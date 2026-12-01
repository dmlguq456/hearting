#!/usr/bin/env python3
"""The one writer of ``<artifact root>/backlog.md`` and ``backlog-closed.md`` (core/ARTIFACT_META.md ``backlog.md``).

A session puts off, notes or closes one job with one command; a person may still edit the files by hand::

    hearting run backlog_write add --campaign <## heading> [--topic <### name>] --block-file <file | ->
    hearting run backlog_write note <title> <one line> [--set state=ready ...]
    hearting run backlog_write close <title> <decision and evidence> [--date YYYY-MM-DD]
    hearting run backlog_write snapshot

Every write changes one job block — its ``- `` line and the indented lines under it, up to the next line at the left edge, read
by the counting rule ``utilities/backlog_items.py`` reads — and never replaces text across the file.  Before it writes, it keeps a
copy of each document it changes in ``<artifact root>/.backlog-snapshots/`` (the newest ``KEEP`` per document); restoring one is
copying it back.  The file edit tools reach the same copy through ``hooks/core-write-guard.py``, which calls ``snapshot_before_edit``
before a native edit of either document is let through.

Writers that use this module hold one lock (``.backlog-snapshots/.lock``) across read, check and write; each document is replaced
whole (a temporary file beside it, flushed, then renamed), so a reader or an interrupted write sees the old file or the new one,
never a part.  A hand edit made while a command works is not lost: the command reads the file again just before it replaces it and,
when it changed, starts over from the new text.  ``close`` appends to the closed record first and then leaves the open file; run
again after an interruption between the two, it finds its block already at the end of the closed record and only removes it from the
open file.  ``add`` run again finds its block already under the topic and writes nothing.  Every write checks before it replaces a
file that the other jobs are unchanged and in their order and that the closed record only grew at its end; a write that would break
that is not made.
"""
from __future__ import annotations

import argparse
import datetime
import errno
import fcntl
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import backlog_items  # noqa: E402

OPEN_NAME = "backlog.md"
CLOSED_NAME = "backlog-closed.md"
DOCUMENTS = (OPEN_NAME, CLOSED_NAME)
SNAPSHOT_DIR = ".backlog-snapshots"
KEEP = 100                  # copies kept per document, newest first
LOCK_WAIT_SECONDS = 30.0
RETRIES = 5                 # starts over when a hand edit lands while a command works
SET_NAMES = ("kind", "area", "state", "date", "priority", "source")
_FENCE, _HEADING, _TOPIC = backlog_items._FENCE, backlog_items._HEADING, backlog_items._TOPIC
_NOTE = re.compile(r"^[ \t]+note([0-9]*):", re.IGNORECASE)
_CLOSED = re.compile(r"^[ \t]+closed:")
_SNAPSHOT = re.compile(r"^[0-9]{8}-[0-9]{6}-[0-9]{6}-[0-9]+\.(backlog(?:-closed)?\.md)$")
CLOSED_HEAD = ["# Closed backlog\n", "\n",
               "Finished jobs moved here whole from backlog.md, each with a `closed:` line. Append only.\n", "\n"]


class BacklogWriteError(Exception):
    """A write that is not made; ``code`` is the exit status (2 a request that does not fit, 3 the lock, 1 a failed check)."""

    def __init__(self, message: str, code: int = 1):
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------------------------------------- reading blocks
def _outside(lines: list[str], start: int = 0, stop: int | None = None):
    """``(index, text)`` for each line of ``lines[start:stop]`` outside a code fence (fence lines themselves are ``(index, None)``), the
    fence rule ``utilities/backlog_items.py`` reads by; ``text`` has no line end."""
    fence = None
    for index in range(start, len(lines) if stop is None else stop):
        line = lines[index].rstrip("\r\n")
        opened = _FENCE.match(line)
        if fence:
            if opened and opened.group(1)[0] == fence[0] and len(opened.group(1)) >= fence[1] and not line.strip().strip(fence[0]):
                fence = None
            continue
        if opened:
            fence = (opened.group(1)[0], len(opened.group(1)))
            yield index, None
            continue
        yield index, line


