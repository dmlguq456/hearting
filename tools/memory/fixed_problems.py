"""What was fixed before, shown where the person tells of the same problem again (memory-system D-119).

Each problem has a list record. Closing a backlog job adds a separate fix record. Both are durable and global,
share the ``mem_base.PROBLEM_SOURCE`` prefix, and travel through ordinary memory exchange.

``notice`` is the one section a person's own window gets after ``mem add``, ``mem note``, ``mem recall`` and
``hearting run backlog add``. It compares letters only (``Problems``), so a line is a candidate the window judges.
Whatever goes wrong here, the section is left out and the command stays as it was.
"""
from __future__ import annotations

import collections
import contextlib
import datetime
import hashlib
import json
import math
import re
import sqlite3
import sys
import time
from pathlib import Path

from mem_base import INJECTION_PAT, PROBLEM_SOURCE, PROBLEM_TAG, PROBLEM_TYPE, sanitize

SAID, ASKED, CLOSED = .22, .25, .30     # how near the person's words, a search and a closed job must be
LAST_WORDS_SECONDS, LAST_WORDS_EDGE = 15 * 60, 2000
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
_FIX = re.compile(r"^- (\d{4}-\d{2}-\d{2}): ([^\n]+)(?:\n  where: ([^\n]+))?$", re.MULTILINE)
_INTRO = "A problem the person told of, with what was fixed and when. `mem problems` keeps this record."
_RECORD = ("durable", "global", PROBLEM_TYPE)
_HELD = "tier='durable' AND scope='global' AND type=?"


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
def _fix_body(fix):
    day, what, ref = (fix[key] for key in ("day", "what", "ref"))
    return f"- {day}: {what}" + (f"\n  where: {ref}" if ref else "")


def body_of(problem):
    lines = [problem["name"], _INTRO, "", "about:", *(f"- {name}" for name in problem["about"]),
             "says:", *(f"- {say}" for say in problem["says"]), "fixed:", *map(_fix_body, problem["fixes"])]
    return "\n".join([*lines, *([f"not covered: {problem['gap']}"] if problem["gap"] else [])])


def problem_of(key, body):
    """The problem a record's text holds, None where it does not read as one."""
    lines = str(body or "").splitlines()
    found = {"id": key, "name": lines[0].strip() if lines else "", "about": [], "says": [], "fixes": [], "gap": ""}
    part, parts, fix_lines = None, {"about:": "about", "says:": "says", "fixed:": "fixes"}, []
    for line in lines[1:]:
        if line in parts:
            part = parts.pop(line)
        elif line.startswith("not covered: ") and part == "fixes":
            found["gap"] = line[len("not covered: "):]
        elif part == "fixes":
            fix_lines.append(line)
        elif line.startswith("- ") and part:
            found[part].append(line[2:])
    found["fixes"] = [{"day": day, "what": what, "ref": ref}
                      for day, what, ref in _FIX.findall("\n".join(fix_lines)) if what.strip()]
    return found if found["name"] and not parts else None


def load(con):
    """Read each list record before its fixes; ordinary memory conflicts have no active row."""
    problems = {}
    rows = con.execute(f"SELECT source, body FROM records WHERE {_HELD} AND status='active' AND source GLOB ?"
                       " ORDER BY source, id", (PROBLEM_TYPE, PROBLEM_SOURCE + "*"))
    for source, body in rows:
        key, child, _ = source[len(PROBLEM_SOURCE):].partition("/")
        if not child and (problem := problem_of(key, body)) is not None:
            problems[key] = problem
        elif child and key in problems and isinstance(body, str) and (fix := _FIX.fullmatch(body)):
            day, what, ref = fix.groups()
            held = problems[key]["fixes"]
            if what.strip() and ref and all(f["ref"] != ref for f in held):
                held.append({"day": day, "what": what, "ref": ref})
    return list(problems.values())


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
    start = f"  - {_cut(problem['name'], NAME)}"
    left = f". Not covered: {_cut(problem['gap'], GAP)}" if problem["gap"] else ""
    said = [f"{fix['day']} {fix['what']}" for fix in _newest(problem) if not INJECTION_PAT.search(fix["what"])][:SHOWN_FIXES]
    if not said:
        return start + left
    start += ": "
    while len(said) > 1 and len(start + "; ".join(said) + left) > LINE:
        said.pop()
    return start + _cut("; ".join(said), LINE - len(start) - len(left)) + left


def _section(problems):
    lines = [line(problem) for problem in problems
             if not any(INJECTION_PAT.search(problem[key]) for key in ("name", "gap"))]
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


