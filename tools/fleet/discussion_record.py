"""The record of a discussion with the person (12-22): one document that grows while they talk.

The person: "실질적으로 사용자과 토론을 하는 라우팅도 그닥 없는듯", "방금 같은 경우를 하고 싶다 이거지". The talk itself stays in
the window; what it settles is written here a line at a time by ``hearting run discuss`` (``utilities/discuss.py``), and the
work tab's DISCUSSION box reads it back (:func:`box`). No route, gate or question belongs to it.

The document is ``<artifact root>/research/<date>_<title>/DISCUSSION.md``: a front matter (``discussion: open|ended``, the
session it belongs to, when it started and ended), its title, then the parts of :data:`KINDS`, each a list. An item is one bold
line, the person's words after it in double quotes as they were said, and what the agent put forward after a ``제안:`` /
``Proposed:`` mark. A part stands only while it has an item. An edit changes only the part it names; every other byte stays, so
the person or the agent may write in the file too.

**Rounds** (12-22, the person: "토론을 계속 하나로 이어가는 기능을 만들자 … 주제는 어쨌든 하나인데", "1차 결론, 2차결론 이런식이어도 좋고").
A discussion between sessions that its opener names as this topic's (``hearting run discuss round``) is one round of the record: a part
of its own above the others, the newest first (``## 2차 · rq-…``), with the person's words put into it, its conclusion, what stays
disputed, its grounds and what was said (:func:`write_round`, from the request record: ``utilities/discussion_rounds.py``). Words said
while no round runs wait in the part of the next one (``## 3차 · 아직 열지 않음``), whose opening message carries them
(:func:`opening`). The document alone tells every ended round, so it reads the same on another server. A round may be between three
(12-22, the picked picture 3), one of them or both a temporary member that is no session (``[codex 임시]``).

A session finds its record by a small pointer in the state folder (``hearting/discussions/<harness>-<session>.json``: the path
alone), and the record's own ``session:`` line has the last word: a record that another session took over is no longer this
one's. A session that took the seat of another on goes on with its record, and neither file is rewritten for that. A record that is missing, broken or not a file gives no box; nothing is guessed in its place.
"""
from __future__ import annotations

import contextlib
import fcntl
import functools
import hashlib
import json
import os
import re
import stat
import tempfile
import textwrap
import time
import unicodedata
from datetime import datetime
from pathlib import Path

from .config import _ui_catalog, ui_text

NAME = "DISCUSSION.md"
# (key, numbered): the parts in the order they stand.
KINDS = (("decided", True), ("dissent", False), ("open", False), ("changed", False), ("basis", False), ("roadmap", True))
NUMBERED = {kind for kind, numbered in KINDS if numbered}
LIMIT = 128 * 1024            # bytes of a record that is read
ROOM = 8 * 1024               # of them, what a new line leaves free, so a full record can still be ended with its roadmap
ENDED_SECONDS = 3600          # an ended discussion's box stays as long as a passed route result does
_SESSION = re.compile(r"(claude|codex|opencode)/([A-Za-z0-9][A-Za-z0-9._:-]{0,199})\Z")
_ITEM = re.compile(r"(?:[-*+]|\d{1,3}[.)])\s+(.*)\Z", re.S)
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\ud800-\udfff]+")


class Broken(ValueError):
    """The record cannot be read as one; the message says why in one word."""


class Full(ValueError):
    """The change would leave a record too large to be read back; nothing is written."""


# -- where it is --------------------------------------------------------------------------------------------------

def _state_folder(environ=None):
    env = os.environ if environ is None else environ
    base = env.get("XDG_STATE_HOME") or os.path.join(env.get("HOME") or str(Path.home()), ".local", "state")
    return os.path.join(base, "hearting", "discussions")


def pointer_path(harness, sid):
    """This session's pointer, or None for a name that is not a session's."""
    if not _SESSION.match("%s/%s" % (harness, sid)):
        return None
    return os.path.join(_state_folder(), "%s-%s.json" % (harness, sid.replace(":", "_")))


def _seat(harness, sid, seats):
    """This session, then those whose seat it took on, the nearest first: each with when it handed the seat on (None: it did not)."""
    me, seats = (harness, sid), seats or {}
    before = sorted(((left, key) for key, (holder, left) in seats.items() if holder == me), reverse=True)
    return [(me, seats[me][1] if me in seats else None), *((key, left) for left, key in before)]


def _pointer(harness, sid, seats=None):
    """``(pointer file, the record it names)`` of this window: this session's, else that of the nearest session whose seat it took on
    (12-29, ``dispatch_seat_handover.seats_moved``'s ``seats``: without them this session's alone). A session that handed its seat on
    keeps only what it wrote after that, and the one that took it on has only what was written before."""
    me = (harness, sid)
    for key, left in _seat(harness, sid, seats):
        path = pointer_path(*key)
        try:
            if path and left is not None and (os.stat(path).st_mtime > left) != (key == me):
                continue
            value = json.loads(_read(path, 4096)) if path else None
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            value = None
        record = value.get("record") if isinstance(value, dict) else None
        if key == me or isinstance(record, str):
            return path, record if isinstance(record, str) and os.path.isabs(record) else None
    return None, None


def pointed(harness, sid, seats=None):
    """The record this window's pointer names (whatever stands there), or None (``seats``: :func:`_pointer`)."""
    return _pointer(harness, sid, seats)[1]


def point(harness, sid, record):
    _write(pointer_path(harness, sid), json.dumps({"record": record}, ensure_ascii=False) + "\n", 0o600)


@contextlib.contextmanager
def _writing(wait=None):
    """One write at a time, so lines added by commands that run side by side all stand. ``wait``: the seconds it is waited for at
    most (``BlockingIOError`` past them), for a writer that has other work and comes back to this one."""
    folder = _state_folder()
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, ".lock"), "a") as lock:
        if wait is None:
            fcntl.flock(lock, fcntl.LOCK_EX)
        else:
            until = time.monotonic() + wait
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= until:
                        raise
                    time.sleep(0.02)
        yield


def _read(path, limit):
    """The text of the regular file ``path``: a link is not followed and a FIFO is not waited on."""
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0))
    with os.fdopen(fd, "rb") as source:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("not a file")
        raw = source.read(limit + 1)
    if len(raw) > limit:
        raise Broken("too-large")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise Broken("not-utf8") from None


