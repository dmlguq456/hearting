#!/usr/bin/env python3
"""``hearting run backlog add TITLE [...]``: put one job off into ``<artifact root>/backlog.md`` (core/ARTIFACT_META.md ``backlog.md``).

The root is the one ``artifact-root.sh`` names (a linked worktree writes to its primary checkout's).  The job goes under its campaign
(``Unassigned`` without one) and topic (with the campaign's jobs that have none, without one), dated today; ``갱신`` is refreshed and every
other line keeps its bytes.  A missing file starts with the rule's head, and the same open title in the same place is not written twice.
The write holds ``.backlog.md.lock`` (waiting ``LOCK_WAIT`` at most), keeps the bytes it replaces in ``.backlog.md.bak`` (one copy) and
swaps the file whole, starting over from the file's new bytes when they changed after it read them (a hand edit is not lost).

A job the person's words started (artifact-path-contract U11a) is done when it is seen working where they met it, not when it is
installed: ``close`` keeps it in the file with an ``installed:`` line and shows those words, ``close --seen`` closes it at once, and the
next write after ``B.INSTALLED_DAYS`` moves the ones no one spoke of again.  ``add`` shows the installed jobs a new one may be, with what
was done; ``note --correction``, ``add`` under the same title and ``link`` to new work open that job again with it.
"""
import argparse
import datetime
import fcntl
import os
import re
import shlex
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


def _root(timeout=None):
    done = subprocess.run(["sh", str(HERE / "artifact-root.sh"), os.getcwd()], capture_output=True, text=True, timeout=timeout)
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
    for name in ("kind", "area", "state", "priority", "source", "note", "verify"):
        value = getattr(args, name)
        if value is not None:
            block += [f"  {name}: {piece}" for piece in (value.splitlines() or [""])]
    if args.route:
        block.append(_route_line(args.route))
    return block


ROUTE_ID = re.compile(r"rt-[0-9a-f]{8,64}")
_VERIFY_LINE = re.compile(r"  verify:\s*(.*?)\s*$")
_ROUTE_LINE = re.compile(r"  route:\s*(rt-[0-9a-f]{8,64})\b")
_CORRECTION_LINE = re.compile(r"  correction:\s*(.*?)\s*·\s*at\s+(\S+)\s*$")
_INSTALLED_LINE = re.compile(r"\s+installed:\s*(.*?)\s*$")


def _stamp_utc():
    return f"{datetime.datetime.now(datetime.timezone.utc):%Y-%m-%dT%H:%M:%SZ}"


def _route_line(route_id):
    return f"  route: {route_id} · linked {_stamp_utc()}"


def _found(pattern, block):
    return [found for found in (pattern.match(raw.rstrip("\r\n")) for raw in block[1:]) if found]


def _compose(text, args, campaign, topic, now, path):
    """``text`` with the job put in, or None when the job is already open there."""
    lines = text.splitlines(keepends=True) if text.strip() else []
    before = B.parse(text.splitlines() if lines else [])
    here = [job for heading, job in B.jobs(before) if heading == campaign and job["topic"] == topic]
    if any(job["title"].strip() == args.title for job in here):
        return None
    if not lines:
        lines = ["# Backlog\n", f"갱신 {now:%Y-%m-%d %H:%M}\n"]
    _refresh_stamp(lines, now)
    at, heads = _place(lines, campaign, topic)
    new = heads + _block(args, now.date().isoformat())
    eol = next((line[len(line.rstrip("\r\n")):] for line in reversed(lines[:at]) if line.endswith("\n")), "\n")
    # (after a last line with no line break, the break goes first: the old bytes stay a prefix of the new ones)
    piece = eol + eol.join(new) if lines[at - 1].splitlines(keepends=True) == lines[at - 1].splitlines() else "".join(line + eol for line in new)
    result = "".join(lines[:at]) + piece + "".join(lines[at:])
    after = B.parse(result.splitlines())
    landed = [job for heading, job in B.jobs(after) if heading == campaign and job["topic"] == topic]
    if len(landed) != len(here) + 1 or len(B.jobs(after)) != len(B.jobs(before)) + 1:
        raise SystemExit(f"backlog: the new job would not be read where it was put in {path} "
                         "(look at the heading names and code fences); nothing written")
    return result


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


