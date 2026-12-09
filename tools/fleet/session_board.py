"""The project's memo board (12-08): ``<artifact root>/board.md``, the notes the person and the agents keep together.

12-09 (sian SIAN-PANEL-BOARD-SKIM-1209; the person: "이걸 내가 정독하려고 만든건 아닐거 아냐"): a board to skim. ``parse`` is the one
reading rule (the drawing reads by it, and the writing command and the line edits after it are to): a ``##`` heading is a part, one line
under it one item, at most ``LINE_CELLS`` cells, ``PART_ITEMS`` of them shown per part, and a Markdown link at its end its detail. The
records tab's BOARD popup is the summary lines (``summary_rows``, from the records that stand, never written) over the board's list
(``board_entries``: one row per item, cut, the rest of a part folded, what runs over counted on top); an item's link opens in the popup
(``link_rows``). The file is never rewritten for it. ``open_board``/``save_board`` are the panel's `e`: the person's copy written only
over the board it was read from; ``changed_lines`` are what the stewards are told. No process but a read-only ``git log``.

12-09 (part 2, the writing path; the person: "기억에 의존하면 또 이렇게 하겠지 뭐"): whoever writes meets the rule where they write. A
new board starts with the rule in one comment line (``template``); ``add_line``/``drop_line``/``change_line`` are the line edits the
``hearting run board`` command (``utilities/board.py``) and the popup's line keys write through: each reads the board by ``parse``,
changes that one line (an item is pointed at by its key, its order among the same lines in its part, and its line as written,
checked again on the board read right before the write) and keeps every other byte; an item gone or changed meanwhile is not
written over (another line changed is no conflict). Every write
(the person's `e` too) holds ``.runtime/board.lock``, reads the board again right before it replaces it, swaps it whole and keeps the
bytes it replaced in one copy (``.runtime/board.md.bak``), as ``utilities/backlog.py``. A board with no rule line gets it on top the
first time a line edit writes it; reading never writes, and no line already written is cut or rewritten.
"""
import difflib
import fcntl
import hashlib
import json
import os
import re
import stat
import tempfile
import time

from .collectors import project_status
from .config import ui_text
from .explorer import transcript
from .explorer.grid import cell_width
from .explorer.output import cell_width as _width

BOARD_NAME = "board.md"
TEXT_LIMIT = 48 * 1024        # bytes of the board the panel reads and edits (a backend request holds 64 KiB)
SESSIONS = 4                  # sessions the summary lists before `+N`
CARDS = 3                     # session cards whose next step it lists
CARD_FILES = 200              # newest card files looked at
CARD_AGE = 86400.0            # a card older than a day says nothing of what comes next
CHANGED_LINES = 30            # changed lines a steward's notice carries before `… +N`
LINE_CHARS = 200
COPIES = os.path.join(".runtime", "board-copies")   # the person's copies (one per `e`): gone once saved, else listed in the popup
# 12-09: the two numbers of the board (sian §3.1). One line is 60 cells, as a backlog title (`utilities/backlog.py` TITLE_COLUMNS: one
# number on both boards); a part shows five. There is no limit on the whole board: a window's screen is not a number a writer can keep.
LINE_CELLS = 60
PART_ITEMS = 5
PANEL_TEXT = 200              # characters of an item the records tab's answer carries
DETAIL_LINES = 12             # an item's detail lines (indented, fenced: an older board's) shown under it when it is opened
LINK_LIMIT = 64 * 1024        # bytes of a linked file the popup reads
LOCK = os.path.join(".runtime", "board.lock")       # (12-09: every write of the board holds it; under the root's runtime folder)
BACKUP = os.path.join(".runtime", "board.md.bak")   # the bytes the last write replaced (one copy)
LOCK_WAIT = 10.0              # seconds a write waits for another write's lock (a test may shorten it)
TRIES = 3                     # reads of a board that changes while a write is made, before the write gives up
_HEAD = re.compile(r"^[ \t]*<!--.*\bhearting run board\b.*-->[ \t\r]*$", re.M)
_MARK = re.compile(r"^(?:[-*+]|\d+[.)])\s+")
# (`refused_char`; written in escapes, so the popup's input line drops by this very pattern: `measure`. 12-10: a surrogate with no
# pair, which JSON carries and no file holds as words, is refused with them)
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069\ufeff\ud800-\udfff]")
_PART = re.compile(r"^#{2,6}\s+(.*?)\s*#*\s*$")
_TITLE = re.compile(r"^#(?:\s|$)")
_LINE = re.compile(r"^(?:[-*+]|\d+[.)])\s+(.*)$")
_RULE = re.compile(r"^(?:-{3,}|\*{3,}|_{3,})$")
_FENCE = re.compile(r"^(`{3,}|~{3,})")
_DESTINATION = re.compile(r"""\s*(?:<([^<>\n]*)>|(\S+))(?:\s+(?:"[^"]*"|'[^']*'|\([^()]*\)))?\s*$""")   # a path, `<a path>`, and a title
_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


def board_path(root):
    return os.path.join(root, BOARD_NAME)


def _read_file(path, limit):
    """At most ``limit`` + 1 bytes of the file ``path``; None when there is none. A link is not followed, and only a file is read
    (a FIFO is opened without waiting on a writer, and is not read)."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as source:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(os.path.basename(path) + " is not a file")
        return source.read(limit + 1)


def _read(root):
    """``(bytes, sha256)`` of the board, at most ``TEXT_LIMIT`` + 1 bytes; ``(None, "")`` when there is none. A link is not followed."""
    raw = _read_file(board_path(root), TEXT_LIMIT)
    return (None, "") if raw is None else (raw, hashlib.sha256(raw).hexdigest())


def _text(raw):
    """The board's words as read: its first ``TEXT_LIMIT`` bytes, a torn last line left off where the board is longer."""
    text = raw[:TEXT_LIMIT].decode("utf-8", "replace")
    return text[:text.rfind("\n") + 1] if len(raw) > TEXT_LIMIT else text


# -- the reading rule (12-09, sian §3.1) ----------------------------------------------------------------------------------------
#
# ``## `` (or a deeper heading) is a part; under it each line that starts with ``- `` (``*``, ``+``, ``1.`` too) is one item, and so
# is a line of plain words (nothing is lost). The words before the first part, a ``#`` title, a comment, a rule and a blank line are
# no item; a list line before the first part is an item of a part with no name (a board with no part still lists). An indented line
# and a fenced block are the detail of the item right above them (how an older board is read; the board is written in single
# lines). A Markdown link at an item's end, ``[›](path)`` or ``[words](path)``, is the item's detail: its path is the item's ``link``
# and its words (``›`` none) end the item's words. (12-09, the review of #2236: a path may hold matched parentheses, stand in ``<…>``
# with blanks, or have a title (a picture is no link); on a board whose fence is left open to its end, a part's heading ends a fence;
# a Setext underline is no item; a byte order mark is no word.)

def cells(text):
    """The cells ``text`` takes on the panel (Fleet's measure)."""
    return sum(cell_width(char) for char in text)


def _tail_link(body):
    """``(start, words, destination)`` of the Markdown link that ends ``body``, its destination's parentheses matched; else None."""
    body, depth = body.rstrip(), 0
    for at in range(len(body) - 1, -1, -1) if body.endswith(")") else ():
        depth += {")": 1, "(": -1}.get(body[at], 0)
        if depth == 0:
            start = body.rfind("[", 0, at - 1) if body[at - 1:at] == "]" else -1
            if start < 0 or "]" in body[start + 1:at - 1] or body[start - 1:start] in ("\\", "!"):
                return None             # (an escaped `[`, or a picture: no link of the item's)
            return start, body[start + 1:at - 1], body[at + 1:-1]
    return None


def _item(body, index, raw):
    link, words, found = None, body, _tail_link(body)
    path = found and _DESTINATION.match(found[2])
    if path:
        link = (path.group(1) if path.group(1) is not None else path.group(2)).split("#", 1)[0].strip()
        label = found[1].strip()
        if _SCHEME.match(link) or not link:
            # (a link that is no path to open, a web address or `#…`, leaves its words, and no part of its destination, in the item's)
            link, words = None, body[:found[0]] + found[1]
        else:
            words = body[:found[0]].rstrip() + ("" if label in ("", "›", ">") else " " + label)
    return {"text": transcript.clean(project_status._plain(words)), "link": link, "more": [], "line": index, "raw": raw,
            "own": [index], "blank": []}