def _write(path, text, mode=0o644):
    """``path`` replaced whole, never half written."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, scratch = tempfile.mkstemp(dir=os.path.dirname(path), prefix="." + os.path.basename(path) + ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as out:
            out.write(text)
        os.chmod(scratch, mode)
        os.replace(scratch, path)
    except BaseException:
        if os.path.lexists(scratch):
            os.unlink(scratch)
        raise


# -- reading ------------------------------------------------------------------------------------------------------

def one_line(value, limit=600):
    return " ".join(_CONTROL.sub(" ", str(value or "")).split())[:limit]


def kind_of(heading):
    """The part a ``## `` heading names, in either language, its number and a remark in parentheses aside; None for another."""
    name = re.sub(r"\s*[(（].*[)）]\s*\Z", "", re.sub(r"\A\d+[.)]\s*", "", heading.strip())).strip().casefold()
    catalog = _ui_catalog()
    for kind, _numbered in KINDS:
        if name == kind or name in {catalog.text("discuss.part." + kind, lang).casefold() for lang in catalog.LANGUAGES}:
            return kind
    return None


def _headline(item):
    """What an item says, without the words quoted after it: its bold line, else its first sentence before a quote."""
    match = _ITEM.match(item)
    text = one_line(match.group(1) if match else item, 4000)
    bold = re.match(r"\*\*(.+?)\*\*", text)
    if bold:
        text = bold.group(1)
    else:
        text = re.split(r"\s[\"“]", re.sub(r"\*\*|`", "", text), maxsplit=1)[0]
        end = re.search(r"(?<=[^0-9\s][.!?。])\s", text)
        text = text[:end.start()] if end else text
    return text.strip().rstrip(".。").strip()[:200]


def _split(lines):
    """``(lead, blocks)`` of a part's lines: a block is a list line at the margin with what belongs to it (the lines right under it,
    the indented ones after a blank), or a paragraph somebody wrote between them; ``lead`` is what stands before the first item."""
    lead, blocks, blank = [], [], False
    for line in lines:
        if _ITEM.match(line.rstrip("\r\n")) or blocks and blank and line.strip() and line[0] not in " \t":
            blocks.append([line])
        else:
            (blocks[-1] if blocks else lead).append(line)
        blank = not line.strip()
    return lead, blocks


def _is_item(block):
    return bool(_ITEM.match(block[0].rstrip("\r\n")))


def _headlines(part):
    """``(its place among the part's blocks, what it says)`` of each item."""
    return [(at, _headline(block[0])) for at, block in enumerate(_split(part["body"])[1]) if _is_item(block)]


def parse(text):
    """``{"front", "head", "title", "parts": [{"heading", "kind", "round", "body"}]}`` of a record's text; :class:`Broken` where it is
    none. ``round`` is a round's ``{"n", "request"}`` (``request`` None: not opened yet), None for another part."""
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        raise Broken("no-front-matter")
    end = next((i for i in range(1, min(len(lines), 40)) if lines[i].strip() == "---"), None)
    if end is None:
        raise Broken("no-front-matter")
    front = {}
    for line in lines[1:end]:
        key, mark, value = line.partition(":")
        if mark:
            front.setdefault(key.strip(), value.strip())
    if front.get("discussion") not in ("open", "ended") or not _SESSION.match(front.get("session", "")):
        raise Broken("no-session")
    head, parts, fence = [], [], False
    for line in lines[end + 1:]:
        # (a fence inside the person's quoted words, indented under their line, is theirs: it hides no part of the record)
        quoted = bool(parts) and parts[-1]["round"] is not None and line[:1] in " \t"
        fence ^= not quoted and line.lstrip().startswith(("```", "~~~"))
        if not fence and re.match(r"##\s+\S", line):
            words = line[2:].strip().rstrip("#")
            parts.append({"heading": line, "kind": kind_of(words), "round": _round_of(words), "body": []})
        else:
            (parts[-1]["body"] if parts else head).append(line)
    title = next((line[1:].strip() for line in head if re.match(r"#\s", line)), "")
    return {"front": front, "head": head, "title": title, "parts": parts}


def _compose(record):
    order = ("discussion", "session", "started", "ended")
    front = record["front"]
    keys = [key for key in order if front.get(key)] + [key for key in front if key not in order]
    return "".join(["---\n", *("%s: %s\n" % (key, front[key]) for key in keys), "---\n", *record["head"],
                    *(line for part in record["parts"] for line in (part["heading"], *part["body"]))])


def load(path):
    """The record at ``path``: ``{"path", "title", "state", "session", "started_at", "ended_at", "items": {kind: [headline]}, "rounds",
    "text"}`` (``rounds``: :func:`_read_round`'s, the first first). :class:`Broken` or ``OSError`` where it cannot be read as one."""
    text = _read(path, LIMIT)
    record = parse(text)
    front, items = record["front"], {kind: [] for kind, _numbered in KINDS}
    for part in record["parts"]:
        if part["kind"]:
            items[part["kind"]] += [line for _at, line in _headlines(part) if line]
    harness, sid = _SESSION.match(front["session"]).groups()
    return {"path": path, "title": one_line(record["title"], 200), "state": front["discussion"], "session": (harness, sid),
            "started_at": _clock(front.get("started")), "ended_at": _clock(front.get("ended")), "items": items,
            "rounds": sorted((_read_round(part) for part in record["parts"] if part["round"]), key=lambda r: r["n"]), "text": text}


def _clock(value):
    try:
        return datetime.fromisoformat(value).timestamp() if value else None
    except ValueError:
        return None


def mine(harness, sid, seats=None):
    """This window's record as :func:`load` reads it, None without one (or once another session took it over);
    :class:`Broken` or ``OSError`` where its pointer names a record that cannot be read. With ``seats`` the record of a session whose
    seat this one took on is this window's as it stands: its ``session:`` line is not rewritten."""
    path = pointed(harness, sid, seats)
    if path is None:
        return None
    found = load(path)
    return found if found["session"] in [key for key, _left in _seat(harness, sid, seats)] else None


def open_records(root, limit=3):
    """The open records under the artifact root, the newest folder first (asked by the command alone, never by the panel)."""
    found = []
    try:
        folders = sorted(os.listdir(os.path.join(root, "research")), reverse=True)
    except OSError:
        return []
    for folder in folders:
        path = os.path.join(root, "research", folder, NAME)
        try:
            if os.path.isfile(path) and load(path)["state"] == "open":
                found.append(path)
        except (OSError, ValueError):
            continue
        if len(found) == limit:
            break
    return found


