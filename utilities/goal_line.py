#!/usr/bin/env python3
"""One line of a goal document, shown where the next piece of work is chosen.

A goal document is a real file named ``GOAL-*.md`` whose path a task's request writes
(``work_request.text``). It is read from that file every time: nothing is stored, no
option or label names it, and anything missing or unreadable shows nothing.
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
CARD_GOALS = 1                  # a saved card carries the latest one: it is injected within 2,400 bytes
MAX_ROUTES = 30                 # the launches looked back over, newest first
_MAX_BYTES = 64 * 1024
_CHUNK = 4 * 1024 * 1024
# A path as written in prose: ends at the first space, quote, bracket or separator.
_PATH = re.compile(r"[^\s\"'`<>()\[\]{}「」『』,;:|*?=]+\.md(?![A-Za-z0-9_-]|\.[A-Za-z0-9])")
_NOT_DOING = re.compile(r"^\s*(?:[-*]\s+)?\**(?:안 할 것|하지 않을 것|not doing|non-goals|out of scope)\**\s*[:：]", re.I)
_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_BULLET = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")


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