def blocks(lines: list[str]) -> list[dict]:
    """The job blocks of ``lines`` (raw, with their line ends): ``[{"start", "end", "campaign", "topic", "title"}]``, ``end`` exclusive.

    The same jobs ``backlog_items.parse`` counts: a ``- `` line at the left edge below the first ``##`` heading and outside a fence;
    its block runs to the next heading, topic line, fence or other line at the left edge (blank lines inside stay in it)."""
    out, campaign, topic, current = [], None, None, None

    def close(index):
        nonlocal current
        if current is not None:
            current["end"] = index
            out.append(current)
            current = None
    for index, line in _outside(lines):
        if line is None:
            close(index)
            continue
        if _HEADING.match(line):
            close(index)
            campaign, topic = _heading_name(line), None
            continue
        if _TOPIC.match(line):
            close(index)
            if campaign is not None:
                topic = backlog_items._topic_name(line) or None
            continue
        if not line.strip() or line[:1] in (" ", "\t"):
            continue
        close(index)
        if campaign is not None and line.startswith("- "):
            current = {"start": index, "end": None, "campaign": campaign, "topic": topic, "title": line[2:].strip()}
    if current is not None:
        # (a block a fence cut stays cut there; one at the end of the file runs to it)
        close(len(lines))
    return out


def _heading_name(line: str) -> str:
    return " ".join(line.strip()[2:].strip().rstrip("#").split())


def _body(lines: list[str], block: dict) -> list[str]:
    """A block's lines without the blank lines that end it, each without its line end."""
    body = [line.rstrip("\r\n") for line in lines[block["start"]:block["end"]]]
    while body and not body[-1].strip():
        body.pop()
    return body


def _shape(lines: list[str]) -> list[tuple]:
    """Every job as ``(campaign, topic, lines)`` in the document's order: what a write must keep apart from its one block."""
    return [(block["campaign"], block["topic"], tuple(_body(lines, block))) for block in blocks(lines)]


def find(lines: list[str], title: str, campaign: str | None = None) -> dict | None:
    """The one job titled ``title`` (else the one whose title starts with it); None when there is none.  Two equally good matches
    refuse: the caller names more of the title or the campaign."""
    wanted = title.strip()
    candidates = [block for block in blocks(lines) if campaign is None or block["campaign"] == " ".join(campaign.split())]
    for test in (lambda block: block["title"] == wanted, lambda block: block["title"].startswith(wanted)):
        hits = [block for block in candidates if wanted and test(block)]
        if len(hits) > 1:
            raise BacklogWriteError(f"{len(hits)} jobs match {title!r}; give more of the title or --campaign", 2)
        if hits:
            return hits[0]
    return None


# ---------------------------------------------------------------------------------------------------------- files
def _read(path: Path) -> tuple[bytes | None, list[str]]:
    """``(bytes, lines with their ends)``; ``(None, [])`` when there is no file.  A link, a folder or text that is not UTF-8 is left to
    a person (core/ARTIFACT_META.md: a root document is a regular file)."""
    if os.path.islink(path) or (os.path.lexists(path) and not os.path.isfile(path)):
        raise BacklogWriteError(f"{path} is not a regular file; edit it by hand", 2)
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return None, []
    try:
        return data, data.decode("utf-8").splitlines(keepends=True)
    except UnicodeDecodeError as exc:
        raise BacklogWriteError(f"{path} is not UTF-8 text; edit it by hand", 2) from exc


def _text(lines: list[str]) -> bytes:
    if lines and not lines[-1].endswith(("\n", "\r")):
        lines = lines[:-1] + [lines[-1] + "\n"]
    return "".join(lines).encode("utf-8")


def _replace(path: Path, data: bytes, expected: bytes | None) -> bool:
    """Replace ``path`` whole with ``data``; False (nothing written) when the file is no longer ``expected``."""
    mode = 0o666 & ~_umask()
    try:
        info = os.lstat(path)
        mode = info.st_mode & 0o7777
    except FileNotFoundError:
        pass
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, mode)
        if _read(path)[0] != expected:
            return False
        os.replace(temporary, path)
        temporary = None
        _sync_directory(path.parent)
        return True
    finally:
        if temporary:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass


