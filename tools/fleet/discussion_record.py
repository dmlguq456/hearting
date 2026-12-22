"""The record of a discussion with the person (12-22): one document that grows while they talk.

The person: "실질적으로 사용자과 토론을 하는 라우팅도 그닥 없는듯", "방금 같은 경우를 하고 싶다 이거지". The talk itself stays in
the window; what it settles is written here a line at a time by ``hearting run discuss`` (``utilities/discuss.py``), and the
work tab's DISCUSSION box reads it back (:func:`box`). No route, gate or question belongs to it.

The document is ``<artifact root>/research/<date>_<title>/DISCUSSION.md``: a front matter (``discussion: open|ended``, the
session it belongs to, when it started and ended), its title, then the parts of :data:`KINDS`, each a list. An item is one bold
line, the person's words after it in double quotes as they were said, and what the agent put forward after a ``제안:`` /
``Proposed:`` mark. A part stands only while it has an item. An edit changes only the part it names; every other byte stays, so
the person or the agent may write in the file too.

A session finds its record by a small pointer in the state folder (``hearting/discussions/<harness>-<session>.json``: the path
alone), and the record's own ``session:`` line has the last word: a record that another session took over is no longer this
one's. A record that is missing, broken or not a file gives no box; nothing is guessed in its place.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import stat
import tempfile
import textwrap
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


def pointed(harness, sid):
    """The record this session's pointer names (whatever stands there), or None."""
    path = pointer_path(harness, sid)
    try:
        value = json.loads(_read(path, 4096)) if path else None
    except (OSError, ValueError):
        return None
    record = value.get("record") if isinstance(value, dict) else None
    return record if isinstance(record, str) and os.path.isabs(record) else None


def point(harness, sid, record):
    _write(pointer_path(harness, sid), json.dumps({"record": record}, ensure_ascii=False) + "\n", 0o600)


@contextlib.contextmanager
def _writing():
    """One write at a time, so lines added by commands that run side by side all stand."""
    folder = _state_folder()
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, ".lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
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
    """``{"front", "head", "title", "parts": [{"heading", "kind", "body"}]}`` of a record's text; :class:`Broken` where it is none."""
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
        fence ^= line.lstrip().startswith(("```", "~~~"))
        if not fence and re.match(r"##\s+\S", line):
            parts.append({"heading": line, "kind": kind_of(line[2:].strip().rstrip("#")), "body": []})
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
    """The record at ``path``: ``{"path", "title", "state", "session", "ended_at", "items": {kind: [headline]}, "text"}``.
    :class:`Broken` or ``OSError`` where it cannot be read as one."""
    text = _read(path, LIMIT)
    record = parse(text)
    front, items = record["front"], {kind: [] for kind, _numbered in KINDS}
    for part in record["parts"]:
        if part["kind"]:
            items[part["kind"]] += [line for _at, line in _headlines(part) if line]
    harness, sid = _SESSION.match(front["session"]).groups()
    return {"path": path, "title": one_line(record["title"], 200), "state": front["discussion"], "session": (harness, sid),
            "ended_at": _clock(front.get("ended")), "items": items, "text": text}


def _clock(value):
    try:
        return datetime.fromisoformat(value).timestamp() if value else None
    except ValueError:
        return None


def mine(harness, sid):
    """This session's record as :func:`load` reads it, None without one (or once another session took it over);
    :class:`Broken` or ``OSError`` where its pointer names a record that cannot be read."""
    path = pointed(harness, sid)
    if path is None:
        return None
    found = load(path)
    return found if found["session"] == (harness, sid) else None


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
def _editing(path, room=0):
    """The record at ``path``, written back as it was changed (nothing is written where the change raised, or where it would leave
    less than ``room`` of :data:`LIMIT`: :class:`Full`)."""
    with _writing():
        record = parse(_read(path, LIMIT))
        yield record
        text = _compose(record)
        if len(text.encode("utf-8")) > LIMIT - room:
            raise Full("full")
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
        before = record["parts"][at - 1]["body"] if at else record["head"]
        if before and before[-1].strip():
            before[-1] = before[-1].rstrip("\r\n") + "\n"
            before.append("\n")
        part = {"heading": "## %s\n" % ui_text("discuss.part." + kind), "kind": kind, "body": []}
        record["parts"].insert(at, part)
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


# -- the panel ----------------------------------------------------------------------------------------------------

def document(text):
    """The record's lines without its front matter (the popup's, and the command's own print)."""
    lines = text.splitlines()
    return lines[next(i for i in range(1, len(lines)) if lines[i].strip() == "---") + 1:]


def counts_line(items):
    return " · ".join(ui_text("discuss.count." + kind, n=len(items[kind])) for kind in ("decided", "dissent", "open"))


def box(harness, sid, now):
    """``(entry, watched)``: the work tab's box of this session's discussion, worded from its record alone, or None.

    While it is open: the newest decision, what is disputed and what is still open, each with its count and only where there is
    one. Once it ended (``✓``): the same, and the roadmap's lines; it stays :data:`ENDED_SECONDS`. ``watched`` are the files a
    change of which draws the panel again. A record that cannot be read gives no box."""
    watched = [path for path in (pointer_path(harness, sid), pointed(harness, sid)) if path]
    try:
        found = mine(harness, sid)
        if found is None:
            return None, watched
        done, items = found["state"] == "ended", found["items"]
        if done and (found["ended_at"] is None or not 0 <= now - found["ended_at"] <= ENDED_SECONDS):
            return None, watched
        word = lambda key, **fields: ui_text("fleet.session_panel.talk_" + key, **fields)  # noqa: E731
        lines = []
        if items["decided"]:
            lines.append({"field": "result", "label": word("decided", n=len(items["decided"])), "text": items["decided"][-1]})
        if items["dissent"]:
            lines.append({"field": "dissent", "label": word("dissent", n=len(items["dissent"])), "text": " · ".join(items["dissent"])})
        if items["open"]:
            lines.append({"field": "remaining", "label": word("open", n=len(items["open"])), "text": " · ".join(items["open"])})
        if done and items["roadmap"]:
            lines.append({"field": "next", "label": word("roadmap"), "text": " · ".join(items["roadmap"])})
        entry = {"id": "talk", "kind": "talk", "done": done, "mark": "✓" if done else "⇄",
                 "title": found["title"] or word("untitled"),
                 "note": ui_text("fleet.session_panel.discussion_done") if done else "", "lines": lines,
                 "path": found["path"], "stamp": str(os.stat(found["path"]).st_mtime_ns)}
        json.dumps(entry, ensure_ascii=False).encode("utf-8")
        return entry, watched
    except (OSError, ValueError):
        return None, watched


def popup_rows(harness, sid, width):
    """The record as the popup reads it: its place, then the document drawn at ``width`` cells; None without one that reads."""
    from .explorer import transcript
    try:
        found = mine(harness, sid)
    except (OSError, ValueError):
        return None
    if found is None:
        return None
    return [*transcript.wrap_spans([(found["path"], "dim")], width), [], *transcript.doc_rows(document(found["text"]), width)]


def with_talk(directions, talk):
    """The work tab's boxes with the discussion among them: the open direction checks (they wait for an answer), the discussion
    while it is open, then what has ended."""
    if talk is None:
        return directions
    at = len(directions) if talk["done"] else next((i for i, box_ in enumerate(directions) if box_.get("done") is True), len(directions))
    return [*directions[:at], talk, *directions[at:]]
