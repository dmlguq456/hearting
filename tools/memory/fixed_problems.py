"""What was fixed before, shown where the person tells of the same problem again (memory-system D-119).

One problem is one record (``mem_base.PROBLEM_SOURCE`` + its id; durable, global): its name, what it is ``about``,
short things a person would ``say`` of it, each fix (day, what, where) and the case they do not cover. The body is a
text to read, and ``problem_of`` reads it back. Exchange carries it to every device; no reader of memories shows it.

``notice`` is the one section a person's own window gets after ``mem add``, ``mem note``, ``mem recall`` and
``hearting run backlog add``. It compares letters only (``Problems``), so a line is a candidate the window judges.
Whatever goes wrong here, the section is left out and the command stays as it was.
"""
from __future__ import annotations

import collections
import contextlib
import datetime
import json
import math
import re
import sqlite3
import sys
import time
from pathlib import Path

from mem_base import INJECTION_PAT, PROBLEM_SOURCE, PROBLEM_TAG, PROBLEM_TYPE

SAID, ASKED, CLOSED = .22, .25, .30     # how near the person's words, a search and a closed job must be
LAST_WORDS_SECONDS = 15 * 60
SHOWN_PROBLEMS = SHOWN_FIXES = 3
LINE, NAME, GAP, WHAT = 300, 60, 100, 100
HEAD = ("[fixed before] If this is a problem the person is telling of, say first when it was fixed and what was "
        "fixed, then look for the case those fixes missed:")

_WORD = re.compile(r"[a-z0-9]{2,}|[^\W\d_a-z]{2,}")
_SENTENCE = re.compile(r"[\n.?!;…]+|(?<=[다요네까])\s+(?=\S)")
_SESSION = re.compile(r"\[[0-9a-z]{2}\]")       # how a window is called: "[fe] too"
_UNKNOWN, _ENOUGH = .6, 14                      # the share of a rare piece no problem has; the weight that is enough
_QUOTE = re.compile(r"「([^」]+)」|“([^”]+)”")
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_FIX = re.compile(r"(\d{4}-\d{2}-\d{2}): (.+)")
_INTRO = "A problem the person told of, with what was fixed and when. `mem problems` keeps this record."


def _pieces(text):
    """The pieces of each word: a word of ASCII letters whole, any other in pairs of letters."""
    return [[word] if word.isascii() else [word[i:i + 2] for i in range(len(word) - 1)]
            for word in _WORD.findall(text.casefold())]


class Problems:
    """How near a text is to each problem. The constants were fitted to what a person really said: change none alone."""

    def __init__(self, problems):
        self.about = {problem["id"]: problem["about"] for problem in problems}
        self.held = {}
        for problem in problems:
            says = [problem["name"], problem["name"], *problem["says"]]
            count = collections.Counter(piece for say in says for piece in {p for word in _pieces(say) for p in word})
            self.held[problem["id"]] = {piece: min(1, 3 * n / len(says)) ** .2 for piece, n in count.items()}
        many, total = collections.Counter(piece for held in self.held.values() for piece in held), len(problems)
        self.weight = {piece: math.log(1 + (total - n + .5) / (n + .5)) for piece, n in many.items()}
        self.rare = _UNKNOWN * math.log(1 + (total + .5) / .5)

    def near(self, text, least=SAID):
        """``[(score, problem id, sentence)]``, the nearest first: one thing the problem is about stands in the text, and
        in one sentence two words or more, and enough of its weight, stand in what is said of the problem."""
        text = _SESSION.sub(" 세션 ", text or "")
        whole, best = re.sub(r"[\W_]+", "", text.casefold()), {}
        told = [key for key, about in self.about.items() if any(name in whole for name in about)]
        for sentence in (_SENTENCE.split(text) if told else ()):
            words = _pieces(sentence)
            every = sum(self.weight.get(piece, self.rare) for word in words for piece in word)
            for key in told if every else ():
                held = self.held[key]
                hits = [sum(self.weight[piece] * held[piece] for piece in word if piece in held) for word in words]
                found = sum(hits)
                score = found / every * min(1, found / _ENOUGH)
                if score >= least and sum(hit > 0 for hit in hits) >= 2 and score > best.get(key, (0,))[0]:
                    best[key] = (score, key, sentence.strip())
        return sorted(best.values(), reverse=True)


