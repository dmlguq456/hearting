"""Which memories reach a reader without being asked for (memory-system D-97).

One order for the three places that show memory by themselves; a place differs only in how much it
takes, and this file is the one home of the order and of the fence every place shares:

  order                                      session start      prompt candidates  worker's first text
  1 always: ``audience:`` labels             9 lines            -                  ``all`` only, 3 bodies
  2 labels of this work (unit, field, repo)  -                  -                  bodies, 4 with 1
    and, naming no field, a part of it       -                  -                  among them (D-108)
  3 the user's latest rules                  2 shared, 2 here   -                  shared preferences, 4 titles
  4 words that match                         -                  2 lines            -
  open work of this project                  the other lines    -                  -

``mem inject`` (session start), ``mem candidates`` (a prompt) and ``mem bootstrap-context`` (a worker's first
text) all read it.

Read-only: nothing here writes, and an inferred topic never chooses a record (D-89, D-92). Functions
take the ``mem`` module and an open connection, as ``structure`` does, and return ``(meta, body)`` rows.
"""

from __future__ import annotations

import collections
import datetime
import hashlib
import json
import math
import re
import sqlite3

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
START_FOREIGN_OBLIGATIONS = 0
START_WORK_OMIT_TYPES = frozenset(("note", "project-completion", "user-correction"))
START_DURABLE = 2 * START_RULES          # rules, and other durable records where no rule is
START_PARTS = ("always", "work", "shared", "local", "other")

# The least share of a prompt's words, weighed by how rare each is, that a candidate carries.
PROMPT_OVERLAP = 0.15
# A word that at most this share of the other records' text carries says what a prompt is about. A headline
# is too short to tell: there "check" and "screen" are as rare as the name of a service.
PROMPT_UNCOMMON = 0.04
# Words that hold a sentence together and name nothing. A headline is short, so there they are rare,
# and a rare word would weigh like a subject. Listed as the tokenizer leaves them, without particles.
_FILLERS = frozenset("""
이 그 저 이것 그것 저것 이거 그거 저거 이건 그건 이게 그게 여기 거기 저기 이런 그런 저런 이렇게 그렇게 이번 그때 제 제가 저희
내 내가 네 네가 우리 것 것은 것을 것이 것만 것도 것으 거 건 걸 게 수 때 때문 때는 때까지 점 등 및 중 쪽 번 번째 뒤 앞 위 아래 안
밖 전 후 끝 더 덜 좀 잘 다 또 다시 이미 아직 지금 이제 먼저 바로 직접 모두 전부 함께 같이 그냥 아주 매우 너무 약 계속 이어서
이어서해 따로 새 각 하나 둘 셋 한 두 세 여러 같은 같음 다른 없는 있는 하는 되는 된 될 할 해 함 하고 해서 하면 되면 했고 됐고 있어 없어
있고 없고 있으면 없으면 있음 없음 않음 않고 않은 않는 않으면 없이 아니 아니라 대로 그대 그리고 그래서 그러면 그럼 그런데 근데 하지만 왜 뭐
뭔가 무엇 어떻게 어디 언제 누가 정도 지 은 는 가 을 를 의 에 와 과 도 만 로 으로 에서 까지 부터 라고 라는
a an the is are was were be been to of in on at and or for with by as it its this that not no
""".split())
_FINITE_VERB = re.compile(r"[가-힣](?:니다|세요|까요|어요|아요|해요|네요|지요|시오)\Z")
_INDEX_WORD = re.compile(r"[^\W_]+")

# Which lines a prompt is shown (memory-system D-102): in 477 judged lines none of those left out was about it.
PROMPT_LINES = 2                         # the third place stays empty
PROMPT_REPLACED = 2                      # one that took over this many of its own type is a list rewritten all day
PROMPT_WORK_DAYS = 1                     # open work: the day it was made, and this many after
PROMPT_LEFT_OUT = ("place", "title", "bundle", "old_work")

# How much a worker's first text takes; ``mem bootstrap-context --limit`` bounds its bodies together.
WORKER_ALWAYS = 3                        # bodies
WORKER_LATEST = 4                        # titles
WORKER_LATEST_TYPES = ("preference",)    # a correction often held only where it was said


