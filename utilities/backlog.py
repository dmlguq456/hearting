#!/usr/bin/env python3
"""``hearting run backlog add TITLE [...]``: put one job off into ``<artifact root>/backlog.md`` (core/ARTIFACT_META.md ``backlog.md``).

The root is the one ``artifact-root.sh`` names (a linked worktree writes to its primary checkout's).  The job goes under its campaign
(``Unassigned`` without one) and topic (with the campaign's jobs that have none, without one), dated today; ``갱신`` is refreshed and every
other line keeps its bytes.  A missing file starts with the rule's head, and the same open title in the same place is not written twice.
The write holds ``.backlog.md.lock`` (waiting ``LOCK_WAIT`` at most), keeps the bytes it replaces in ``.backlog.md.bak`` (one copy) and
swaps the file whole, starting over from the file's new bytes when they changed after it read them (a hand edit is not lost).

A correction the person asked for (artifact-path-contract U11a) carries ``verify:`` (what counts as done), ``route:``
lines (the registered work, newest last) and stamped ``correction:`` lines (the person saying it again): ``add --verify
--route``, ``link TITLE ROUTE [--verify]``, ``note TITLE TEXT --correction``, and ``add`` with the same exact title again,
wherever it is written, joins its criterion, its ``--note`` (as a correction) and its work to the one open job.  Such a job
closes only when the last linked route itself completed (its own events in a completed producer cycle), after it was linked
and after the last correction; progress notes do not hold it.  ``evidence TITLE`` shows that.
"""
import argparse
import datetime
import fcntl
import os
import re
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
    for name in ("kind", "area", "state", "priority", "source", "note", "verify"):
        value = getattr(args, name, None)
        if value is not None:
            block += [f"  {name}: {piece}" for piece in (value.splitlines() or [""])]
    if getattr(args, "route", None):
        block.append(_route_line(args.route))
    return block


# A correction job (core/ARTIFACT_META.md `backlog.md`, artifact-path-contract U11a): a `verify:` line names
# what counts as done, `route:` lines the registered work that carries it (newest last), and `correction:`
# lines what the person said again, each stamped with when it was written.
ROUTE_ID = re.compile(r"rt-[0-9a-f]{8,64}")
_ROUTE_LINE = re.compile(r"^  route:\s*(rt-[0-9a-f]{8,64})\b(?:.*?·\s*linked\s+(\S+))?")
_VERIFY_LINE = re.compile(r"^  verify:")
_CORRECTION_LINE = re.compile(r"^  correction:\s*(.*?)\s*·\s*at\s+(\S+)\s*$")


def _utc_now():
    return datetime.datetime.now(datetime.timezone.utc)


def _stamp_utc(when=None):
    return f"{(when or _utc_now()):%Y-%m-%dT%H:%M:%SZ}"


def _route_line(route_id, when=None):
    return f"  route: {route_id} · linked {_stamp_utc(when)}"


def _correction_line(text, when=None):
    return f"  correction: {text} · at {_stamp_utc(when)}"


def _check_route(root, route_id):
    """A route id this artifact root registered, or SystemExit (nothing written)."""
    if not ROUTE_ID.fullmatch(route_id or ""):
        raise SystemExit(f"backlog: {route_id!r} is not a route id (rt-…); nothing written")
    if not (root / ".runtime" / "routes" / f"{route_id}.json").is_file():
        raise SystemExit(f"backlog: no route {route_id} is registered under {root}; nothing written")
    return route_id


def _parse_utc(value):
    try:
        moment = datetime.datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else None


def _cycle_document(root, record):
    """The sealed manifest of one producer cycle, or None when it cannot be read."""
    import json
    try:
        import artifact_producer_store as store
        path = store._record_cycle_manifest_path(root, record)
        value = json.loads(path.read_text(encoding="utf-8")) if path else None
    except Exception:
        return None
    return value if isinstance(value, dict) else None


