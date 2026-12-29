"""The one reading of ``<artifact root>/backlog.md``: its jobs and their optional lines (core/ARTIFACT_META.md ``backlog.md``).

The panel's BACKLOG part, its board (the popup) and the artifact entrance read the document through this module and no
other way, so the three count the same jobs and see the same kind, state, area, date and priority.  It reads lines it is given:
it opens no file, writes nothing, warns of nothing and refuses nothing.  A value that is wrong leaves that one cell
undecided (kind ``None``: drawn ``TBD``; state, area or date ``None``: drawn ``—`` or ``No area``; priority ``None``: the panel puts
the job after the ranked ones, the newest first); the document still opens.

``parse(lines, detail=True)`` is ``{"title", "updated", "updated_text", "groups"}``: ``groups`` is ``[{"line", "heading", "topics", "jobs"}]``
in the document's order (``line`` the heading line, its blanks cut; ``heading`` the text after ``##``; ``topics`` the topic names that hold at least
one job, in the order their first job stands), and a job is::

    {"title": <the raw text after "- ">, "kind": "fix"|"task"|"note"|None, "state": "discuss"|"ready"|"waiting"|"installed"|None,
     "topic": <its topic's name>|None,
     "area": <the area's name>|None, "area_key": <its folded name>|None, "date": "YYYY-MM-DD"|None,
     "priority": <a positive whole number>|None,
     "said": <the person's words it came from, '' for none>, "installed": (<YYYY-MM-DD>, <what was done>)|None,
     "source": <first source: value>, "note": <first note: value>, "lines": [(name, value)], "has_detail": bool, "at": <order>}

``topic`` (11-29) is the nearest topic line above the job in its campaign — ``###`` after at most three spaces, then a blank or the end of the
line, its ends and closing ``#``s cut and its runs of blanks folded to one; ``####`` is no topic, a ``###`` before the first ``##`` is none, an
empty ``###`` names ``No topic`` — and ``None`` for a job with none above it (a campaign with no ``###``, or a ``- `` above the first one).  A
topic line closes no job: only a ``##`` heading, a fence or another line at the left edge does.  ``priority`` (11-26, panel B) is the order the
person gave (1 first); a session writes it only where the person said the order.
``lines`` (kept only with ``detail``) are the job's indented lines in order, ``name`` the lower-case line name
(``kind``, ``area``, ``state``, ``date``, ``source``, ``note``) or ``None`` for a line of other text (a ``priority:`` line is one: it stands as written).
A job the person's words started is closed when it is seen working where they met it (12-23).  Its words (``said``) are the last ``correction:``,
else a first ``source:`` that names the person; one ``installed: YYYY-MM-DD <what was done>`` line (the last one counts) keeps it in the open file
until then, and its state reads ``installed``.
``counts(parsed)`` is the number of jobs left of each kind and state and in all, the number of topics (a topic holding at least one job left; the
same name under another campaign is another topic), the number of jobs left with no topic, and apart from them all the ``installed`` ones.
``noting(lines, refs)`` is the open jobs whose last memo line (``note:`` or ``noteN:``) names one of ``refs``.
"""
import datetime
import re

KINDS = ("fix", "task", "note")
STATES = ("discuss", "ready", "waiting")
# The kind values read: the three, and the earlier `improve`, read as `task` (11-26, scheme A: what can be used and is to be made
# better is a task like any other).  Any other value is no kind.
KIND_VALUES = {"fix": "fix", "task": "task", "note": "note", "improve": "task"}
DETAIL_LINES = 12          # indented lines kept under one job
# What becomes of a job installed and not yet seen working is set here alone (12-23, the person is being asked): the days it stays (0: `close`
# closes it at once, as any other) and whether it is counted apart from what is left (False: with it, by the state it is written with).
INSTALLED_DAYS, INSTALLED_APART = 8, True
PERSON = re.compile(r"사용자|\b(?:the person|user)\b", re.IGNORECASE)
_INSTALLED = re.compile(r"^installed:\s*([0-9-]{10})(?:\s+(.*))?$")
_AGAIN = re.compile(r"^correction:\s*(.*?)(?:\s*·\s*at\s+\S+)?$")
_NAMED = re.compile(r"^(kind|area|state|date|priority|source|note):(.*)$", re.IGNORECASE)
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_HEADING = re.compile(r"^ {0,3}##(?:[ \t]|$)")
_TOPIC = re.compile(r"^ {0,3}###(?:[ \t]|$)")
_TITLE = re.compile(r"^#[ \t]+(.*?)[ \t]*#*[ \t]*$")
_UPDATED = re.compile(r"^갱신 ([0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2})$")
_DAY = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
_RANK = re.compile(r"^[0-9]{1,6}$")
_MEMO = re.compile(r"^note[0-9]*:(.*)$", re.IGNORECASE)


