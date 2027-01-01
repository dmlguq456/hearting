#!/usr/bin/env python3
"""One line of a goal document, shown where the next piece of work is chosen.

A goal document is a real file named ``GOAL-*.md`` whose path a task's request writes
(``work_request.text``). It is read from that file every time: nothing is stored, no
option or label names it, and anything missing or unreadable shows nothing.

``card_words`` gives a handed-on card the person's own words the same way: the document's
「사용자 말씀」 section or, without one, the latest prompts the session's timeline knows to
be the person's.

A goal stands until its own status line says it was achieved or stopped (:func:`standing`): one nobody works on
is found in the project's artifact folder (:func:`_project_goals`) and says for how many days it has stood still.
"""
from __future__ import annotations

import contextlib
import glob
import hashlib
import json
import os
import re
import sys
import threading
import time
from collections import deque
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

MAX_LINE = 160
MAX_GOALS = 2
WORDS_BYTES = 2_000              # the person's words under a card's goal line, on top of the card's own limit
RECENT_WORDS = 3
PRIOR_CHARS = 1_500              # the closed windows' words in a new window's first input, on top of its limit too
CARD_GOALS = 1                  # a saved card carries the latest one: it is injected within 2,400 bytes
MAX_ROUTES = 30                 # the launches looked back over, newest first
ENDED = ("achieved", "stopped") # what a goal's status line closes it with; nothing else, and no time that passes, does (12-29)
STALL_SECONDS = 2 * 86400       # a goal that has not moved for this long stands still
_MAX_BYTES = 64 * 1024
_CHUNK = 4 * 1024 * 1024
# A path as written in prose: ends at the first space, quote, bracket or separator.
_PATH = re.compile(r"[^\s\"'`<>()\[\]{}「」『』,;:|*?=]+\.md(?![A-Za-z0-9_-]|\.[A-Za-z0-9])")
_NOT_DOING = re.compile(r"^\s*(?:[-*]\s+)?\**(?:안 할 것|하지 않을 것|not doing|non-goals|out of scope)\**\s*[:：]", re.I)
_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_BULLET = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_QUOTED = re.compile(r"^\s*(?:>\s?)+")      # the marks of a Markdown quotation, not its words
_OWNER = re.compile(r"(?:감독|supervisor|steward)\s*\[([0-9a-z]{1,8})\]", re.I)
# The one status line, between the title and the first section: how it ended and that day, or the day it rests until. Any other
# wording (a day it should be done by, a stop with no reason) is no status: a goal never ends by a line that cannot be read.
_STATUS = re.compile(r"(?:[-*]\s+)?(?:상태|status)\s*[:：]\s*(?:(?P<achieved>이룸|achieved)|(?P<stopped>그만둠|stopped)"
                     r"|(?P<resting>쉼(?=\s+\S+?\s*까지)|resting\s+until))\s+(?P<day>\d{4}-\d{2}-\d{2})(?(resting)(?:\s*까지)?)"
                     r"(?(stopped)\s*[—–-]+\s*[^\s—–-].*|\s*(?:[—–-].*)?)", re.I)
_WORDS_HEADING = re.compile(r"사용자\s*(?:말씀|원문)|(?:the\s+)?(?:user|person)['’]?s?['’]?\s+(?:own\s+)?words", re.I)
# What ``work_intent.prompt_excerpt`` lets through although it is not, or may not be, the person's:
# a tag, a command with a plugin name, a line opening with a session, request or alarm label (`[d7] …`;
# not `[d7]는 …` or an attached image), a request's end and a runtime's plain sentences.
_NOT_SAID = re.compile(r"\s*(?:<|/[\w-]+(?::[\w-]+)+(?:\s|$)|\[(?!Image\b)[^\]\n]{1,60}\](?:\s|$)"
                       r"|요청 rq-[0-9a-f]+ (?:닫힘|만료)|Needs attention: rt-|The owner result remains "
                       r"|Your claude\.ai usage limit )")


def _resolve(token: str, root: Path | None) -> Path | None:
    path = Path(os.path.expanduser(token))
    if path.is_absolute():
        return path if path.is_file() else None
    if root is None:
        return None
    for base in (root, root.parent):            # `research/...` and `.agent_reports/research/...`
        if (base / path).is_file():
            return base / path
    if path.parts[:1] == ("inputs",):           # written from inside a research topic folder
        try:
            with os.scandir(root / "research") as topics:
                found = [Path(topic.path) / path for topic in topics if topic.is_dir()]
        except OSError:
            return None
        return max((item for item in found if item.is_file()),
                   key=lambda item: item.stat().st_mtime, default=None)
    return None


def goal_paths(text, artifact_root=None) -> list[Path]:
    """The goal documents ``text`` points at, in the order written; a path on a not-doing line comes last."""
    if not isinstance(text, str) or "GOAL-" not in text:
        return []
    lines = sorted(text.splitlines(), key=lambda line: bool(_NOT_DOING.match(line)))
    root = Path(artifact_root) if isinstance(artifact_root, str) and artifact_root else None
    found: dict[str, Path] = {}
    for line in lines:
        for token in _PATH.findall(line):
            if "/" not in token or not token.rsplit("/", 1)[1].startswith("GOAL-"):
                continue
            try:
                path = _resolve(token, root)
                if path is not None:
                    found.setdefault(os.path.realpath(path), path)
            except (OSError, ValueError):
                continue
    return list(found.values())


def _plain(value: str) -> str:
    return " ".join(value.replace("**", "").split())


def _first_block(lines: list[str]) -> str:
    """The first bullet, or the first paragraph, of a section."""
    block: list[str] = []
    for line in lines:
        line = _QUOTED.sub("", line)
        if not line.strip() or line.lstrip().startswith(("|", "```", "<!--")):
            if block:
                break
            continue
        if _BULLET.match(line):
            if not block:
                return _plain(_BULLET.sub("", line, count=1))
            break
        block.append(line)
    return _plain(" ".join(block))


def _first_quote(block: str) -> str:
    """The person's words of a block: its first 「 」 quotation without the marks, else the block."""
    start, depth = block.find("「"), 0
    for at in range(max(start, 0), len(block) if start >= 0 else 0):
        depth += {"「": 1, "」": -1}.get(block[at], 0)
        if not depth:
            return block[start + 1:at].strip()
    return block


def _status(text: str) -> tuple[str, str] | None:
    """``("achieved" | "stopped" | "resting", day)`` of a goal document's status line, None for any other line."""
    found = _STATUS.fullmatch(_plain(text))
    try:
        return found and (next(name for name in ("achieved", "stopped", "resting") if found[name]),
                          date.fromisoformat(found["day"]).isoformat())
    except ValueError:                          # a day the calendar does not have
        return None