def route_completion(root, record, route_id):
    """When ``route_id`` itself completed this cycle, or None.

    A cycle another route continues is closed again by that route (§45 D-127) while the record's
    ``completion.at`` keeps the first completion. So the route's own events decide: its
    ``cycle.completed`` (by provenance), else its ``route.terminal.recorded`` in a cycle now completed
    and never abandoned by it. Only when the manifest cannot be read does the record's
    ``completion.at`` stand, and only for the route that began the cycle."""
    document = _cycle_document(root, record)
    if document is None:
        completion = record.get("completion") if isinstance(record.get("completion"), dict) else {}
        return _parse_utc(completion.get("at")) if record.get("route_id") == route_id else None
    completed, terminal, abandoned = [], [], False
    for event in document.get("events") or ():
        if not isinstance(event, dict):
            continue
        by = (event.get("provenance") or {}).get("producer_route_id")
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        at = _parse_utc(event.get("recorded_at"))
        kind = event.get("event_type")
        if at is None:
            continue
        if kind == "cycle.completed" and by == route_id:
            completed.append(at)
        elif kind == "cycle.abandoned" and by == route_id:
            abandoned = True
        elif kind == "route.terminal.recorded" and route_id in (payload.get("route_id"), by):
            terminal.append(at)
    if completed:
        return max(completed)
    state = (document.get("cycle") or {}).get("state") if isinstance(document.get("cycle"), dict) else None
    if terminal and not abandoned and state == "completed":
        return max(terminal)
    return None


def route_evidence(root, route_id):
    """The completion of one registered route, read from its producer cycle.

    ``{"route", "cycle", "state", "cycle_state", "completed_at"}`` for the cycle that route writes
    (``artifact_producer_routes.route_cycle_for``: its own, or its verified lineage's), else the
    cycles it began; ``completed_at`` is that route's own completion (``route_completion``).
    ``None`` when there is no cycle. Only reads."""
    import json
    records = []
    try:
        import artifact_producer_routes as routes
        route = json.loads((root / ".runtime" / "routes" / f"{route_id}.json").read_text(encoding="utf-8"))
        found = routes.route_cycle_for(root, route)
        records = [found] if found else []
    except Exception:
        records = []
    if not records:
        try:
            import artifact_producer_store as store
            records = store.list_cycle_records(root, route_ids={route_id})
        except Exception:
            records = []
    best = None
    for record in records:
        if not isinstance(record, dict):
            continue
        row = {"route": route_id, "cycle": record.get("cycle_id"), "state": record.get("state"),
               "cycle_state": record.get("cycle_state"), "completed_at": None}
        if record.get("state") == "open":
            return row          # the work is still going on: nothing earlier stands for it
        if row["state"] == "sealed" and row["cycle_state"] == "completed":
            row["completed_at"] = route_completion(root, record, route_id)
        done = row["completed_at"] is not None
        if done and (best is None or best["completed_at"] is None or row["completed_at"] > best["completed_at"]):
            best = row
        elif best is None:
            best = row
    return best


def correction_evidence(root, block):
    """Whether a job may close, from its own lines and the linked work: ``(True, facts)`` or ``(False, reason)``.

    A job without a ``verify:`` line closes as before. One with it closes only when the last linked
    route itself completed, after it was linked and after the last ``correction:`` the person gave.
    Progress notes do not hold it. Apologies, promises, memory writes or consumption, answer
    receipts, tool calls and earlier completions are no evidence."""
    lines = [raw.rstrip("\r\n") for raw in block[1:]]
    if not any(_VERIFY_LINE.match(raw) for raw in lines):
        return True, None
    routes = [found for found in (_ROUTE_LINE.match(raw) for raw in lines) if found]
    if not routes:
        return False, ("it has a verify: line and no registered work is linked: "
                       "run `hearting run backlog link '<title>' <route id>` for the work that carries it")
    route_id = routes[-1].group(1)
    linked = _parse_utc(routes[-1].group(2)) if routes[-1].group(2) else None
    said = [_parse_utc(found.group(2)) for found in (_CORRECTION_LINE.match(raw) for raw in lines) if found]
    corrected = max((when for when in said if when), default=None)
    evidence = route_evidence(root, route_id)
    if evidence is None:
        return False, f"route {route_id} has no producer cycle, so no completion"
    if evidence["state"] == "open":
        return False, f"route {route_id} is still running (cycle {evidence['cycle']} open)"
    if not (evidence["state"] == "sealed" and evidence["cycle_state"] == "completed"):
        return False, (f"route {route_id} ended without a completion "
                       f"(cycle {evidence['cycle']} {evidence['cycle_state'] or evidence['state']})")
    if evidence["completed_at"] is None:
        return False, (f"route {route_id}'s own completion time could not be read from cycle {evidence['cycle']}: "
                       "link the work whose completion is recorded")
    if linked is None or evidence["completed_at"] < linked:
        return False, (f"route {route_id} completed before it was linked to this job: "
                       "an earlier completion is not evidence for it")
    if corrected is not None and evidence["completed_at"] <= corrected:
        return False, (f"route {route_id} completed {_stamp_utc(evidence['completed_at'])}, before the last correction "
                       f"({_stamp_utc(corrected)}): link the work that covers it and close once that completes")
    return True, evidence