# -- writing ------------------------------------------------------------------------------------------------------

def _now():
    return datetime.now().astimezone()


def _folder_name(title, day):
    words = "".join(c if c.isalnum() else "-" for c in unicodedata.normalize("NFC", title))
    return "%s_%s" % (day, re.sub(r"-{2,}", "-", words).strip("-").lower()[:48].rstrip("-") or "discussion")


def _quoted(said):
    return ['"%s"' % words for words in (one_line(value, 4000) for value in said or ()) if words]


def _entry(kind, number, line, said=(), proposed=""):
    """One item as it is written: the line in bold (a ground as it is, for its path), the person's words, the agent's proposal."""
    words = one_line(line).replace("**", "").strip()
    words = words if kind == "basis" else "**%s**" % words
    more = [*_quoted(said), *([ui_text("discuss.proposed", text=one_line(proposed, 2000))] if one_line(proposed) else [])]
    return " ".join([("%d." % number if kind in NUMBERED else "-"), words, *more]) + "\n"


def start(root, harness, sid, title, said=()):
    """A new record of ``title`` for this session, and its path."""
    now, title = _now(), one_line(title, 200)
    day = now.strftime("%Y-%m-%d")
    base = os.path.join(root, "research", _folder_name(title, day))
    record = {"front": {"discussion": "open", "session": "%s/%s" % (harness, sid), "started": now.isoformat(timespec="seconds")},
              "head": ["# %s\n" % title, *("\n%s\n" % words for words in _quoted(said)), "\n%s\n" % ui_text("discuss.note")],
              "parts": []}
    with _writing():
        path, number = os.path.join(base, NAME), 1
        while os.path.lexists(path):
            number += 1
            path = os.path.join("%s-%d" % (base, number), NAME)
        _write(path, _compose(record))
        point(harness, sid, path)
    return path


@contextlib.contextmanager
def _editing(path, room=0, wait=None):
    """The record at ``path``, written back as it was changed (nothing is written where the change raised or changed nothing, or where it
    would leave less than ``room`` of :data:`LIMIT`: :class:`Full`)."""
    with _writing(wait):
        before = _read(path, LIMIT)
        record = parse(before)
        yield record
        text = _compose(record)
        if len(text.encode("utf-8")) > LIMIT - room:
            raise Full("full")
        if text != before:
            _write(path, text, stat.S_IMODE(os.stat(path).st_mode))


def resume(path, harness, sid):
    """The record ``path`` goes on in this session (after ``/clear``, in another window, or once it had ended)."""
    with _editing(path) as record:
        record["front"].update(discussion="open", session="%s/%s" % (harness, sid))
        record["front"].pop("ended", None)
    point(harness, sid, path)


def _put(record, part, blocks):
    """A part's blocks written back: a numbered part's numbers follow, one empty row parts it from the next, and a part left with
    nothing in it goes with its heading."""
    lead, _was = _split(part["body"])
    if not blocks and not "".join(lead).strip():
        record["parts"].remove(part)
        return
    lines, number = [], 0
    for block in blocks:
        if part["kind"] in NUMBERED and _is_item(block):
            number += 1
            block = [re.sub(r"\A(?:[-*+]|\d{1,3}[.)])", "%d." % number, block[0]), *block[1:]]
        lines += [line if line.endswith("\n") else line + "\n" for line in block]
    while lines and not lines[-1].strip():
        lines.pop()
    lead = lead or ["\n"]
    gap = ["\n"] if lines and lead[-1].strip() else []
    part["body"] = [*lead, *gap, *lines, *(["\n"] if part is not record["parts"][-1] else [])]


def _insert(record, at, part):
    """``part`` stands at ``at`` among the parts, one empty row under what comes before it."""
    before = record["parts"][at - 1]["body"] if at else record["head"]
    if before and before[-1].strip():
        before[-1] = before[-1].rstrip("\r\n") + "\n"
        before.append("\n")
    record["parts"].insert(at, part)


def _kept(block):
    """An item that is taken out, as the lines that stand under what took its place: whole, for the person's words on it, what was
    proposed and what somebody wrote beneath it. Nothing where it said no more than its line."""
    first, more = _ITEM.match(block[0].rstrip("\r\n")).group(1), textwrap.dedent("".join(block[1:])).rstrip().splitlines()
    if not more and one_line(first, 4000).replace("**", "").rstrip(".。").strip() == _headline(block[0]):
        return []
    return ["    - %s\n" % first.strip(), *("      %s\n" % line if line.strip() else "\n" for line in more)]


def _append(record, kind, entry, under=()):
    """``entry`` (with the lines ``under`` it) after the last item of the part ``kind``, which is made in its own place where it does
    not stand yet."""
    part = next((part for part in record["parts"] if part["kind"] == kind), None)
    if part is None:
        order = [key for key, _numbered in KINDS]
        at = next((i for i, other in enumerate(record["parts"])
                   if other["kind"] and order.index(other["kind"]) > order.index(kind)), len(record["parts"]))
        part = {"heading": "## %s\n" % ui_text("discuss.part." + kind), "kind": kind, "round": None, "body": []}
        _insert(record, at, part)
    blocks, new = _split(part["body"])[1], [entry, *under]
    last = max((at for at, block in enumerate(blocks) if _is_item(block)), default=-1)
    while last >= 0 and len(blocks[last]) > 1 and not blocks[last][-1].strip():
        new.append(blocks[last].pop())
    _put(record, part, [*blocks[:last + 1], new, *blocks[last + 1:]])


class NoMatch(ValueError):
    """``--replaces`` names no line, or several (``found``)."""

    def __init__(self, found):
        super().__init__("many" if found else "no-match")
        self.found = found