def _write(change, closing=False):
    """Write what ``change(text, closed text, path, now)`` makes of the two files, and say it with the numbers left.  It gives ``(text or None for
    nothing to write, closed text, what to say, the titles it showed or touched)``; the other installed jobs whose days are over move with it.

    One lock, one ``.bak`` copy of each file and a whole-file swap; the closed file is read only when a job goes there and is replaced first,
    so a failed closed write leaves backlog.md untouched."""
    (root := _root()).mkdir(parents=True, exist_ok=True)
    path, closed_path, now, warning = root / NAME, root / CLOSED_NAME, datetime.datetime.now(), ""
    with open(root / f".{NAME}.lock", "a") as lock:
        _hold(lock)
        for _try in range(TRIES):
            old, version = _read(path)
            text = (old or b"").decode("utf-8", "surrogateescape")
            late = any(_overdue(text, now))
            try:
                cold, cversion = _read(closed_path) if closing or late else (None, None)
            except (OSError, SystemExit):
                if closing:
                    raise
                late, cold, cversion = False, None, None    # (a closed file that cannot take them holds no other write back)
            before = (cold or b"").decode("utf-8", "surrogateescape")
            result, closed, said, shown = change(text, before, path, now)
            if result is None:
                result = text
                break
            result, closed = _sweep(result, closed, now, shown) if late else (result, closed)
            mode = version[0] if version is not None else stat.S_IMODE(os.fstat(lock.fileno()).st_mode)
            closed_mode, staged = cversion[0] if cversion is not None else mode, []

            def stage(target, payload, bits):
                staged.append(_stage(target, payload, bits))
                return staged[-1], target
            try:
                copies = [stage(root / f".{name}.bak", was, bits) for name, was, bits, moved in
                          ((NAME, old, mode, True), (CLOSED_NAME, cold, closed_mode, closed != before)) if moved and was is not None]
                swaps = [stage(target, new.encode("utf-8", "surrogateescape"), bits) for target, new, bits, moved in
                         ((closed_path, closed, closed_mode, closed != before), (path, result, mode, True)) if moved]
                if _read(path) != (old, version) or _file_version(path) != version \
                        or (closing or late) and (_read(closed_path) != (cold, cversion) or _file_version(closed_path) != cversion):
                    continue
                # A hand edit can still land between this last check and the rename.
                for tmp, target in swaps:
                    os.replace(tmp, target)
                    staged.remove(tmp)
                for tmp, target in copies:  # Keep each staged recovery copy if its rename fails.
                    staged.remove(tmp)
                    try:
                        os.replace(tmp, target)
                    except OSError:
                        warning += f" Warning: backup {target} was not updated. Previous contents are in {tmp}."
                break
            finally:
                for tmp in staged:
                    Path(tmp).unlink(missing_ok=True)
        else:
            raise SystemExit(f"backlog: {path} kept changing while this job was put in (is it being edited?); nothing written")
    from artifact_entrance import MAX_BACKLOG_BYTES     # (the readers' limit: the panel and the entrance read this much of it)
    if len(result.encode("utf-8", "surrogateescape")) > MAX_BACKLOG_BYTES:
        warning = f" The file is over the {MAX_BACKLOG_BYTES >> 20} MiB the panel reads, so jobs past it do not show there: close finished ones." + warning
    first, _line, more = said.partition("\n")
    return f"{first}{warning} Backlog: {B.counted(B.parse(result.splitlines()))}." + (f"\n{more}" if more else "")


def _job(block):
    """What the reader makes of one job's lines."""
    return B.jobs(B.parse(["##", *"".join(block).splitlines()], memo=True))[0][1]


def _overdue(text, now, shown=()):
    """``(start, end)`` of the installed jobs whose days are over, but the ones just ``shown`` or touched."""
    lines = text.splitlines(keepends=True) if "installed:" in text else []
    for start, end in _job_blocks(lines):
        since = _job(lines[start:end])["installed"]
        if since and lines[start][2:].strip() not in shown and (now.date() - datetime.date.fromisoformat(since[0])).days >= B.INSTALLED_DAYS:
            yield start, end