def _evidence_words(evidence):
    return (f"completed by linked work {evidence['route']} (cycle {evidence['cycle']}, "
            f"{_stamp_utc(evidence['completed_at'])})")


class _Unchanged(Exception):
    """A block operation that would write nothing new (a route already linked)."""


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
    if getattr(args, "route", None):
        _check_route(root, args.route)
    with open(root / f".{NAME}.lock", "a") as lock:
        _hold(lock)
        for _try in range(TRIES):
            old, version = _read(path)
            text = (old or b"").decode("utf-8", "surrogateescape")
            same = [job for _heading, job in B.jobs(B.parse(text.splitlines()))
                    if job["title"].strip() == args.title]
            correction = bool(getattr(args, "route", None) or getattr(args, "verify", None)) or any(
                value.startswith("verify:") for job in same for _name, value in job["lines"])
            if same and correction:
                # The same correction again, wherever it is written: one open job takes it.
                if len(same) > 1:
                    raise SystemExit(f'backlog: "{args.title}" is open {len(same)} times in {path}; '
                                     "say which one by hand (nothing written)")
                result, parsed = None, None
                break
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
    if result is None:
        relink = argparse.Namespace(command="link", title=args.title, route=args.route, verify=args.verify,
                                    correction=args.note, exact=True, text=None)
        said, parsed = _block_op(relink)
        return f'"{args.title}" is already open in {path}; nothing added. ' + said, parsed
    said = f'Added "{args.title}" to {path}' if old is not None else f'Created {path} and added "{args.title}"'
    said += f" under {place}."
    if len(result) > MAX_BACKLOG_BYTES:
        said += f" The file is over the {MAX_BACKLOG_BYTES >> 20} MiB the panel reads, so jobs past it do not show there: close finished ones."
    return said + backup_warning, parsed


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
               if (lines[start][2:].rstrip("\r\n").strip() == prefix if exact
                   else lines[start][2:].rstrip("\r\n").startswith(prefix))]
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


def _note_line(block, text, eol):
    """The next ``note``/``noteN`` line for a block (a bare ``note:`` counts as note 1)."""
    numbers = []
    for raw in block[1:]:
        matched = re.match(r"  note(\d*):", raw)
        if matched:
            numbers.append(int(matched.group(1) or 1))
    label = "note" if not numbers else f"note{max(numbers) + 1}"
    return f"  {label}: {text}{eol}"


def _refresh_stamp(lines, now):
    for i, (part, _name) in enumerate(_shape(lines)):
        if part == "h2":
            break
        if part == "text" and B._stamp(lines[i]):
            lines[i] = lines[i].replace(B._stamp(lines[i])[1], f"{now:%Y-%m-%d %H:%M}", 1)
            break