def area_key(value):
    """The area's folded name: case folded, runs of blanks one blank, the ends cut ('' for none)."""
    return " ".join(str(value).split()).casefold()


def _stamp(line):
    found = _UPDATED.match(line.strip())
    if not found:
        return None
    try:
        when = datetime.datetime.strptime(found.group(1), "%Y-%m-%d %H:%M")
    except ValueError:
        return None
    return (when.year, when.month, when.day, when.hour, when.minute), found.group(1)


def _day(value):
    if not _DAY.match(value):
        return None
    try:
        datetime.date.fromisoformat(value)
    except ValueError:
        return None
    return value


def _rank(value):
    """A ``priority:`` value: a positive whole number of digits alone (``1``, ``12``), else None."""
    return int(value) if _RANK.match(value) and int(value) > 0 else None


def _one(values):
    """The one value a job's lines of a name gave, or None (none, or two different ones)."""
    return next(iter(values)) if len(values) == 1 else None


def _topic_name(line):
    """A topic line's name: its ends cut, its closing ``#``s cut, its runs of blanks one blank ('' for an empty ``###``)."""
    return " ".join(line.strip()[3:].strip().rstrip("#").split())


def parse(lines, detail=True, memo=False):
    """The document's title, ``갱신`` time and jobs by the counting rule (core/ARTIFACT_META.md ``backlog.md``).

    With ``memo`` a job also carries ``memo``, the text of its last ``note:``/``noteN:`` line ('' for none)."""
    title, updated, updated_text, groups = "", None, "", []
    group, job, topic, fence, seen = None, None, None, None, {}
    count = 0

    def close():
        if job is None:
            return
        values = job.pop("_values")
        kinds = {KIND_VALUES.get(value, "?") for value in values["kind"]}
        job["kind"] = _one(kinds) if _one(kinds) in KINDS else None
        states = values["state"]
        job["state"] = _one(states) if _one(states) in STATES else None
        dates = {_day(value) for value in values["date"]}
        job["date"] = _one(dates)
        job["priority"] = _one({_rank(value) for value in values["priority"]})
        areas = {area_key(value): " ".join(value.split()) for value in values["area"]}
        key = _one(set(areas))
        if key:
            # (the first name a folded area was written with is the name its group goes by in the whole document)
            job["area"], job["area_key"] = seen.setdefault(key, areas[key]), key
        job["said"] = job["said"] or (job["source"] if PERSON.search(job["source"]) else "")
        if job["installed"] and INSTALLED_APART:
            job["state"] = "installed"
    for raw in lines:
        raw = str(raw)
        opened = _FENCE.match(raw)
        if fence:
            if opened and opened.group(1)[0] == fence[0] and len(opened.group(1)) >= fence[1] and not raw.strip().strip(fence[0]):
                fence = None
            continue
        if opened:
            fence = (opened.group(1)[0], len(opened.group(1)))
            close()
            job = None
            continue
        if _HEADING.match(raw):
            close()
            job = None
            topic = None
            group = {"line": raw.strip(), "heading": raw.strip()[2:].strip().rstrip("#").strip(), "topics": [], "jobs": []}
            groups.append(group)
            continue
        if _TOPIC.match(raw):
            # (a topic line closes the job above it, and names the jobs under it; before the first `##` it is no topic)
            close()
            job = None
            if group is not None:
                topic = _topic_name(raw) or None
            continue
        if group is None and updated is None:
            found = _stamp(raw)
            if found:
                updated, updated_text = found
        stripped = raw.strip()
        if not stripped:
            continue
        if raw[:1] in (" ", "\t"):
            if job is not None:
                job["has_detail"] = True
                named = _NAMED.match(stripped)
                name, value = (named.group(1).lower(), named.group(2).strip()) if named else (None, stripped)
                if name in ("kind", "state"):
                    job["_values"][name].add(value.lower())
                elif name in ("area", "date", "priority"):
                    job["_values"][name].add(value)
                elif name in ("source", "note") and not job[name]:
                    job[name] = value
                elif (found := _INSTALLED.match(stripped)) and _day(found.group(1)):
                    job["installed"] = (found.group(1), found.group(2) or "")
                elif found := _AGAIN.match(stripped):
                    job["said"] = found.group(1)
                if memo and (noted := _MEMO.match(stripped)):
                    job["memo"] = noted.group(1).strip()
                if detail and len(job["lines"]) < 4 * DETAIL_LINES:
                    # (a `priority:` line stays a line of text, as written: the board shows it as it did before it was read, and neither sorts by it nor changes it)
                    job["lines"].append((None, stripped) if name == "priority" else (name, value))
            continue
        close()
        job = None
        if group is None:
            found = _TITLE.match(stripped)
            if found and not title:
                title = found.group(1)
            continue
        if raw.startswith("- "):
            job = {"title": raw[2:], "kind": None, "state": None, "topic": topic, "area": None, "area_key": None, "date": None, "priority": None,
                   "said": "", "installed": None, "source": "", "note": "", "lines": [], "has_detail": False, "at": count,
                   "_values": {"kind": set(), "state": set(), "area": set(), "date": set(), "priority": set()}}
            if memo:
                job["memo"] = ""
            count += 1
            if topic and topic not in group["topics"]:
                group["topics"].append(topic)
            group["jobs"].append(job)
    close()
    return {"title": title, "updated": updated, "updated_text": updated_text, "groups": groups}