def _sweep(text, closed, now, shown):
    """The two files with those jobs moved: no one spoke of them again."""
    while late := next(_overdue(text, now, shown), None):
        said = _notice_translator()("backlog.closed.unsaid", days=B.INSTALLED_DAYS)
        try:
            text, closed = _to_closed(text.splitlines(keepends=True), *late, closed, said, now)
        except SystemExit:
            break
    return text, closed


def add(args):
    campaign, topic = (args.campaign or "").strip() or "Unassigned", " ".join((args.topic or "").split()) or None

    def change(text, closed, path, now):
        if again := _same_job(text, args):
            result, closed, said, shown = _change_block(text, closed, again, path, now)
            return result, closed, f'"{args.title}" is already in {path}; no second job added. {said}', shown
        place = f"{campaign} / {topic or 'No topic'}"
        if (result := _compose(text, args, campaign, topic, now, path)) is None:
            return None, closed, f'"{args.title}" is already open in {path} under {place}; nothing added.', ()
        said = f'Added "{args.title}" to {path}' if path.exists() else f'Created {path} and added "{args.title}"'
        near = _installed_like(text, args, topic)
        return (result, closed, f"{said} under {place}.{_unregistered(path.parent, args.route)}{_again(near, args)}",
                [job["title"].strip() for job in near])
    return _write(change)


def _same_job(text, args):
    """The change that puts this ``add`` into the one job it repeats, or None: that exact title stands once, wherever it is written, and it is
    installed, or the request or that job names what counts as done.  Its ``--source`` is the person saying it again only where it names them
    and is not what the job began with (the same command run twice).  Its ``--note`` is a note, never the person's words."""
    lines = text.splitlines(keepends=True)
    same = [lines[start:end] for start, end in _job_blocks(lines) if lines[start][2:].strip() == args.title]
    if len(same) != 1 or not ((job := _job(same[0]))["installed"] or args.verify or args.route or _found(_VERIFY_LINE, same[0])):
        return None
    kept = [job["source"]] * (not job["installed"]) + [memo.group(1).strip() for raw in same[0][1:] if (memo := B._MEMO.match(raw.strip()))]
    source, note = (value if value and value.splitlines()[0].strip() not in kept else None for value in (args.source, args.note))
    return argparse.Namespace(command="link", title=args.title, exact=True, verify=args.verify, route=args.route,
                              correction=source if source and B.PERSON.search(source) else None, note=note and " ".join(note.split()))


def _pairs(text):
    """The pairs of letters in the words of ``text`` (a word of ASCII letters whole): what two titles are compared by."""
    return {pair for word in re.findall(r"[a-z0-9]{2,}|[^\W\d_a-z]{2,}", text.casefold())
            for pair in ([word] if word.isascii() else [word[i:i + 2] for i in range(len(word) - 1)])}


def _installed_like(text, args, topic):
    """At most three installed jobs this one may be again: those of its topic, then, where the person said it, the nearest titles.  Which one it
    is, if any, is the session's to judge: words alone do not tell (12-23: of eight known repeats the first job was among the three for five)."""
    mine, rows = _pairs(f"{args.title} {topic or ''}"), []
    for _heading, job in B.jobs(B.parse(text.splitlines(), memo=True)):
        theirs = _pairs(f"{job['title']} {job['topic'] or ''}")
        same = bool(topic) and B.area_key(job["topic"] or "") == B.area_key(topic)
        if job["installed"] and (same or B.PERSON.search(args.source or "") and mine & theirs):
            rows.append((not same, -len(mine & theirs) / (len(mine) + len(theirs) or 1), job["at"], job))
    return [row[-1] for row in sorted(rows, key=lambda row: row[:3])[:3]]


def _done_then(job):
    return f"installed {job['installed'][0]}: {job['installed'][1] or job['memo'] or '(nothing written)'}"