def _compose_block(old, cold, args, today, now, path, closed_path):
    """``old`` (and ``cold`` for a close) with one job-block operation applied.

    Returns ``(backlog bytes, closed bytes or None, parsed after, full title)``.
    Raises SystemExit (nothing written) when the title prefix does not match
    exactly one job, the job has no ``state:`` line to change, or the result
    would not be read back as intended. Bytes outside the job block (and the
    one ``갱신`` stamp) are unchanged.
    """
    text = old.decode("utf-8", "surrogateescape")
    lines = text.splitlines(keepends=True)
    start, end, title = _find_one(lines, args.title, path, exact=getattr(args, "exact", False))
    block = lines[start:end]
    closed_bytes = None
    if args.command == "close":
        eol = _eol_of(block[-1]) if block else "\n"
        allowed, evidence = correction_evidence(path.parent, block)
        if not allowed:
            raise SystemExit(f'backlog: "{title}" stays open: {evidence}; nothing written')
        words = " ".join(part for part in (_evidence_words(evidence) if evidence else "", args.text or "") if part)
        closed_line = f"  closed: {today}" + (f" {words}" if words else "") + eol
        campaign, topic = _headings_of(lines, start)
        new_lines = lines[:start] + lines[end:]
        if topic:
            heading = next((k for k in range(min(start, len(new_lines)) - 1, -1, -1)
                            if new_lines[k].rstrip("\r\n").strip() == topic), None)
            if heading is not None:
                after = heading + 1
                while after < len(new_lines) and not new_lines[after].strip():
                    after += 1
                if after >= len(new_lines) or not new_lines[after].startswith("- "):
                    del new_lines[heading:after]
        lines = new_lines
        closed_text = cold.decode("utf-8", "surrogateescape") if cold else ""
        closed_lines = closed_text.splitlines(keepends=True)
        ceol = _eol_of(closed_lines[-1]) if closed_lines else "\n"
        last_campaign = last_topic = None
        for raw in closed_lines:
            stripped = raw.strip()
            if stripped.startswith("## "):
                last_campaign, last_topic = stripped, None
            elif stripped == "###":
                last_topic = None
            elif stripped.startswith("### "):
                last_topic = stripped
        want_campaign = campaign or "## Unassigned"
        want_topic = topic or "###"
        additions = []
        if closed_lines:
            if last_campaign != want_campaign:
                additions += ["", want_campaign]
                last_topic = None
            if want_topic != last_topic:
                additions += ["", want_topic]
            additions += [""]
        else:
            additions += [want_campaign, "", want_topic, ""]
        piece = "".join(line + ceol for line in additions)
        moved = "".join(block)
        if moved and not moved.endswith("\n"):
            moved += ceol
        piece += moved + closed_line
        closed_bytes = (cold or b"") + (b"\n" if cold and not cold.endswith(b"\n") else b"") \
            + piece.encode("utf-8", "surrogateescape")
        closed_after = B.parse(closed_bytes.decode("utf-8", "surrogateescape").splitlines())
        landed = [job for _heading, job in B.jobs(closed_after) if job["title"].strip() == title]
        if len(landed) != 1:
            raise SystemExit(f"backlog: the closed job would not be read in {closed_path}; nothing written")
    elif args.command == "state":
        at = next((i for i in range(start + 1, end) if lines[i].rstrip("\r\n").strip().startswith("state:")), None)
        if at is None:
            raise SystemExit(f'backlog: "{title}" has no state: line to change; nothing written')
        eol = _eol_of(lines[at])
        lines[at] = f"  state: {args.state}" + eol
        if args.note:
            lines.insert(end, _note_line(block, args.note, eol))
    elif args.command == "link":
        eol = _eol_of(block[-1]) if block else "\n"
        linked = [found.group(1) for found in (_ROUTE_LINE.match(raw.rstrip("\r\n")) for raw in block[1:]) if found]
        has_verify = any(_VERIFY_LINE.match(raw.rstrip("\r\n")) for raw in block[1:])
        added = []
        if getattr(args, "verify", None) and not has_verify:
            added.append(f"  verify: {args.verify}" + eol)
        said = {found.group(1) for found in (_CORRECTION_LINE.match(raw.rstrip("\r\n")) for raw in block[1:]) if found}
        if getattr(args, "correction", None) and args.correction.strip() not in said:
            added.append(_correction_line(args.correction.strip()) + eol)
        if args.route and args.route not in linked:
            added.append(_route_line(args.route) + eol)
        if not added:
            kept = [f"already linked to {args.route}" if args.route else "",
                    "its verify: line is kept" if getattr(args, "verify", None) and has_verify else "",
                    "already holds that correction" if getattr(args, "correction", None) else ""]
            raise _Unchanged(f'"{title}" ' + " and ".join(part for part in kept if part) + "; nothing written.")
        lines[end:end] = added
    else:  # note
        eol = _eol_of(block[-1]) if block else "\n"
        line = (_correction_line(args.note) + eol) if getattr(args, "as_correction", False) \
            else _note_line(block, args.note, eol)
        lines.insert(end, line)
    _refresh_stamp(lines, now)
    result = "".join(lines).encode("utf-8", "surrogateescape")
    after = B.parse(result.decode("utf-8", "surrogateescape").splitlines())
    totals = B.counts(after)["total"]
    before_total = B.counts(B.parse(text.splitlines()))["total"]
    here = B.jobs(after)
    if args.command == "close":
        if totals != before_total - 1 or [job for _h, job in here if job["title"].strip() == title]:
            raise SystemExit("backlog: the job would not leave the open file cleanly; nothing written")
    elif totals != before_total or len([job for _h, job in here if job["title"].strip() == title]) != 1:
        raise SystemExit("backlog: the job would not be read where it was kept; nothing written")
    return result, closed_bytes, after, title