def fence_sql(mem, con, *, include_personal_examples=False):
    """The predicate every place shares; bind ``(mem._names_json(project), today)``. A retired, expired,
    flagged, disputed, conflicted or search-only record, and any record of another project, never passes."""
    conflicts = ("AND id NOT IN (SELECT record_id FROM sync_conflicts WHERE resolved_by IS NULL) "
                 if mem.has_sync_conflicts(con) else "")
    example_fence = "" if include_personal_examples else "AND type<>'personal-example' "
    return ("status='active' AND (injection_flag=0 OR injection_flag IS NULL) "
            f"AND (scope='global' OR {mem._NAMES_SQL}) "
            f"AND {mem._unexpired_sql('')} "
            f"AND type<>'profile' {example_fence}"
            f"AND {mem._recovery_fence_sql('')} "
            f"AND {mem.settled_preference_sql(con, 'id')} {conflicts}"
            f"AND instr(COALESCE(tags,''), '\"{SEARCH_ONLY_TAG}')=0")


def for_repository(mem, con, project):
    """A test of a record's topics: false when its ``repo:`` label names only other projects. No other
    label is read: which reader an ``audience:`` or a ``unit:`` means is for that reader's place to ask."""
    known = {"repo": mem._bootstrap_known((), project, con)["repo"]}
    return lambda topics: mem._bootstrap_matched(mem._bootstrap_stated(topics), known) is not None


def _rows(mem, con, project, where, params=()):
    """Fenced records in a replica-independent order, excluding other repositories."""
    here = for_repository(mem, con, project)
    found = mem.db_iter_records(con, f"{fence_sql(mem, con)} AND ({where}) ORDER BY created, id",
                                (mem._names_json(project, con), mem.today(), *params))
    return [(meta, body) for meta, body in found if here(meta.get("topics"))]


def said_key(mem, meta):
    """``(day, moment)`` the user said a rule: its ``preference-said:`` time on this machine's
    calendar, else the day the record was made."""
    said = mem._said_of(meta.get("tags"))
    if not said:
        return (meta.get("created") or "", "")
    moment = datetime.datetime.fromisoformat(said.replace("Z", "+00:00")).astimezone()
    return (moment.date().isoformat(), said)


def _latest_said(mem, rows):
    """Latest said first, then creation time and stable record ID."""
    return sorted(rows, key=lambda row: (said_key(mem, row[0]), *_tie_key(row)), reverse=True)


def _tie_key(row):
    return (row[0].get("created") or "", row[0]["id"])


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
    return sorted(rows, key=lambda row: (row[0].get("strength") or 1, row[0].get("updated") or "", *_tie_key(row)), reverse=True)


def _latest_updated(rows):
    return sorted(rows, key=lambda row: (row[0].get("updated") or "", *_tie_key(row)), reverse=True)


def open_work(mem, con, project):
    """This project's open work: what waits for an answer, latest first, then the rest by day of update and
    then strength, then the promises kept for longer than a working record lives, latest first.

    A promise waits at whichever tier it is kept until it is received (``consumed``). One made durable long
    ago takes only a line nothing newer needs, so old promises never fill the summary of a busy project; a
    delivery nobody took for as long no longer goes first either."""
    rows = _rows(mem, con, project,
                 f"{mem._NAMES_SQL} AND (tier='working' OR (scope='project' AND (delivery_state='pending' "
                 "OR (type=? AND COALESCE(delivery_state,'')<>'consumed'))))",
                 (mem._names_json(project, con), PROMISE_TYPE))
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
    rest.sort(key=lambda row: (row[0].get("updated") or "", row[0].get("strength") or 1, *_tie_key(row)), reverse=True)
    return _latest_updated(waiting) + rest + _latest_updated(kept)