def _again(near, args):
    """Those jobs with what was done then, and how one opens again: with the person's words only where this ``add`` brought them."""
    if not near:
        return ""
    opens = "note '<that title>' '<their words>' --correction" if B.PERSON.search(args.source or "") else "state '<that title>' ready --note '<what was seen>'"
    return ("\nInstalled and not seen working yet. Is this the same thing again?"
            + "".join(f'\n  - "{job["title"].strip()}": {then if len(then := _done_then(job)) <= 300 else then[:299] + "…"}' for job in near)
            + f"\nIf so, open that one and fold this one: hearting run backlog {opens}"
            + f" && hearting run backlog close {shlex.quote(args.title)} --seen 'the same as <that title>'")


def _unregistered(root, route_id):
    if not route_id or (root / ".runtime" / "routes" / f"{route_id}.json").is_file():
        return ""
    return f" Route {route_id} is not registered under {root}; look at the id."


CLOSED_NAME = "backlog-closed.md"


def _eol_of(line, fallback="\n"):
    ending = line[len(line.rstrip("\r\n")):]
    return ending or fallback


def _job_blocks(lines):
    """``(start, end)`` ranges of jobs: a ``- `` line outside a fence below the first
    heading, through its indented lines (the counting rule in backlog_items)."""
    shape = _shape(lines)
    first = next((i for i, (part, _name) in enumerate(shape) if part in ("h2", "h3")), len(lines))
    blocks = []
    for i, raw in enumerate(lines):
        if i <= first or shape[i][0] != "text" or not raw.startswith("- "):
            continue
        end = i + 1
        while end < len(lines) and lines[end].startswith("  "):
            end += 1
        blocks.append((i, end))
    return blocks


def _find_one(lines, prefix, path, exact=False):
    """The one job block whose title starts with ``prefix`` (is ``prefix`` with ``exact``); nothing is written otherwise."""
    matches = [(start, end) for start, end in _job_blocks(lines)
               if (lines[start][2:].strip() == prefix if exact else lines[start][2:].rstrip("\r\n").startswith(prefix))]
    if len(matches) == 1:
        start, end = matches[0]
        return start, end, lines[start][2:].rstrip("\r\n").strip()
    if not matches:
        raise SystemExit(f'backlog: no job title starts with "{prefix}" in {path}; nothing written')
    shown = "\n".join(f"  - {lines[start][2:].rstrip(chr(13) + chr(10)).strip()}" for start, _end in matches)
    raise SystemExit(f'backlog: "{prefix}" matches {len(matches)} jobs in {path}; nothing written:\n{shown}')


def _headings_of(lines, start):
    """The ``##`` campaign and ``###`` topic lines above a job (stripped), or None each."""
    campaign = topic = None
    for k in range(start - 1, -1, -1):
        raw = lines[k].rstrip("\r\n")
        if topic is None and raw.startswith("### "):
            topic = raw.strip()
        if raw.startswith("## "):
            campaign = raw.strip()
            break
    return campaign, topic


def _note_line(block, text):
    """The next ``note``/``noteN`` line for a block (a bare ``note:`` counts as note 1)."""
    numbers = []
    for raw in block[1:]:
        matched = re.match(r"  note(\d*):", raw)
        if matched:
            numbers.append(int(matched.group(1) or 1))
    label = "note" if not numbers else f"note{max(numbers) + 1}"
    return f"  {label}: {text}"


def _put(block, new):
    """``block`` with the lines ``new`` at its end."""
    eol = _eol_of(block[-1])
    return block[:-1] + [block[-1].rstrip("\r\n") + eol] + [line + eol for line in new]


def _reopened(block):
    """``block`` open again: what was installed then stays in it as a note."""
    out = [raw for raw in block if not _INSTALLED_LINE.match(raw)]
    for then in _found(_INSTALLED_LINE, block):
        out = _put(out, [_note_line(out, f"installed {then.group(1)}")])
    return out