def _umask() -> int:
    current = os.umask(0)
    os.umask(current)
    return current


def _sync_directory(directory: Path) -> None:
    try:
        handle = os.open(str(directory), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(handle)
    except OSError:
        pass
    finally:
        os.close(handle)


def _folder(root: Path) -> Path:
    """``<root>/.backlog-snapshots/``, made when missing with the one-line ``*`` ``.gitignore`` that keeps a folder out of version
    control and out of a cycle's payload (``utilities/artifact_payload.py``), for an artifact root a repository tracks."""
    folder = Path(root) / SNAPSHOT_DIR
    folder.mkdir(exist_ok=True)
    marker = folder / ".gitignore"
    if not os.path.lexists(marker):
        try:
            with open(marker, "x", encoding="utf-8") as handle:
                handle.write("*\n")
        except FileExistsError:
            pass
    return folder


def snapshot(root: Path, name: str, data: bytes | None = None) -> Path | None:
    """Keep a copy of ``<root>/<name>`` as it is now in ``<root>/.backlog-snapshots/``; the path, or None (no regular file, or the
    newest copy already holds the same bytes).  Older copies past ``KEEP`` per document leave."""
    path = Path(root) / name
    if data is None:
        try:
            if not os.path.isfile(path) or os.path.islink(path):
                return None
            data = path.read_bytes()
        except OSError:
            return None
    folder = _folder(root)
    kept = sorted(entry for entry in os.listdir(folder) if (found := _SNAPSHOT.match(entry)) and found.group(1) == name)
    if kept and (folder / kept[-1]).read_bytes() == data:
        return None
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    target = folder / f"{stamp}-{os.getpid()}.{name}"
    descriptor, temporary = tempfile.mkstemp(prefix=".copy.", dir=str(folder))
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, target)
    for old in (kept + [target.name])[:-KEEP]:
        try:
            os.unlink(folder / old)
        except FileNotFoundError:
            pass
    return target


def snapshot_before_edit(target: str) -> Path | None:
    """For an edit tool about to write ``target``: a copy of it when it is a root backlog document of an artifact root (its folder is
    ``.agent_reports``/``.claude_reports`` or ``AGENT_ARTIFACT_ROOT``); anything else, or any failure, is None and nothing else."""
    try:
        path = Path(os.path.abspath(os.path.expanduser(target)))
        if path.name not in DOCUMENTS:
            return None
        parent = Path(os.path.realpath(path.parent))
        configured = os.environ.get("AGENT_ARTIFACT_ROOT", "")
        if parent.name not in (".agent_reports", ".claude_reports") and not (
                configured and parent == Path(os.path.realpath(configured))):
            return None
        return snapshot(parent, path.name)
    except Exception:  # noqa: BLE001 -- a copy never stands in the way of an edit
        return None


class _locked:
    def __init__(self, root: Path, wait: float | None = None):
        self.root, self.wait, self.handle = Path(root), LOCK_WAIT_SECONDS if wait is None else wait, None

    def __enter__(self):
        folder = _folder(self.root)
        self.handle = os.open(str(folder / ".lock"), os.O_RDWR | os.O_CREAT, 0o666)
        deadline = time.monotonic() + self.wait
        while True:
            try:
                fcntl.flock(self.handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EACCES) or time.monotonic() >= deadline:
                    os.close(self.handle)
                    raise BacklogWriteError(f"another backlog write holds {folder / '.lock'}; run the command again", 3) from exc
                time.sleep(0.05)

    def __exit__(self, *_exc):
        fcntl.flock(self.handle, fcntl.LOCK_UN)
        os.close(self.handle)


# ---------------------------------------------------------------------------------------------------------- the three edits
def _refresh_updated(lines: list[str], now: datetime.datetime) -> list[str]:
    for index, raw in enumerate(lines):
        line = raw.rstrip("\r\n")
        if _HEADING.match(line):
            break
        if backlog_items._stamp(line):
            ending = raw[len(line):] or "\n"
            return lines[:index] + [f"갱신 {now.strftime('%Y-%m-%d %H:%M')}{ending}"] + lines[index + 1:]
    return lines