def start(mem, con, project, *, lines, work, durable, session_id=None, harness=None):
    """What a session start shows: ``always``, ``work``, ``shared`` and ``local`` rules, and ``other``
    durable records (``START_PARTS``), each a list of rows, with the counts of this project's records left
    out and ``always_more``, the labelled records past the limit, which the reader is told about.

    ``lines`` bounds them all; ``work`` and ``durable`` bound open work and the durable lines after
    ``always``. Open work takes its lines before any rule does, and a record is shown once. ``other`` keeps
    a project that has little to show readable: only when open work left lines free, this project's
    strongest durable records take the durable lines no rule took.
    """
    chosen, shown = {}, set()
    omitted_work, reserved = set(), 0

    def take(part, rows, limit):
        rows = [row for row in rows if row[0]["id"] not in shown and row[0]["id"] not in omitted_work]
        chosen[part] = rows[:max(0, min(limit, lines - len(shown) - reserved))]
        shown.update(meta["id"] for meta, _body in chosen[part])

    labelled = always(mem, con, project, (AUDIENCE_EVERYONE, AUDIENCE_MAIN))
    take("always", labelled, START_ALWAYS)
    unfinished = open_work(mem, con, project)
    eligible = unfinished
    excluded = set()
    session_work = False
    if session_id:
        def maker(row):
            values = set()
            for entity in row[0].get("entities") or []:
                if isinstance(entity, str) and entity.startswith("maker-session:"):
                    kind, sep, sid = entity[len("maker-session:"):].partition(":")
                    if sep and kind and sid:
                        values.add((kind, sid))
            return next(iter(values)) if len(values) == 1 else None

        makers = [maker(row) for row in unfinished]
        matching = {m[0] for m in makers if m and m[1] == session_id}
        reader_harness = harness or (next(iter(matching)) if len(matching) == 1 else None)

        def relation(m):
            if not m:
                return None
            if m[1] == session_id:
                return m[0] == reader_harness if reader_harness else None
            return False

        foreign = lambda row, m: (relation(m) is False and row[0].get("type") == PROMISE_TYPE)
        if any(foreign(row, m) for row, m in zip(unfinished, makers)):
            session_work = True
            pairs = list(zip(unfinished, makers))
            pairs.sort(key=lambda pair: relation(pair[1]) is not True)
            eligible = []
            foreign_count = 0
            for row, m in pairs:
                if row[0]["id"] not in shown and foreign(row, m):
                    if foreign_count >= START_FOREIGN_OBLIGATIONS:
                        excluded.add(row[0]["id"])
                        continue
                    foreign_count += 1
                eligible.append(row)
    take("work", eligible, work)
    work_slots = len(chosen["work"])
    if session_work:
        omitted_work = {meta["id"] for meta, _body in chosen["work"]
                        if meta.get("type") in START_WORK_OMIT_TYPES and meta.get("delivery_state") != "pending"}
        chosen["work"] = [row for row in chosen["work"] if row[0]["id"] not in omitted_work]
        shown.difference_update(omitted_work)
        reserved = len(omitted_work)
    take("shared", rules(mem, con, project, "global"), min(START_RULES, durable))
    durable -= len(chosen["shared"])
    take("local", rules(mem, con, project, "project"), min(START_RULES, durable))
    durable -= len(chosen["local"])
    durables = _rows(mem, con, project, "tier='durable' AND scope='project'")
    take("other", _by_strength([row for row in durables if row[0]["id"] not in excluded]),
         durable if work_slots < work else 0)
    chosen["always_more"] = sum(meta["id"] not in shown for meta, _body in labelled)
    chosen["foreign_omitted"] = len(excluded)
    chosen["left_out"] = {
        "working": sum(meta["tier"] == "working" and meta["id"] not in shown for meta, _body in unfinished),
        "durable": sum(meta["id"] not in shown for meta, _body in durables)}
    return chosen


def prompt_terms(mem, text):
    """The words of a prompt worth searching, as search terms, at most ``CANDIDATE_MAX_FTS_TERMS``.

    Left out: fillers, finite verbs of polite speech, numbers that name nothing (one or two digits, or a
    number inside a longer name, which is still searched whole), and a word already taken in another
    spelling the index reads as the same."""
    found = {}
    for word in text.split():
        terms = mem._tokenize_query(word)
        for term in terms:
            parts = tuple(_INDEX_WORD.findall(term.casefold()))
            plain = "".join(parts)
            if plain in _FILLERS or _FINITE_VERB.search(plain) or (
                    plain.isdigit() and len(parts) == 1 and (len(terms) > 1 or len(plain) < 3)):
                continue
            found.setdefault(parts, term)
            if len(found) == mem.CANDIDATE_MAX_FTS_TERMS:
                return list(found.values())
    return list(found.values())