def parse(text, ends=False):
    """The board's parts as the reading rule reads them, in the file's order: ``[{id, name, line, items}]``, an item
    ``{key, text, link, more, line, end, raw, own, blank}``. ``line`` is the 0-based line the part's heading or the item stands on
    (``None`` for the part with no name), ``end`` the line after the item's last detail line (12-09, part 2: what a line edit takes out
    with it), ``raw`` the item's line as written, ``more`` its detail lines (``str.splitlines`` numbers the lines). ``own`` (12-10, the
    review of #2239 🟡2) is every line the rule gives the item, its own, its indented lines and a fenced block's every line, and
    ``blank`` the blank lines after it outside a comment: a comment, a ``#`` title, a rule or a Setext underline between an item and
    its detail lines is no one's and stays where an item goes. ``id`` and ``key`` are short
    names made of the part's name and the item's line as written (as the STATUS list's: ``i:<part>:<line>[:N]``), so a choice follows
    the same line when the board is read again, whatever other line goes (12-09: two lines of the same words and other links are two
    keys; the line edits point at an item by its key). A board whose fence is left open to its end is read once more with ``ends``: a
    part's heading then ends a fence (the parts after it stand); a board whose fences all close is read as written, a ``## `` line in
    a code block being code."""
    from .session_status import _group_ids, _item_key
    parts, part, item, fence, comment = [], None, None, None, False
    for index, raw in enumerate(text[1:].splitlines() if text.startswith("\ufeff") else text.splitlines()):
        line = raw.rstrip().expandtabs(4)
        stripped = line.strip()
        if ends and fence and raw[:1] not in (" ", "\t") and _PART.match(stripped):
            fence = None                # (on a board left open to its end, a part's heading ends a fence: the parts after it stand)
        if fence:
            if stripped.startswith(fence) and not stripped.strip(fence[0]):
                fence = None
            elif item is not None and stripped:
                item["more"].append(line)
            if item is not None:
                item["end"] = index + 1
                item["own"].append(index)
            continue
        if comment:
            comment = "-->" not in stripped
            continue
        if not stripped:
            if item is not None:
                item["blank"].append(index)
            continue
        opened = _FENCE.match(stripped)
        if opened:
            fence = opened.group(1)
            if item is not None:
                item["end"] = index + 1
                item["own"].append(index)
            continue
        if stripped.startswith("<!--"):
            comment = "-->" not in stripped
            continue
        indented = raw[:1] in (" ", "\t")
        if indented and item is not None:
            item["more"].append(line)
            item["end"] = index + 1
            item["own"].append(index)
            continue
        head = None if indented else _PART.match(stripped)
        if head:
            name = re.sub(r"(?:^|\s)#+$", "", stripped.lstrip("#").strip())        # (`## C#` is `C#`: a closing `#` follows a blank)
            part, item = {"name": transcript.clean(project_status._plain(name)), "line": index, "items": []}, None
            parts.append(part)
            continue
        if _TITLE.match(stripped) or _RULE.match(stripped) or not stripped.strip("=") or not stripped.strip("-"):
            continue                    # (and a Setext underline, `===` or `--`)
        bullet = _LINE.match(stripped)
        if part is None and not bullet:
            continue                    # (the words before the first part: the older template's line, a note on the board itself)
        if part is None:
            part = {"name": "", "line": None, "items": []}
            parts.append(part)
        found = dict(_item(bullet.group(1) if bullet else stripped, index, raw), end=index + 1)
        if found["text"] or found["link"]:
            item = found
            part["items"].append(item)
    if fence and not ends:
        return parse(text, ends=True)
    for part, gid in zip(parts, _group_ids(parts)):
        part["id"], taken = gid, {}
        for found in part["items"]:
            taken[found["raw"]] = taken.get(found["raw"], 0) + 1
            found["key"] = _item_key(gid, found["raw"], taken[found["raw"]])
    return parts


def counts(parts):
    """``{over, hidden, items}``: the items longer than ``LINE_CELLS``, the ones past ``PART_ITEMS`` in their part, and all of them."""
    return {"over": sum(1 for part in parts for item in part["items"] if cells(item["text"]) > LINE_CELLS),
            "hidden": sum(max(0, len(part["items"]) - PART_ITEMS) for part in parts),
            "items": sum(len(part["items"]) for part in parts)}


def find(parts, key):
    """The item ``key`` names, else None."""
    return next((item for part in parts for item in part["items"] if item["key"] == key), None)


def read_parts(root):
    """The board's parts (``parse``), or None where there is no board. Raises ``OSError`` where it cannot be read."""
    raw, _sign = _read(root)
    return None if raw is None else parse(_text(raw))


def panel_value(root):
    """The records tab's BOARD part: whether the board stands, its items, whether it runs over (``over``: a line past ``LINE_CELLS``
    or a part past ``PART_ITEMS``) and its first ``PART_ITEMS`` items in the file's order (``{text, key, link}``)."""
    try:
        parts = read_parts(root)
    except OSError:
        parts = None
    if parts is None:
        return {"has_doc": False, "total": 0}
    tally = counts(parts)
    first = [item for part in parts for item in part["items"]][:PART_ITEMS]
    return {"has_doc": True, "total": tally["items"], "over": bool(tally["over"] or tally["hidden"]),
            "items": [{"text": item["text"][:PANEL_TEXT], "key": item["key"], **({"link": True} if item["link"] else {})} for item in first]}


def over_row(tally, width):
    """The line over a board that runs over: ``! lines over 38 · hidden items 18 · one line 60 cells · five a part``; None where it does not."""
    said = [ui_text(name, n=tally[key]) for key, name in (("over", "fleet.board.over"), ("hidden", "fleet.board.hidden")) if tally[key]]
    if not said:
        return None
    return transcript._cut([("! ", "lvl_y"), (" · ".join(said), "lvl_y"),
                            (" · " + ui_text("fleet.board.rule", cells=LINE_CELLS, items=PART_ITEMS), "dim")], width)


def board_entries(parts, width, line=None):
    """The board's list screen at ``width`` cells as entries (``session_status._entry``; the host lays them out with
    ``status-list.cjs``, as the STATUS list): the line over a board that runs over, then each part's head (its name and count) and
    one row per item, cut with ``…`` (its whole words come with it, to open in place) and ``›`` at the right end of an item with a
    link (Enter opens it); a part's items past ``PART_ITEMS`` stand only while its ``+N more ▸`` is open. With ``line``, an item's
    words are cut at ``line`` cells whether it has a link or not (``hearting run board`` draws the board as 60-cell lines).
    12-10 (part 3, the popup's line keys): a part's head can be chosen (``h:<id>``, its ``name``, ``head``: the host puts the choice's
    mark in front of it), and an item carries what a line edit points at it with and what `c` fills its input line with (``edit``)."""
    from . import session_status as status
    width = max(8, int(width))
    out, over = [], over_row(counts(parts), width)
    if over:
        out += [status._entry([over]), status._entry([[]])]
    for part in parts:
        items, gid = part["items"], part["id"]
        if part["name"]:
            out.append({**status._entry([status._cut_row([(part["name"], "sect"), (" %d" % len(items), "dim")], width - 2)], key="h:" + gid),
                        "name": part["name"], "head": True})
        for index, item in enumerate(items):
            later = index >= PART_ITEMS
            lead, room = [status._SLOT, ("· ", "dim")], width - (2 if item["link"] else 0)
            if line is not None:
                room = min(room, cells(status._SLOT[0]) + 2 + line)
            whole = lead + [(item["text"], "soft")]
            row = status._cut_row(whole, room)
            cut = cells("".join(text for text, _key in row)) < cells("".join(text for text, _key in whole))
            if item["link"]:
                row = row + [(" " * (room - cells("".join(text for text, _key in row))), None), (" ›", "dim")]
            more = None if item["link"] else _detail_rows(item["more"], width)
            out.append({**status._entry([row], key=item["key"], group=gid if later else None, when="open" if later else None,
                                        text=item["text"] if cut and not item["link"] else None, more=more, link=bool(item["link"])),
                        "edit": edit_of(item)})
        if len(items) > PART_ITEMS:
            more = ui_text("fleet.board.more", n=len(items) - PART_ITEMS)
            out.append(status._entry([status._cut_row([status._SLOT, (more + " ▸", "soft")], width)], key="a:" + gid, group=gid,
                                     alt=[status._cut_row([status._SLOT, (ui_text("fleet.board.fold") + " ▾", "soft")], width)]))
        out.append(status._entry([[]]))
    if not parts:
        out.append(status._entry([[(ui_text("fleet.board.empty"), "dim")]]))
    return out


def _detail_rows(lines, width):
    """An item's detail lines (indented, fenced) as the rows under it while it is open: four cells in, dim, ``… +N`` past ``DETAIL_LINES``."""
    rows = [[("    ", None)] + row for line in lines[:DETAIL_LINES]
            for row in transcript.wrap_spans([(transcript.clean(line.strip()), "dim")], max(8, width - 4))]
    if len(lines) > DETAIL_LINES:
        rows.append([("    ", None), ("… +%d" % (len(lines) - DETAIL_LINES), "dim")])
    return rows