def _section_end(lines: list[str], start: int, stop, limit: int | None = None) -> int:
    """The first line in ``lines[start:limit]`` outside a fence that ``stop`` matches, else ``limit`` (the end of the file)."""
    return next((index for index, line in _outside(lines, start, limit) if line is not None and stop(line)),
                len(lines) if limit is None else limit)


def _insert_at(lines: list[str], at: int, new: list[str]) -> list[str]:
    """``new`` (lines without ends) placed before ``at``, after the content above it, with one blank line on each side."""
    while at > 0 and not lines[at - 1].strip():
        at -= 1
    before = list(lines[:at])
    if before and not before[-1].endswith(("\n", "\r")):
        before[-1] += "\n"
    rest = lines[at:]
    while rest and not rest[0].strip():
        rest = rest[1:]
    return before + (["\n"] if before else []) + [line + "\n" for line in new] + (["\n"] + rest if rest else [])


def _append(lines: list[str], new: list[str]) -> list[str]:
    """``new`` (lines without ends) after everything in ``lines``, one blank line between: what was there stays byte for byte."""
    out = list(lines)
    if out and not out[-1].endswith(("\n", "\r")):
        out[-1] += "\n"
    if out and out[-1].strip():
        out.append("\n")
    return out + [line + "\n" for line in new]


def plan_add(lines: list[str], campaign: str, topic: str | None, block: list[str], now: datetime.datetime) -> list[str] | None:
    """The open file with ``block`` added at the end of its topic (the topic and the campaign heading made when missing; a missing
    file gets a title and a ``갱신`` line first); None when the same block already stands there."""
    campaign = " ".join(campaign.split())
    topic = " ".join(topic.split()) if topic else None
    if any(item == (campaign, topic, tuple(block)) for item in _shape(lines)):
        return None
    if not lines:
        lines = ["# Backlog\n", "\n", f"갱신 {now.strftime('%Y-%m-%d %H:%M')}\n"]
    heads = [index for index, line in _outside(lines) if line is not None and _HEADING.match(line) and _heading_name(line) == campaign]
    if not heads:
        return _insert_at(lines, len(lines), [f"## {campaign}", ""] + ([f"### {topic}", ""] if topic else []) + block)
    start = heads[0] + 1
    end = _section_end(lines, start, lambda line: bool(_HEADING.match(line)))
    if topic is None:
        return _insert_at(lines, _section_end(lines, start, lambda line: bool(_TOPIC.match(line)), end), block)
    topics = [index for index, line in _outside(lines, start, end)
              if line is not None and _TOPIC.match(line) and backlog_items._topic_name(line) == topic]
    if not topics:
        return _insert_at(lines, end, [f"### {topic}", ""] + block)
    return _insert_at(lines, _section_end(lines, topics[0] + 1, lambda line: bool(_TOPIC.match(line)), end), block)


def plan_note(lines: list[str], block: dict, text: str | None, settings: list[tuple[str, str]]) -> list[str]:
    """The open file with one ``noteN:`` line added under the job (the file's own numbering: ``note``, ``note2``, ...) and each named
    line set (its one line rewritten, or added when there is none)."""
    body = _body(lines, block)
    indent = next((line[:len(line) - len(line.lstrip())] for line in body[1:] if line.strip()), "  ")
    for name, value in settings:
        found = [index for index, line in enumerate(body) if index and re.match(rf"^[ \t]+{name}:", line, re.IGNORECASE)]
        if len(found) > 1:
            raise BacklogWriteError(f"the job has {len(found)} {name}: lines; edit it by hand", 2)
        line = f"{indent}{name}: {value}"
        if found:
            body[found[0]] = line
        else:
            body.append(line)
    if text is not None:
        numbers = [int(found.group(1) or 1) for line in body[1:] if (found := _NOTE.match(line))]
        number = max(numbers) + 1 if numbers else 1
        body.append(f"{indent}{'note' if number == 1 else f'note{number}'}: {text}")
    tail = lines[block["start"]:block["end"]][len(_body(lines, block)):]
    return lines[:block["start"]] + [line + "\n" for line in body] + tail + lines[block["end"]:]