def prompt_overlap(mem, con, project, terms, record_ids):
    """``{record id: share}``: how much of a prompt's weight each candidate carries.

    A word weighs more the fewer of the records this project can see carry it (BM25's IDF); a word none
    of them carries weighs nothing. The share only keeps weak lines from being shown: it neither ranks
    nor adopts a record.

    A long prompt says several things and a record is about one of them. So the best match, the first of
    ``record_ids``, needs no more than the weight of two average words when it shares two uncommon ones:
    what the prompt names and what it is about to do. Up to ``2 / PROMPT_OVERLAP`` weighed words that asks
    for more than the least share does, and nothing changes.
    """
    visible = {row[0] for row in con.execute(f"SELECT id FROM records WHERE {fence_sql(mem, con)}",
                                             (mem._names_json(project, con), mem.today()))}
    names = dict(con.execute("SELECT rowid,id FROM records_capsule_fts"))
    seen = {rowid for rowid, record_id in names.items() if record_id in visible}
    total, words, shared, carried = 0.0, 0, [], dict.fromkeys(record_ids, 0.0)
    for term in terms:
        hits = seen.intersection(row[0] for row in con.execute(
            "SELECT rowid FROM records_capsule_fts WHERE records_capsule_fts MATCH ?", (term,)))
        if not hits:
            continue
        weight = math.log(1 + (len(seen) - len(hits) + 0.5) / (len(hits) + 0.5))
        total += weight
        words += 1
        for record_id in {names[rowid] for rowid in hits}.intersection(carried):
            carried[record_id] += weight
            if record_id == record_ids[0]:
                shared.append(term)
    shares = {record_id: share / total if total else 0.0 for record_id, share in carried.items()}
    longer = words * PROMPT_OVERLAP / 2
    if longer > 1:
        few = 1 + PROMPT_UNCOMMON * len(names)      # its own text, and few others
        counts = [con.execute("SELECT COUNT(*) FROM records_fts WHERE records_fts MATCH ?", (term,)).fetchone()[0]
                  for term in shared]
        if sum(count <= few for count in counts) >= 2:
            shares[record_ids[0]] *= longer
    return shares


def for_sent_text(mem, con, rows):
    """Of a prompt's chosen lines ``(id, tier, type, headline)``, those offered when another session sent
    the text: this moment's open work. The places of the others stay empty.

    Such a text speaks of work going on, and in the 2026-12-25 sample only working records were about it. A
    record of how a matter ended is no open work either: one that replaced a promise, or whose headline opens
    by saying so (the promise's own row expires first, and its link with it). A rule, a choice or a promise
    is never taken for one."""
    marks = ",".join("?" for _ in rows)
    promises = ",".join("?" for _ in mem._OBLIGATION_TYPES)
    closed = {row[0] for row in con.execute(
        f"SELECT superseded_by FROM records WHERE superseded_by IN ({marks}) AND type IN ({promises})",
        (*(row[0] for row in rows), *mem._OBLIGATION_TYPES))}
    return [row for row in rows if row[1] == "working" and (
        row[2] in mem._NEVER_AN_ENDING or not (row[0] in closed or mem._ENDED_OPENING.match(row[3])))]