def doc_rows(root, width):
    """The board at ``width`` cells, as the STATUS popup draws a document; without one, the word that `e` makes it."""
    raw, _sign = _read(root)
    if raw is None:
        return [[(ui_text("fleet.board.none"), "dim")]]
    rows = transcript.doc_rows(raw[:TEXT_LIMIT].decode("utf-8", "replace").splitlines(), width)
    return rows + ([[("… 48 KiB", "dim")]] if len(raw) > TEXT_LIMIT else []) + _copy_rows(root, width)


# -- an item's link (12-09, sian §3.3) --------------------------------------------------------------------------------------------

def _repository(folder):
    """The top of the git checkout ``folder`` is in (where its ``.git`` stands), else None. Nothing is run."""
    folder = os.path.abspath(folder or "/")
    while not os.path.lexists(os.path.join(folder, ".git")):
        if os.path.dirname(folder) == folder:
            return None
        folder = os.path.dirname(folder)
    return folder


def _bases(root, cwd):
    """The places a link may be opened under: the artifact root, then the repository of ``cwd`` and the root's own checkout."""
    return [os.path.abspath(root)] + [top for top in (_repository(cwd), _repository(root)) if top]


def _open_under(base, path):
    """A descriptor of the file ``path`` (under ``base``), opened one name at a time from ``base``'s own folder with none of the names a
    symbolic link: a name swapped for one after ``link_path`` looked is refused here, the same on Linux and macOS (no ``/proc``). A
    FIFO is not waited on; only a file is opened."""
    flags, folder = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0), getattr(os, "O_DIRECTORY", 0)
    fd, names = os.open(os.path.realpath(base), os.O_RDONLY | folder), os.path.relpath(path, base).split(os.sep)
    try:
        for name in names[:-1]:
            fd, up = os.open(name, flags | folder, dir_fd=fd), fd
            os.close(up)
        found = os.open(names[-1], flags, dir_fd=fd)
    finally:
        os.close(fd)
    if not stat.S_ISREG(os.fstat(found).st_mode):
        os.close(found)
        raise OSError(path + " is not a file")
    return found


def link_path(root, cwd, link):
    """The file an item's ``link`` names, or None where it may not be opened. A path is opened only under the artifact root (a
    relative one is the board's own, then the repository's) or the repository (of ``cwd``, or the root's own checkout), and with no
    symbolic link on its way from there (the board's own reading follows none either)."""
    if not isinstance(link, str) or not link or "\0" in link or len(link) > 1024:
        return None
    bases = _bases(root, cwd)
    candidates = [link] if os.path.isabs(link) else [os.path.join(base, link) for base in bases]
    allowed, refused = [], False
    for candidate in (os.path.normpath(path) for path in candidates):
        base = next((base for base in bases if os.path.commonpath([candidate, base]) == base), None)
        real = base and os.path.normpath(os.path.join(os.path.realpath(base), os.path.relpath(candidate, base)))
        if base and os.path.realpath(candidate) == real:
            if os.path.lexists(candidate):
                return candidate
            allowed.append(candidate)
        else:
            refused = refused or os.path.lexists(candidate)
    # (none there: a path that stands where it may not be opened is refused as such, else the first place it may be read from)
    return None if refused or not allowed else allowed[0]


def link_rows(root, cwd, key, width):
    """``(rows, reason, link)`` of the item ``key`` and the file it links to, at ``width`` cells: the item's whole words, its detail
    lines and the link on top, then the file as a document, or the words that say why it is not opened (``reason``: ``link-outside``,
    outside the artifact root and the repository or through a symbolic link; ``link-unread``), so a cut item is read whole whatever
    becomes of its link (12-09). ``rows`` is None only where there is no such item with a link (``no-item``)."""
    try:
        parts = read_parts(root)
    except OSError:
        parts = None
    item = find(parts or [], key)
    if item is None or not item["link"]:
        return None, "no-item", ""
    width, link = max(1, int(width)), item["link"]
    rows = (transcript.wrap_spans([(item["text"], "sect")], width) + _detail_rows(item["more"], width)
            + [transcript._cut([(link, "dim")], width), []])
    said = lambda words: rows + [transcript._cut([(ui_text(words, path=link), "dim")], width)]
    path = link_path(root, cwd, link)
    if path is None:
        return said("fleet.session_panel.board_link_outside"), "link-outside", link
    try:
        # (opened from the place it was checked under, name by name: the check and the read are of the same file)
        fd = _open_under(next(base for base in _bases(root, cwd) if os.path.commonpath([path, base]) == base), path)
        with os.fdopen(fd, "rb") as source:
            raw = source.read(LINK_LIMIT + 1)
    except (OSError, StopIteration):
        return said("fleet.session_panel.board_link_unread"), "link-unread", link
    rows += transcript.doc_rows(raw[:LINK_LIMIT].decode("utf-8", "replace").splitlines(), width)
    return rows + ([[("… 64 KiB", "dim")]] if len(raw) > LINK_LIMIT else []), "", link


def _copy_rows(root, width, entry=False):
    """The person's copies still beside the board (one not saved, or under edit now): how many, and the newest one's place (as one
    entry of the list screen with ``entry``)."""
    try:
        names = sorted((name for name in os.listdir(os.path.join(root, COPIES)) if name.endswith(".md")), reverse=True)
    except OSError:
        return []
    if not names:
        return []
    row = transcript._cut([(ui_text("fleet.board.copies", n=len(names), path=os.path.join(COPIES, names[0])), "lvl_y")], width)
    return [{"rows": [row]}] if entry else [[], row]


def popup_doc(root, width, now, want_list=False):
    """``(rows, title, has_doc, listing)``: the popup's document part, its title (``BOARD · <age>``) and, when asked, its list screen
    (12-09: ``board_entries``; None without a board). With a list, ``rows`` is a function that makes the document's rows (only an
    answer that has to leave the list out calls it)."""
    try:
        info = os.stat(board_path(root))
        at, size = info.st_mtime, info.st_size
    except OSError:
        at, size = None, 0
    from .explorer.live import _ago
    age = (_ago(at, now) or "") if at is not None else ""
    title = "BOARD" + (" · " + age if age else "")
    parts = read_parts(root) if want_list else None
    if parts is None:
        return doc_rows(root, width), title, at is not None, None
    cut = [{"rows": [[("… 48 KiB", "dim")]]}] if size > TEXT_LIMIT else []
    return (lambda: doc_rows(root, width)), title, True, board_entries(parts, width) + cut + _copy_rows(root, width, entry=True)