def add(path, kind, line, *, said=(), proposed="", replaces=""):
    """One line under ``kind``. ``replaces`` (the first words of a line that stands) takes that line out: what was open or disputed
    is settled so, and a decision that another decision replaces is written under what changed too, with the words that changed
    it. The person's words on the line taken out stay, under what took its place (:func:`_kept`). Answers the line taken out."""
    first = lambda text: one_line(text).rstrip(".。").casefold()  # noqa: E731
    replaced, kept = "", []
    with _editing(path, ROOM) as record:
        if first(replaces or ""):
            found = [(part, at, words) for part in record["parts"] if part["kind"]
                     for at, words in _headlines(part) if first(words).startswith(first(replaces))]
            whole = [hit for hit in found if first(hit[2]) == first(replaces)]
            found = whole if len(whole) == 1 else found
            if len(found) != 1:
                raise NoMatch([words for _part, _at, words in found])
            part, gone, replaced = found[0]
            blocks = _split(part["body"])[1]
            kept = _kept(blocks.pop(gone))
            _put(record, part, blocks)
            if part["kind"] == "decided" and kind == "decided" and first(replaced) != first(line):
                _append(record, "changed", _entry("changed", 0, "%s → %s" % (replaced, one_line(line).rstrip(".。")), said), kept)
                kept = []
        _append(record, kind, _entry(kind, 0, line, said, proposed), kept)
    return replaced


def end(path, roadmap=()):
    """The discussion ended (once: a later call only adds roadmap lines), the lines of ``roadmap`` written under it."""
    with _editing(path) as record:
        for line in roadmap or ():
            if one_line(line):
                _append(record, "roadmap", _entry("roadmap", 0, line))
        if record["front"]["discussion"] != "ended":
            record["front"].update(discussion="ended", ended=_now().isoformat(timespec="seconds"))


# -- rounds: the discussions between sessions about this topic ----------------------------------------------------

_HIDDEN = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\ud800-\udfff]")
_LABELS = ("when", "who", "said", "result", "unsettled", "dissent", "basis", "steps")
_LABELLED = re.compile(r"([^:(]+?)\s*(?:\(([^)]*)\))?\s*:(?:\s+(.*))?\Z")
_STAMP = "%Y-%m-%d %H:%M"


def exact(value):
    """The person's words as they said them, every line; only what no screen can show is left out."""
    return "\n".join(_HIDDEN.sub("", line).rstrip() for line in str(value or "").splitlines()).strip()


def _stamp(at):
    return datetime.fromtimestamp(at).strftime(_STAMP)


def _unstamp(value, day=None):
    """The time a :func:`_stamp` says; ``HH:MM`` alone is of ``day`` (or the day after, where it would be before it)."""
    try:
        if re.fullmatch(r"\d\d:\d\d", value) and day is not None:
            at = datetime.strptime(_stamp(day)[:11] + value, _STAMP).timestamp()
            return at if at >= day - 60 else at + 86400
        return datetime.strptime(value, _STAMP).timestamp()
    except ValueError:
        return None


def word_key(at, text):
    """What tells one saying from another: its minute and its words."""
    return hashlib.sha256(("%s\n%s" % (_stamp(at) if at else "", text)).encode("utf-8", "replace")).hexdigest()[:16]


def _every(key, **fields):
    catalog = _ui_catalog()
    return [catalog.text(key, lang, **fields) for lang in catalog.LANGUAGES]


@functools.lru_cache(maxsize=1)
def _round_words():
    """``(the pattern of a round's heading, {label: what it is})``, in every language the screen texts have."""
    number = "|".join(re.escape(words).replace("987", r"(\d{1,3})") for words in _every("discuss.round", n=987))
    waits = "|".join(re.escape(words) for words in _every("discuss.round.waiting"))
    return (re.compile(r"(?:%s)\s*·\s*(?:(?P<request>rq-[0-9a-f]{6})|%s)\Z" % (number, waits), re.I),
            {words.casefold(): key for key in _LABELS for words in _every("discuss.round." + key)})


def _round_of(heading):
    """``{"n", "request"}`` of a round's heading (``2차 · rq-1a2b3c``; ``request`` None: ``3차 · 아직 열지 않음``), None for another."""
    match = _round_words()[0].match(heading.strip())
    if not match:
        return None
    return {"n": int(next(group for group in match.groups() if group and group.isdigit())), "request": match["request"]}


def _round_item(block):
    """``(what, note, value)`` of one line of a round, its further lines with it; None for a line somebody else wrote."""
    item = _ITEM.match(block[0].rstrip("\r\n"))
    match = _LABELLED.match(item.group(1).split("\n")[0]) if item else None
    what = match and _round_words()[1].get(match[1].strip().casefold())
    if not what:
        return None
    more = [line.rstrip("\r\n") for line in block[1:]]
    return what, match[2] or "", "\n".join([match[3] or "", *(line[2:] if line.startswith("  ") else line for line in more)]).strip()


def _words_of(part):
    """The person's words in a round: ``[{"at", "text"}]``."""
    found = [item for item in map(_round_item, _split(part["body"])[1]) if item and item[0] == "said"]
    return [{"at": _unstamp(note), "text": value[1:-1] if len(value) > 1 and value[0] == value[-1] == '"' else value}
            for _what, note, value in found]


def _read_round(part):
    """What a round's part says: ``{"n", "request", "at", "until", "deadline", "who", "said", "result", "unsettled", "dissent",
    "basis", "steps"}``. ``until`` is when it ended, None while it had not when this was written."""
    found = {**part["round"], "at": None, "until": None, "deadline": None, "who": [], "said": _words_of(part), "steps": [],
             **{key: "" for key in ("result", "unsettled", "dissent", "basis")}}
    for item in map(_round_item, _split(part["body"])[1]):
        what, _note, value = item or ("", "", "")
        if what == "when":
            times = re.findall(r"\d{4}-\d\d-\d\d \d\d:\d\d|\d\d:\d\d", value)
            found["at"] = _unstamp(times[0]) if times else None
            if len(times) > 1:
                found["deadline" if "(" in value else "until"] = _unstamp(times[1], found["at"])
        elif what == "who":
            found["who"] = re.findall(r"\[([^\]]+)\]", value)
        elif what == "steps":
            found["steps"] = [re.sub(r"\A[-*+]\s+", "", line.strip()) for line in value.splitlines() if line.strip()]
        elif what in ("result", "unsettled", "dissent", "basis"):
            found[what] = one_line(value, 2000)
    if found["dissent"].casefold() in {words.casefold() for words in _every("discuss.round.nothing")}:
        found["dissent"] = ""
    return found


def _line(what, value, note=""):
    label = ui_text("discuss.round." + what) + (" (%s)" % note if note else "")
    first, *more = ("- %s: %s" % (label, value)).split("\n")
    return [first.rstrip() + "\n", *("  %s\n" % line if line else "\n" for line in more)]