def plan_close(open_lines: list[str], closed_lines: list[str], block: dict, line: str) -> tuple[list[str], list[str] | None]:
    """``(open file without the job, closed record with it appended)``; the closed record is None when its last job is this one
    already (an earlier close stopped between the two files).  A topic whose last job leaves loses its ``###`` line."""
    body = _body(open_lines, block)
    closed = None
    last = blocks(closed_lines)[-1:]
    if not (last and [item for item in _body(closed_lines, last[0]) if not _CLOSED.match(item)] == body):
        campaign = topic = None
        for _index, text in _outside(closed_lines):
            if text is not None and _HEADING.match(text):
                campaign, topic = _heading_name(text), None
            elif text is not None and _TOPIC.match(text):
                topic = backlog_items._topic_name(text) or None
        heads = []
        if campaign != block["campaign"]:
            heads += [f"## {block['campaign']}", ""]
            topic = None
        if block["topic"] and topic != block["topic"]:
            heads += [f"### {block['topic']}", ""]
        closed = _append(closed_lines or CLOSED_HEAD, heads + body + [line])
    rest = open_lines[:block["start"]] + open_lines[block["end"]:]
    if block["topic"] and not any(item["campaign"] == block["campaign"] and item["topic"] == block["topic"] for item in blocks(rest)):
        campaign = None
        for index, text in _outside(rest):
            if text is not None and _HEADING.match(text):
                campaign = _heading_name(text)
            elif (text is not None and _TOPIC.match(text) and campaign == block["campaign"]
                  and backlog_items._topic_name(text) == block["topic"]):
                drop = index + 1
                while drop < len(rest) and not rest[drop].strip():
                    drop += 1
                rest = rest[:index] + rest[drop:]
                break
    return rest, closed


# ---------------------------------------------------------------------------------------------------------- one transaction
def _check_open(before: list[str], after: list[str], removed: tuple | None = None, added: tuple | None = None,
                changed: tuple[int, tuple] | None = None) -> None:
    old, new = _shape(before), _shape(after)
    expected = list(old)
    if removed is not None:
        expected.remove(removed)
    if changed is not None:
        expected[changed[0]] = changed[1]
    if added is not None:
        others = list(new)
        if added not in others:
            raise BacklogWriteError("the new job is not in the written file; nothing written")
        others.remove(added)
        new = others
    if new != expected:
        raise BacklogWriteError("the write would change other jobs; nothing written")


def _sweep(root: Path) -> None:
    """Temporary files a killed writer left: its own beside the documents (only a lock holder makes them, so none is in use now) and
    copies the edit hook began more than a minute ago."""
    for entry in os.scandir(root):
        if entry.name.startswith(tuple(f".{name}." for name in DOCUMENTS)) and entry.name.endswith(".tmp") and entry.is_file():
            os.unlink(entry.path)
    folder = root / SNAPSHOT_DIR
    for entry in os.scandir(folder) if folder.is_dir() else ():
        if entry.name.startswith(".copy.") and entry.is_file() and time.time() - entry.stat().st_mtime > 60:
            os.unlink(entry.path)


def _transaction(root: Path, build) -> dict:
    """Under the lock: read both documents, ``build(open_lines, closed_lines)`` -> ``(open, closed, result)`` (None for a file left as
    it is), copy each document about to change, replace closed first and then open.  Starts over when a file changed underneath."""
    root = Path(root)
    with _locked(root):
        _sweep(root)
        for _attempt in range(RETRIES):
            open_data, open_lines = _read(root / OPEN_NAME)
            closed_data, closed_lines = _read(root / CLOSED_NAME)
            new_open, new_closed, result = build(open_lines, closed_lines)
            result["snapshots"] = []
            for name, data, new in ((CLOSED_NAME, closed_data, new_closed), (OPEN_NAME, open_data, new_open)):
                if new is not None and data is not None:
                    copy = snapshot(root, name, data)
                    if copy:
                        result["snapshots"].append(str(copy))
            if new_closed is not None:
                if closed_data and not _text(new_closed).startswith(closed_data):
                    raise BacklogWriteError("the closed record would change above its end; nothing written")
                if not _replace(root / CLOSED_NAME, _text(new_closed), closed_data):
                    continue
            if new_open is not None and not _replace(root / OPEN_NAME, _text(new_open), open_data):
                continue
            return result
    raise BacklogWriteError(f"{OPEN_NAME} kept changing while it was written; run the command again", 3)