def _block_op(args):
    """close / state / note under the same lock, .bak copies and whole-file swap as ``add``:
    the closed file is replaced first, so a failed closed write leaves backlog.md untouched."""
    (root := _root()).mkdir(parents=True, exist_ok=True)
    path, closed_path = root / NAME, root / CLOSED_NAME
    backup, closed_backup = root / f".{NAME}.bak", root / f".{CLOSED_NAME}.bak"
    now = datetime.datetime.now()
    warning = ""
    if args.command == "link" and args.route:
        _check_route(root, args.route)
    with open(root / f".{NAME}.lock", "a") as lock:
        _hold(lock)
        for _try in range(TRIES):
            old, version = _read(path)
            cold, cversion = _read(closed_path)
            try:
                result, closed_result, parsed, title = _compose_block(
                    old or b"", cold, args, now.date().isoformat(), now, path, closed_path)
            except _Unchanged as same:
                return str(same), B.parse((old or b"").decode("utf-8", "surrogateescape").splitlines())
            mode = version[0] if version is not None else stat.S_IMODE(os.fstat(lock.fileno()).st_mode)
            closed_mode = cversion[0] if cversion is not None else mode
            staged = []
            backups = []
            try:
                if old is not None:
                    tmp = _stage(backup, old, mode)
                    staged.append(tmp)
                    backups.append((tmp, backup))
                if cold is not None:
                    tmp = _stage(closed_backup, cold, closed_mode)
                    staged.append(tmp)
                    backups.append((tmp, closed_backup))
                closed_tmp = None
                if closed_result is not None:
                    closed_tmp = _stage(closed_path, closed_result, closed_mode)
                    staged.append(closed_tmp)
                back_tmp = _stage(path, result, mode)
                staged.append(back_tmp)
                if _read(path) != (old, version) or _file_version(path) != version \
                        or _read(closed_path) != (cold, cversion) or _file_version(closed_path) != cversion:
                    continue
                if closed_tmp is not None:
                    os.replace(closed_tmp, closed_path)
                    staged.remove(closed_tmp)
                os.replace(back_tmp, path)
                staged.remove(back_tmp)
                for tmp, dest in backups:  # Keep each staged recovery copy if its rename fails.
                    staged.remove(tmp)
                    try:
                        os.replace(tmp, dest)
                    except OSError:
                        warning += f" Warning: backup {dest} was not updated. Previous contents are in {tmp}."
                break
            finally:
                for tmp in staged:
                    Path(tmp).unlink(missing_ok=True)
        else:
            raise SystemExit(f"backlog: {path} kept changing while this job was put in (is it being edited?); nothing written")
    if args.command == "close":
        said = f'Closed "{title}" from {path} into {closed_path}.'
    elif args.command == "state":
        said = f'Set "{title}" to state: {args.state} in {path}.'
    elif args.command == "link":
        said = f'Updated "{title}" in {path} (verify:, correction:, route: as given).'
    elif getattr(args, "as_correction", False):
        said = f'Added a correction to "{title}" in {path}.'
    else:
        said = f'Added a note to "{title}" in {path}.'
    return said + warning, parsed