def read_goal(path) -> dict | None:
    """``{"end", "premise", "said", "owner", "date", "path", "state", "day", "changed"}`` of one goal document, or None.

    ``end`` is the first sentence under 「끝의 모습」, else the ``# 목표 — `` title; ``premise``
    is the first line under 「전제」 and ``said`` the first quotation under 「사용자 말씀」 (empty
    without one); ``owner`` is the supervisor's number the title names (「감독 [74]」), or empty;
    ``date`` is the day the file changed and ``changed`` when; ``state`` is what the status line between the title and
    the first section says, "doing" without one that can be read, and ``day`` the day written there.
    """
    try:
        with open(path, "rb") as handle:
            text = handle.read(_MAX_BYTES).decode("utf-8", "replace")
        changed = os.stat(path).st_mtime
    except (OSError, ValueError):
        return None
    title, owner, sections, current, status, on_top = "", "", {}, None, None, False
    for line in text.splitlines():
        heading = _HEADING.match(line)
        if heading is None:
            if current is not None:
                sections[current].append(line)
            elif on_top and not status:
                status = _status(line)
            continue
        level, name = len(heading[1]), _plain(heading[2])
        on_top = level == 1 and not title
        if on_top:
            owner = (_OWNER.search(name) or ("", ""))[1]
            title = re.sub(r"^(?:목표|goal)\s*[—–:\-]\s*", "", name, flags=re.I)
            title = re.sub(r"\s*\([^()]*\d{4}-\d{2}-\d{2}[^()]*\)\s*$", "", title)     # when and who set it
        lowered = name.lower()
        current = ("end" if lowered.startswith(("끝의 모습", "end state")) else
                   "premise" if lowered.startswith(("전제", "이미 정한", "premise")) else
                   "said" if _WORDS_HEADING.match(name) else None)
        if current in sections:
            current = None                                                              # the first one counts
        elif current:
            sections[current] = []
    end = re.split(r"(?<=[.!?。])\s+", _first_block(sections.get("end", [])))[0] or title
    if not end:
        return None
    return {"end": end, "premise": _first_block(sections.get("premise", [])),
            "said": _first_quote(_first_block(sections.get("said", []))), "owner": owner,
            "date": datetime.fromtimestamp(changed).strftime("%m-%d"), "path": str(path),
            "state": status[0] if status else "doing", "day": status[1] if status else "", "changed": changed}