def _link_lines(block, args):
    """``block`` open again with what ``args`` adds: a criterion where there is none, the person's words again, the work that takes it on.

    Words said before keep one line with the new time (it has not held since), and so does a route linked again after another."""
    out, new = _reopened(block), []
    if args.verify and not _found(_VERIFY_LINE, block):
        new.append(f"  verify: {args.verify}")
    if args.note:
        new.append(_note_line(out, args.note))
    if words := " ".join((args.correction or "").split()):
        out = [raw for raw in out if not ((said := _CORRECTION_LINE.match(raw.rstrip("\r\n"))) and said.group(1) == words)]
        new.append(f"  correction: {words} · at {_stamp_utc()}")
    linked = [found.group(1) for found in _found(_ROUTE_LINE, block)]
    if args.route and linked[-1:] != [args.route]:
        out = [raw for raw in out if not ((found := _ROUTE_LINE.match(raw)) and found.group(1) == args.route)]
        new.append(_route_line(args.route))
    return _put(out, new) if new else out


def _refresh_stamp(lines, now):
    for i, (part, _name) in enumerate(_shape(lines)):
        if part == "h2":
            break
        if part == "text" and B._stamp(lines[i]):
            lines[i] = lines[i].replace(B._stamp(lines[i])[1], f"{now:%Y-%m-%d %H:%M}", 1)
            break


def _to_closed(lines, start, end, closed, said, now):
    """``(text, closed text)`` with the job at ``start`` moved to the end of the closed file under its headings and a ``closed:`` line."""
    block, title = lines[start:end], lines[start][2:].strip()
    campaign, topic = _headings_of(lines, start)
    lines = lines[:start] + lines[end:]
    heading = next((k for k in range(start - 1, -1, -1) if lines[k].strip() == topic), None) if topic else None
    if heading is not None:
        after = heading + 1
        while after < len(lines) and not lines[after].strip():
            after += 1
        if after >= len(lines) or not lines[after].startswith("- "):
            del lines[heading:after]
    closed_lines = closed.splitlines(keepends=True)
    last_campaign = last_topic = None
    for raw in closed_lines:
        stripped = raw.strip()
        if stripped.startswith("## "):
            last_campaign, last_topic = stripped, None
        elif stripped == "###" or stripped.startswith("### "):
            last_topic = stripped if stripped != "###" else None
    want_campaign, want_topic = campaign or "## Unassigned", topic or "###"
    additions = [""] if closed_lines else [want_campaign, "", want_topic, ""]
    if closed_lines and (last_campaign, last_topic) != (want_campaign, want_topic):
        additions = ([] if last_campaign == want_campaign else ["", want_campaign]) + ["", want_topic, ""]
    eol = _eol_of(closed_lines[-1]) if closed_lines else "\n"
    moved = _put(block, [f"  closed: {now.date()}" + (f" {said}" if said else "")])
    result = closed + ("" if not closed or closed.endswith("\n") else "\n") + "".join(line + eol for line in additions) + "".join(moved)
    if _titled(result, title) != _titled(closed, title) + 1:
        raise SystemExit(f"backlog: the closed job would not be read in {CLOSED_NAME}; nothing written")
    return "".join(lines), result


def _titled(text, title):
    return sum(job["title"].strip() == title for _heading, job in B.jobs(B.parse(text.splitlines())))


