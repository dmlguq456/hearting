#!/usr/bin/env python3
"""``hearting run backlog add TITLE [...]``: put one job off into ``<artifact root>/backlog.md`` (core/ARTIFACT_META.md ``backlog.md``).

The root is the one ``artifact-root.sh`` names (a linked worktree writes to its primary checkout's).  The job goes under its campaign
(``Unassigned`` without one) and topic (with the campaign's jobs that have none, without one), dated today; ``갱신`` is refreshed and every
other line keeps its bytes.  A missing file starts with the rule's head, and the same open title in the same place is not written twice.
The write holds ``.backlog.md.lock`` (waiting ``LOCK_WAIT`` at most), keeps the bytes it replaces in ``.backlog.md.bak`` (one copy) and
swaps the file whole, starting over from the file's new bytes when they changed after it read them (a hand edit is not lost).
"""
import argparse
import datetime
import fcntl
import os
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import backlog_items as B  # noqa: E402

NAME, TITLE_COLUMNS, TRIES = "backlog.md", 60, 3
LOCK_WAIT = 10.0      # seconds a write waits for another write's lock (a test may shorten it)


def _root():
    done = subprocess.run(["sh", str(HERE / "artifact-root.sh"), os.getcwd()], capture_output=True, text=True)
    if done.returncode:
        raise SystemExit(done.stderr.strip() or "backlog: no artifact root here")
    return Path(done.stdout.strip())


def _stage(path, payload, mode):
    """A temp file beside ``path`` holding ``payload`` on disk, so that putting it in place is one rename."""
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return tmp


def _shape(lines):
    """Each line's part by the reading rule: ``("h2", name)``, ``("h3", topic)``, ``("fence", None)`` or ``("text", None)``."""
    out, fence = [], None
    for raw in ((line.splitlines() or [""])[0] for line in lines):     # (each line without its break, as ``str.splitlines`` ends it)
        opened = B._FENCE.match(raw)
        if fence or opened:
            closes = fence and opened and opened.group(1)[0] == fence[0] and len(opened.group(1)) >= fence[1] and not raw.strip().strip(fence[0])
            fence = None if closes else fence or (opened.group(1)[0], len(opened.group(1)))
            out.append(("fence", None))
        elif B._HEADING.match(raw):
            out.append(("h2", raw.strip()[2:].strip().rstrip("#").strip()))
        else:
            out.append(("h3", B._topic_name(raw) or None) if B._TOPIC.match(raw) else ("text", None))
    return out


def _place(lines, campaign, topic):
    """Where the job goes: ``(line index, heading lines to write first)``."""
    shape, n = _shape(lines), len(lines)
    groups = [(i, next((j for j in range(i + 1, n) if shape[j][0] == "h2"), n)) for i, (part, name) in enumerate(shape)
              if part == "h2" and name == campaign]
    region, heads = None, ["", f"## {campaign}"] + (["", f"### {topic}"] if topic else [])
    for first, end in groups:
        topics = [j for j in range(first + 1, end) if shape[j][0] == "h3"]
        if topic is None:
            region, heads = (first, (topics or [end])[0]), []
        elif any(shape[j][1] == topic for j in topics):
            at = next(j for j in topics if shape[j][1] == topic)
            region, heads = (at, next((j for j in topics if j > at), end)), []
            break
        else:
            region, heads = (first, end), ["", f"### {topic}"]
    first, end = region or (0, n)
    last = max([i for i in range(first, end) if lines[i].strip()], default=first - 1)
    return last + 1, heads


def _block(args, today):
    block = [f"- {args.title}", f"  date: {today}"]
    for name in ("kind", "area", "state", "priority", "source", "note"):
        value = getattr(args, name)
        if value is not None:
            block += [f"  {name}: {piece}" for piece in (value.splitlines() or [""])]
    return block


def _compose(old, args, campaign, topic, now, path):
    """``old`` with the job put in, and its reading: ``(bytes, parsed)``, or ``(None, parsed)`` when the job is already open there."""
    text = old.decode("utf-8", "surrogateescape")
    lines = text.splitlines(keepends=True) if text.strip() else []
    before = B.parse(text.splitlines() if lines else [])
    here = [job for heading, job in B.jobs(before) if heading == campaign and job["topic"] == topic]
    if any(job["title"].strip() == args.title for job in here):
        return None, before
    if not lines:
        lines = ["# Backlog\n", f"갱신 {now:%Y-%m-%d %H:%M}\n"]
    for i, (part, _name) in enumerate(_shape(lines)):
        if part == "h2":
            break
        if part == "text" and B._stamp(lines[i]):
            lines[i] = lines[i].replace(B._stamp(lines[i])[1], f"{now:%Y-%m-%d %H:%M}", 1)
            break
    at, heads = _place(lines, campaign, topic)
    new = heads + _block(args, now.date().isoformat())
    eol = next((line[len(line.rstrip("\r\n")):] for line in reversed(lines[:at]) if line.endswith("\n")), "\n")
    # (after a last line with no line break, the break goes first: the old bytes stay a prefix of the new ones)
    piece = eol + eol.join(new) if lines[at - 1].splitlines(keepends=True) == lines[at - 1].splitlines() else "".join(line + eol for line in new)
    result = "".join(lines[:at]) + piece + "".join(lines[at:])
    after = B.parse(result.splitlines())
    landed = [job for heading, job in B.jobs(after) if heading == campaign and job["topic"] == topic]
    if len(landed) != len(here) + 1 or B.counts(after)["total"] != B.counts(before)["total"] + 1:
        raise SystemExit(f"backlog: the new job would not be read where it was put in {path} "
                         "(look at the heading names and code fences); nothing written")
    return result.encode("utf-8", "surrogateescape"), after