def standing(goal: dict, launched: str = "", running: bool = False, now=None) -> dict:
    """``{"state", "days"[, "day"]}``: where a goal stands and how many days ago it last moved.

    It moved when its document changed or when work for it was last launched (``launched``, a registry time), whichever
    is later. One not ended nor at rest that has not moved for ``STALL_SECONDS`` is "stalled", unless work for it runs now.
    A rest holds through the day it names (``day``; of an ended one, the day it ended)."""
    now = time.time() if now is None else now
    still = now - max(goal["changed"], _seconds(launched) if launched else 0)
    state, day = goal["state"], goal["day"]
    if state == "resting" and day < date.fromtimestamp(now).isoformat():
        state, day = "doing", ""
    if state == "doing" and still >= STALL_SECONDS and not running:
        state = "stalled"
    return {"state": state, "days": max(0, int(still // 86400)), **({"day": day} if day else {})}


def task_goals(text, artifact_root=None) -> list[dict]:
    """The goal documents of one task, read now from the paths its request writes."""
    return [goal for goal in map(read_goal, goal_paths(text, artifact_root)) if goal]


def shown_path(path: str, artifact_root=None) -> str:
    """The path as the line writes it: from the artifact root when the file is under it, else whole."""
    if isinstance(artifact_root, str) and artifact_root:
        for root in (artifact_root, os.path.realpath(artifact_root)):
            if path.startswith(root.rstrip("/") + "/"):
                return path[len(root.rstrip("/")) + 1:]
    return path


def _cut(text: str, room: int) -> str:
    return text if len(text) <= room else text[:room - 1].rstrip() + "…"


def line(goal: dict, artifact_root, t, others: int = 0) -> str:
    """``목표: … · 전제: … (목표 글 MM-DD 고침 · <path>)`` in ``MAX_LINE`` characters: the premise is
    shortened first, then the end state; the date and the path stay whole. ``t`` is a UI-text translator.
    ``others``: how many more goals are open, said before the path (``그 밖에 열린 목표 6``, a saved card)."""
    path = shown_path(goal["path"], artifact_root)
    if others:
        path = t("goal.line_others", n=others) + " · " + path

    def make(end, premise):
        key = "goal.line_premise" if premise else "goal.line"
        return t(key, end=end, premise=premise, date=goal["date"], path=path)

    end, premise = goal["end"].rstrip(), goal["premise"].rstrip()
    full = make(end, premise)
    if len(full) <= MAX_LINE:
        return full
    if premise:
        room = MAX_LINE - len(make(end, "x")) + 1
        if room >= 10:                                  # a shorter stub says nothing
            return make(end, _cut(premise, room))
    return make(_cut(end, max(MAX_LINE - len(make("x", "")) + 1, 20)), "")


def still_line(goal: dict, stands: dict, nobody: bool, artifact_root, t) -> str:
    """``멈춘 목표: … · N일째 멈춤 (<path>)``, or ``쉬는 목표: … · <day>까지 쉼 (<path>)``, in ``MAX_LINE`` characters, the end state
    shortened; ``nobody``: no window is known to have it."""
    key = "goal.resting" if stands["state"] == "resting" else "goal.stalled_unknown" if nobody else "goal.stalled"

    def make(end):
        return t(key, end=end, days=stands["days"], day=stands.get("day", ""), path=shown_path(goal["path"], artifact_root))
    return make(_cut(goal["end"].rstrip(), max(MAX_LINE - len(make("")), 20)))


# A line `line` wrote, in either catalog language: its own wording about the file's date and the path
# of a goal document at the end. A person's `목표: … · <path>)` line has neither and is not one.
_WRITTEN = re.compile(r"(?:목표: .* \(목표 글 \d\d-\d\d 고침(?: · 그 밖에 열린 목표 \d+)?"
                      r"|Goal: .* \(goal file changed \d\d-\d\d(?: · other open goals \d+)?) · "
                      r"(?P<path>(?:[^()]*/)?(?P<name>GOAL-[^/()]*\.md))\)")


_OTHERS = re.compile(r" · (?:그 밖에 열린 목표|other open goals) \d+(?= · [^·]*$)")


def written_name(text: str) -> str:
    """The goal document's file name when ``text`` is a line this tool wrote, else ""."""
    found = _WRITTEN.fullmatch(text)
    return found["name"] if found else ""


def read_words(path) -> str:
    """The 「사용자 말씀」 section of one goal document exactly as written, "" without one."""
    try:
        with open(path, "rb") as handle:
            lines = handle.read(_MAX_BYTES).decode("utf-8", "replace").splitlines()
    except (OSError, ValueError):
        return ""
    start = level = 0
    for at, text in enumerate(lines):
        heading = _HEADING.match(text)
        if heading and level and len(heading[1]) <= level:
            return "\n".join(lines[start:at]).strip()
        if heading and not level and _WORDS_HEADING.match(_plain(heading[2])):
            start, level = at + 1, len(heading[1])
    return "\n".join(lines[start:]).strip() if level else ""


def document_words(path, shown: str, t) -> list[str]:
    """The card lines of a goal document's words: from the start, and where it is cut the document's path."""
    import session_card_format
    words = read_words(path)
    if not words:
        return []
    kept = (session_card_format.complete_lines(words, WORDS_BYTES)
            or words.encode("utf-8")[:WORDS_BYTES].decode("utf-8", "ignore"))
    return [t("goal.words_document"), *kept.split("\n"),
            t("goal.words_end") if kept == words else t("goal.words_cut", path=shown)]


def marked(text: str) -> bool:
    """Whether another session's or a runtime's mark stands in ``text``, proved by a record or not. A command is
    none, nor is a bare go-ahead."""
    _fleet_on_path()
    import work_intent
    text = re.sub(r"\A\s*/[\w:-]+(?=\s|\Z)", "", text).strip()
    return bool(text) and ("HEARTING_RECEIPT_V1" in text or "(runtime-from:" in text        # a Hearting delivery
                           or not work_intent._human_text(text) or bool(_NOT_SAID.match(text)))


def own_words(text) -> str:
    """``text`` when it reads as the person's own words, else "": a bare go-ahead, a command, a
    runtime's notice and another session's marked line are not. Unmarked text another agent typed
    into the window reads like the person's."""
    import work_intent
    shown = "" if isinstance(text, str) and marked(text) else work_intent.prompt_excerpt(text)
    return "" if _NOT_SAID.match(shown) else shown


def _said(row: dict) -> bool:
    """Whether a timeline prompt is known to be the person's own.

    The hook that wrote the row judged the whole prompt (``said``). An earlier row has only a first
    line: it counts when that line is the whole prompt, was not the window's first (that one may be
    another agent's launch brief) and reads as the person's."""
    if "said" in row:
        return row["said"] is True
    return (row.get("paste") is False and row.get("lines") == 1 and row.get("seq", 1) != 1
            and not row["text"].endswith("…") and bool(own_words(row["text"])))


def _fleet_on_path() -> None:
    if (tools := str(HERE.parent / "tools")) not in sys.path:
        sys.path.insert(0, tools)


def _recorded_lines(harness: str, sid: str):
    """``(when, line)`` of each prompt a session's timeline knows to be the person's own, the newest first.

    The record keeps one line of a prompt, so a longer one ends in ``…``."""
    _fleet_on_path()
    from fleet import titles
    for row in reversed(titles.read_timeline(sid, harness=harness)):
        if row["kind"] == "prompt" and _said(row):
            more = " …" if row.get("lines", 1) != 1 and not row["text"].endswith("…") else ""
            yield row["at"], f"- ({datetime.fromtimestamp(row['at']):%m-%d %H:%M}) 「{row['text']}{more}」"


def recorded_words(harness: str, sid: str, t) -> list[str]:
    """The card lines of the latest prompts a session's timeline knows to be the person's own."""
    latest: list[str] = []
    room = WORDS_BYTES
    for _at, text in _recorded_lines(harness, sid):
        room -= len(text.encode("utf-8")) + 1
        if len(latest) == RECENT_WORDS or room < 0:
            break
        latest.insert(0, text)
    return [t("goal.words_record"), *latest, t("goal.words_end")] if latest else []


def prior_words(sid: str, cwd: str, t) -> str:
    """What the person said in this project's closed windows, for a window they open anew; "" without any. Within
    ``PRIOR_CHARS``, filled from the window written to last and its newest words, no line cut, and shown oldest first."""
    import session_tidy
    _fleet_on_path()
    from fleet import titles
    opening, end, suffix = t("goal.prior_words"), t("goal.prior_end"), ".timeline.jsonl"
    files, kept, room = [], [], PRIOR_CHARS - len(opening) - len(end) - 1
    for harness in session_tidy.HARNESSES:
        for path in glob.glob(os.path.join(glob.escape(titles.titles_dir(harness)), "*" + suffix)):
            with contextlib.suppress(OSError):
                files.append((os.stat(path).st_mtime, harness, os.path.basename(path)[:-len(suffix)]))
    closed = session_tidy.closed_windows_of(cwd)
    said = (line for _at, harness, other in sorted(files, reverse=True)
            if other != sid and closed(harness, other) for line in _recorded_lines(harness, other))
    for line in said:
        room -= len(line[1]) + 1
        if room < 0:
            break
        kept.append(line)
    return "\n".join([opening, *(text for _at, text in sorted(reversed(kept), key=lambda line: line[0])), end]) if kept else ""


def card_words(field: str, author: dict, artifact_root, t) -> list[str]:
    """The person's words for a card that is being handed on, under its goal line.

    ``field`` is the card's original-goal field, the tool's goal line first: its goal document is
    the source. A card that names none uses the latest one its author's work pointed at, with that
    document's line. Without a document, or a words section in it, the author's prompt record is."""
    harness, sid = str(author.get("harness") or ""), str(author.get("sid") or "")
    named = written_name(field.split("\n", 1)[0])
    source = [(path, artifact_root, []) for path in goal_paths(field, artifact_root)]
    source = source or [(goal["path"], root, [] if named else [line(goal, root, t)]) for goal, root in recent_goals([sid])
                        if named in ("", os.path.basename(goal["path"]))]
    added: list[str] = []
    for path, root, added in source[:CARD_GOALS]:
        words = document_words(path, shown_path(str(path), root), t)
        if words:
            return added + words
    return added + (recorded_words(harness, sid, t) if harness and sid else [])


# The first and last line `card_words` puts around the words, in either catalog language.
_WORDS_OPEN = re.compile(r"사용자 말씀 \(원문 · .+\):|The user's words \(verbatim · .+\):")
_WORDS_CLOSE = re.compile(r"\(사용자 말씀 끝\)|\(end of the user's words\)"
                          r"|…\(사용자 말씀이 더 있음 · 목표 글: .+\)|…\(more of the user's words · goal file: .+\)")


def drop_words(text: str) -> str:
    """``text`` without the words ``card_words`` put in a card that a writer copied along."""
    lines, kept, at = text.split("\n"), [], 0
    while at < len(lines):
        if _WORDS_OPEN.fullmatch(lines[at]):
            stop = next((n for n in range(at + 1, len(lines)) if _WORDS_CLOSE.fullmatch(lines[n])
                         or _WORDS_OPEN.fullmatch(lines[n]) or re.match(r"#{1,2}\s", lines[n])), None)
            if stop is not None and _WORDS_CLOSE.fullmatch(lines[stop]):    # else an unfinished copy: the writer's text
                at = stop + 1
                continue
        kept.append(lines[at])
        at += 1
    return "\n".join(kept) if len(kept) != len(lines) else text


def _rows_naming(jobs: Path, needles: list[bytes]):
    """Registry rows containing a needle, newest first, without parsing the rest of the file."""
    with open(jobs, "rb") as handle:
        position = handle.seek(0, os.SEEK_END)
        carried = b""
        while position > 0:
            size = min(_CHUNK, position)
            position -= size
            handle.seek(position)
            block = handle.read(size) + carried
            carried = b""
            if position:
                cut = block.find(b"\n") + 1 or len(block)
                carried, block = block[:cut], block[cut:]
            spans = set()
            for needle in needles:
                at = block.find(needle)
                while at >= 0:
                    start = block.rfind(b"\n", 0, at) + 1
                    stop = block.find(b"\n", at)
                    stop = len(block) if stop < 0 else stop
                    spans.add((start, stop))
                    at = block.find(needle, stop)
            for start, stop in sorted(spans, reverse=True):
                yield block[start:stop]


def _stamp(at: float) -> str:
    """A time as the registry's rows begin with it, to the second."""
    return datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def _seconds(stamp: str) -> float:
    return datetime.fromisoformat(stamp + "+00:00").timestamp()


# Whose a launch and a goal are once a seat went on (12-29): the window that took it on reads as the one before it, and what the
# earlier one did after that is its own. The panel's headings, the cards and the steward check all judge by these two.

def _moved(seats=None) -> dict:
    """``{session id: (who holds its seat now, when it handed it on)}`` of ``dispatch_seat_handover.seats_moved``."""
    if seats is None:
        from dispatch_seat_handover import seats_moved
        seats = seats_moved()
    return {key[1]: value for key, value in seats.items()}


def _now_of(moved: dict, sid: str, at: str) -> str:
    """The session a launch counts for: who holds the seat now, where it was launched before the seat went on."""
    holder, left = moved.get(sid, (None, 0))
    return holder[1] if holder and at <= _stamp(left) else sid


def _began(harness: str, sid: str) -> str:
    """When this conversation began: the first line of its timeline, which is only added to; "" where it has none. (Both times in the
    number table are written anew when a window comes back after its row was dropped: Claude's ``startedAt`` is its process's.)"""
    if (harness, sid) not in _begun:
        try:
            _fleet_on_path()
            from fleet import titles
            with open(titles.timeline_path(sid, harness=harness), "rb") as handle:
                _begun[harness, sid] = _stamp(json.loads(handle.readline(titles.TIMELINE_LINE_MAX))["at"])
        except (OSError, ValueError, KeyError, TypeError, OverflowError):
            return ""
    return _begun[harness, sid]


_begun: dict[tuple[str, str], str] = {}


def _set_by(owner: str, launches, holders: dict, moved: dict) -> list[str]:
    """The sessions whose own a goal is whose title names the number ``owner``, the first to launch work for it first; [] where
    nobody known set it. ``launches``: the ``(time, session id)`` known of work for it.

    The window with that number, where its seat launched work for the goal or it had the number before anybody did (a supervisor may
    leave all the work to others). Else the goal went with the seats that worked on it. Where none went on, the number may have come
    back with its window: it did where the conversation there had begun before that work, else it is another window's by now."""
    first, back = min((at for at, _sid in launches), default=""), []
    if owner in holders:
        harness, sid, since = holders[owner]
        seat = _now_of(moved, sid, first)           # (its window may still be open under its number after it handed the seat on)
        if since is None or not first or _stamp(since) < first or any(_now_of(moved, who, at) == seat for at, who in launches):
            return [seat]
        line = [sid, *(who for who, (holder, _left) in moved.items() if holder[1] == sid)]      # (a ``/clear`` keeps the number)
        back = [sid] if any("" < _began(harness, who) <= first for who in line) else []
    went = dict.fromkeys(now for at, who in sorted(launches) if (now := _now_of(moved, who, at)) != who)
    return [*went] or back


def launched_routes(session_ids, jobs=None, until=None):
    """``(route file, launcher, time)`` of the work these sessions launched themselves, most recently touched first; of one in
    ``until`` only what it launched up to that time."""
    import dispatch_registry_cache
    ids = {str(item) for item in session_ids if item}
    if not ids:
        return
    if jobs is None:
        jobs = os.environ.get("AGENT_DISPATCH_JOBS")
    if not jobs:
        from dispatch_contract import stable_state_root
        jobs = stable_state_root(os.environ) / "jobs.log"
    seen = set()
    for row in _rows_naming(Path(jobs), [b"parent_sid=" + item.encode() for item in sorted(ids)]):
        fields = row.decode("utf-8", "replace").split("\t")
        if len(fields) < 6:
            continue
        meta = dict(dispatch_registry_cache._parse_completion(fields[5]))
        sid, at = meta.get("parent_sid"), fields[0][:19]
        if sid not in ids or meta.get("dispatch_depth") != "1" or until and at > until.get(sid, at):
            continue
        route_file = meta.get("route_file")
        if route_file and route_file not in seen:
            seen.add(route_file)
            yield route_file, sid, at
            if len(seen) >= MAX_ROUTES:
                return


def _stands(path, root, owner: str, sid: str, launches=(), moved=None) -> bool:
    """Whether a goal document is this window's: one in the project's artifact folder ``root``, else one whose
    title names the window's number, or that of a window whose seat it took on (:func:`_set_by`). Another project's goal
    that the window's work only read is not."""
    if root and os.path.realpath(path).startswith(os.path.realpath(root) + os.sep):
        return True
    if not owner:
        return False
    _fleet_on_path()
    from fleet.session_tags import tag_holders
    holders = tag_holders()
    return (owner in holders and holders[owner][1] == sid
            or sid in _set_by(owner, launches, holders, _moved() if moved is None else moved))


def own_lines(lines: list[str], sid: str, cwd: str) -> list[str]:
    """The goal lines an earlier save wrote that are still this window's and have not ended. A relative path was written from inside
    its work's artifact folder; a whole one is judged like a fresh find, against the folder of the card's ``cwd``."""
    _fleet_on_path()
    from fleet.collectors.project_status import artifact_root
    root = artifact_root(cwd) if cwd else None
    def own(text):
        path = _WRITTEN.fullmatch(text)["path"]
        goal = read_goal(os.path.join(root or "", path)) or {}
        return goal.get("state") not in ENDED and (not os.path.isabs(path) or _stands(path, root, goal.get("owner", ""), sid))
    return [_OTHERS.sub("", text) for text in lines if own(text)]          # (how many more are open was counted then)


def recent_goals(session_ids, *, jobs=None) -> list[tuple[dict, str]]:
    """``(goal, artifact_root)`` of at most two of this window's (the first session's) goal documents that the
    sessions' recent work pointed at, most recently used first; empty when there is none or nothing can be read.
    What the windows before it launched until they handed the seat on is this window's work too. One whose status
    line says it ended is passed over."""
    session_ids = [str(item) for item in session_ids if item]
    found: dict[str, tuple[dict, str]] = {}
    try:
        import work_intent
        moved, launches = _moved() if session_ids else {}, {}
        until = {sid: _stamp(left) for sid, (holder, left) in moved.items() if holder[1] == session_ids[0]}
        for route_file, launcher, at in launched_routes([*session_ids, *until], jobs, until):
            try:
                with open(route_file, encoding="utf-8") as handle:
                    route = json.load(handle)
                text = work_intent.original_work_request(route["work_request"]["text"])
                root = route.get("artifact_root")
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                continue
            for path in goal_paths(text, root):
                key = os.path.realpath(path)
                launches.setdefault(key, []).append((at, launcher))
                goal = None if key in found else read_goal(path)
                if goal and goal["state"] not in ENDED and _stands(key, root, goal["owner"], session_ids[0], launches[key], moved):
                    found[key] = (goal, root)
                    if len(found) == MAX_GOALS:
                        return list(found.values())
    except Exception:  # noqa: BLE001 -- the line is an aid; a reader that breaks shows nothing
        pass
    return list(found.values())


# -- the panel's headings -------------------------------------------------------------------------------------------
# What the work tab stands under a goal (`panel_goals`). Nothing is stored: this process remembers what it read, a route
# file once (its request is sealed), a goal document until it changes, and of the registry only what it gained. The
# folders may stand on a slow or stalled network drive, so every read of them is a reader thread's: the panel waits for a
# first reading a moment, for a later look hardly at all, and goes on with what it holds.

WORKED_SECONDS = 86400           # who launched work for a goal stands under it for this long
WINDOW_SECONDS = 7 * 86400      # a goal belongs to a window for this long after its last use there
_TAIL = 256 * 1024
_FIRST_READ_SECONDS = 0.3       # the first reading of a week's routes never holds the panel longer; it goes on behind it
_LOOK_SECONDS = 2               # a goal document is looked at again this long after the last look,
_LOOK_WAIT = 0.05               # and holds the panel this long at most
_POPUP_READ_SECONDS = 6
_RETRY_SECONDS = 300
_LAUNCH = re.compile(r"(?:^|,)(parent_sid|route_file|artifact_root|main_runtime_harness)=([^,\n]*)")
_launches: dict[tuple, dict] = {}
# ("route", file) -> the goal documents its request points at; ("goal", path) ->
# (its stat, what `read_goal` gave); ("real", root) -> its real path; ("root", folder) -> its artifact root;
# ("project", root, registry) -> `_project_goals`; ("launched", "", registry) -> `_launched_for`; ("own work", root, registry) ->
# `_own_work`; ("written", route file) -> when its outcome was; ("ended", route file) -> what the outcome of one done directly says.
# Each with the time it is due to be looked at again.
_reads: dict[tuple, tuple] = {}
_asked: deque = deque()
_asking: set[tuple] = set()
_complete: set[str] = set()                 # the windows whose first reading ended


def _jobs_file(jobs=None) -> str:
    jobs = jobs or os.environ.get("AGENT_DISPATCH_JOBS")
    if jobs:
        return str(jobs)
    from dispatch_contract import stable_state_root
    return str(stable_state_root(os.environ) / "jobs.log")


def _launch_rows(jobs, since: str, chunk: int):
    """The owner rows of the registry from the newest back to ``since``, unparsed; a chunk whose rows are all older ends it."""
    with open(jobs, "rb") as handle:
        position, carried = handle.seek(0, os.SEEK_END), b""
        while position > 0:
            size = min(chunk, position)
            position -= size
            handle.seek(position)
            block, carried = handle.read(size) + carried, b""
            if position:
                cut = block.find(b"\n") + 1 or len(block)
                carried, block = block[:cut], block[cut:]
            rows = [row for row in block.split(b"\n") if row]
            for row in reversed(rows):
                if b"dispatch_depth=1," in row and row[:len(since)].decode("ascii", "replace") >= since:
                    yield row
            if rows and max(row[:len(since)] for row in rows).decode("ascii", "replace") < since:
                return


def week_launches(jobs=None, now=None, *, whole=False) -> dict[str, dict]:
    """``route file -> {"at", "sid", "harness", "root", "by"}`` of the work every window launched in the last seven days: its latest
    launch, and in ``by`` when each session that launched it did so first. The registry is read back only as far as the newest row
    known, and not at all while it stands unchanged. ``whole``: all it holds, not the last seven days alone."""
    jobs, now = _jobs_file(jobs), time.time() if now is None else now
    known = _launches.setdefault((jobs, whole), {"sign": None, "newest": "", "rows": {}, "lock": threading.Lock()})
    with known["lock"]:                                                    # (several readers ask for the whole: one half read is not it)
        return _catch_up(known, jobs, "" if whole else _stamp(now - WINDOW_SECONDS))


def _catch_up(known: dict, jobs, since: str) -> dict[str, dict]:
    try:
        info = os.stat(jobs)
    except OSError:
        return known["rows"]
    sign = info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns
    if sign != known["sign"]:
        # (rows stand in the order they were added, give or take the hour a slow writer holds one)
        newest = known["newest"]
        back = max(since, _stamp(_seconds(newest) - 3600)) if newest else since
        try:
            for row in _launch_rows(jobs, back, _TAIL if newest else _CHUNK):
                fields = row.decode("utf-8", "replace").split("\t")
                meta = dict(_LAUNCH.findall(fields[5])) if len(fields) > 5 else {}
                name, at = meta.get("route_file"), fields[0][:19]
                if not name or not meta.get("parent_sid"):
                    continue
                row = known["rows"].get(name, {"at": "", "by": {}})
                if at > row["at"]:
                    row = known["rows"][name] = {"at": at, "sid": meta["parent_sid"], "root": meta.get("artifact_root", ""),
                                                 "harness": meta.get("main_runtime_harness", ""), "by": row["by"]}
                    known["newest"] = max(known["newest"], at)
                row["by"][meta["parent_sid"]] = min(at, row["by"].get(meta["parent_sid"], at))
        except (OSError, ValueError):
            return known["rows"]
        known["sign"] = sign
    for route_file in [name for name, row in known["rows"].items() if row["at"] < since]:
        del known["rows"][route_file]
    return known["rows"]


def _read_route(route_file: str) -> tuple[str, ...]:
    """The goal documents a route's request points at, the one it stands under first."""
    import work_intent
    with open(route_file, encoding="utf-8") as handle:
        text = handle.read()
    if "GOAL-" not in text:                                                # (most of them, and all of a project's are read once)
        return ()
    route = json.loads(text)
    request, root = work_intent.original_work_request(route["work_request"]["text"]), (route.get("artifact_root") or "").rstrip("/")
    home, under, _name = route_file.rpartition("/.runtime/routes/")
    if under and root and root != home:                                     # (another server's name of the folder this file stands in)
        request, root = request.replace(root, home), home
    return tuple(map(os.path.realpath, goal_paths(request, root)))


def _read_ended(route_file: str) -> tuple[str, bool] | None:
    """``(when it ended, whether it passed)`` of a route its window did directly, None for any other."""
    with open(_outcome(route_file), encoding="utf-8") as handle:
        outcome = json.load(handle)
    if outcome.get("effective_intensity") != "direct":
        return None
    return outcome["closed_at"][:19], outcome.get("terminal_gate_proven") is not False


def _outcome(route_file: str) -> str:
    return route_file[:-len(".json")] + ".outcome.json"


def _look(path: str) -> tuple:
    """``(stat, read_goal)`` of a document, the text read again only when the file changed or gave no goal the last time (one
    failed read of a slow drive must not hide a heading for good); None for one that is gone."""
    try:
        info = os.stat(path)
    except (OSError, ValueError):
        return (None, None)
    sign, held = (info.st_ino, info.st_size, info.st_mtime_ns), _held(("goal", path), (None, None))
    if held[0] == sign:
        return held
    goal = read_goal(path)
    return (sign if goal else None), goal


def _load(key: tuple) -> tuple:
    kind, name, never = key[0], key[1], float("inf")
    if kind == "goal":
        return _look(name), time.time() + _LOOK_SECONDS
    if kind == "real":
        return os.path.realpath(name), never
    if kind == "root":
        from fleet.collectors import project_status
        root = project_status.artifact_root(name)
        return (os.path.realpath(root) if root else ""), time.time() + _RETRY_SECONDS
    if kind == "project":
        return _project_goals(name, key[2]), time.time() + _RETRY_SECONDS
    if kind == "launched":
        return _launched_for(key[2]), time.time() + _RETRY_SECONDS
    if kind == "own work":
        return _own_work(name, _stamp(time.time() - WINDOW_SECONDS), dict(week_launches(key[2], whole=True))), time.time() + _LOOK_SECONDS
    if kind == "written":
        return _stamp(os.stat(_outcome(name)).st_mtime), never
    if kind == "ended":
        return _read_ended(name), never
    paths = _read_route(name)
    for path in paths[:1]:                                                 # (its document with it, so that a drawing has both)
        if ("goal", path) not in _reads:
            _reads["goal", path] = _load(("goal", path))
    return paths, never


def _read(key: tuple) -> None:
    """Read one of these now, in this thread."""
    try:
        _reads[key] = _load(key)
    except Exception:  # noqa: BLE001 -- what cannot be read is no goal, and is asked again after a while
        nothing = {"goal": (None, None), "route": (), "project": None, "launched": ("", None), "own work": {}}.get(key[0], "")
        _reads[key] = (_held(key, nothing), time.time() + _RETRY_SECONDS)


def _reader(asked: deque = _asked) -> None:
    while True:
        try:
            key = asked.popleft()
        except IndexError:
            return
        try:
            _read(key)
        finally:
            _asking.discard(key)


def _read_all(keys, wait=None) -> None:
    """Read, before going on (``wait`` seconds at most, where given), those of these that were never read or not readable a while ago:
    eight at a time, apart from what a drawing asks for. (A thousand files the drive has to fetch took one reader twenty seconds and
    more, eight of them three to five.)"""
    now = time.time()
    unread = deque(key for key in keys if _reads.get(key, (None, 0))[1] <= now)
    readers = [threading.Thread(target=_reader, args=(unread,), daemon=True) for _ in range(min(8, len(unread)))]
    for reader in readers:
        reader.start()
    for reader in readers:
        reader.join(None if wait is None else max(0.0, now + wait - time.time()))


def _held(key: tuple, default):
    return _reads.get(key, (default,))[0]


def _learn(keys, wait: float) -> bool:
    """Have these read, eight at a time; whether none is left unread. One never read holds the caller ``wait`` seconds at
    most, one only due for another look ``_LOOK_WAIT``; what takes longer goes on behind the panel, for a later drawing."""
    now, keys = time.time(), list(dict.fromkeys(keys))
    new = [key for key in keys if key not in _reads]
    fresh = [key for key in (*new, *(key for key in keys if key in _reads and _reads[key][1] <= now)) if key not in _asking]
    _asking.update(fresh)
    _asked.extend(fresh)
    readers = [threading.Thread(target=_reader, daemon=True) for _ in fresh[:8]]
    for reader in readers:
        reader.start()
    for reader in readers:
        reader.join(max(0.0, now + (wait if new else min(wait, _LOOK_WAIT)) - time.time()))
    return all(key in _reads for key in new)


def folder_root(cwd) -> str | None:
    """The artifact root of a folder, "" where it has none, None while the first look at it is under way."""
    key = ("root", str(cwd))
    _learn([key], _FIRST_READ_SECONDS)
    return _held(key, None)


def _goal_id(path: str) -> str:
    return hashlib.sha256(path.encode("utf-8", "surrogatepass")).hexdigest()[:12]


# A goal nobody works on any more is no route's to find, so the project's own folder names them all (12-29). That takes the
# registry whole and each of the project's route files once: a reader thread's work for the panel, the steward check's own.

def _project_goals(root: str, jobs, own=()) -> dict[str, dict]:
    """``{path: {"goal", "rows", "last", "running"}}`` of every goal document in a project's artifact folder (its real path):
    ``rows`` the launches (:func:`week_launches`) that stand under it, ``last`` when work that points at it was last launched
    and ``running`` whether such work runs now. Work launched from another project's folder counts where a session of ``own`` did it."""
    found = {}
    for path in glob.glob(os.path.join(glob.escape(root), "research", "*", "inputs", "GOAL-*.md")):
        path = os.path.realpath(path)
        _read(("goal", path))
        if goal := _held(("goal", path), (None, None))[1]:
            found[path] = {"goal": goal, "rows": [], "last": "", "running": False}
    if not found:
        return found
    launched = dict(week_launches(jobs, whole=True))
    others = {row["root"] for row in launched.values()} - {root, ""}
    _learn([("real", name) for name in others], _FIRST_READ_SECONDS)           # (another project's may stand on a drive that hangs)
    names = [name for name, row in launched.items()
             if root in (row["root"], _held(("real", row["root"]), "")) or not row["by"].keys().isdisjoint(own)]
    _read_all(("route", name) for name in names)
    running = _running(jobs)
    for name in names:
        for at, path in enumerate(_held(("route", name), ())):
            if entry := found.get(path):
                entry["last"] = max(entry["last"], launched[name]["at"])
                entry["running"] |= name in running
                entry["rows"] += [launched[name]] if at == 0 else []
    # (work a window did itself moves a goal too: what ended after a goal last moved; and the popup's week with it, so that it opens at once)
    since = min([_stamp(time.time() - WINDOW_SECONDS), *(max(entry["last"], _stamp(entry["goal"]["changed"]))
                                                         for entry in found.values() if entry["goal"]["state"] not in ENDED)])
    for name, (ended, _passed) in _own_work(root, since, launched).items():
        for path in _held(("route", name), ()):
            if entry := found.get(path):
                entry["last"] = max(entry["last"], ended)
    return found


def _own_work(root: str, since: str, launched) -> dict[str, tuple[str, bool]]:
    """``{route file: (when it ended, whether it passed)}`` of the work the windows of the project ``root`` did directly and that ended
    since then. No registry row tells of it (``launched``: those that have one); its outcome beside the route file does. A folder
    holds thousands: each outcome is looked at once, and read only where it was written since then."""
    folder, known = os.path.join(root, ".runtime", "routes"), {os.path.basename(name) for name in launched}
    try:
        names = [name[:-len(".outcome.json")] + ".json" for name in os.listdir(folder)
                 if name.endswith(".outcome.json") and name.count(".") == 2]            # (not one a later end took the place of)
    except OSError:
        return {}
    names = [os.path.join(folder, name) for name in names if name not in known]
    _read_all(("written", name) for name in names)
    names = [name for name in names if _held(("written", name), "") >= since]
    _read_all(("ended", name) for name in names)
    found = {name: ended for name in names if (ended := _held(("ended", name), None)) and ended[0] >= since}
    _read_all(("route", name) for name in found)
    return found


def _launched_for(jobs) -> tuple[str, dict[str, list[tuple[str, str]]]]:
    """``(the newest launch it holds, {goal: [(time, session id)]})`` of all work ever launched for each goal, whichever project's
    folder it was launched from: what says whose a goal is, so that every window says the same."""
    launched = dict(week_launches(jobs, whole=True))
    _read_all({("real", row["root"]) for row in launched.values() if row["root"]}, _POPUP_READ_SECONDS)    # (a drive that hangs is left out)
    names, found = [name for name, row in launched.items() if not row["root"] or ("real", row["root"]) in _reads], {}
    _read_all(("route", name) for name in names)
    for name in names:
        for path in _held(("route", name), ())[:1]:
            found.setdefault(path, []).extend(_launches_of([launched[name]]))
    return max((row["at"] for row in launched.values()), default=""), found


def _running(jobs) -> set[str]:
    """The route files whose own work runs now: an open row of the registry whose process lives. A row whose process
    ended unseen can stand open for weeks."""
    import dispatch_contract_process as processes
    import dispatch_registry_cache
    found = set()
    for row in _rows_naming(Path(jobs), [b"\topen\t", b"\trunning\t"]):
        fields = row.decode("utf-8", "replace").split("\t")
        if len(fields) > 5 and fields[1] in ("open", "running"):
            meta = dict(dispatch_registry_cache._parse_completion(fields[5]))
            if meta.get("dispatch_depth") == "1" and any(processes.process_identity_is_live(known.pid, known.expected_start)
                                                         for known in processes.authoritative_process_identities(meta)):
                found.add(meta.get("route_file", ""))
    return found


def _launches_of(rows) -> list[tuple[str, str]]:
    """The ``(time, session id)`` of the launches in these rows of the registry (:func:`week_launches`)."""
    return [(at, who) for row in rows for who, at in row["by"].items()]


def _work_for(goal: dict, launches) -> list[tuple[str, str]]:
    """``launches`` for a goal, for :func:`_set_by`. Where no work was ever launched the document's last change stands for it, so that a
    number given anew after it brings nobody the goal."""
    return list(launches) or [(_stamp(goal["changed"]), "")]


def open_goals(session_ids, root, *, jobs=None, now=None) -> list[tuple[dict, dict, bool, bool]]:
    """``(goal, where it stands, own, nobody)`` of the goals of the project ``root`` that have not ended, the one that moved last first:
    every one that is this window's (``own``: the first session's, or of the sessions its role came from), and of the others the ones
    that stand still with no window known to have them now (``nobody``), which every steward of the project is to see.

    Whose a goal is goes as on the panel: the window's that set it, and one whose title names no number the windows' that launched
    work for it; such a one that nobody launched work for in the last seven days has no window known."""
    _fleet_on_path()
    from fleet.session_tags import tag_holders
    now, root = time.time() if now is None else now, os.path.realpath(root)
    holders, moved, since, found = tag_holders(), _moved(), _stamp(now - WINDOW_SECONDS), []
    here = {holder[1] for holder in holders.values()} | set(session_ids)
    sids = {*session_ids, *(sid for sid, (holder, _left) in moved.items() if holder[1] in session_ids)}
    for entry in _project_goals(root, _jobs_file(jobs), sids).values():
        goal, stands = entry["goal"], standing(entry["goal"], entry["last"], entry["running"], now)
        if stands["state"] in ENDED:
            continue
        if goal["owner"]:
            whose = lately = set(_set_by(goal["owner"], _work_for(goal, _launches_of(entry["rows"])), holders, moved))
        else:
            launched = [(row["at"], _now_of(moved, row["sid"], row["at"])) for row in entry["rows"]]
            whose, lately = {who for _at, who in launched}, {who for at, who in launched if at >= since}
        own = not whose.isdisjoint(session_ids)
        # (with no number table to read, who has a number and which window is there cannot be told: nothing is guessed)
        nobody = stands["state"] == "stalled" and (lately.isdisjoint(here) if holders else not lately and not goal["owner"])
        if own or nobody:
            found.append((goal, stands, own, nobody))
    return sorted(found, key=lambda item: (item[1]["days"], -item[0]["changed"], item[0]["path"]))


def card_line(sid: str, cwd: str, t) -> tuple[str, str]:
    """``(document's name, its line)`` of the one goal a saved card carries, ("", "") without one: the latest open one this session's
    work pointed at, else the one of its own that moved last. The line counts this window's other open goals of the project."""
    _fleet_on_path()
    from fleet.collectors.project_status import artifact_root
    recent, root = recent_goals([sid])[:CARD_GOALS], artifact_root(cwd) if cwd else None
    own = [goal for goal, _stands_at, mine, _nobody in open_goals([sid], root) if mine] if root else []
    goal, base = recent[0] if recent else (own[0], root) if own else (None, None)
    if goal is None:
        return "", ""
    others = sum(os.path.realpath(other["path"]) != os.path.realpath(goal["path"]) for other in own)
    return os.path.basename(goal["path"]), line(goal, base, t, others)


def panel_goals(harness, sid, root, panel, *, tag_of=None, sessions=(), jobs=None, now=None, seats=None, holders=None):
    """What the work tab's headings read, ``{"mine": [...], "still": [...]}`` (None where this window has no goal), and each route and
    direction check of ``panel`` marked with its heading (``goal``).

    ``mine`` are the goals being worked on, a heading each; ``still`` the ones that stand still, rest or ended, a row each at the
    bottom. Each says where it stands (:func:`standing`: ``state``, ``days``, ``day``). No time that passes takes a goal away
    (12-29, the person: "애초에 목표는 명시적으로 닫는게 아닌이상 닫으면 안되지"): only its status line ends it, and then it is there on
    the day that line names and the next. The goals no work of the last seven days points at come from the project's folder, once a
    reader thread has read it.

    A goal is the window's that set it (the number its title names) and, while they work on it, of the windows that
    launched work for it: in the last day (``WORKED_SECONDS``), or still listed here. Nobody declares it (12-26, the person:
    a team changes), and a request that names a goal does not make it another's. One whose title names no number stands where
    work for it was launched, never guessed onto one window. A route stands under the goal its request points at where that is
    this window's; one that names none under the window's one goal where it has one alone; else under none. ``worked`` on a
    heading: the known windows (``sessions``) that launched work for it in the last day, the latest first, the one that set it
    left out (its number stands on the heading). ``tag_of(harness, sid)`` is a session's number.

    A window that took a seat on is the window before it (12-29): what that one launched until then is its own, the goal its number
    set too (:func:`_set_by`), and the heading's number is the one the window has now. That number and its color are the same on every
    panel: they are judged by all the work ever launched for the goal (:func:`_launched_for`), and left out until that was read.
    ``seats``: ``seats_moved``'s, none where nothing was handed on; ``holders``: who holds each number and since when (``session_tags.tag_holders``), else this window alone its own."""
    now, jobs = time.time() if now is None else now, _jobs_file(jobs)
    launched = week_launches(jobs, now)
    # (this window's own folder first and alone: another project's may stand on a drive that hangs)
    own = str(root or "")
    whole = _learn([("real", own)] if own else [], _FIRST_READ_SECONDS)
    _learn([("real", row["root"]) for row in launched.values() if row["root"]], _FIRST_READ_SECONDS)
    root = _held(("real", own), "")
    moved = _moved(seats or {})
    now_of = {name: _now_of(moved, row["sid"], row["at"]) for name, row in launched.items()}
    near = {name: row for name, row in launched.items()
            if sid in (row["sid"], now_of[name]) or root and _held(("real", row["root"]), "") == root}
    files = {os.path.basename(name)[:-5]: name for name in launched}
    file_of = lambda rid: files.get(rid) or (os.path.join(root, ".runtime", "routes", rid + ".json") if root else "")  # noqa: E731
    routes = [row for row in panel.get("routes") or () if row.get("id")]
    checks = [row for row in panel.get("directions") or () if row.get("kind") == "direction" and row.get("id")]
    ids = {row["id"] for row in [*routes, *checks]}
    names = [("route", name) for name in dict.fromkeys([*filter(None, map(file_of, ids)), *near])]
    whole = _learn(names, _FIRST_READ_SECONDS) and whole
    window = harness + "\0" + sid
    if whole:
        _complete.add(window)
    elif window not in _complete:
        return None                 # the first reading is under way: the tab stands as it does without goals

    whose = ("launched", "", jobs)
    if whose in _reads and _held(whose, None)[0] < max((row["at"] for row in launched.values()), default=""):
        _reads[whose] = _held(whose, None), 0                                              # (work was launched since: due again)
    _learn([*([("project", root, jobs)] if root else ()), whose], _LOOK_WAIT)
    everyone = _held(whose, ("", None))[1]                                                 # (None until it was read)
    project = root and _held(("project", root, jobs), None) or {}
    paths = {path for key in names for path in _held(key, ())[:1]}.union(project)
    _learn([("goal", path) for path in paths], _FIRST_READ_SECONDS)
    documents = {path: _held(("goal", path), (None, None))[1] for path in paths}        # (one look at each a drawing)
    goal_at = documents.get

    def goal_of(route_file):
        path = next(iter(_held(("route", route_file), ())), "")
        return path if path and goal_at(path) else ""

    marks = [(row, goal_of(file_of(row["id"]))) for row in [*routes, *checks]]
    stamp, day = _stamp(now), _stamp(now - WORKED_SECONDS)
    listed = {path for _row, path in marks if path}
    used, here, worked, rows, pointed = dict.fromkeys(listed, stamp), set(listed), {}, {}, {}
    for name, row in near.items():
        for path in _held(("route", name), ()):
            pointed[path] = max(pointed.get(path, ""), row["at"])
        if path := goal_of(name):
            used[path] = max(used.get(path, ""), row["at"])
            here |= {path} if now_of[name] == sid else set()
            rows.setdefault(path, []).append(row)
            if row["at"] >= day:
                times = worked.setdefault(path, {})
                times[now_of[name]] = max(times.get(now_of[name], ""), row["at"])
    tag_of = tag_of or (lambda _harness, _sid: None)
    me = str(tag_of(harness, sid) or "")

    holders = {me: (harness, sid, None)} if holders is None else holders
    # (until the whole registry was read, what is at hand tells whether a goal stands here, and no heading says a number)
    work = {path: _work_for(goal_at(path), [*(everyone or {}).get(path, ()), *_launches_of(
        [*rows.get(path, ()), *project.get(path, {"rows": ()})["rows"]])]) for path in {*used, *project} if goal_at(path)}
    set_by = {path: _set_by(goal_at(path)["owner"], known, holders, moved) for path, known in work.items() if goal_at(path)["owner"]}
    set_here = lambda path: sid in set_by[path] if path in set_by else path in here  # noqa: E731
    mine = {path: at for path, at in used.items() if path in listed or sid in worked.get(path, ()) or set_here(path)}
    for path, entry in project.items():
        goal = goal_at(path)
        if path in mine or not goal:
            continue
        if sid in (set_by[path] if goal["owner"] else {_now_of(moved, row["sid"], row["at"]) for row in entry["rows"]}):
            mine[path] = ""
    yesterday = (date.fromtimestamp(now) - timedelta(days=1)).isoformat()
    ended = {path for path in mine if goal_at(path)["state"] in ENDED}
    mine = {path: at for path, at in mine.items() if path not in ended or goal_at(path)["day"] >= yesterday}
    if not mine:
        return None
    # (a route that names no goal: the window's one goal of the last seven days, else its one goal)
    alone = [path for path in mine if mine[path] and path not in ended] or [path for path in mine if path not in ended]
    # (standing under it is no work for it: only a route that points at a goal keeps it from standing still)
    alone, live, at_work = alone[0] if len(alone) == 1 else "", set(), set()
    for row, path in marks:
        stands = path if path in mine else "" if path else alone
        if stands:
            row["goal"] = _goal_id(stands)
            if row.get("kind") in ("working", "blocked"):
                live.add(stands)
                at_work |= {path} & {stands}
    where, last = {}, {}
    for path in mine:
        entry = project.get(path) or {"last": "", "running": False}
        last[path] = max(entry["last"], pointed.get(path, ""))
        where[path] = standing(goal_at(path), last[path], entry["running"] or path in at_work, now)
    keys = {str(tag_of(*session)): "hb_" + session[0] for session in sessions}
    known = lambda tag: {"tag": tag, "key": keys.get(tag, "hb_other"), **({"me": True} if tag == me else {})}  # noqa: E731
    number_of = {holder[1]: (tag, "hb_" + holder[0]) for tag, holder in holders.items()}        # (one whose model is not known yet too)

    def number(path):
        """The window that has the goal, the same on every panel: the one that set it, the first where two seats have it, or whoever
        launched work for it first where the title names no number. The title's number alone, with no color, where that window
        is gone (another may have the number by now); None where nobody is known to have it."""
        if everyone is None:
            return None
        owner, first = goal_at(path)["owner"], min(work[path])
        who = next(iter(set_by[path]), "") if owner else _now_of(moved, first[1], first[0])
        tag, key = number_of.get(who) or (owner, "hb_other")
        return {**known(tag), "key": key} if tag else None

    def worked_on(path, own):
        times = worked.get(path, {})
        found = sorted((session for session in dict.fromkeys(sessions) if session[1] in times),
                       key=lambda session: times[session[1]], reverse=True)
        tags = dict.fromkeys(str(tag_of(*session) or "") for session in found)
        ends = [known(tag) for tag in tags if tag and tag != (own or {}).get("tag")]
        return {"worked": ends} if ends else {}

    def heading(path):
        goal, own = goal_at(path), number(path)
        return {"id": _goal_id(path), "path": path, "end": goal["end"][:400], "said": goal["said"][:400],
                **({"own": own} if own else {}), **worked_on(path, own), **where[path]}
    # The ones with something running first, then the ones used last (one no recent work points at: when it moved last). Of the
    # still ones the ones at rest, then the ones that stopped, the latest first, then the ended.
    used_at = lambda path: mine[path] or max(last[path], _stamp(goal_at(path)["changed"]))  # noqa: E731
    going = sorted((path for path in mine if where[path]["state"] == "doing"), key=lambda path: (
        path not in live, [-ord(char) for char in used_at(path)], path))
    still = sorted((path for path in mine if where[path]["state"] != "doing"), key=lambda path: (
        ("resting", "stalled", *ENDED).index(where[path]["state"]), where[path]["days"], path))
    return {"mine": [heading(path) for path in going], "still": [heading(path) for path in still]}


def _asked_for(route_file: str) -> str:
    """What a route was asked for, in one line."""
    try:
        import work_intent
        with open(route_file, encoding="utf-8") as handle:
            text = work_intent.original_work_request(json.load(handle)["work_request"]["text"])
        return " ".join(str(work_intent.draft(text).get("intent") or "").split()).lstrip("# ")
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return ""


def popup_rows(path, width, *, jobs=None, most=12):
    """``(text, key)`` rows of the popup a heading opens: the document's path, the work for it that finished in the last seven days,
    launched or done by a window itself (the newest ``most``), then the document whole. None for a path that is no goal document or
    cannot be read."""
    from fleet.config import ui_text
    from fleet.explorer import transcript
    if not re.fullmatch(r"GOAL-[^/]*\.md", os.path.basename(path or "")):
        return None
    try:
        with open(path, "rb") as handle:
            text = handle.read(_MAX_BYTES).decode("utf-8", "replace")
    except (OSError, ValueError):
        return None
    path, jobs = os.path.realpath(path), _jobs_file(jobs)
    launched = week_launches(jobs)
    _learn([("real", row["root"]) for row in launched.values() if row["root"]], _POPUP_READ_SECONDS)
    near = [name for name, row in launched.items() if (root := _held(("real", row["root"]), "")) and path.startswith(root + "/")]
    _learn([("route", name) for name in near or launched], _POPUP_READ_SECONDS)
    since, done, seen = datetime.fromtimestamp(time.time() - WINDOW_SECONDS, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"), [], set()
    try:
        for row in _launch_rows(jobs, since, _CHUNK):
            fields = row.decode("utf-8", "replace").split("\t")
            name = dict(_LAUNCH.findall(fields[5])).get("route_file") if len(fields) > 5 else None
            if not name or name in seen or _held(("route", name), ())[:1] != (path,):
                continue
            seen.add(name)
            if fields[1] == "done":
                done.append((fields[0][:19], "failure_class=pass" in fields[5], name, fields[4]))
    except (OSError, ValueError):
        pass
    if home := next((folder for folder in Path(path).parents if (folder / ".runtime/routes").is_dir()), None):     # (its artifact folder)
        own = ("own work", str(home), jobs)
        _learn([own], _POPUP_READ_SECONDS)
        done += [(at, passed, name, os.path.basename(name)[:-len(".json")]) for name, (at, passed) in _held(own, {}).items()
                 if _held(("route", name), ())[:1] == (path,)]
        done.sort(key=lambda row: row[0], reverse=True)
    rows = [*transcript.wrap_spans([(path, "dim")], width), []]
    if done:
        rows.append([(ui_text("fleet.session_panel.goal_finished", n=len(done)), "loc_repo")])
        for at, passed, name, slug in done[:most]:
            when = datetime.fromtimestamp(_seconds(at)).strftime("%m-%d %H:%M")
            room = max(8, width - len(when) - 4)
            title = transcript._cut([(transcript.clean(_asked_for(name) or slug), "")], room)
            rows.append([("✓ " if passed else "✕ ", "lvl_g" if passed else "g_dead"), *title, ("  " + when, "dim")])
        if len(done) > most:
            rows.append([(ui_text("fleet.session_panel.goal_more", n=len(done) - most), "dim")])
        rows.append([])
    return [*rows, *transcript.doc_rows(text.splitlines(), width)]