def nearest(problems, texts):
    """The problems the ``(text, least score)`` pairs tell of, the nearest first."""
    judge, best = Problems(problems), {}
    for text, least in texts:
        for score, key, _sentence in judge.near(text, least):
            best[key] = max(score, best.get(key, 0))
    by_id = {problem["id"]: problem for problem in problems}
    return [by_id[key] for _score, key in sorted(((score, key) for key, score in best.items()), reverse=True)]


def quotes(*texts):
    """The person's words quoted in the texts (「…」, “…”)."""
    return [one or two for text in texts for one, two in _QUOTE.findall(text or "")]


# ---------- the record ----------
def body_of(problem):
    lines = [problem["name"], _INTRO, "", "about:", *(f"- {name}" for name in problem["about"]),
             "says:", *(f"- {say}" for say in problem["says"]), "fixed:"]
    for fix in problem["fixes"]:
        lines += [f"- {fix['day']}: {fix['what']}", *([f"  where: {fix['ref']}"] if fix["ref"] else [])]
    return "\n".join([*lines, *([f"not covered: {problem['gap']}"] if problem["gap"] else [])])


def problem_of(key, body):
    """The problem a record's text holds, None where it does not read as one."""
    lines = str(body or "").splitlines()
    found = {"id": key, "name": lines[0].strip() if lines else "", "about": [], "says": [], "fixes": [], "gap": ""}
    part, parts = None, {"about:": "about", "says:": "says", "fixed:": "fixes"}
    for line in lines[1:]:
        if line in parts:
            part = parts.pop(line)
        elif line.startswith("not covered: ") and part == "fixes":
            found["gap"] = line[len("not covered: "):]
        elif line.startswith("  where: ") and part == "fixes" and found["fixes"]:
            found["fixes"][-1]["ref"] = line[len("  where: "):]
        elif line.startswith("- ") and part == "fixes":
            if not (fix := _FIX.fullmatch(line[2:])):
                return None
            found["fixes"].append({"day": fix.group(1), "what": fix.group(2), "ref": ""})
        elif line.startswith("- ") and part:
            found[part].append(line[2:])
    return found if found["name"] and not parts else None


def _joined(one, other):
    """Two devices' versions of a problem: the fixes of both."""
    return {**other, "fixes": one["fixes"] + [fix for fix in other["fixes"] if fix not in one["fixes"]]}


def load(con):
    """The problems the store holds, in one order on every device; a record that cannot be read is left out."""
    held = "type=? AND status='active' AND substr(source, 1, ?)=?"
    named = (PROBLEM_TYPE, len(PROBLEM_SOURCE), PROBLEM_SOURCE)
    rows = con.execute(f"SELECT source, body FROM records WHERE {held} ORDER BY source, id", named).fetchall()
    if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sync_conflicts'").fetchone():
        fields = ", ".join(f"json_extract(version, '$.{name}') AS {name}" for name in ("source", "body", "type", "status"))
        rows += con.execute(f"SELECT source, body FROM (SELECT {fields}, op_id FROM (SELECT op_id, CAST(variant_bytes AS TEXT) AS "
                            f"version FROM sync_conflicts WHERE resolved_by IS NULL)) WHERE {held} ORDER BY source, op_id", named)
    problems = {}
    for source, body in rows:
        key = source[len(PROBLEM_SOURCE):]
        if problem := problem_of(key, body):
            problems[key] = _joined(problems[key], problem) if key in problems else problem
    return [problems[key] for key in sorted(problems)]