def prompt_unfit(mem, con, terms, rows):
    """``{record id: why}`` of a prompt's chosen lines ``(id, tier, type, headline)`` that are not shown,
    whoever sent it; the first of ``PROMPT_LEFT_OUT`` that holds.

    ``title``: the stored title (an answered choice prints its answer first, ``mem_base._decision_line``) has
    none of the prompt's words, so its reader cannot tell why it came. ``bundle``: it took over
    ``PROMPT_REPLACED`` records of its own type or more, itself or through those it replaced, as a session's list
    of what is left does. ``old_work``: a working record made before yesterday."""
    def read(words):
        return {tuple(_INDEX_WORD.findall(word.casefold())) for word in words} - {()}      # a bare 「 is no word

    ids = [row[0] for row in rows]
    marks = ",".join("?" for _ in ids)
    made = dict(con.execute(f"SELECT id,created FROM records WHERE id IN ({marks})", ids))
    replaced = dict(con.execute(
        f"WITH RECURSIVE earlier(top,id) AS (SELECT superseded_by,id FROM records WHERE superseded_by IN ({marks}) "
        "UNION SELECT e.top,r.id FROM earlier e JOIN records r ON r.superseded_by=e.id) "
        "SELECT e.top,COUNT(*) FROM earlier e JOIN records r ON r.id=e.id JOIN records t ON t.id=e.top "
        "WHERE r.type=t.type AND r.id<>t.id GROUP BY e.top", ids))
    oldest = (datetime.date.fromisoformat(mem.today()) - datetime.timedelta(days=PROMPT_WORK_DAYS)).isoformat()
    asked, unfit = read(terms), {}
    for rid, tier, _type, headline in rows:
        if not asked & read(mem._tokenize_query(mem._candidate_title(headline))):
            unfit[rid] = "title"
        elif replaced.get(rid, 0) >= PROMPT_REPLACED:
            unfit[rid] = "bundle"
        elif tier == "working" and (made.get(rid) or "") < oldest:
            unfit[rid] = "old_work"
    return unfit


def prompt_lines(rows, unfit):
    """``(shown, left_out)`` of the lines a session has not seen: those in the first ``PROMPT_LINES`` places
    that ``prompt_unfit`` let through, and how many each of ``PROMPT_LEFT_OUT`` left out. No line moves up."""
    why = ["place" if at >= PROMPT_LINES else unfit.get(row[0]) for at, row in enumerate(rows)]
    return ([row for row, reason in zip(rows, why) if not reason],
            {reason: why.count(reason) for reason in PROMPT_LEFT_OUT})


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


def _for_the_window(mem, con):
    """Ids of the shared records filed only in groups the user's list marks ``(audience:main)``
    (``structure.part_places``, D-110). A record in no part, or in another part too, is not one."""
    import structure
    places = structure.part_places(mem, con, structure.EVERY_PROJECT)
    if not any(place["main"] for place in places):
        return set()
    members = structure.part_members(mem, con, structure.EVERY_PROJECT, only={place["part"] for place in places})
    marked, other = set(), set()
    for place in places:
        (marked if place["main"] else other).update(members.get(place["part"], ()))
    return marked - other


_PURPOSE = re.compile(r"^(?:Assignment:\s*)?(?:Intent|Why):(.*)$", re.M)     # the lines of what the work is for


def _pieces(text):
    """Counts of what two texts are compared by: whole Latin words, and letter pairs of any other script."""
    found = collections.Counter()
    for word in re.findall(r"[a-z0-9]{2,}|[^\W\d_a-z]{2,}", (text or "").casefold()):
        found.update([word] if word.isascii() else (word[at:at + 2] for at in range(len(word) - 1)))
    return found


def _nearness(task, rows):
    """``{id: how near the rule is to what the work is for}`` (BM25 against the task's ``Intent:`` and ``Why:`` lines);
    nothing without them, so the reader of a stage's fixed task puts those lines of the work's request in front."""
    wanted = _pieces(" ".join(_PURPOSE.findall(task or "")))
    if not wanted or not rows:
        return {}
    texts = {meta["id"]: _pieces(" ".join((meta.get("headline") or "", *(meta.get("aliases") or ()), body[:900])))
             for meta, body, _matched in rows}
    holding = collections.Counter(piece for text in texts.values() for piece in text)
    usual = sum(sum(text.values()) for text in texts.values()) / len(texts) or 1
    return {rid: sum(math.log(1 + (len(texts) - holding[piece] + .5) / (holding[piece] + .5)) * text[piece] * 2.2
                     / (text[piece] + 1.2 * (.4 + .6 * sum(text.values()) / usual)) for piece in wanted if piece in text)
            for rid, text in texts.items()}