def _hold(lock):
    """Take the write lock, waiting at most ``LOCK_WAIT`` seconds (a lock whose holder ended is free at once)."""
    end = time.monotonic() + LOCK_WAIT
    while True:
        try:
            return fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if time.monotonic() >= end:
                raise SystemExit(f"backlog: another write holds {lock.name}; nothing written")
            time.sleep(0.1)


def _file_version(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise SystemExit(f"backlog: {path} is not a regular file; nothing written")
    return (stat.S_IMODE(info.st_mode), info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _read(path):
    version = _file_version(path)
    try:
        return (path.read_bytes(), version) if version is not None else (None, None)
    except FileNotFoundError:
        return None, None


def add(args):
    from artifact_entrance import MAX_BACKLOG_BYTES     # (the readers' limit: the panel and the entrance read this much of it)
    (root := _root()).mkdir(parents=True, exist_ok=True)
    path, backup, now = root / NAME, root / f".{NAME}.bak", datetime.datetime.now()
    campaign, topic = (args.campaign or "").strip() or "Unassigned", " ".join((args.topic or "").split()) or None
    place = f"{campaign} / {topic or 'No topic'}"
    backup_warning = ""
    with open(root / f".{NAME}.lock", "a") as lock:
        _hold(lock)
        for _try in range(TRIES):
            old, version = _read(path)
            result, parsed = _compose(old or b"", args, campaign, topic, now, path)
            if result is None:
                return f'"{args.title}" is already open in {path} under {place}; nothing added.', parsed
            mode = version[0] if version is not None else stat.S_IMODE(os.fstat(lock.fileno()).st_mode)
            staged = []
            try:
                if old is not None:
                    staged.append(_stage(backup, old, mode))
                staged.append(_stage(path, result, mode))
                if _read(path) != (old, version) or _file_version(path) != version:
                    continue
                # A hand edit can still land between this last check and the rename.
                os.replace(staged[-1], path)
                staged.pop()
                if staged:
                    backup_tmp = staged.pop()  # Keep the staged recovery copy if its rename fails.
                    try:
                        os.replace(backup_tmp, backup)
                    except OSError:
                        backup_warning = f" Warning: backup {backup} was not updated. Previous contents are in {backup_tmp}."
                break
            finally:
                for tmp in staged:
                    Path(tmp).unlink(missing_ok=True)
        else:
            raise SystemExit(f"backlog: {path} kept changing while this job was put in (is it being edited?); nothing written")
    said = f'Added "{args.title}" to {path}' if old is not None else f'Created {path} and added "{args.title}"'
    said += f" under {place}."
    if len(result) > MAX_BACKLOG_BYTES:
        said += f" The file is over the {MAX_BACKLOG_BYTES >> 20} MiB the panel reads, so jobs past it do not show there: close finished ones."
    return said + backup_warning, parsed


def _rank(value):
    if B._rank(value.strip()) is None:
        raise argparse.ArgumentTypeError(f"{value!r} is not read as an order (a whole number 1 to 999999, 1 first); nothing written")
    return str(int(value))


def main(argv=None):
    parser = argparse.ArgumentParser(prog="hearting run backlog", allow_abbrev=False, description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    put = sub.add_parser("add", allow_abbrev=False, help="add one job to <artifact root>/backlog.md",
                         epilog="example: hearting run backlog add 'Panel shows the wrong count'")
    put.add_argument("title", help=f"the job in one line of at most {TITLE_COLUMNS} columns")
    put.add_argument("--campaign", help="the campaign folder name (default: Unassigned)")
    put.add_argument("--topic", help="the result the person wants (default: no topic)")
    put.add_argument("--kind", choices=B.KINDS)
    put.add_argument("--area", help="the part of the repo it mainly lands in")
    put.add_argument("--state", choices=B.STATES)
    put.add_argument("--priority", type=_rank,
                     help="1 for work the person requested, 2 for defects that stop work, 3 for the rest. "
                          "Keep or raise any priority the person set.")
    for name, meaning in (("source", "where it came from, such as the person's words"), ("note", "what was seen, and what was said")):
        group = put.add_mutually_exclusive_group()
        group.add_argument(f"--{name}", help=meaning)
        group.add_argument(f"--{name}-file", metavar="PATH", help=f"the {name} text from a file ('-': standard input)")
    args = parser.parse_args(argv)
    for name in ("source", "note"):
        file = getattr(args, f"{name}_file")
        try:
            if file is not None:
                setattr(args, name, sys.stdin.read() if file == "-" else Path(file).read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError) as exc:
            raise SystemExit(f"backlog: cannot read --{name}-file: {exc}; nothing written")
    for name in ("title", "campaign", "topic", "area"):
        value = getattr(args, name)
        if value is not None and (len(value.splitlines()) != 1 or not value.strip()):
            parser.error(f"the {name} takes one non-empty line")
    args.title = args.title.strip()
    width = sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in args.title)
    if width > TITLE_COLUMNS:
        parser.error(f"the title is {width} columns; keep it to {TITLE_COLUMNS} and put the rest in --note")
    try:
        message, parsed = add(args)
    except OSError as exc:
        raise SystemExit(f"backlog: {exc}; nothing written")
    counts = B.counts(parsed)
    print(f"{message} Backlog: {counts['topics']} topics · {counts['total']} items.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