def _unshown(mem, sid, problems, *, touch):
    """Those this window was not shown today, now counted as shown; beside what prompt candidates keep of it."""
    digest, name = mem._seen_names(sid, "fixed-problems")
    now, today = time.time(), datetime.date.today()
    with (mem._seen_lock(name) if touch else contextlib.nullcontext(False)) as held:
        state = mem._seen_load(name, now)
        new = [problem for problem in problems
               if datetime.date.fromtimestamp(state["ids"].get(problem["id"], 0)) != today]
        if held and new:
            state["ids"].update((problem["id"], now) for problem in new)
            mem._seen_save(name, digest, "fixed-problems", state, now)
    return new


def notice(mem, texts, problems=None, *, touch=True):
    """The section for a command whose own ``(text, least score)`` pairs are ``texts``, '' for none. ``problems``: what
    the command has already read of the store."""
    try:
        problems = read(mem) if problems is None else problems
        window = _window(mem) if problems else None
        if window is None:
            return ""
        said = _last_words(*window)
        if len(said) > 2 * LAST_WORDS_EDGE:
            said = said[:LAST_WORDS_EDGE] + "\n" + said[-LAST_WORDS_EDGE:]
        near = nearest(problems, [*texts, (said, SAID)])
        return _section(_unshown(mem, window[1], [p for p in near if p["fixes"]][:SHOWN_PROBLEMS], touch=touch))
    except (Exception, SystemExit):  # noqa: BLE001 - see the module's last sentence
        return ""


# ---------- writing ----------
def _put(mem, problem):
    key, body, status = problem["id"], sanitize(body_of(problem))[0], "new"

    def replace(previous, tags, links):
        nonlocal status
        status = "same" if previous == body else "changed"
        return (body, tags or [PROBLEM_TAG], links) if status == "changed" else None

    kept = mem.write_record(*_RECORD, body, tags=[PROBLEM_TAG], source=PROBLEM_SOURCE + key, quiet=True,
                            headline=problem["name"], record_id=f"d_fixed-problem-{key}", dedup_body=False, upsert=replace)
    return status if kept else None


def _summary(what):
    text = sanitize(_one_line(what))[0].lstrip(".!?。… ")
    for end in re.finditer(r"[.!?。]+(?=\s|$)", text):
        if end.start() >= WHAT:
            break
        if sum(ch.isalnum() for ch in text[:end.start()]) > 10:
            text = text[:end.end()]
            break
    text = _cut(text.rstrip(".。"), WHAT)
    return text if any(ch.isalnum() for ch in text) else ""


def fixed(mem, *, title, words, what, day):
    """A job the person's words started is installed or closed: one line under the one problem nearest to its title and
    those ``words`` → that problem, None when there is none or the job stands under one already."""
    ref, what = sanitize(_one_line(title))[0], _summary(what)
    if not what:
        return None
    problems = read(mem)
    if any(fix["ref"] == ref for problem in problems for fix in problem["fixes"]):
        return None
    near = nearest(problems, [("\n".join([title, *words]), CLOSED)])
    if not near:
        return None
    key = near[0]["id"]
    suffix = hashlib.sha256(ref.encode()).hexdigest()[:16]
    parent = PROBLEM_SOURCE + key
    source = f"{parent}/{suffix}"

    def blocked(con):
        if mem.find_by_source(*_RECORD, source, "global", con):
            return True
        row = con.execute(f"SELECT body FROM records WHERE {_HELD} AND status='active' AND source=?",
                          (PROBLEM_TYPE, parent)).fetchone()
        problem = row and problem_of(key, row[0])
        return not problem or any(fix["ref"] == ref for fix in problem["fixes"])

    kept = mem.write_record(*_RECORD, _fix_body({"day": day, "what": what, "ref": ref}),
                            tags=[PROBLEM_TAG], source=source, quiet=True, record_id=f"d_fixed-job-{key}-{suffix}",
                            dedup_body=False, guard=blocked)
    return near[0] if kept else None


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
    counts = collections.Counter(_put(mem, problem) for problem in given)
    print(f"[problems] {counts['new']} new, {counts['changed']} changed, {counts['same']} unchanged")
    return 0


def _remove(mem, key):
    source = PROBLEM_SOURCE + key
    with contextlib.closing(mem.get_con()) as con:
        con.execute("BEGIN IMMEDIATE")
        rows = con.execute(f"SELECT id, delivery_state FROM records WHERE {_HELD} AND (source=? OR source GLOB ?)",
                           (PROBLEM_TYPE, source, source + "/*")).fetchall() if _ID.fullmatch(key) else []
        graveyard = [mem._graveyard_prepare(con, rid, action="delete") if delivery != "pending" else None
                     for rid, delivery in rows]
        if None in graveyard:
            print(f"[problems] could not remove {key}")
            return 1
        prior = {rid: mem._record_state(con, rid) for rid, _delivery in rows}
        for rid in prior:
            mem._delete_rows(con, rid)
        mem._capture_tombstone_groups(con, "tombstone", prior, action="delete", reason="delete")
        con.commit()
    mem._graveyard_flush(graveyard)
    print(f"[problems] removed {key}" if rows else f"[problems] no such problem: {key}")
    return 0 if rows else 1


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