def jobs(parsed):
    """Every job in the document's order, with the heading of its group: ``[(heading, job)]``."""
    return [(group["heading"], job) for group in parsed["groups"] for job in group["jobs"]]


def counts(parsed):
    """``{fix, task, note, tbd, discuss, ready, waiting, total, topics, no_topic, installed}``: the jobs left of each kind (``tbd``: no kind) and
    state, all of them, the topics holding at least one (the same name under another campaign is another topic), the ones with no topic, and
    beside them the jobs ``installed`` and not yet seen working.  Every place that shows a number reads it here."""
    out = {name: 0 for name in KINDS + ("tbd",) + STATES + ("total", "topics", "no_topic", "installed")}
    left = [(heading, job) for heading, job in jobs(parsed) if job["state"] != "installed"]
    out["installed"] = len(jobs(parsed)) - len(left)
    out["topics"] = len({(heading, job["topic"]) for heading, job in left if job["topic"]})
    for _heading, job in left:
        out[job["kind"] or "tbd"] += 1
        if job["state"]:
            out[job["state"]] += 1
        if not job["topic"]:
            out["no_topic"] += 1
        out["total"] += 1
    return out


def counted(parsed):
    """The numbers as the commands say them: ``39 topics · 128 items``, then the installed ones where there are any."""
    n = counts(parsed)
    return f"{n['topics']} topics · {n['total']} items" + (f" · {n['installed']} installed, not seen working yet" if n["installed"] else "")


def _names(ref):
    """The pattern that finds ``ref`` written whole: ``#12`` is not ``#123``, a branch or route id is not part of a longer one.
    Only ASCII ends a name, so a Korean particle may follow it."""
    if ref.startswith("#"):
        return re.compile(re.escape(ref) + r"(?![0-9])")
    return re.compile(r"(?<![A-Za-z0-9_.-])" + re.escape(ref) + r"(?![A-Za-z0-9_/-]|\.[A-Za-z0-9_])")


def noting(lines, refs):
    """The jobs of an open backlog whose last memo line names one of ``refs`` (``#<PR>``, ``rt-<id>``, a branch name):
    ``[(title, ref)]`` in the document's order, each job once with the first of ``refs`` it names."""
    patterns = [(ref, _names(ref)) for ref in refs if ref]
    found = []
    for _heading, job in jobs(parse(lines, detail=False, memo=True)):
        ref = next((ref for ref, pattern in patterns if pattern.search(job["memo"])), None)
        if ref:
            found.append((job["title"].strip(), ref))
    return found