def _said_line(word):
    return _line("said", '"%s"' % word["text"], _stamp(word["at"]) if word["at"] else "")


def _waiting(record):
    """The part of the round not opened yet, made where none stands; its number follows the rounds opened."""
    rounds = [part for part in record["parts"] if part["round"]]
    number = max([part["round"]["n"] for part in rounds if part["round"]["request"]], default=0) + 1
    part = next((part for part in rounds if part["round"]["request"] is None), None)
    if part is None:
        part = {"kind": None, "body": []}
        _insert(record, next((at for at, other in enumerate(record["parts"]) if other["round"]), 0), part)
    part.update(round={"n": number, "request": None},
                heading="## %s · %s\n" % (ui_text("discuss.round", n=number), ui_text("discuss.round.waiting")))
    return part


def add_word(path, text, at):
    """The person's words, kept for the round opened next: ``(its number, whether they were written)``. The same words said again
    with nothing between are the same saying (a command run twice)."""
    with _editing(path, ROOM) as record:
        part = _waiting(record)
        said = _words_of(part)
        new = not said or said[-1]["text"] != text
        if new:
            _put(record, part, [*_split(part["body"])[1], _said_line({"at": at, "text": text})])
        return part["round"]["n"], new


def write_round(path, facts, wait=None):
    """One round as its request record tells it now (``discussion_rounds.facts``), over what an earlier writing of it left: written
    twice it stands once, and words or lines somebody else put there stay.

    ``carried`` are the keys of the waiting words its opening took along, ``said`` the words put into it while it ran, and ``missed``
    (once it ended) the keys of those that never went to the other session: they wait for the next round, unless one holds them already,
    and come back here when one did go after all."""
    with _editing(path, wait=wait) as record:
        rounds = [part for part in record["parts"] if part["round"]]
        mine = next((part for part in rounds if part["round"]["request"] == facts["request"]), None)
        if mine is None:
            taken = [part["round"]["n"] for part in rounds if part["round"]["request"]]
            number = facts["n"] if facts["n"] not in taken else max(taken) + 1
            mine = {"kind": None, "round": {"n": number, "request": facts["request"]}, "body": [],
                    "heading": "## %s · %s\n" % (ui_text("discuss.round", n=number), facts["request"])}
            below = next((at for at, part in enumerate(record["parts"])
                          if part["round"] and part["round"]["request"] and part["round"]["n"] < number), None)
            last = max((at for at, part in enumerate(record["parts"]) if part["round"]), default=-1)
            _insert(record, last + 1 if below is None else below, mine)
        key = lambda word: word_key(word["at"], word["text"])  # noqa: E731
        waiting = next((part for part in rounds if part["round"]["request"] is None), None)
        held = {key(word) for part in rounds if part is not mine and part is not waiting for word in _words_of(part)}
        words, kept = _words_of(mine), _words_of(waiting) if waiting else []
        its = facts["carried"] | {key(word) for word in facts["said"]}
        words += [word for word in kept if key(word) in its and key(word) not in facts["missed"]]
        kept = [word for word in kept if key(word) not in {key(word) for word in words}]
        for word in facts["said"]:
            if key(word) not in held | {key(other) for other in [*words, *kept]}:
                words.append({"at": word["at"], "text": word["text"]})
        kept += [word for word in words if key(word) in facts["missed"] and key(word) not in held]
        words = sorted((word for word in words if key(word) not in facts["missed"]), key=lambda word: word["at"] or 0)
        # (a line somebody else wrote in the round stays under what is written here)
        others = [block for block in _split(mine["body"])[1] if _round_item(block) is None]
        if others and not others[-1][-1].strip():
            others[-1] = others[-1][:-1]
        times = "%s ~ %s" % (_stamp(facts["at"]), _short(facts["until"], facts["at"]) if facts["until"] else
                             "(%s)" % ui_text("discuss.round.until", time=_short(facts["deadline"], facts["at"])))
        blocks = [_line("when", times), _line("who", " · ".join("[%s]" % name for name in facts["who"])), *map(_said_line, words)]
        if facts["until"]:
            blocks.append(_line("unsettled", facts["unsettled"]) if facts["unsettled"] else _line("result", facts["result"]))
            if facts["dissent"] or not facts["unsettled"]:
                blocks.append(_line("dissent", facts["dissent"] or ui_text("discuss.round.nothing")))
            blocks += [_line("basis", facts["basis"])] if facts["basis"] else []
            blocks += [_line("steps", "\n".join(["", *("- " + step for step in facts["steps"])]))] if facts["steps"] else []
        _put(record, mine, [*blocks, *others])
        if waiting or kept:
            waiting = _waiting(record)
            rest = [block for block in _split(waiting["body"])[1] if (_round_item(block) or ("",))[0] != "said"]
            _put(record, waiting, [*map(_said_line, kept), *rest])


def _short(at, day):
    """``HH:MM`` where it is of the day ``day`` is, the whole time else."""
    return _stamp(at)[11:] if _stamp(at)[:10] == _stamp(day)[:10] else _stamp(at)