def _change_block(text, closed, args, path, now):
    """close / state / note / link on the one job the title names, as ``_write`` takes a change.

    Raises SystemExit (nothing written) when the title prefix does not match exactly one job, the job has no ``state:`` line to change, or the
    result would not be read back as intended.  Bytes outside the job (and the one ``갱신`` stamp) are unchanged."""
    lines = text.splitlines(keepends=True)
    start, end, title = _find_one(lines, args.title, path, exact=getattr(args, "exact", False))
    block, moves = lines[start:end], False
    said_in, job, args.fixed = block, _job(block), None
    if args.command == "close" and (args.seen or not job["said"] or not B.INSTALLED_DAYS):
        moves, said = True, f'Closed "{title}" from {path} into {path.parent / CLOSED_NAME}.'
    elif args.command == "close":
        ask = _ask(block, job, title)
        if job["installed"] and (args.text or job["installed"][1]) == job["installed"][1]:
            return None, closed, f'"{title}" already stands as installed {job["installed"][0]} in {path}; nothing written.{ask}', ()
        block = _reopened(block)
        block[0:1] = _put(block[:1], [f"  installed: {now.date()}" + (f" {args.text}" if args.text else "")])
        said = f'"{title}" stays in {path} as installed, for {B.INSTALLED_DAYS} days or until it is seen working.{ask}'
    elif args.command == "state":
        block = _reopened(block)
        at = next((i for i, raw in enumerate(block) if i and raw.strip().startswith("state:")), None)
        if at is not None:
            block[at] = f"  state: {args.state}" + _eol_of(block[at])
        elif job["installed"]:
            block[0:1] = _put(block[:1], [f"  state: {args.state}"])
        else:
            raise SystemExit(f'backlog: "{title}" has no state: line to change; nothing written')
        block = _put(block, [_note_line(block, args.note)]) if args.note else block
        said = f'Set "{title}" to state: {args.state} in {path}.'
    elif args.command == "link":
        new = _link_lines(block, args)
        if new == block:
            return None, closed, f'"{title}" already holds this; nothing written.', ()
        said = (f'Opened "{title}" again in {path}. Done before: {_done_then(job)}.' if job["installed"] else f'Updated "{title}" in {path}.') + _unregistered(path.parent, args.route)
        block = new
    else:  # note
        block, said = _put(block, [_note_line(block, args.note)]), f'Added a note to "{title}" in {path}.'
    if moves:
        result, closed = _to_closed(lines, start, end, closed, " · ".join(part for part in (args.text, args.seen and f"seen: {args.seen}") if part), now)
    else:
        result = "".join(lines[:start] + block + lines[end:])
    lines = result.splitlines(keepends=True)
    _refresh_stamp(lines, now)
    result = "".join(lines)
    before, after = (len(B.jobs(B.parse(value.splitlines()))) for value in (text, result))
    if after != before - moves or _titled(result, title) != 1 - moves:
        raise SystemExit("backlog: the job would not be read where it was kept; nothing written" if not moves
                         else "backlog: the job would not leave the open file cleanly; nothing written")
    if args.command == "close" and job["said"]:
        day, what = (str(now.date()), args.text) if args.text else job["installed"] or ("", "")
        args.fixed = {"title": title, "what": what, "day": day, "block": said_in} if what else None
    return result, closed, said, [title]


def _problems():
    """``(mem, fixed_problems)``: the memory store and its list of problems with what was fixed (memory-system D-119)."""
    sys.path.insert(0, str(HERE.parent / "tools" / "memory"))
    import fixed_problems
    import mem
    return mem, fixed_problems


def _fixed_before(args):
    """What was fixed before of the problem this new job tells of, by its title and the person's words quoted with it;
    '' for none and on any failure."""
    try:
        mem, problems = _problems()
        texts = [args.title, *problems.quotes(args.source, args.note)]
        return problems.notice(mem, [(text, problems.SAID) for text in texts])
    except (Exception, SystemExit):
        return ""


def _keep_fix(done):
    """Put the fix of a job just closed (``args.fixed``) under the problem it was of, and say so; '' for none and on any
    failure."""
    if not done:
        return ""
    try:
        mem, problems = _problems()
        block = [re.sub(r"^\s+\w+:\s?", "", raw.rstrip("\r\n")) for raw in done["block"][1:]]
        words = [*problems.quotes("\n".join(block)), *(said.group(1) for said in _found(_CORRECTION_LINE, done["block"]))]
        kept = problems.fixed(mem, title=done["title"], words=words, what=done["what"], day=done["day"])
        if kept:
            mem._exchange_after_command()
        return f'Added this fix to the problem "{kept["name"]}" ({kept["id"]}).\n' if kept else ""
    except (Exception, SystemExit):
        return ""


def _ask(block, job, title):
    """What the person said, what counts as done, and the command that closes the job once it is seen working there."""
    done = _found(_VERIFY_LINE, block)
    return (f"\nThe person said: {job['said']}" + (f"\nDone means: {done[-1].group(1)}" if done else "")
            + f"\nSeen working where they met it? hearting run backlog close {shlex.quote(title)} --seen '<what you saw, and where>'")


def _notice_translator():
    sys.path.insert(0, str(HERE.parent / "tools" / "i18n"))
    import ui_text
    return ui_text.translator()