def read(mem):
    """``load`` from the store as it stands, [] without one; it writes nothing."""
    if not mem.DB.is_file():
        return []
    with contextlib.closing(sqlite3.connect(mem.DB.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as con:
        return load(con)


# ---------- the section ----------
def _cut(text, most):
    return text if len(text) <= most else text[:most - 1].rstrip() + "…"


def _newest(problem):
    fixes = problem["fixes"]
    return [fixes[at] for at in sorted(range(len(fixes)), key=lambda at: (fixes[at]["day"], at), reverse=True)]


def line(problem):
    """One problem on one line: its fixes, the newest first, and the case they do not cover."""
    start = f"  - {_cut(problem['name'], NAME)}: "
    left = f". Not covered: {_cut(problem['gap'], GAP)}" if problem["gap"] else ""
    said = [f"{fix['day']} {fix['what']}" for fix in _newest(problem)[:SHOWN_FIXES]]
    while len(said) > 1 and len(start + "; ".join(said) + left) > LINE:
        said.pop()
    return start + _cut("; ".join(said), LINE - len(start) - len(left)) + left


def _section(problems):
    lines = [text for text in map(line, problems) if not INJECTION_PAT.search(text)]
    return "\n".join([HEAD, *lines]) + "\n" if lines else ""


def _window(mem):
    """``(harness, session id)`` of the person's own window, None for a worker or an unknown session."""
    labels = mem._labels_module() if mem._exchange_main_session() else None
    session = labels.main_session() if labels is not None else None
    return tuple(session.split(":", 2)[1:]) if session else None


def _last_words(harness, sid):
    """What the person last said in this window, '' when that is a while ago or cannot be read."""
    try:
        tools = str(Path(__file__).resolve().parents[1])
        if tools not in sys.path:
            sys.path.append(tools)
        from fleet.explorer import timeline
        return next((row["text"] for row in timeline.said(harness, sid, most=1, whole=True)
                     if time.time() - row["at"] <= LAST_WORDS_SECONDS), "")
    except Exception:  # noqa: BLE001 - the command's own words are still compared
        return ""


def _unshown(mem, sid, problems):
    """Those this window was not shown today, now counted as shown; beside what prompt candidates keep of it."""
    digest, name = mem._seen_names(sid, "fixed-problems")
    now, today = time.time(), datetime.date.today()
    with mem._seen_lock(name) as held:
        state = mem._seen_load(name, now)
        new = [problem for problem in problems
               if datetime.date.fromtimestamp(state["ids"].get(problem["id"], 0)) != today]
        if held and new:
            state["ids"].update((problem["id"], now) for problem in new)
            mem._seen_save(name, digest, "fixed-problems", state, now)
    return new


def notice(mem, texts, problems=None):
    """The section for a command whose own ``(text, least score)`` pairs are ``texts``, '' for none. ``problems``: what
    the command has already read of the store."""
    try:
        problems = read(mem) if problems is None else problems
        window = _window(mem) if problems else None
        if window is None:
            return ""
        near = nearest(problems, [*texts, (_last_words(*window), SAID)])
        return _section(_unshown(mem, window[1], [problem for problem in near if problem["fixes"]][:SHOWN_PROBLEMS]))
    except (Exception, SystemExit):  # noqa: BLE001 - see the module's last sentence
        return ""


def show(stream, text):
    with contextlib.suppress(OSError, ValueError):
        stream.write(text)


# ---------- writing ----------
def _settle(mem):
    """Write one text for each problem that two devices changed at once: the fixes of both."""
    versions = {}
    con = mem.get_con()
    try:
        for rid, op_id, version in con.execute("SELECT record_id, op_id, CAST(variant_bytes AS TEXT) FROM sync_conflicts "
                                               "WHERE resolved_by IS NULL ORDER BY op_id"):
            state = json.loads(version)
            if mem.own_list(state.get("type"), state.get("source")) and state["source"].startswith(PROBLEM_SOURCE):
                versions.setdefault((rid, state["source"][len(PROBLEM_SOURCE):]), []).append(op_id)
        joined = {problem["id"]: body_of(problem) for problem in load(con)} if versions else {}
    finally:
        con.close()
    for (rid, key), parents in versions.items():
        with contextlib.redirect_stdout(sys.stderr):
            mem.resolve_conflict(rid, joined.get(key), parents=parents)


def _write(mem, key, change, *, start=None):
    """Keep what ``change(problem)`` makes of the problem ``key``, or begin it with ``start`` →
    ``"new"``, ``"changed"``, ``"same"``, or None for no such record."""
    source, operation = PROBLEM_SOURCE + key, []

    def text(problem):
        return mem.sanitize(body_of(problem))[0]

    def changed(body, tags, links):
        new = change(problem_of(key, body))
        return None if new is None or text(new) == body else (text(new), tags or [PROBLEM_TAG], links)

    def missing(con):
        known.append(mem.find_by_source("durable", "global", PROBLEM_TYPE, source, "global", con))
        return start is None and known[0] is None

    known = []
    first = start or {"id": key, "name": "a problem that is already kept", "about": [], "says": [], "fixes": [], "gap": ""}
    kept = mem.write_record("durable", "global", PROBLEM_TYPE, text(first), tags=[PROBLEM_TAG], source=source, quiet=True,
                            headline=start and start["name"], record_id=f"d_fixed-problem-{key}", dedup_body=False,
                            upsert=changed, guard=missing, retry_guard=False,
                            before_commit=lambda _con, op_id: operation.append(op_id))
    return None if kept is None else "same" if not operation else "changed" if known[0] else "new"


def fixed(mem, *, title, words, what, day):
    """A job the person's words started is installed or closed: one line under the one problem nearest to its title and
    those ``words`` → that problem, None when there is none or the job stands under one already."""
    problems = read(mem)
    if any(fix["ref"] == title for problem in problems for fix in problem["fixes"]):
        return None
    near = nearest(problems, [("\n".join([title, *words]), CLOSED)])
    if not near:
        return None
    new = {"day": day, "what": _cut(re.split(r"(?<=[.!?。])\s+", _one_line(what))[0].rstrip(".。"), WHAT), "ref": _one_line(title)}

    def add(problem):
        return problem and {**problem, "fixes": [*problem["fixes"], new]}
    _settle(mem)
    return near[0] if _write(mem, near[0]["id"], add) == "changed" else None


def _one_line(text):
    return " ".join(text.split())


def _given(raw):
    """One group of ``--file``, its texts on one line each; ValueError says what is wrong with it."""
    if not isinstance(raw, dict) or not isinstance(raw.get("id"), str) or not _ID.fullmatch(raw["id"]):
        raise ValueError("each group needs an id of letters, digits, '.', '_' or '-'")
    where = raw["id"]

    def text(value, name, need=False):
        if not isinstance(value, str) and (need or value is not None) or need and not value.strip():
            raise ValueError(f"{where}: {name} takes a text")
        return _one_line(value or "")

    def items(name):
        if not isinstance(raw.get(name, []), list):
            raise ValueError(f"{where}: {name} takes a list")
        return raw.get(name, [])

    fixes = []
    for fix in items("fixes"):
        if not isinstance(fix, dict):
            raise ValueError(f"{where}: a fix takes day, what and ref")
        day = text(fix.get("day"), "a fix's day", True)
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            raise ValueError(f"{where}: a fix's day is YYYY-MM-DD, not {day}")
        datetime.date.fromisoformat(day)
        fixes.append({"day": day, "what": text(fix.get("what"), "a fix's what", True), "ref": text(fix.get("ref"), "a fix's ref")})
    return {"id": where, "name": text(raw.get("name"), "name", True), "fixes": fixes, "gap": text(raw.get("gap"), "gap"),
            **{name: [text(value, name, True) for value in items(name)] for name in ("about", "says")}}


def _put_file(mem, path):
    try:
        raw = json.loads(sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8"))
        if not isinstance(raw, list):
            raise ValueError("the file holds a list of groups")
        given = [_given(group) for group in raw]
        if len({problem["id"] for problem in given}) != len(given):
            raise ValueError("an id stands twice")
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"[problems] {exc}; nothing written\n")
        return 2
    counts = collections.Counter()
    _settle(mem)
    for problem in given:
        gone = []

        def replaced(old, problem=problem, gone=gone):
            gone[:] = [fix for fix in (old or {"fixes": []})["fixes"] if fix not in problem["fixes"]]
            return problem
        counts[_write(mem, problem["id"], replaced, start=problem)] += 1
        for fix in gone:        # a job closed since may have added it: said, so that it can be put back
            print(f"[problems] {problem['id']}: no longer holds {fix['day']} {fix['what']}"
                  + (f" ({fix['ref']})" if fix["ref"] else ""))
    print(f"[problems] {counts['new']} new, {counts['changed']} changed, {counts['same']} unchanged")
    return 0


def _remove(mem, key):
    _settle(mem)
    con = mem.get_con()
    try:
        ids = [rid for rid, in con.execute("SELECT id FROM records WHERE type=? AND source=?", (PROBLEM_TYPE, PROBLEM_SOURCE + key))]
    finally:
        con.close()
    removed = [rid for rid in ids if mem.delete_record(rid, quiet=True, journal=False)]
    print(f"[problems] removed {key}" if removed else f"[problems] no such problem: {key}")
    return 0 if removed else 1


def run(mem, args):
    """``mem problems``: the list, what is near a text, or a change of the list."""
    if args.file is not None:
        return _put_file(mem, args.file)
    if args.remove is not None:
        return _remove(mem, args.remove)
    problems = read(mem)
    if args.text is not None:
        near = [problem for problem in nearest(problems, [(args.text, SAID)]) if problem["fixes"]]
        print(_section(near[:SHOWN_PROBLEMS]).rstrip("\n") or "(no fixed problem is near this)")
        return 0
    for problem in problems:
        print(f"{problem['id']} · {problem['name']} · {_newest(problem)[0]['day'] if problem['fixes'] else '-'}")
    print("(one in full: mem show d_fixed-problem-<id>)" if problems else "(no problem is kept here)")
    return 0