def opening(found, question=""):
    """``(body, carried, counts)``: the message that opens this topic's next round. Under ``question`` stand what the earlier rounds
    came to, what is decided, disputed and open, and the person's words the other session has not been sent, each as the record has it;
    ``carried`` are those words' keys."""
    record, rounds = parse(found["text"]), [one for one in found["rounds"] if one["request"]]
    waiting = next((one for one in found["rounds"] if one["request"] is None), None)
    said = list(waiting["said"]) if waiting else []
    words = lambda key, **fields: ui_text("discuss.opening." + key, **fields)  # noqa: E731
    lines = [words("topic", title=found["title"], n=(rounds[-1]["n"] if rounds else 0) + 1)]
    for one in rounds:
        name = ui_text("discuss.round", n=one["n"])
        if one["result"]:
            lines.append("%s %s: %s" % (name, ui_text("discuss.round.result"), one["result"]))
        else:
            lines.append("%s: %s" % (name, " · ".join(part for part in (ui_text("discuss.round.unsettled"), one["unsettled"]) if part)))
            lines += ["- " + step for step in one["steps"]]
    counts = {"rounds": len(rounds), "said": 0}
    dissent = [rounds[-1]["dissent"]] if rounds and rounds[-1]["dissent"] else []
    for kind in ("decided", "dissent", "open"):
        items = [re.sub(r"\*\*", "", one_line(_ITEM.match("".join(block).strip()).group(1), 8000)) for part in record["parts"]
                 if part["kind"] == kind for block in _split(part["body"])[1] if _is_item(block)]
        items = [*(dissent if kind == "dissent" else ()), *items]
        counts[kind] = len(items)
        lines += ["%s:" % ui_text("discuss.part." + kind), *("- " + item for item in items)] if items else []
    if not rounds:           # (the words that opened the record were said before any round could carry them)
        said = [{"at": None, "text": line.strip()[1:-1]} for line in record["head"] if re.fullmatch(r'"[^\n]+"', line.strip())] + said
    for word in said:
        lines += ["", words("said", time=_stamp(word["at"])) if word["at"] else words("said_first"), '"%s"' % word["text"]]
    counts["said"] = len(said)
    question = question.strip() or words("again")
    body = "\n".join([question, "", words("head"), *lines, "", words("take_up") if said else "", words("record", path=found["path"])])
    return re.sub(r"\n{3,}(?=[^\n]*\Z)", "\n\n", body), [word_key(word["at"], word["text"]) for word in said if word["at"]], counts


# -- the panel ----------------------------------------------------------------------------------------------------

def document(text):
    """The record's lines without its front matter (the popup's, and the command's own print)."""
    lines = text.splitlines()
    return lines[next(i for i in range(1, len(lines)) if lines[i].strip() == "---") + 1:]


def counts_line(items):
    return " · ".join(ui_text("discuss.count." + kind, n=len(items[kind])) for kind in ("decided", "dissent", "open"))


def _told(found, live=None):
    """``(the rounds opened, the one not opened yet or None)``: the document's, each as its request record tells it now where this
    session has that (``live``: request id → ``discussion_rounds.live``'s), so a document not written yet hides nothing."""
    rounds = {one["request"]: one for one in found["rounds"]}
    waiting, live = rounds.pop(None, None), live or {}
    kept = list(waiting["said"]) if waiting else []
    key = lambda word: word_key(word["at"], word["text"])  # noqa: E731
    for request, now in live.items():
        was = rounds.get(request) or {"n": now["n"], "said": []}
        its = now["carried"] | {key(word) for word in now["said"]}
        said = was["said"] + [word for word in kept if key(word) in its and key(word) not in now["missed"]]
        have = {key(word) for word in [*said, *kept, *(word for one in rounds.values() if one is not was for word in one["said"])]}
        said += [word for word in now["said"] if key(word) not in have and key(word) not in now["missed"]]
        kept = [word for word in kept if key(word) not in {key(word) for word in said}]
        rounds[request] = {**now, "n": was["n"], "said": sorted(said, key=lambda word: word["at"] or 0)}
    opened = sorted(rounds.values(), key=lambda one: one["n"])
    return opened, ({"n": (opened[-1]["n"] if opened else 0) + 1, "said": kept} if kept else None)


def running(one, now):
    """Whether a round is still on: what its request record says, else (another server, another session's) the times written."""
    return one["running"] if "running" in one else one["until"] is None and one["deadline"] is not None and now < one["deadline"]


def _talk(key, **fields):
    return ui_text("fleet.session_panel.talk_" + key, **fields)


def _came_to(one, key="dim", text="loc_repo"):
    """What an ended round came to, as parts: its conclusion, or that it had none and why (never one made up)."""
    name = ui_text("discuss.round", n=one["n"])
    if one["result"]:
        label = _talk("result", n=one["n"])                 # (a conclusion written with its own label does not say it twice)
        words = re.sub(r"\A%s\s*[.:·—-]\s*" % re.escape(label), "", one["result"]) or one["result"]
        return [[label + " ", key], [words, text]]
    why = " · ".join(part for part in (ui_text("discuss.round.unsettled"), one["unsettled"]) if part) if one["until"] else _talk("unwritten")
    return [[name + " ", key], [why, text]]


def _pair(one, faces=None, opener=True):
    """Those in a round as parts, ``[83] ─ [c2]`` (between three ``[83] ─ [c2] [e5]``), each number in its harness's color where this
    window knows it. ``opener``: the first is who opened it; without, they are some of the round's members."""
    ends = faces or [{"tag": name, "key": "dim"} for name in one["who"]]
    out = []
    for at, end in enumerate(ends):
        out += [[" ─ " if opener and at == 1 else " ", "dim"]] if at else []
        out += [["[", "dim"], [end["tag"], end["key"]], ["]", "dim"]]
    return out


def _members(opened):
    """The newest round's number row: who was in an earlier round first, then ``새로 들어옴`` after one that is in its first."""
    last, before = opened[-1], {name for one in opened[:-1] for name in one["who"][1:]}
    faces = last.get("faces") or [{"tag": name, "key": "dim", "name": name} for name in last["who"]]
    new = [end for end in faces[1:] if end.get("name") not in before] if before else []
    return [*_pair(last, [faces[0], *(end for end in faces[1:] if end not in new), *new]),
            *([["  " + _talk("joined"), "dim"]] if new else [])]


def _turn(one):
    """What the next step is: an answer, or (between three, once everybody answered) the opener's synthesis."""
    return _talk("synthesis" if one.get("turn") == "synthesis" else "turn")