def close_notices(refs, root=None, *, translator=None):
    """One line per open job whose last memo names one of ``refs``, or whose last ``route:`` line is one, with the command that
    closes it.  It only reads.

    ``refs`` maps what to look for to how the line says it."""
    path = Path(root if root is not None else _root(timeout=20)) / NAME
    if not path.is_file():
        return []
    t = translator or _notice_translator()
    body = path.read_bytes().decode("utf-8", "surrogateescape")
    lines = body.splitlines(keepends=True)
    out = []
    named = [("backlog.notice.named", title, ref) for title, ref in B.noting(body.splitlines(), refs)]
    linked = [("backlog.notice.linked", lines[start][2:].strip(), found[-1].group(1)) for start, end in _job_blocks(lines)
              if (found := _found(_ROUTE_LINE, lines[start:end])) and found[-1].group(1) in refs]
    for key, title, ref in named + [row for row in linked if row[1] not in {title for _key, title, _ref in named}]:
        said = t(key, title=title, ref=refs[ref])
        try:
            _find_one(lines, title, path)       # (the command is offered only where ``close`` finds this one job by it)
        except SystemExit:
            out.append(said + t("backlog.notice.ambiguous", path=path))
            continue
        out.append(said + t("backlog.notice.close", command=f"hearting run backlog close {shlex.quote(title)}"))
    return out


def pr_close_notices(pr):
    t = _notice_translator()
    return close_notices({f"#{pr}": t("backlog.notice.pr_ref", pr=pr)}, translator=t)


def route_close_notices(route):
    """``close_notices`` for a finished route: its id, and its source branch unless that is a default branch."""
    route_id, cwd = route["route_id"], route.get("cwd")
    t = _notice_translator()
    refs = {route_id: t("backlog.notice.route_ref", route=route_id)}
    if route.get("source_commit") not in (None, "", "unversioned") and cwd:
        branch = subprocess.run(["git", "-C", str(cwd), "symbolic-ref", "-q", "--short", "HEAD"],
                                capture_output=True, text=True, timeout=10).stdout.strip()
        if branch not in ("", "main", "master"):
            refs[branch] = t("backlog.notice.branch_ref", branch=branch)
    return close_notices(refs, root=route["artifact_root"], translator=t)


def _say(text):
    try:
        sys.stdout.write(text)
    except (OSError, ValueError):
        pass


def _rank(value):
    if B._rank(value.strip()) is None:
        raise argparse.ArgumentTypeError(f"{value!r} is not read as an order (a whole number 1 to 999999, 1 first); nothing written")
    return str(int(value))


def _route_id(value):
    if not ROUTE_ID.fullmatch(value.strip()):
        raise argparse.ArgumentTypeError(f"{value!r} is not a route id (rt-…); nothing written")
    return value.strip()