def worker(mem, con, project, labels, *, bodies, turn="", task=""):
    """What a worker's first text chooses from: ``(chosen, latest)``, each a list of
    ``(meta, body, matched)`` in the order it is shown.

    ``chosen``: up to ``WORKER_ALWAYS`` records for everyone, then those labelled for this work until
    ``bodies`` are filled; what is left of both follows for the titles. Among the labelled are the records that
    state no field and are filed under a part the user's list puts under this work's field (``heads.linked``);
    ``matched`` says they came that way. A record that states a field goes to that field alone. ``latest``: the user's latest
    shared preferences that hold for this worker and are not chosen; the text shows ``WORKER_LATEST``. One that names
    no reader and is filed only in groups marked for a person's window is not among them (``_for_the_window``).

    Labelled records go direct words first, then no stated origin, then observed; inside that the unit's
    before the field's, then strength and update. When more match than the text holds, the nearest to what
    ``task`` says it is for (a stage's work request) come first (``_nearness``), titles too. Where that says nothing
    ``turn`` (one piece of work: its route) shuffles instead, or the same ones would be left out every time:
    every worker of that work gets the same order, another piece of work another one, and nothing records
    what was handed over.

    A record for everyone, or the latest, must have every condition it states answered; a labelled one was
    asked for by a label, so a kind this worker has no label for does not rule it out.
    """
    known = mem._bootstrap_known(labels, project, con)

    def whole(rows):
        return [row for row in _answered(mem, con, rows, known)
                if mem._bootstrap_stated(row[0].get("topics")).keys() <= known.keys()]

    everyone = whole(always(mem, con, project, (AUDIENCE_EVERYONE,)))
    taken = {meta["id"] for meta, _body, _matched in everyone}
    labelled = []
    if labels:
        import heads
        marks = ",".join("?" for _ in labels)
        rows = _rows(mem, con, project, f"id IN (SELECT record_id FROM record_topics WHERE topic IN ({marks}))",
                     tuple(labels))
        have = {meta["id"] for meta, _body in rows}
        through, added = {}, []
        try:        # what the parts add never costs what the labels give: a part that cannot be read adds nothing
            parts = heads.linked(mem, con, project, {label.partition(":")[2] for label in known.get("field", ())})
            if parts:
                for row in _rows(mem, con, project, "id IN (SELECT value FROM json_each(?))",
                                 (json.dumps(sorted(parts)),)):
                    rid = row[0]["id"]
                    if rid not in have and "field" not in mem._bootstrap_stated(row[0].get("topics")):
                        through[rid] = [f"part of field:{name}" for name in parts[rid]]
                        added.append(row)
        except sqlite3.Error:
            through, added = {}, []
        rows += added
        labelled = [(meta, body, [*through.get(meta["id"], ()), *matched])
                    for meta, body, matched in _answered(mem, con, _by_strength(rows), known)
                    if meta["id"] not in taken]

    near = _nearness(task, labelled)

    def share(row):
        shuffled = hashlib.sha256(f"{turn}\0{row[0]['id']}".encode()).hexdigest() if turn else ""
        return not any(label.startswith("unit:") for label in row[2]), -near.get(row[0]["id"], 0), shuffled

    labelled.sort(key=lambda row: (
        mem._BOOTSTRAP_ORIGIN_RANK.get(mem._bootstrap_origin(row[0].get("tags")), 1), *share(row)))
    first = everyone[:WORKER_ALWAYS]
    fill = max(0, bodies - len(first))
    titles = sorted(labelled[fill:], key=share) if turn else labelled[fill:]
    chosen = first + labelled[:fill] + everyone[WORKER_ALWAYS:] + titles
    taken.update(meta["id"] for meta, _body, _matched in labelled)
    latest = [row for row in whole(rules(mem, con, project, "global", WORKER_LATEST_TYPES))
              if row[0]["id"] not in taken]
    try:        # a list, parts or a record that cannot be read hold nothing back: the text is as it was without this
        window = _for_the_window(mem, con)
    except (sqlite3.Error, ValueError, TypeError, KeyError):
        window = set()
    # A record that names its reader keeps to that; one that does not is read as its groups say.
    latest = [row for row in latest if row[0]["id"] not in window
              or "audience" in mem._bootstrap_stated(row[0].get("topics"))]
    return chosen, latest