def evidence(args):
    """``evidence TITLE``: the job's linked work and whether it may close now. Reads only."""
    root = _root()
    path = root / NAME
    old, _version = _read(path)
    lines = (old or b"").decode("utf-8", "surrogateescape").splitlines(keepends=True)
    start, end, title = _find_one(lines, args.title, path)
    block = lines[start:end]
    out = [f"job: {title}"]
    verify = [raw.strip()[len("verify:"):].strip() for raw in block[1:] if _VERIFY_LINE.match(raw.rstrip("\r\n"))]
    out += [f"verify: {text}" for text in verify] or ["verify: (none: closes as any job)"]
    for raw in block[1:]:
        found = _ROUTE_LINE.match(raw.rstrip("\r\n"))
        if not found:
            continue
        row = route_evidence(root, found.group(1))
        state = ("no producer cycle" if row is None else
                 f"cycle {row['cycle']} {row['state']}/{row['cycle_state'] or '-'}"
                 + (f" completed {row['completed_at']:%Y-%m-%dT%H:%M:%SZ}" if row.get("completed_at") else ""))
        out.append(f"route: {found.group(1)} (linked {found.group(2) or 'unknown'}) — {state}")
    for raw in block[1:]:
        said = _CORRECTION_LINE.match(raw.rstrip("\r\n"))
        if said:
            out.append(f"correction at {said.group(2)}: {said.group(1)}")
    allowed, detail = correction_evidence(root, block)
    out.append("close: allowed" + (f" ({_evidence_words(detail)})" if detail else "") if allowed
               else f"close: refused — {detail}")
    print("\n".join(out))
    return 0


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
    put.add_argument("--verify", help="what counts as done for a correction the person asked for; the job then closes "
                                      "only on the verified completion of its linked work")
    put.add_argument("--route", help="the registered work (rt-…) that carries the job; the same title again links it")
    link = sub.add_parser("link", allow_abbrev=False, help="link one job to the registered work that carries it",
                          epilog="example: hearting run backlog link 'Panel shows the wrong count' rt-0123456789abcdef")
    link.add_argument("title", help="the job's exact title prefix (must match exactly one job)")
    link.add_argument("route", help="the route id (rt-…) registered under this artifact root")
    link.add_argument("--verify", help="what counts as done, when the job has no verify: line yet")
    show = sub.add_parser("evidence", allow_abbrev=False, help="show one job's linked work and whether it may close (reads only)")
    show.add_argument("title", help="the job's exact title prefix (must match exactly one job)")
    close = sub.add_parser("close", allow_abbrev=False, help="move one job from backlog.md to backlog-closed.md",
                           epilog="example: hearting run backlog close 'Panel shows the wrong count' --text 'fixed by #1234'")
    close.add_argument("title", help="the job's exact title prefix (must match exactly one job)")
    group = close.add_mutually_exclusive_group()
    group.add_argument("--text", help="the closed: line's decision and evidence")
    group.add_argument("--text-file", metavar="PATH", help="the closed: text from a file ('-': standard input)")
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
    note.add_argument("--correction", dest="as_correction", action="store_true",
                      help="the person said this correction again: a stamped correction: line the job's "
                           "linked work must complete after")
    args = parser.parse_args(argv)
    if args.command == "evidence":
        return evidence(args)
    if args.command == "link":
        if args.verify is not None and (len(args.verify.splitlines()) != 1 or not args.verify.strip()):
            parser.error("the verify takes one non-empty line")
        args.title, args.text, args.note, args.correction = args.title.strip(), None, None, None
        message, parsed = _block_op(args)
        counts = B.counts(parsed)
        print(f"{message} Backlog: {counts['topics']} topics · {counts['total']} items.")
        return 0
    if args.command in ("close", "state", "note"):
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
        for name in ("text", "note"):
            value = getattr(args, name, None)
            if value is not None and (len(value.splitlines()) != 1 or not value.strip()):
                parser.error(f"the {name} takes one non-empty line")
        try:
            message, parsed = _block_op(args)
        except OSError as exc:
            raise SystemExit(f"backlog: {exc}; nothing written")
        counts = B.counts(parsed)
        print(f"{message} Backlog: {counts['topics']} topics · {counts['total']} items.")
        return 0
    for name in ("source", "note"):
        file = getattr(args, f"{name}_file")
        try:
            if file is not None:
                setattr(args, name, sys.stdin.read() if file == "-" else Path(file).read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError) as exc:
            raise SystemExit(f"backlog: cannot read --{name}-file: {exc}; nothing written")
    for name in ("title", "campaign", "topic", "area", "verify", "route"):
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