def _round_rows(found, opened, waiting, now):
    """``(the top line's word, rows)`` of the box of a discussion with rounds (12-22, the picked pictures 1 and 2). Each row says how
    soon it goes where the window is short (``kind``, the panel's own ladder: ``evidence`` first, then ``member``, ``numbers``,
    ``next``; a ``line`` stays with the box)."""
    last, rows = opened[-1], []
    row = lambda kind, *parts: rows.append({"kind": kind, "parts": [["  ", ""], *parts]})  # noqa: E731
    said = lambda word: row("line", [_talk("said") + " ", "lvl_y"], [_talk("quote", text=one_line(word["text"])), "loc_repo"])  # noqa: E731
    under = " " * (_cells(_talk("said")) + 1)
    if running(last, now):
        row("numbers", *_members(opened))
        if len(opened) > 1:
            row("evidence", *_came_to(opened[-2]))
        if last["said"]:
            word = last["said"][-1]
            heard = (last.get("heard") or {}).get(word_key(word["at"], word["text"]))
            said(word)
            three = len(last["who"]) > 2
            row("member", [under + _talk("put", n=last["n"]), "dim"], *(
                [[" · ", "dim"], [_talk("all" if three else "both"), "lvl_g"]] if heard is True
                else [[" · %s" % heard, "dim"]] if heard and not three else []))
            if three and heard and heard is not True:        # (who has not, on a row of its own: two names are as wide as the box)
                row("member", [under + heard, "dim"])
        for end, words in last.get("late") or ():
            row("delivery", *_pair(last, [end]), [" " + words, "lvl_y"])
        if last.get("next"):
            row("next", [_talk("next") + " ", "lvl_y"], *_pair(last, last["next"], opener=False), [" " + _turn(last), "lvl_y"])
        return _talk("running", n=last["n"]), rows
    for one in opened[-3:-1]:
        row("evidence", *_came_to(one, "dim", "dim"))
    row("line", *_came_to(last, "lvl_g" if last["result"] else "lvl_y"))
    disputed = [part for part in [last["dissent"], *found["items"]["dissent"]] if part]
    if disputed:
        row("numbers", [_talk("dissent", n=len(disputed)) + " · ", "loc_repo"], [" · ".join(disputed), "lvl_y"])
    if waiting:
        said(waiting["said"][-1])
        row("member", [under + _talk("waits", n=waiting["n"]), "dim"])
    else:
        row("evidence", [_talk("go_on", n=last["n"] + 1), "dim"])
    return _talk("result" if last["result"] else "unsettled" if last["until"] else "round", n=last["n"]), rows


def box(harness, sid, now, live=None, seats=None):
    """``(entry, watched)``: the work tab's box of this session's discussion, worded from its record alone, or None.

    While it is open: the newest decision, what is disputed and what is still open, each with its count and only where there is
    one. Once it ended (``✓``): the same, and the roadmap's lines; it stays :data:`ENDED_SECONDS`. ``watched`` are the files a
    change of which draws the panel again. A record that cannot be read gives no box.

    With rounds (12-22) it says instead where the newest one stands (``rows``, :func:`_round_rows`), and once the topic ended what the
    last round came to stands before the lines above. ``live(path)`` gives the rounds this session's request records tell
    (``discussion_rounds.live``); ``entry["rounds"]`` are the ids of the discussions this box stands for. ``seats``: :func:`mine`'s."""
    watched = [path for path in dict.fromkeys((pointer_path(harness, sid), *_pointer(harness, sid, seats))) if path]
    try:
        found = mine(harness, sid, seats)
        if found is None:
            return None, watched
        done, items = found["state"] == "ended", found["items"]
        if done and (found["ended_at"] is None or not 0 <= now - found["ended_at"] <= ENDED_SECONDS):
            return None, watched
        word = lambda key, **fields: ui_text("fleet.session_panel.talk_" + key, **fields)  # noqa: E731
        opened, waiting = _told(found, live(found["path"]) if live else None)
        lines, more = [], {}
        if opened and not done:
            note, rows = _round_rows(found, opened, waiting, now)
            more = {"note": note, "rows": rows}
        elif opened:
            lines.append({"field": "round", "label": _came_to(opened[-1])[0][0].strip(), "text": _came_to(opened[-1])[1][0]})
        if opened:
            more["rounds"] = [one["request"] for one in opened if not done or not running(one, now)]
        if items["decided"]:
            lines.append({"field": "result", "label": word("decided", n=len(items["decided"])), "text": items["decided"][-1]})
        if items["dissent"]:
            lines.append({"field": "dissent", "label": word("dissent", n=len(items["dissent"])), "text": " · ".join(items["dissent"])})
        if items["open"]:
            lines.append({"field": "remaining", "label": word("open", n=len(items["open"])), "text": " · ".join(items["open"])})
        if done and items["roadmap"]:
            lines.append({"field": "next", "label": word("roadmap"), "text": " · ".join(items["roadmap"])})
        if waiting and not opened and not done:      # (said before any round: the lines above, then the words that wait)
            lines.append({"field": "said", "label": _talk("said"), "text": _talk("quote", text=one_line(waiting["said"][-1]["text"]))})
        entry = {"id": "talk", "kind": "talk", "done": done, "mark": "✓" if done else "⇄",
                 "title": found["title"] or word("untitled"),
                 "note": ui_text("fleet.session_panel.discussion_done") if done else "", "lines": lines,
                 "path": found["path"], "stamp": str(os.stat(found["path"]).st_mtime_ns), **more}
        json.dumps(entry, ensure_ascii=False).encode("utf-8")
        return entry, watched
    except (OSError, ValueError):
        return None, watched


def popup_rows(harness, sid, width, live=None, opened="", seats=None):
    """``(rows, hits)`` of the record as the popup reads it, None without one that reads: its place, then the document drawn at
    ``width`` cells. With rounds (12-22, the picked picture 4) they stand first, the newest on top: the person's words and what was said
    by time while a round runs, then what each came to with what was said folded, and last what stands so far. ``opened`` names what is
    unfolded (``1,doc``; ``all``), and a press on a fold (``hits``) is the host's to add or take out."""
    from .explorer import transcript
    try:
        found = mine(harness, sid, seats)
    except (OSError, ValueError):
        return None
    if found is None:
        return None
    rounds, waiting = _told(found, live(found["path"], steps=True) if live else None)
    whole = [*transcript.wrap_spans([(found["path"], "dim")], width), [], *transcript.doc_rows(document(found["text"]), width)]
    if not rounds and not waiting:
        return whole, []
    return _topic_rows(found, rounds, waiting, width, set(opened.split(",")), whole)


def _cells(text):
    from .explorer.grid import cell_width
    return sum(cell_width(char) for char in text)


def _hung(lead, body, width):
    """``body`` after ``lead`` (parts both), its further rows standing under where it began."""
    from .explorer import transcript
    lead = [tuple(part[:2]) for part in lead]
    at = sum(_cells(text) for text, _key in lead)
    if at > width // 2:
        return transcript.wrap_spans([*lead, *(tuple(part) for part in body)], width)
    rows = []
    for line in _by_line(body):
        rows += transcript.wrap_spans(line, max(1, width - at))
    return [[*(lead if not n else [(" " * at, "")]), *row] for n, row in enumerate(rows)]