def add(root: Path, campaign: str, topic: str | None, block_text: str, now: datetime.datetime | None = None) -> dict:
    block = [line.rstrip() for line in block_text.splitlines() if line.strip()]
    if not block or not block[0].startswith("- ") or not block[0][2:].strip():
        raise BacklogWriteError("the block's first line is '- <title>'", 2)
    if any(line[:1] not in (" ", "\t") for line in block[1:]):
        raise BacklogWriteError("every line under the title is indented", 2)
    now = now or datetime.datetime.now()

    def build(open_lines, _closed):
        planned = plan_add(open_lines, campaign, topic, block, now)
        if planned is None:
            return None, None, {"action": "add", "title": block[0][2:].strip(), "written": False}
        planned = _refresh_updated(planned, now)
        _check_open(open_lines, planned, added=(" ".join(campaign.split()), " ".join(topic.split()) if topic else None, tuple(block)))
        return planned, None, {"action": "add", "title": block[0][2:].strip(), "written": True}
    return _transaction(root, build)


def note(root: Path, title: str, text: str | None, settings: list[tuple[str, str]], campaign: str | None = None,
         now: datetime.datetime | None = None) -> dict:
    if text is not None and ("\n" in text or "\r" in text or not text.strip()):
        raise BacklogWriteError("a note is one line", 2)
    now = now or datetime.datetime.now()

    def build(open_lines, _closed):
        block = find(open_lines, title, campaign)
        if block is None:
            raise BacklogWriteError(f"no job titled {title!r} in {OPEN_NAME}", 2)
        planned = _refresh_updated(plan_note(open_lines, block, text, settings), now)
        index = [item["start"] for item in blocks(open_lines)].index(block["start"])
        changed = next(item for item in blocks(planned) if item["start"] == block["start"])
        _check_open(open_lines, planned, changed=(index, (changed["campaign"], changed["topic"], tuple(_body(planned, changed)))))
        return planned, None, {"action": "note", "title": block["title"], "written": True}
    return _transaction(root, build)


def close(root: Path, title: str, text: str, day: str | None = None, campaign: str | None = None,
          now: datetime.datetime | None = None) -> dict:
    if "\n" in text or "\r" in text or not text.strip():
        raise BacklogWriteError("the closed: text is one line", 2)
    now = now or datetime.datetime.now()
    day = day or now.date().isoformat()

    def build(open_lines, closed_lines):
        block = find(open_lines, title, campaign)
        if block is None:
            last = blocks(closed_lines)[-1:] if closed_lines else []
            if last and last[0]["title"].startswith(title.strip()):
                return None, None, {"action": "close", "title": last[0]["title"], "written": False}
            raise BacklogWriteError(f"no job titled {title!r} in {OPEN_NAME}", 2)
        indent = next((line[:len(line) - len(line.lstrip())] for line in _body(open_lines, block)[1:] if line.strip()), "  ")
        rest, closed = plan_close(open_lines, closed_lines, block, f"{indent}closed: {day} {text}")
        rest = _refresh_updated(rest, now)
        _check_open(open_lines, rest, removed=(block["campaign"], block["topic"], tuple(_body(open_lines, block))))
        return rest, closed, {"action": "close", "title": block["title"], "written": True}
    return _transaction(root, build)