def gather(vm, cwd, root, now):
    """The summary's facts for the repository of ``cwd`` (artifact root ``root``), every line by one rule: the sessions whose folder
    is in it (the git common folder, as the cards, requests and stewards), never Fleet's project name, which two repositories may
    share. From Fleet's ``vm`` their TITLE · NOW, the questions they (or this root's routes) wait on and this root's routes ended
    today; from the other records the cards' next steps, the open requests to them and today's merged PRs."""
    from .collectors import steward
    from .session_tags import assigned_tag
    repository, midnight = steward._repository_key(cwd), _midnight(now)
    keys = {(str(row.harness or "").lower(), row.session_id) for row in steward._projection_sessions()
            if repository and row.session_id and steward._repository_key(row.cwd) == repository}
    tags = {str(tag) for tag in (assigned_tag(*key) for key in keys) if tag}
    here = lambda rid: bool(isinstance(rid, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", rid)
                            and os.path.isfile(os.path.join(root, ".runtime", "routes", rid + ".json")))
    return {"sessions": [(row.get("tag"), row.get("title"), row.get("now")) for row in getattr(vm, "sessions", ()) or () if str(row.get("tag")) in tags],
            "steps": _or([], lambda: card_steps(repository, now, assigned_tag) if repository else []),
            "questions": sum(1 for q in getattr(vm, "questions", ()) or () if not q.get("older") and not q.get("sent")
                             and (str(q.get("session_tag")) in tags or here(q.get("route_id")))),
            "requests": _or(0, lambda: open_requests({"%s:%s" % key for key in keys})),
            "routes": sum(1 for route in getattr(vm, "routes", ()) or () if route.get("state") == "done"
                          and (route.get("result_at") or 0) >= midnight and here(route.get("id"))),
            "prs": _or([], lambda: merged_today(cwd, now))}


def _or(default, read):
    """One record the summary reads, or ``default`` where it cannot be read: the other lines still stand."""
    try:
        return read()
    except Exception:  # noqa: BLE001 -- an unreadable record is a line with nothing in it
        return default


def _midnight(now):
    day = time.localtime(now)
    return time.mktime((day.tm_year, day.tm_mon, day.tm_mday, 0, 0, 0, 0, 0, -1))


def card_steps(repository, now, tag_of):
    """``[(tag, first next step)]`` of the newest card of each session of ``repository`` written within a day (newest first)."""
    import session_card_format
    import session_tidy
    from .collectors import steward
    try:
        files = sorted((session_tidy.state_root() / "cards").glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return []
    out, seen = [], set()
    for path in files[:CARD_FILES]:
        card = session_tidy.read_json(path)
        author = card.get("author") if isinstance(card, dict) else None
        if not isinstance(author, dict) or not isinstance(card.get("body"), str):
            continue
        key, at = (str(author.get("harness") or ""), str(author.get("sid") or "")), card.get("authored_at_epoch")
        if (key in seen or not isinstance(at, (int, float)) or now - at > CARD_AGE
                or not card.get("cwd") or steward._repository_key(card["cwd"]) != repository):
            continue
        seen.add(key)
        step = next((line.strip().lstrip("-*+• ").strip() for found, _title, text in session_card_format._sections(card["body"])
                     if found == "next_actions" for line in text.splitlines() if line.strip()), "")
        if step:
            out.append((tag_of(*key), step))
        if len(out) >= CARDS:
            break
    return out


def open_requests(keys):
    """How many requests to sessions ``keys`` (``harness:sid``) are still open or partly answered."""
    import peer_request
    count = 0
    for request_id, (_requester, recipient) in peer_request._index().items():
        if recipient in keys:
            record = peer_request.load(request_id)
            count += bool(record and record.get("state") in peer_request._OPEN_STATES)
    return count


def merged_today(cwd, now):
    """The PR numbers merged into the main line today (its `Merge pull request #N` commits; read only, nothing fetched)."""
    import campaign_document
    git = campaign_document._GitPass(budget=1)
    base = git.base(cwd)
    if not base:
        return []
    code, out = git._run(cwd, "log", "--first-parent", "--format=%s", "--since=" + time.strftime("%Y-%m-%d 00:00", time.localtime(now)), base)
    found = (campaign_document._MERGED_PR.match(line) for line in out.splitlines()) if code == 0 else ()
    return [int(match.group(1)) for match in found if match]


def summary_rows(facts, width):
    """The summary lines at ``width`` cells from ``facts``: ``sessions`` ``[(tag, title, now)]``, ``steps`` ``[(tag, step)]``,
    ``questions``, ``requests``, ``routes`` (ended today), ``prs`` (merged today); then the rule over the board."""
    words = {name: ui_text("fleet.board." + name) for name in ("doing", "next", "waiting", "done")}
    pad = max(sum(cell_width(c) for c in word) for word in words.values()) + 1
    tagged = lambda tag: [("[%s] " % tag, "dim")] if tag else []

    def line(name, parts, first=True):
        lead = words[name] if first else ""
        lead += " " * (pad - sum(cell_width(c) for c in lead))
        return transcript._cut([(lead, "sect" if first else None)] + [(transcript.clean(t), k) for t, k in parts], width)
    rows, sessions = [], facts.get("sessions") or []
    for i, (tag, title, now) in enumerate(sessions[:SESSIONS]):
        rows.append(line("doing", tagged(tag) + [(title or "—", "soft")] + ([(" · " + now, "dim")] if now else []), i == 0))
    if len(sessions) > SESSIONS:
        rows.append(line("doing", [("+%d" % (len(sessions) - SESSIONS), "dim")], False))
    if not sessions:
        rows.append(line("doing", [("—", "dim")]))
    for i, (tag, step) in enumerate(facts.get("steps") or [("", "—")]):
        rows.append(line("next", tagged(tag) + [(step, "soft" if tag else "dim")], i == 0))
    rows.append(line("waiting", [(ui_text("fleet.board.waiting_line", questions=facts.get("questions", 0),
                                          requests=facts.get("requests", 0)), "lvl_y" if facts.get("questions") else "soft")]))
    prs = " ".join("#%d" % n for n in facts.get("prs") or ()) or "0"
    rows.append(line("done", [(ui_text("fleet.board.done_line", routes=facts.get("routes", 0), prs=prs), "soft")]))
    lead = "── " + BOARD_NAME + " "
    return rows + [transcript._cut([(lead + "─" * max(0, width - len(lead)), "dim")], width)]


def _held_copies(folder):
    """The copies of ``folder`` a running command still names on its command line (an editor is out on one): their paths,
    else an empty set where ``/proc`` cannot be read."""
    folder, held = os.path.abspath(folder), set()
    try:
        pids = os.listdir("/proc")
    except OSError:
        return held
    for pid in pids:
        if not pid.isdigit():
            continue
        try:
            with open(os.path.join("/proc", pid, "cmdline"), "rb") as source:
                for arg in source.read().split(b"\0"):
                    name = os.fsdecode(arg)
                    if name.endswith(".md") and os.path.dirname(os.path.abspath(name)) == folder:
                        held.add(os.path.abspath(name))
        except OSError:
            continue
    return held


def _drop_same(folder, text):
    """The copies beside the board whose text is still the board's own (a quick `:q`, an ``open`` cut off before its answer)
    go; the person's own words, a copy an editor is out on and one that cannot be read as text all stay."""
    try:
        names = [name for name in os.listdir(folder) if name.endswith(".md")]
    except OSError:
        return
    if not names:
        return
    held = _held_copies(folder)
    for name in names:
        copy = os.path.join(folder, name)
        try:
            if os.path.islink(copy) or os.path.abspath(copy) in held:
                continue
            with open(copy, "rb") as source:
                raw = source.read(TEXT_LIMIT + 1)
            if len(raw) <= TEXT_LIMIT and raw.decode("utf-8") == text:
                os.unlink(copy)
        except (OSError, UnicodeDecodeError):
            continue


def open_board(root):
    """The board as the panel's `e` edits it: ``{ok, path, text, sign, copy}``, made from the template when there is none;
    ``copy`` is the person's copy of it beside the board, so their text is found again whatever becomes of the panel. An
    ``open`` first takes the copies beside it that still hold the board's own text out (a quick `:q`, an ``open`` cut off
    before its answer); the person's own words and a copy an editor is out on stay."""
    path = board_path(root)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(template())
    except FileExistsError:
        pass
    try:
        raw, sign = _read(root)
        text = raw.decode("utf-8") if raw is not None and len(raw) <= TEXT_LIMIT else None
    except (OSError, UnicodeDecodeError):
        text = None
    folder = os.path.join(root, COPIES)
    try:
        if text is None or os.path.islink(folder):
            raise OSError("no copy")
        os.makedirs(folder, mode=0o700, exist_ok=True)      # (under the root's own runtime folder: no new top-level name)
        _drop_same(folder, text)                            # (the copies that still read as the board go, before one more is made)
        fd, copy = tempfile.mkstemp(dir=folder, prefix=time.strftime("board-%Y%m%d-%H%M%S-"), suffix=".md")
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(text)
    except OSError:
        return {"ok": False, "reason": "board-unreadable", "path": path}
    return {"ok": True, "path": path, "text": text, "sign": sign, "copy": copy}


def read_copy(root, copy):
    """The person's text in ``copy``, one of the board's copies (``open_board``'s), else None."""
    if (not isinstance(copy, str) or os.path.dirname(copy) != os.path.join(root, COPIES) or not copy.endswith(".md")
            or os.path.islink(copy)):
        return None
    try:
        with open(copy, "rb") as source:
            raw = source.read(TEXT_LIMIT + 1)
        return raw.decode("utf-8") if len(raw) <= TEXT_LIMIT else None
    except (OSError, UnicodeDecodeError):
        return None


def save_board(root, sign, text):
    """Write the person's ``text`` over the board read with ``sign``. ``changed`` (``reason: "changed"``) when the board is not
    the one read: nothing is written; ``busy`` while another write holds the board, ``board-unwritten`` where it cannot be written.
    ``changed_lines`` of what was written (none when the text is the board's)."""
    path = board_path(root)
    if not isinstance(sign, str) or not isinstance(text, str) or len(text.encode("utf-8")) > TEXT_LIMIT:
        return {"ok": False, "reason": "invalid-board", "path": path}

    def change(old):
        now_sign = "" if old is None else hashlib.sha256(old.encode("utf-8", "surrogateescape")).hexdigest()
        if now_sign != sign:
            return None, {"ok": False, "reason": "changed"}
        return (None, {"ok": True, "changed": []}) if text == old else (text, {})
    return _write(root, change)


# -- the writing path (12-09, sian §3.4 and §3.6) ---------------------------------------------------------------------------------

def template():
    """A new board: the rule in one comment line (the drawing shows no comment), then the template's parts."""
    return head() + "\n" + ui_text("fleet.board.template")


def head():
    """The rule line on top of a board: ``<!-- … 쓰기: hearting run board -->``."""
    return ui_text("fleet.board.head", cells=LINE_CELLS, items=PART_ITEMS)


def has_head(text):
    """Whether ``text`` carries the rule line (a comment line that names ``hearting run board``, in any language, anywhere; a byte
    order mark before it is no word)."""
    return bool(_HEAD.search(text[1:] if text.startswith("﻿") else text))


def refused_char(text):
    """The first character no line edit writes into the board, as ``U+XXXX`` (C0 and C1 controls, a tab, ESC, BEL and DEL among them;
    the direction controls; U+FEFF), else None. A line written with one would move whoever reads the file (``cat``) or turn its words
    around. ZWNJ and ZWJ (U+200C, U+200D), which emoji and some scripts need, are taken."""
    found = _CONTROL.search(text) if isinstance(text, str) else None
    return "U+%04X" % ord(found.group()) if found else None


def _hold(lock):
    """Take the write lock, waiting at most ``LOCK_WAIT`` seconds (a lock whose holder ended is free at once)."""
    end = time.monotonic() + LOCK_WAIT
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() >= end:
                return False
            time.sleep(0.05)


def _stage(path, payload, mode):
    """A temporary file beside ``path`` holding ``payload`` on disk, so that putting it in place is one rename."""
    fd, scratch = tempfile.mkstemp(dir=os.path.dirname(path), prefix="." + os.path.basename(path) + ".", suffix=".tmp")
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as out:
            out.write(payload)
            out.flush()
            os.fsync(out.fileno())
    except BaseException:
        if os.path.lexists(scratch):
            os.unlink(scratch)
        raise
    return scratch


def _write(root, change):
    """One write of the board. ``change(text)`` (``text`` None where there is no board) answers ``(new text, answer)``, or
    ``(None, answer)`` to write nothing. The write holds ``LOCK``, reads the board again right before it replaces it (a write that
    came meanwhile, by hand or by another command, is read and ``change`` made over it again, ``TRIES`` times at most), swaps it
    whole and keeps the bytes it replaced in ``BACKUP``. ``{ok, path, changed, …}``; ``reason`` where nothing is written:
    ``busy`` (another write holds the board, or it kept changing), ``board-big`` (past ``TEXT_LIMIT``), ``board-unreadable``,
    ``board-unwritten`` (the lock, the copy or the board could not be written: the disk, ``.runtime``)."""
    path = board_path(root)
    runtime = os.path.join(root, ".runtime")
    unreadable, unwritten = ({"ok": False, "reason": why, "path": path} for why in ("board-unreadable", "board-unwritten"))
    try:
        if os.path.islink(runtime):
            raise OSError(runtime + " is a symbolic link")
        os.makedirs(runtime, exist_ok=True)
        fd = os.open(os.path.join(root, LOCK), os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except OSError:
        return unwritten
    with os.fdopen(fd, "a") as lock:
        if not _hold(lock):
            return {"ok": False, "reason": "busy", "path": path}
        for _try in range(TRIES):
            try:
                old = _read_file(path, TEXT_LIMIT)
            except OSError:
                return unreadable
            if old is not None and len(old) > TEXT_LIMIT:
                return {"ok": False, "reason": "board-big", "path": path}
            text = None if old is None else old.decode("utf-8", "surrogateescape")
            new, answer = change(text)
            if new is None:
                return {"path": path, **answer}
            payload = new.encode("utf-8", "surrogateescape")
            if len(payload) > TEXT_LIMIT:
                return {"ok": False, "reason": "board-big", "path": path}
            staged = []
            try:
                mode = stat.S_IMODE(os.lstat(path).st_mode) if old is not None else 0o644
                if old is not None:
                    staged.append(_stage(os.path.join(root, BACKUP), old, mode))
                staged.append(_stage(path, payload, mode))
                # (the board read once more right before it is replaced: a write that came meanwhile is not overwritten)
                try:
                    again = _read_file(path, TEXT_LIMIT)
                except OSError:
                    return unreadable
                if again != old:
                    continue
                os.replace(staged.pop(), path)
                if staged:
                    try:
                        os.replace(staged[-1], os.path.join(root, BACKUP))
                        staged.pop()
                    except OSError:
                        pass                                        # (the board is written; only its copy is not new)
            except OSError:
                return unwritten
            finally:
                for scratch in staged:
                    if os.path.lexists(scratch):
                        os.unlink(scratch)
            before = "" if old is None else old.decode("utf-8", "replace")
            return {**answer, "ok": True, "path": path, "changed": changed_lines(before, payload.decode("utf-8", "replace"))}
        return {"ok": False, "reason": "busy", "path": path}


def _readable(text):
    """``text`` (bytes not UTF-8 kept as surrogates) as the readers read it (each such byte run a U+FFFD, as ``read_parts``): the line
    edits find an item, its key and its line as written the way the popup and the command read them, and keep the bytes as they are."""
    return text.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


def _end_link(body):
    """The Markdown link or picture that ends ``body`` as written (``[…](…)``, ``![…](…)``; a web address too), else None."""
    body, depth = body.rstrip(), 0
    for at in range(len(body) - 1, -1, -1) if body.endswith(")") else ():
        depth += {")": 1, "(": -1}.get(body[at], 0)
        if depth == 0:
            start = body.rfind("[", 0, at - 1) if body[at - 1:at] == "]" else -1
            if start < 0 or "]" in body[start + 1:at - 1] or body[start - 1:start] == "\\":
                return None
            return body[start - (body[start - 1:start] == "!"):]
    return None


def _split_end(rest):
    """``(words, blank, end, trail)`` of an item's line as written after its list mark (``rest``, no line break): the words, the blanks
    before the end a change keeps, that end (``_end_link``: a link, a web address or a picture; ``""`` for none) and the blanks the line
    ends with. The four make ``rest`` back."""
    body = rest.rstrip()
    end = _end_link(body) or ""
    front = body[:len(body) - len(end)]
    words = front.rstrip()
    return words, front[len(words):], end, rest[len(body):]


def _parts_of(written):
    """``(indent, list mark, words, blank, end, trail)`` of an item's line as written (no line break, no byte order mark)."""
    indent = written[:len(written) - len(written.lstrip())]
    mark = _MARK.match(written[len(indent):])
    mark = mark.group(0) if mark else ""
    return (indent, mark) + _split_end(written[len(indent) + len(mark):])


def edit_of(item):
    """What the popup points at ``item`` with and fills `c`'s input line with (12-10, the review of #2239 🟡3): ``{raw, more, words,
    end}``. ``raw`` and ``more`` are the item's line as written and its detail lines (a line edit checks both again right before it
    writes); ``words`` ``[start, end)`` is where, in ``raw``, its words stand as written (its indent, list mark and the end a change
    keeps left out), so the host fills its input line with the line's own words, never the words as drawn, and reads no Markdown;
    ``end`` (where the line keeps one) is that end as the list draws it after the words (``text``, its ``cells``)."""
    indent, mark, words, blank, end, _trail = _parts_of(item["raw"])
    start = len(indent) + len(mark)
    out = {"raw": item["raw"], "words": [start, start + len(words)]}
    if item["more"]:
        out["more"] = list(item["more"])
    if end:
        whole, alone = _item(words + blank + end, 0, "")["text"], _item(words, 0, "")["text"] if words else ""
        drawn = {"text": whole[len(alone):] if whole.startswith(alone) else "", "cells": max(0, cells(whole) - cells(alone))}
        if drawn["text"] or drawn["cells"]:
            out["end"] = drawn          # (a `[›](…)` end draws nothing after the words: its ` ›` stands at the row's right end)
    return out


def measure():
    """What the popup's input line counts and drops by (12-10, sian §3.6): the backend's own. ``cells`` is ``LINE_CELLS``; ``zero``
    and ``wide`` are the code point ranges ``cells`` counts as none and as two (every other one is one), read from this Python's
    own Unicode tables; ``refuse`` is ``refused_char``'s pattern. The host counts and drops by these, so its count is this one's
    (the backend still judges the line it is sent)."""
    if not _MEASURE:
        zero, wide = [], []
        for code in range(0x110000):
            width = _width(chr(code))          # (``cells``' own measure, one character at a time; not kept per character)
            ranges = zero if width == 0 else wide if width == 2 else None
            if ranges is not None:
                if ranges and ranges[-1][1] == code - 1:
                    ranges[-1][1] = code
                else:
                    ranges.append([code, code])
        _MEASURE.update(cells=LINE_CELLS, zero=zero, wide=wide, refuse=_CONTROL.pattern)
    return dict(_MEASURE)


_MEASURE = {}


def _body(root, cwd, words, link, end=None, blank=" "):
    """``(body, None)``: an item's words as the line edits write them, with ``end`` after them as it was written (an item's own end,
    not checked again; ``blank`` before it as written) or else ``[›](link)``; else ``(None, refusal)``: ``one-line`` (empty, or more
    than one line), ``control`` (``refused_char``), ``too-long`` (past ``LINE_CELLS`` as the board draws it) or ``link`` (a link the
    popup would not open: outside the artifact root and the repository, through a symbolic link, or no file; or one the reading
    rule would not read back)."""
    words = words.strip() if isinstance(words, str) else ""
    if not words or len(words.splitlines()) != 1:
        return None, {"reason": "one-line"}
    link = link.strip() if isinstance(link, str) and link.strip() else None
    char = refused_char(words) or refused_char(link)
    if char:
        return None, {"reason": "control", "char": char}
    if end:
        body = words + blank + end
    else:
        # (a path with a blank is written in `<…>`, the form the reading rule reads it back from; parentheses stay as they are)
        body = words + (" [›](%s)" % ("<%s>" % link if re.search(r"\s", link) else link) if link else "")
    read = _item(body, 0, body)
    if cells(read["text"]) > LINE_CELLS:
        return None, {"reason": "too-long", "cells": cells(read["text"])}
    if not end and link and read["link"] != link.split("#", 1)[0]:
        return None, {"reason": "link", "link": link}
    if not end and read["link"] and not _opens(root, cwd or root, read["link"]):
        return None, {"reason": "link", "link": read["link"]}
    return body, None


def _opens(root, cwd, link):
    """Whether the popup opens ``link`` (``link_rows``' own check: under the artifact root or the repository, a file, reached name by
    name with no symbolic link on the way)."""
    path = link_path(root, cwd, link)
    try:
        os.close(_open_under(next(base for base in _bases(root, cwd) if os.path.commonpath([path, base]) == base), path))
        return True
    except (OSError, StopIteration, TypeError, ValueError):
        return False


def _eol(lines):
    """The line break the board is written with (its first line's), ``\n`` for one with none."""
    first = lines[0] if lines else ""
    return first[len(first.rstrip("\r\n")):] or "\n"


def _put(lines, at, line, eol):
    """``line`` put in as the line ``at`` of ``lines`` (each with its break): after a last line with no break, the break first."""
    if at and not lines[at - 1].endswith(("\n", "\r")):
        lines[at - 1] += eol
    lines.insert(at, line + eol)


def _headed(text, lines, eol):
    """``lines`` with the rule line on top where ``text`` has none (after a byte order mark): ``(lines, whether it was put in)``."""
    if has_head(text):
        return lines, False
    mark = "﻿" if lines and lines[0].startswith("﻿") else ""
    return [mark + head() + eol] + ([lines[0][len(mark):]] + lines[1:] if lines else []), True


def named_parts(parts, name):
    """The parts called ``name`` (the same words, or the same but for case)."""
    name = " ".join(str(name or "").split())
    return [part for part in parts if part["name"] == name] or [part for part in parts if part["name"].casefold() == name.casefold()]


def _items(parts):
    """Every item as the reading rule reads it, in the file's order: ``(part, line as written, words, link, detail lines)``."""
    return [(part["name"], item["raw"], item["text"], item["link"], tuple(item["more"])) for part in parts for item in part["items"]]


def _only(before, after, at, kind, line=None, new_part=None, more=()):
    """The invariant of a line edit (12-09, the review of #2239): the board it would write, read by the reading rule, is the board it
    read with only the item at ``at`` (in the file's order) put in (``add``: ``line`` as written, its detail lines ``more``: none for a
    new line, the ones it had for one put back), taken out (``drop``) or written anew (``change``: ``line``, in its part, its detail
    lines the same); every other item's part, line, words, link and detail lines and the parts' names (``new_part`` one more at the
    end) as they were."""
    old, new = _items(before), _items(after)
    names = [part["name"] for part in after if part["name"]] == [part["name"] for part in before if part["name"]] + ([new_part] if new_part else [])
    if kind == "add":
        return (names and len(new) == len(old) + 1 and new[:at] + new[at + 1:] == old and new[at][1] == line
                and new[at][4] == tuple(more))
    if kind == "drop":
        return names and old[:at] + old[at + 1:] == new
    return (names and len(new) == len(old) and new[:at] == old[:at] and new[at + 1:] == old[at + 1:]
            and new[at][0] == old[at][0] and new[at][4] == old[at][4] and new[at][1] == line)


def _order(parts, item):
    """``item``'s place among all the items of ``parts``, in the file's order."""
    return next(n for n, found in enumerate(found for part in parts for found in part["items"]) if found is item)


def _at(parts, at):
    """``(part, item, its index in the part)`` of the item at ``at`` in the file's order, else None."""
    for part in parts:
        if at < len(part["items"]):
            return part, part["items"][at], at
        at -= len(part["items"])
    return None


def _sign(text):
    """The board's sign as its bytes are (``save_board``'s; bytes that are not UTF-8 kept)."""
    return hashlib.sha256(text.encode("utf-8", "surrogateescape")).hexdigest()


def _match(parts, key, raw, more):
    """The item ``key`` names in ``parts``, its line still ``raw`` as written and its detail lines still ``more``; else None (sian
    §3.6: the line is checked on the board read right before the write, not trusted to the key)."""
    item = find(parts, key) if isinstance(key, str) else None
    return item if item is not None and item["raw"] == raw and isinstance(more, (list, tuple)) and item["more"] == list(more) else None


def _where(after, at):
    """The answer's word of where the item at ``at`` now stands (12-10): its ``key``, its part's ``group`` id and its ``index`` there."""
    found = _at(after, at)
    return {"key": found[1]["key"], "group": found[0]["id"], "index": found[2]} if found else {}


def _undo(op, old, new, **record):
    """What undoes a line edit (12-10, sian §3.6 `u`), as words the popup holds while it stands and hands back (``undo_line``):
    ``sign`` the board it wrote, ``patch`` the lines that turn it back into the board it read (the line put in taken out, the
    one taken out put back where it stood, among the lines it left, a rule line it put on top taken off), and how to undo it on a
    board changed since (``record``). Kept in ASCII escapes where the board holds bytes that are not UTF-8."""
    before, after = (template() if old is None else old).splitlines(keepends=True), new.splitlines(keepends=True)
    patch = [[i1, i2, before[j1:j2]] for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, after, before).get_opcodes() if tag != "equal"]
    record = {"op": op, "sign": _sign(new), "patch": patch, **record}
    words = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
    try:
        words.encode("utf-8")
    except UnicodeEncodeError:
        words = json.dumps(record, separators=(",", ":"))
    return words


def _add(text, block, named=None, group=None, after=None, first=False, more=()):
    """``(new text, answer)``: the lines ``block`` (an item's line, then any detail lines of its, as written) put in ``text`` (None: no
    board, made from the template first), else ``(None, refusal)``. They go right under the item ``after`` names (``(key, raw,
    more)``: after its detail lines) where it still reads so; else, with ``first``, before the first item of the part ``group`` (an id)
    or ``named``; else after the last line that part holds (never above a code block or words it would take for its own detail); the
    first part with a name where neither is given; a part ``named`` that is not there is made at the board's end. Written only where
    the board then reads as before with that one item more (``_only``)."""
    made = text is None
    text = template() if made else text
    lines, parts = text.splitlines(keepends=True), parse(_readable(text))
    eol = _eol(lines)
    anchor = _match(parts, *after) if after else None
    found = [next(p for p in parts if any(i is anchor for i in p["items"]))] if anchor is not None else []
    found = found or ([p for p in parts if p.get("id") == group] if group else []) or (
        named_parts(parts, named) if named is not None else [p for p in parts if p["name"]][:1] or parts[:1])
    if found:
        into = found[0]
        index = next(n for n, p in enumerate(parts) if p is into)
        end = next((p["line"] for p in parts[index + 1:] if p["line"] is not None), len(lines))
        begin = into["line"] + 1 if into["line"] is not None else 0
        name = into["name"]
        if anchor is not None:
            line, at = anchor["end"], _order(parts, anchor) + 1
        elif first and into["items"]:
            line, at = into["items"][0]["line"], _order(parts, into["items"][0])
        else:
            # (after the part's last line that is not blank, before the blank lines and the next part's heading: the line goes under
            # whatever the part holds, never above a code block or words it would take for its own detail)
            line, at = max((n + 1 for n in range(begin, end) if lines[n].strip()), default=begin), sum(len(p["items"]) for p in parts[:index + 1])
        for n, written in enumerate(block):
            _put(lines, line + n, written, eol)
    else:
        name, at = named or "", len(_items(parts))
        if named is not None:
            if lines and lines[-1].strip():
                _put(lines, len(lines), "", eol)
            _put(lines, len(lines), "## " + named, eol)
        for written in block:
            _put(lines, len(lines), written, eol)
    lines, headed = (lines, False) if made else _headed(text, lines, eol)
    new = "".join(lines)
    later = parse(_readable(new))
    if not _only(parts, later, at, "add", line=_readable(block[0]), new_part=named if not found else None, more=more):
        return None, {"ok": False, "reason": "not-read"}
    count = len(((named_parts(later, name) if name else [p for p in later if not p["name"]]) or [{"items": []}])[0]["items"])
    return new, {"part": name, "count": count, "made": made, "headed": headed, "new_part": bool(named is not None and not found),
                 **_where(later, at)}


def add_line(root, words, part=None, link=None, cwd=None, after=None, group=None):
    """Put one item in: after the last line of the part named ``part`` (the first part with a name without one; a part that is not
    there is made at the board's end), its words ``words`` and ``[›](link)`` after them. A board that is not there is made from the
    template first. 12-10 (the popup's `a`): with ``after`` (``(key, raw, more)`` of an item), right under that item and its detail
    lines while it still reads so, else at its part's end; ``group`` (a part's id) names the part before ``part`` does. An added line
    meets no conflict: a board changed meanwhile is read again and the line put in that one. It is written only where the board then
    reads as before with this one item more (``_only``). ``{ok, path, part, count, made, headed, new_part, changed, text, key, group,
    index, undo}`` (``count`` the items of the part now; ``key``, ``group`` and ``index`` the new item's), else ``{ok: False, reason,
    …}`` (``_body``'s, the part's name as words are, ``not-read`` where the line would not be read as that one item where it goes, or
    ``_write``'s)."""
    named = " ".join(str(part).split()) if isinstance(part, str) and part.strip() else None
    if named is not None:
        # (12-10, the review of #2239 🟡4: a line break in the part's name is one as in the words, before any other character)
        char = None if len(part.strip().splitlines()) != 1 else refused_char(part.strip())
        if char or len(part.strip().splitlines()) != 1:
            return {"ok": False, "path": board_path(root), **({"reason": "control", "char": char} if char else {"reason": "one-line"})}
    body, refused = _body(root, cwd, words, link)
    if refused:
        return {"ok": False, "path": board_path(root), **refused}
    line = "- " + body

    def change(text):
        new, answer = _add(text, [line], named=named, group=group if isinstance(group, str) else None, after=after)
        if new is None:
            return None, answer
        record = {"item": [answer.get("key"), _readable(line), []], "part": answer["part"], "text": _item(body, 0, "")["text"]}
        return new, {**answer, "text": record["text"], "undo": _undo("add", text, new, **record)}
    return _write(root, change)


def _drop(text, key, raw, more):
    """``(new text, answer)``: the item ``key`` names taken out of ``text`` with what the reading rule gives it (its line, its
    indented lines and its fenced block, and the blank lines among them); a comment, a ``#`` title, a rule or a Setext underline
    between them stays (12-10, the review of #2239 🟡2: every other byte kept). ``(None, changed)`` where the item is gone or written
    otherwise."""
    parts = parse(_readable(text)) if text is not None else []
    item = _match(parts, key, raw, more)
    if item is None:
        return None, {"ok": False, "reason": "changed"}
    lines = text.splitlines(keepends=True)
    eol = _eol(lines)
    gone = sorted(set(item["own"]) | {n for n in item["blank"] if n < item["end"]})
    bom = 0 in gone and lines[0].startswith("﻿")
    taken = [lines[n][len("﻿") if bom and n == 0 else 0:].rstrip("\r\n") for n in gone]
    for n in reversed(gone):
        del lines[n]
    lines[:0] = ["﻿"] if bom else []              # (a byte order mark stays the board's first character)
    lines, headed = _headed(text, lines, eol)
    new = "".join(lines)
    at = _order(parts, item)
    if not _only(parts, parse(_readable(new)), at, "drop"):
        return None, {"ok": False, "reason": "not-read"}
    part = next(p for p in parts if any(found is item for found in p["items"]))
    place = part["items"].index(item)
    prev = part["items"][place - 1] if place else None
    record = {"lines": taken, "raw": item["raw"], "more": list(item["more"]), "line": item["line"], "part": {"id": part["id"], "name": part["name"]},
              "prev": [prev["key"], prev["raw"], list(prev["more"])] if prev else None, "text": item["text"]}
    return new, {"part": part["name"], "text": item["text"], "removed": len(gone), "headed": headed, "record": record}


def drop_line(root, key, raw, more):
    """Take the item ``key`` names (``parse``'s: its part, its line as written and its order among the same lines there) out, with
    its detail lines (an older board's indented ones and fenced block; 12-10: only what the reading rule gives it, a comment or a
    title among them stays), where its line still reads ``raw`` and its detail lines ``more`` (the item's as it was read). ``changed``
    where it is gone or written otherwise now: nothing is written (another line changed meanwhile is no conflict). ``{ok, path,
    part, text, removed, headed, changed, undo}``: ``removed`` the lines taken out, its own and the detail's."""
    def change(text):
        new, answer = _drop(text, key, raw, more)
        if new is None:
            return None, answer
        record = answer.pop("record")
        return new, {**answer, "undo": _undo("drop", text, new, **record)}
    return _write(root, change)


def _change(root, cwd, text, key, raw, more, words, link=None, written=None):
    """``(new text, answer)``: the item ``key`` names written anew in ``text`` (``change_line``), or with ``written`` its line set to
    that line as written (a change undone); ``(None, refusal)`` else."""
    parts = parse(_readable(text)) if text is not None else []
    item = _match(parts, key, raw, more)
    if item is None:
        return None, {"ok": False, "reason": "changed"}
    lines = text.splitlines(keepends=True)
    old = lines[item["line"]]
    lead = "﻿" if item["line"] == 0 and old.startswith("﻿") else ""
    was = old[len(lead):len(old.rstrip("\r\n"))]                 # (the line as its bytes are, not as it reads)
    if written is None:
        indent, mark, _words, blank, end, trail = _parts_of(was)
        # (the blanks before the end as written; none written, one only where the words would end it as a picture's `!` or a `\`)
        blank = blank or (" " if isinstance(words, str) and words.strip().endswith(("!", "\\")) else "")
        body, refused = _body(root, cwd, words, link, end=end if link is None else None, blank=blank)
        if refused:
            return None, {"ok": False, **refused}
        # (12-10, the review of #2239 🟡3: the indent, the list mark, the blanks and the end it keeps stay as written, so a character
        # not changed is the byte it was; a line of plain words stays one)
        written = indent + mark + body + (trail if link is None else "")
    lines[item["line"]] = lead + written + old[len(old.rstrip("\r\n")):]
    lines, headed = _headed(text, lines, _eol(lines))
    new = "".join(lines)
    later, at = parse(_readable(new)), _order(parts, item)
    if not _only(parts, later, at, "change", line=_readable(written)):
        return None, {"ok": False, "reason": "not-read"}
    part = next(p for p in parts if any(found is item for found in p["items"]))
    where = _where(later, at)
    return new, {"part": part["name"], "headed": headed, "text": _at(later, at)[1]["text"], **where,
                 "record": {"item": [where.get("key"), _readable(written), list(item["more"])], "line": was, "part": part["name"],
                            "text": item["text"]}}


def change_line(root, key, raw, more, words, link=None, cwd=None):
    """Write the item ``key`` names, where its line still reads ``raw`` and its detail lines ``more``, anew: ``words`` in place of its
    words, its indent, list mark (none for a line of plain words), detail lines and line break kept. With ``link`` None the line's
    end stays as written (a link, a web address or a picture, not checked again, and the blanks before it and after it; 12-10: the
    popup's `c` fills its input line with the words as written, ``edit_of``); ``""`` takes it off, a path puts that link there
    (checked as an add's). ``changed`` where the item is gone or written otherwise now: nothing is written (another line changed
    meanwhile is no conflict). ``{ok, path, part, headed, changed, text, key, group, index, undo}``, else ``_body``'s reasons and
    ``not-read``."""
    def change(text):
        new, answer = _change(root, cwd, text, key, raw, more, words, link)
        if new is None:
            return None, answer
        record = answer.pop("record")
        return new, {**answer, "undo": _undo("change", text, new, **record)}
    return _write(root, change)


def _record(words):
    """The undo ``_undo`` wrote, checked as words handed back: a dict of the shape a line edit gives, else None."""
    try:
        record = json.loads(words) if isinstance(words, str) and len(words) <= 4 * TEXT_LIMIT else None
    except ValueError:
        return None
    strings = lambda value: isinstance(value, list) and all(isinstance(v, str) for v in value)  # noqa: E731
    pointer = lambda value: (isinstance(value, list) and len(value) == 3 and isinstance(value[0], str)  # noqa: E731
                             and isinstance(value[1], str) and strings(value[2]))
    if (not isinstance(record, dict) or record.get("op") not in ("add", "change", "drop") or not isinstance(record.get("sign"), str)
            or not isinstance(record.get("patch"), list) or not isinstance(record.get("text"), str)
            or not all(isinstance(p, list) and len(p) == 3 and type(p[0]) is int and type(p[1]) is int and strings(p[2]) for p in record["patch"])):
        return None
    if record["op"] in ("add", "change") and not (pointer(record.get("item")) and isinstance(record.get("part"), str)):
        return None
    if record["op"] == "change" and not isinstance(record.get("line"), str):
        return None
    part = record.get("part")
    if record["op"] == "drop" and not (strings(record.get("lines")) and record["lines"] and isinstance(record.get("raw"), str)
                                       and strings(record.get("more")) and type(record.get("line")) is int and isinstance(part, dict)
                                       and isinstance(part.get("id"), str) and isinstance(part.get("name"), str)
                                       and (record.get("prev") is None or pointer(record.get("prev")))):
        return None
    return record


def _patched(lines, patch):
    """``lines`` with each ``[from, to, lines]`` of ``patch`` (in order) put in place of ``lines[from:to]``; None where it does not fit."""
    out, at = [], 0
    for begin, end, put in patch:
        if not at <= begin <= end <= len(lines):
            return None
        out += lines[at:begin] + put
        at = end
    return "".join(out + lines[at:])


def undo_line(root, undo):
    """Undo one line edit (12-10, sian §3.6 `u`: the popup's last `a`, `c` or `x` while it stands) from ``undo``, the words that edit
    answered. It is a line edit as the others are (the same lock, read again right before the write, one copy, ``_only``). On the board
    that edit wrote, unchanged since, the board is put back as it read, byte for byte (a line taken out stands again where it
    stood, among the lines it left). On a board changed since: the line put in is taken out and the line changed is set back as it
    was written, each only where it still reads as that edit left it (else ``changed``: nothing is written); the line taken out is
    put back with its detail lines right under the item before it where that still reads so (before its part's first item where it
    was the first), else at its part's end, else as an add puts it (its part made at the board's end). ``{ok, path, part, text,
    changed, key, group, index}`` (the item that stands again or anew), else ``{ok: False, reason}``."""
    record, path = _record(undo), board_path(root)
    if record is None:
        return {"ok": False, "reason": "invalid", "path": path}
    op = record["op"]

    def change(text):
        said = {"part": record["part"]["name"] if op == "drop" else record["part"], "text": record["text"]}
        if text is not None and _sign(text) == record["sign"]:
            new = _patched(text.splitlines(keepends=True), record["patch"])
            now = parse(_readable(text))
            if new is None:
                return None, {"ok": False, "reason": "not-read"}
            later = parse(_readable(new))
            if op == "drop":
                item = next((i for p in later for i in p["items"] if i["line"] == record["line"]), None)
                at = _order(later, item) if item is not None else -1
                fits = item is not None and _only(now, later, at, "add", line=record["raw"], more=record["more"])
                return (new, {**said, **_where(later, at)}) if fits else (None, {"ok": False, "reason": "not-read"})
            item = _match(now, *record["item"])
            at = _order(now, item) if item is not None else -1
            if op == "add":
                fits = item is not None and _only(now, later, at, "drop")
                return (new, said) if fits else (None, {"ok": False, "reason": "not-read"})
            fits = item is not None and _only(now, later, at, "change", line=_readable(record["line"]))
            return (new, {**said, **_where(later, at)}) if fits else (None, {"ok": False, "reason": "not-read"})
        if text is None and op != "drop":
            return None, {"ok": False, "reason": "changed"}
        if op == "add":
            new, answer = _drop(text, *record["item"])
        elif op == "change":
            new, answer = _change(root, None, text, *record["item"], None, written=record["line"])
        else:
            part = record["part"]
            new, answer = _add(text, record["lines"], named=part["name"] or None, group=part["id"], after=record["prev"],
                               first=record["prev"] is None, more=record["more"])
        if new is None:
            return None, answer
        return new, {**said, **{k: answer[k] for k in ("key", "group", "index", "headed", "made") if k in answer}}
    return _write(root, change)


def line_edit(root, cwd, line):
    """The `board` operation's ``line`` step (12-10, sian §3.6): the popup's `a`, `c`, `x` and `u`, through the line edits above (the
    command's own: one lock, read again right before the write, one copy, the 60 cells and the characters refused). ``line`` is
    ``{op: add|change|drop|undo, part: {id, name}, anchor: {key, raw, more}, text, undo}`` as JSON brought it: whatever it holds is
    answered, ``{ok: False, reason}`` where it is no such step or the words are refused, and nothing is written then. The answer's
    ``what`` is the step."""
    path = board_path(root)
    if not isinstance(line, dict) or line.get("op") not in ("add", "change", "drop", "undo"):
        return {"ok": False, "reason": "invalid", "path": path}
    op, anchor = line["op"], line.get("anchor")
    pointer = None
    if isinstance(anchor, dict) and isinstance(anchor.get("key"), str) and isinstance(anchor.get("raw"), str):
        more = anchor.get("more", [])
        if isinstance(more, list) and all(isinstance(m, str) for m in more):
            pointer = (anchor["key"], anchor["raw"], more)
    if op == "undo":
        answer = undo_line(root, line.get("undo"))
    elif op == "add":
        part = line.get("part") if isinstance(line.get("part"), dict) else {}
        name = part.get("name") if isinstance(part.get("name"), str) and part.get("name").strip() else None
        group = part.get("id") if isinstance(part.get("id"), str) else None
        answer = add_line(root, line.get("text"), part=name, cwd=cwd, after=pointer, group=group)
    elif pointer is None:
        answer = {"ok": False, "reason": "changed", "path": path}
    elif op == "change":
        answer = change_line(root, *pointer, line.get("text"), cwd=cwd)
    else:
        answer = drop_line(root, *pointer)
    return {**answer, "what": op}


def refusal(answer):
    """The words of a line edit's refusal (the command's and the popup's: one line, what to do instead where there is something)."""
    reason = answer.get("reason")
    if reason == "too-long":
        return ui_text("board.run.long", cells=answer["cells"], limit=LINE_CELLS)
    if reason == "board-unreadable":
        return ui_text("board.run.unreadable", path=answer.get("path", "")) + " · " + ui_text("board.run.nothing")
    return ui_text(REFUSALS.get(reason, "board.run.busy"), link=answer.get("link", ""), path=answer.get("path", ""),
                   char=answer.get("char", ""))


REFUSALS = {"one-line": "board.run.one_line", "link": "board.run.link", "not-read": "board.run.not_read", "busy": "board.run.busy",
            "board-big": "board.run.big", "changed": "board.run.changed", "control": "board.run.control",
            "board-unwritten": "board.run.unwritten", "invalid": "board.run.nothing"}


def line_note(answer, stewards=0, lost=False):
    """The one line over the popup's list after a line step (12-10, sian §4.3): ``넣음 · 사용자 차례 · 감독 1에게 알림``, ``고침 · …``,
    ``끝냄: <words> · u 되돌림``, ``되돌림 · …``, with the command's word where a part goes past five; ``그 줄이 그 사이 바뀜 · 다시
    읽음`` where the line changed meanwhile, and the command's words for any other refusal."""
    if not answer.get("ok"):
        return ui_text("fleet.board.line.conflict") if answer.get("reason") == "changed" else refusal(answer)
    what, part = answer.get("what"), answer.get("part") or ui_text("board.run.no_part")
    if what == "drop":
        said = [ui_text("fleet.board.line.dropped", text=answer.get("text", ""))]
        said += [ui_text("board.run.dropped_more", n=answer["removed"] - 1)] if answer.get("removed", 0) > 1 else []
        said.append(ui_text("fleet.board.line.undo_key"))
    else:
        said = [ui_text("fleet.board.line." + {"add": "added", "change": "changed", "undo": "undone"}.get(what, "undone")), part]
    if answer.get("new_part"):
        said.append(ui_text("board.run.new_part"))
    if what == "add" and answer.get("count", 0) > PART_ITEMS:
        said.append(ui_text("board.run.full", part=answer["part"], n=answer["count"], items=PART_ITEMS, hidden=answer["count"] - PART_ITEMS))
    if answer.get("made"):
        said.append(ui_text("board.run.made", path=answer.get("path", "")))
    if answer.get("headed"):
        said.append(ui_text("board.run.headed"))
    if stewards:
        said.append(ui_text("fleet.board.line.lost") if lost else ui_text("fleet.board.line.told", n=stewards))
    return " · ".join(said)


def line_notice(answer):
    """The steward's notice of one line the person wrote in the popup (12-10, sian §3.6, one a write): what was done, its part and words."""
    return ui_text("peer.board.line", path=answer.get("path", ""), what=ui_text("peer.board.line_" + answer.get("what", "undo")),
                   part=answer.get("part") or ui_text("board.run.no_part"), text=answer.get("text", ""))


def changed_lines(old, new):
    """The lines taken out (``- ``) and put in (``+ ``), in order; blank lines are no change worth telling. The diff's two file
    lines and its ``@@`` lines are skipped by where they stand, so a changed line that reads ``---`` or ``++ …`` is one."""
    diff = list(difflib.unified_diff(old.splitlines(), new.splitlines(), n=0, lineterm=""))[2:]
    return [line[0] + " " + line[1:].strip()[:LINE_CHARS] for line in diff
            if not line.startswith("@@") and line[:1] in "+-" and line[1:].strip()]


def notice(path, changed):
    """The steward's notice of the person's edit: the board's path and the changed lines."""
    shown = changed[:CHANGED_LINES]
    more = "\n… +%d" % (len(changed) - len(shown)) if len(changed) > len(shown) else ""
    return ui_text("peer.board.user_edit", path=path, lines="\n".join(shown) + more)