def _by_line(parts):
    """Parts split where their words have a line of their own (the person's words keep their lines)."""
    lines = [[]]
    for text, key in parts:
        first, *more = text.split("\n")
        lines[-1].append((first, key))
        lines += [[(line, key)] for line in more]
    return lines


def _topic_rows(found, rounds, waiting, width, unfolded, whole):
    from .explorer import transcript
    now, rows, hits = time.time(), [], []
    everything = "all" in unfolded

    def head(name, more=""):
        rows.append([])
        name = transcript.wrap_spans([(name, "bold"), (more, "dim")], width)[0]
        used = sum(_cells(text) for text, _key in name)
        rows.append([*name, *([(" " + "─" * (width - used - 1), "dim")] if width - used > 2 else [])])

    def fold(key, words):
        """A fold's own row, a press on which opens or shuts it; whether it is open."""
        is_open = everything or key in unfolded
        words = "  %s %s" % ("▾" if is_open else "▸", words)
        rows.append([(words, "dim")])
        hits.append({"row": len(rows) - 1, "left": 0, "right": min(width, _cells(words)) - 1, "action": ["fold", key]})
        return is_open

    def step(one, line, lead="  "):
        """``15:20 [c2] 일부 답 · …``, the number in the color this window knows it by."""
        match = re.match(r"(\S+)\s+\[([^\]]+)\]\s+(.*)\Z", line, re.S)
        if not match:
            return _hung([(lead, "")], [(line, "loc_repo")], width)
        face = next((end["key"] for end in one.get("faces") or () if end["name"] == match[2] or end["tag"] == match[2]), "dim")
        tag = next((end["tag"] for end in one.get("faces") or () if end["name"] == match[2]), match[2])
        return _hung([("%s%s " % (lead, match[1]), "dim"), ("[", "dim"), (tag, face), ("] ", "dim")], [(match[3], "loc_repo")], width)

    def word_rows(word, day):
        when = _short(word["at"], day or word["at"]) if word["at"] else ""
        return _hung([("  %s " % when if when else "  ", "dim"), (_talk("said") + "  ", "lvl_y")],
                     [(_talk("quote", text=word["text"]), "loc_repo")], width)

    rows += transcript.wrap_spans([("⇄ ", "zone_request"), (found["title"] or _talk("untitled"), "bold")], width)
    last = rounds[-1] if rounds else None
    state = [_talk("since", time=datetime.fromtimestamp(found["started_at"]).strftime("%m-%d %H:%M"))] if found["started_at"] else []
    if found["state"] == "ended":
        state.append(ui_text("fleet.session_panel.discussion_done"))
    elif last:
        state.append(_talk("running" if running(last, now) else "result" if last["result"] else "unsettled" if last["until"] else "round",
                           n=last["n"]).replace(" · ", " "))
    rows += transcript.wrap_spans([*(tuple(part) for part in (_pair(last, last.get("faces")) if last else [])),
                                   ("  " if last else "", ""), (" · ".join(state), "dim")], width)
    if waiting:
        head(ui_text("discuss.round", n=waiting["n"]), " · " + ui_text("discuss.round.waiting"))
        for word in waiting["said"]:
            rows += word_rows(word, None)
    for one in reversed(rounds):
        name = ui_text("discuss.round", n=one["n"])
        if running(one, now):
            head(name, " · " + _talk("on") + (" · " + ui_text("discuss.round.until", time=_short(one["deadline"], one["at"]))
                                             if one["deadline"] and one["at"] else ""))
            told = [(word["at"] or 0, 0, word_rows(word, one["at"])) for word in one["said"]]
            told += [(at, 1, step(one, line)) for at, line in one.get("timed") or ()]
            for _at, _order, lines in sorted(told, key=lambda item: item[:2]):
                rows += lines
            for end, words in one.get("late") or ():
                rows.append([("  ", ""), *(tuple(part) for part in _pair(one, [end])), (" " + words, "lvl_y")])
            if one.get("next"):
                rows.append([("  %s " % _talk("next"), "lvl_y"), *(tuple(part) for part in _pair(one, one["next"], opener=False)),
                             (" " + _turn(one), "lvl_y")])
            continue
        times = "%s ~ %s" % (_short(one["at"], now), _short(one["until"], one["at"])) if one["at"] and one["until"] else (
            _short(one["at"], now) if one["at"] else "")
        head(name, "".join(" · " + part for part in (times, " ".join("[%s]" % (
            end["tag"] if isinstance(end, dict) else end) for end in one.get("faces") or one["who"])) if part))
        for word in one["said"]:
            rows += word_rows(word, one["at"])
        value = lambda what, words: rows.extend(_hung([("  %s: " % ui_text("discuss.round." + what), "dim")], [(words, "loc_repo")], width))  # noqa: E731
        if one["result"]:
            value("result", one["result"])
        elif one["until"]:
            rows += _hung([("  ", "")], [(_came_to(one)[1][0], "lvl_y")], width)
        else:
            rows.append([("  " + _talk("unwritten"), "lvl_y")])
        if one["result"] or one["dissent"]:
            value("dissent", one["dissent"] or ui_text("discuss.round.nothing"))
        if one["steps"] and fold(str(one["n"]), "%s %d" % (ui_text("discuss.round.steps"), len(one["steps"]))):
            for line in one["steps"]:
                rows += step(one, line, "    ")
            if one["basis"]:
                value("basis", one["basis"])
    standing = [(kind, found["items"][kind]) for kind, _numbered in KINDS if found["items"][kind]]
    head(_talk("so_far"))
    labels = ["%s %d" % (ui_text("discuss.part." + kind), len(items)) for kind, items in standing]
    wide = max(map(_cells, labels), default=0)
    for label, (_kind, items) in zip(labels, standing):
        for at, item in enumerate(items):
            text = label if not at else ""
            rows += _hung([("  " + text + " " * (wide - _cells(text) + 2), "dim")], [(item, "loc_repo")], width)
    if fold("doc", _talk("whole")):
        rows += whole
    return rows, hits


def with_talk(directions, talk):
    """The work tab's boxes with the discussion among them: the open direction checks (they wait for an answer), the discussion
    while it is open, then what has ended."""
    if talk is None:
        return directions
    at = len(directions) if talk["done"] else next((i for i, box_ in enumerate(directions) if box_.get("done") is True), len(directions))
    return [*directions[:at], talk, *directions[at:]]