# ---------------------------------------------------------------------------------------------------------- command line
def resolve_root(explicit: str | None) -> Path:
    """``--root``, else the artifact root ``utilities/artifact-root.sh`` names for this folder, else ``AGENT_ARTIFACT_ROOT``."""
    if explicit:
        return Path(explicit).resolve()
    script = Path(__file__).resolve().parent / "artifact-root.sh"
    if script.is_file():
        try:
            done = subprocess.run(["sh", str(script), os.getcwd()], capture_output=True, text=True, timeout=30)
            if done.returncode == 0 and done.stdout.strip():
                return Path(done.stdout.strip()).resolve()
        except (OSError, subprocess.SubprocessError):
            pass
    if os.environ.get("AGENT_ARTIFACT_ROOT"):
        return Path(os.environ["AGENT_ARTIFACT_ROOT"]).resolve()
    return Path(os.getcwd()) / ".agent_reports"


def _counts(root: Path) -> str:
    try:
        parsed = backlog_items.parse((root / OPEN_NAME).read_text(encoding="utf-8").splitlines(), detail=False)
    except OSError:
        return ""
    counted = backlog_items.counts(parsed)
    return f"topics {counted['topics']} · items {counted['total']}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="backlog_write", description=__doc__.split("\n\n")[0], allow_abbrev=False)
    parser.add_argument("--root", help="the artifact root (default: this folder's)")
    commands = parser.add_subparsers(dest="command", required=True)
    adding = commands.add_parser("add", help="put one job off under a campaign and topic", allow_abbrev=False)
    adding.add_argument("--campaign", required=True, help="the ## heading (a campaign folder name or Unassigned)")
    adding.add_argument("--topic", help="the ### topic: the result the person wants")
    adding.add_argument("--block-file", required=True, help="the job's lines ('- title', then indented lines); - reads stdin")
    noting = commands.add_parser("note", help="add one note line to a job, or set its lines", allow_abbrev=False)
    noting.add_argument("title")
    noting.add_argument("text", nargs="?")
    noting.add_argument("--set", action="append", default=[], metavar="NAME=VALUE", help=f"one of {', '.join(SET_NAMES)}")
    noting.add_argument("--campaign")
    closing = commands.add_parser("close", help="move a finished job to backlog-closed.md", allow_abbrev=False)
    closing.add_argument("title")
    closing.add_argument("text", help="the decision and its evidence (the PR, the board, the person's answer)")
    closing.add_argument("--date", help="YYYY-MM-DD (default: today)")
    closing.add_argument("--campaign")
    commands.add_parser("snapshot", help="keep a copy of both documents now", allow_abbrev=False)
    args = parser.parse_args(argv)
    root = resolve_root(args.root)
    if not root.is_dir():
        print(f"backlog_write: no artifact root at {root}; give --root", file=sys.stderr)
        return 2
    try:
        if args.command == "snapshot":
            with _locked(root):
                copies = [str(path) for name in DOCUMENTS if (path := snapshot(root, name))]
            print("copies: " + (", ".join(copies) if copies else "none (unchanged since the newest copy, or no document)"))
            return 0
        if args.command == "add":
            text = sys.stdin.read() if args.block_file == "-" else Path(args.block_file).read_text(encoding="utf-8")
            result = add(root, args.campaign, args.topic, text)
        elif args.command == "note":
            settings = []
            for item in args.set:
                name, _, value = item.partition("=")
                if name.strip().lower() not in SET_NAMES or not value.strip() or "\n" in value:
                    raise BacklogWriteError(f"--set takes one of {', '.join(SET_NAMES)}=<one line>", 2)
                settings.append((name.strip().lower(), value.strip()))
            if args.text is None and not settings:
                raise BacklogWriteError("give a note, --set, or both", 2)
            result = note(root, args.title, args.text, settings, args.campaign)
        else:
            if args.date and backlog_items._day(args.date) is None:
                raise BacklogWriteError("--date is YYYY-MM-DD", 2)
            result = close(root, args.title, args.text, args.date, args.campaign)
    except BacklogWriteError as exc:
        print(f"backlog_write: {exc}", file=sys.stderr)
        return exc.code
    state = "written" if result["written"] else "already there; nothing written"
    print(f"{result['action']} {result['title'][:60]!r}: {state} · {_counts(root)}")
    for copy in result.get("snapshots", []):
        print(f"copy before the write: {copy}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