def main(argv=None):
    from command_names import CommandParser
    parser = CommandParser(prog="hearting run backlog", allow_abbrev=False, description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="show each open job's state and title")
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
    put.add_argument("--verify", help="what counts as done, for a correction the person asked for (the same title again joins that job)")
    put.add_argument("--route", type=_route_id, help="the registered work (rt-…) that carries the job")
    link = sub.add_parser("link", allow_abbrev=False, help="link one job to the registered work that carries it",
                          epilog="example: hearting run backlog link 'Panel shows the wrong count' rt-0123456789abcdef")
    link.add_argument("title", help="the job's exact title prefix (must match exactly one job)")
    link.add_argument("route", type=_route_id, help="the route id (rt-…)")
    link.add_argument("--verify", help="what counts as done, when the job has no verify: line yet")
    close = sub.add_parser("close", allow_abbrev=False, help="move one job from backlog.md to backlog-closed.md; one the person's words "
                           f"started stays {B.INSTALLED_DAYS} days as installed first, or until --seen",
                           epilog="example: hearting run backlog close 'Panel shows the wrong count' --text 'fixed by #1234'")
    close.add_argument("title", help="the job's exact title prefix (must match exactly one job)")
    group = close.add_mutually_exclusive_group()
    group.add_argument("--text", help="the closed: line's decision and evidence")
    group.add_argument("--text-file", metavar="PATH", help="the closed: text from a file ('-': standard input)")
    close.add_argument("--seen", help="what was seen working where the person met it (or their word to drop it): closes at once")
    state = sub.add_parser("state", allow_abbrev=False, help="change one job's state: line",
                           epilog="example: hearting run backlog state 'Panel shows the wrong count' ready --note 'next step written down'")
    state.add_argument("title", help="the job's exact title prefix (must match exactly one job)")
    state.add_argument("state", choices=B.STATES)
    group = state.add_mutually_exclusive_group()
    group.add_argument("--note", help="one note line to append with the change")
    group.add_argument("--note-file", metavar="PATH", help="the note text from a file ('-': standard input)")
    note = sub.add_parser("note", allow_abbrev=False, help="append one note line to one job",
                          epilog="example: hearting run backlog note 'Panel shows the wrong count' 'still seen on 12-13'")
    note.add_argument("title", help="the job's exact title prefix (must match exactly one job)")
    note.add_argument("text", nargs="?", help="the note text, one line (or --note-file)")
    note.add_argument("--note-file", metavar="PATH", help="the note text from a file ('-': standard input)")
    note.add_argument("--correction", dest="again", action="store_true", help="the person said this correction again: a stamped correction: line")
    args = parser.parse_args(argv)
    if args.command == "list":
        content, _ = _read(_root() / NAME)
        for _, job in B.jobs(B.parse((content or b"").decode().splitlines(), detail=False)):
            if job["state"] != "installed":
                print(f"{job['state'] or '—'}  {job['title']}")
        return 0
    if args.command in ("close", "state", "note", "link"):
        for name in ("text", "note"):
            file = getattr(args, f"{name}_file", None)
            try:
                if file is not None:
                    setattr(args, name, (sys.stdin.read() if file == "-" else Path(file).read_text(encoding="utf-8")).rstrip("\r\n"))
            except (OSError, UnicodeDecodeError) as exc:
                raise SystemExit(f"backlog: cannot read --{name}-file: {exc}; nothing written")
        if args.command == "note":
            if (args.text is None) == (args.note_file is None):
                parser.error("note takes exactly one of the text argument or --note-file")
            if args.text is not None:
                args.note = args.text
        if len(args.title.splitlines()) != 1 or not args.title.strip():
            parser.error("the title takes one non-empty line")
        args.title = args.title.strip()
        for name in ("text", "note", "verify", "seen"):
            value = getattr(args, name, None)
            if value is not None and (len(value.splitlines()) != 1 or not value.strip()):
                parser.error(f"the {name} takes one non-empty line")
        if args.command == "link":
            args.correction = args.note = None
        elif args.command == "note" and args.again:
            args.command, args.correction, args.verify, args.route, args.note = "link", args.note, None, None, None
        try:
            print(_write(lambda text, closed, path, now: _change_block(text, closed, args, path, now), closing=args.command == "close"))
        except OSError as exc:
            raise SystemExit(f"backlog: {exc}; nothing written")
        _say(_keep_fix(args.fixed))
        return 0
    for name in ("source", "note"):
        file = getattr(args, f"{name}_file")
        try:
            if file is not None:
                setattr(args, name, sys.stdin.read() if file == "-" else Path(file).read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError) as exc:
            raise SystemExit(f"backlog: cannot read --{name}-file: {exc}; nothing written")
    for name in ("title", "campaign", "topic", "area", "verify"):
        value = getattr(args, name)
        if value is not None and (len(value.splitlines()) != 1 or not value.strip()):
            parser.error(f"the {name} takes one non-empty line")
    args.title = args.title.strip()
    width = sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in args.title)
    if width > TITLE_COLUMNS:
        parser.error(f"the title is {width} columns; keep it to {TITLE_COLUMNS} and put the rest in --note")
    try:
        print(add(args))
    except OSError as exc:
        raise SystemExit(f"backlog: {exc}; nothing written")
    _say(_fixed_before(args))
    return 0


if __name__ == "__main__":
    sys.exit(main())
