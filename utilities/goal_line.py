#!/usr/bin/env python3
"""One line of a goal document, shown where the next piece of work is chosen.

A goal document is a real file named ``GOAL-*.md`` whose path a task's request writes
(``work_request.text``). It is read from that file every time: nothing is stored, no
option or label names it, and anything missing or unreadable shows nothing.

``card_words`` gives a handed-on card the person's own words the same way: the document's
「사용자 말씀」 section or, without one, the latest prompts the session's timeline knows to
be the person's.
"""
from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

MAX_LINE = 160
MAX_GOALS = 2
WORDS_BYTES = 2_000              # the person's words under a card's goal line, on top of the card's own limit
RECENT_WORDS = 3
CARD_GOALS = 1                  # a saved card carries the latest one: it is injected within 2,400 bytes
MAX_ROUTES = 30                 # the launches looked back over, newest first
_MAX_BYTES = 64 * 1024
_CHUNK = 4 * 1024 * 1024
# A path as written in prose: ends at the first space, quote, bracket or separator.
_PATH = re.compile(r"[^\s\"'`<>()\[\]{}「」『』,;:|*?=]+\.md(?![A-Za-z0-9_-]|\.[A-Za-z0-9])")
_NOT_DOING = re.compile(r"^\s*(?:[-*]\s+)?\**(?:안 할 것|하지 않을 것|not doing|non-goals|out of scope)\**\s*[:：]", re.I)
_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_BULLET = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_WORDS_HEADING = re.compile(r"사용자\s*(?:말씀|원문)|(?:the\s+)?user['’]?s?['’]?\s+(?:own\s+)?words", re.I)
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


def read_goal(path) -> dict | None:
    """``{"end", "premise", "date", "path"}`` of one goal document, or None.

    ``end`` is the first sentence under 「끝의 모습」, else the ``# 목표 — `` title; ``premise``
    is the first line under 「전제」 (empty without one); ``date`` is the day the file changed.
    """
    try:
        with open(path, "rb") as handle:
            text = handle.read(_MAX_BYTES).decode("utf-8", "replace")
        changed = os.stat(path).st_mtime
    except (OSError, ValueError):
        return None
    title, sections, current = "", {}, None
    for line in text.splitlines():
        heading = _HEADING.match(line)
        if heading is None:
            if current is not None:
                sections[current].append(line)
            continue
        level, name = len(heading[1]), _plain(heading[2])
        if level == 1 and not title:
            title = re.sub(r"^(?:목표|goal)\s*[—–:\-]\s*", "", name, flags=re.I)
            title = re.sub(r"\s*\([^()]*\d{4}-\d{2}-\d{2}[^()]*\)\s*$", "", title)     # when and who set it
        lowered = name.lower()
        current = ("end" if lowered.startswith(("끝의 모습", "end state")) else
                   "premise" if lowered.startswith(("전제", "이미 정한", "premise")) else None)
        if current in sections:
            current = None                                                              # the first one counts
        elif current:
            sections[current] = []
    end = re.split(r"(?<=[.!?。])\s+", _first_block(sections.get("end", [])))[0] or title
    if not end:
        return None
    return {"end": end, "premise": _first_block(sections.get("premise", [])),
            "date": datetime.fromtimestamp(changed).strftime("%m-%d"), "path": str(path)}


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


def line(goal: dict, artifact_root, t) -> str:
    """``목표: … · 전제: … (목표 글 MM-DD 고침 · <path>)`` in ``MAX_LINE`` characters: the premise is
    shortened first, then the end state; the date and the path stay whole. ``t`` is a UI-text translator."""
    path = shown_path(goal["path"], artifact_root)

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


# A line `line` wrote, in either catalog language: its own wording about the file's date and the path
# of a goal document at the end. A person's `목표: … · <path>)` line has neither and is not one.
_WRITTEN = re.compile(r"(?:목표: .* \(목표 글 \d\d-\d\d 고침|Goal: .* \(goal file changed \d\d-\d\d) · "
                      r"(?:[^()]*/)?(?P<name>GOAL-[^/()]*\.md)\)")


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


def own_words(text) -> str:
    """``text`` when it reads as the person's own words, else "": a bare go-ahead, a command, a
    runtime's notice and another session's marked line are not. Unmarked text another agent typed
    into the window reads like the person's."""
    import work_intent
    if isinstance(text, str) and ("HEARTING_RECEIPT_V1" in text or "(runtime-from:" in text):
        return ""                                   # a Hearting delivery, also one its record did not prove
    shown = work_intent.prompt_excerpt(text)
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


def recorded_words(harness: str, sid: str, t) -> list[str]:
    """The card lines of the latest prompts a session's timeline knows to be the person's own.

    The record keeps one line of a prompt, so a longer one ends in ``…``."""
    tools = str(HERE.parent / "tools")
    if tools not in sys.path:
        sys.path.insert(0, tools)
    from fleet import titles
    latest: list[str] = []
    room = WORDS_BYTES
    for row in reversed(titles.read_timeline(sid, harness=harness)):
        if row["kind"] != "prompt" or not _said(row):
            continue
        more = " …" if row.get("lines", 1) != 1 and not row["text"].endswith("…") else ""
        text = f"- ({datetime.fromtimestamp(row['at']):%m-%d %H:%M}) 「{row['text']}{more}」"
        room -= len(text.encode("utf-8")) + 1
        if len(latest) == RECENT_WORDS or room < 0:
            break
        latest.insert(0, text)
    return [t("goal.words_record"), *latest, t("goal.words_end")] if latest else []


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


def launched_routes(session_ids, jobs=None):
    """Route files of the work these sessions launched themselves, most recently touched first."""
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
        if meta.get("parent_sid") not in ids or meta.get("dispatch_depth") != "1":
            continue
        route_file = meta.get("route_file")
        if route_file and route_file not in seen:
            seen.add(route_file)
            yield route_file
            if len(seen) >= MAX_ROUTES:
                return


def recent_goals(session_ids, *, jobs=None) -> list[tuple[dict, str]]:
    """``(goal, artifact_root)`` of at most two goal documents the sessions' recent work pointed
    at, most recently used first; empty when there is none or anything cannot be read."""
    found: dict[str, tuple[dict, str]] = {}
    try:
        import work_intent
        for route_file in launched_routes(session_ids, jobs):
            try:
                with open(route_file, encoding="utf-8") as handle:
                    route = json.load(handle)
                text = work_intent.original_work_request(route["work_request"]["text"])
                root = route.get("artifact_root")
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                continue
            for path in goal_paths(text, root):
                key = os.path.realpath(path)
                goal = None if key in found else read_goal(path)
                if goal:
                    found[key] = (goal, root)
                    if len(found) == MAX_GOALS:
                        return list(found.values())
    except Exception:  # noqa: BLE001 -- the line is an aid; a reader that breaks shows nothing
        pass
    return list(found.values())
