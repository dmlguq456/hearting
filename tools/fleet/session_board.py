"""The project's memo board (12-08): ``<artifact root>/board.md``, the free notes the person and the agents keep together.

The records tab's BOARD popup is the summary lines (``summary_rows``, from the records that stand, never written) over the board
(``doc_rows``). ``open_board``/``save_board`` are the panel's `e`: the person's copy written only over the board it was read from;
``changed_lines`` are what the stewards are told. Agents edit the file as any file. No process but a read-only ``git log``.
"""
import difflib
import hashlib
import os
import re
import stat
import tempfile
import time

from .config import ui_text
from .explorer import transcript
from .explorer.grid import cell_width

BOARD_NAME = "board.md"
TEXT_LIMIT = 48 * 1024        # bytes of the board the panel reads and edits (a backend request holds 64 KiB)
SESSIONS = 4                  # sessions the summary lists before `+N`
CARDS = 3                     # session cards whose next step it lists
CARD_FILES = 200              # newest card files looked at
CARD_AGE = 86400.0            # a card older than a day says nothing of what comes next
CHANGED_LINES = 30            # changed lines a steward's notice carries before `… +N`
LINE_CHARS = 200
COPIES = os.path.join(".runtime", "board-copies")   # the person's copies (one per `e`): gone once saved, else listed in the popup
_ITEM = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+\S")


def board_path(root):
    return os.path.join(root, BOARD_NAME)


def _read(root):
    """``(bytes, sha256)`` of the board, at most ``TEXT_LIMIT`` + 1 bytes; ``(None, "")`` when there is none. A link is not followed."""
    try:
        fd = os.open(board_path(root), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return None, ""
    with os.fdopen(fd, "rb") as source:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("board.md is not a file")
        raw = source.read(TEXT_LIMIT + 1)
    return raw, hashlib.sha256(raw).hexdigest()


def panel_value(root):
    """The records tab's BOARD head: whether the board stands and how many items (bullet lines) it holds."""
    try:
        raw, _sign = _read(root)
    except OSError:
        raw = None
    if raw is None:
        return {"has_doc": False, "total": 0}
    lines = raw[:TEXT_LIMIT].decode("utf-8", "replace").splitlines()
    return {"has_doc": True, "total": sum(1 for line in lines if _ITEM.match(line))}


def doc_rows(root, width):
    """The board at ``width`` cells, as the STATUS popup draws a document; without one, the word that `e` makes it."""
    raw, _sign = _read(root)
    if raw is None:
        return [[(ui_text("fleet.board.none"), "dim")]]
    rows = transcript.doc_rows(raw[:TEXT_LIMIT].decode("utf-8", "replace").splitlines(), width)
    return rows + ([[("… 48 KiB", "dim")]] if len(raw) > TEXT_LIMIT else []) + _copy_rows(root, width)


def _copy_rows(root, width):
    """The person's copies still beside the board (one not saved, or under edit now): how many, and the newest one's place."""
    try:
        names = sorted((name for name in os.listdir(os.path.join(root, COPIES)) if name.endswith(".md")), reverse=True)
    except OSError:
        return []
    line = ui_text("fleet.board.copies", n=len(names), path=os.path.join(COPIES, names[0])) if names else ""
    return [[], transcript._cut([(line, "lvl_y")], width)] if names else []


def popup_doc(root, width, now):
    """``(rows, title, has_doc)``: the popup's document part and its title, ``BOARD · <age>``."""
    rows = doc_rows(root, width)
    try:
        at = os.stat(board_path(root)).st_mtime
    except OSError:
        at = None
    from .explorer.live import _ago
    age = (_ago(at, now) or "") if at is not None else ""
    return rows, "BOARD" + (" · " + age if age else ""), at is not None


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
            out.write(ui_text("fleet.board.template"))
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
    the one read: nothing is written. ``changed_lines`` of what was written (none when the text is the board's)."""
    path = board_path(root)
    if not isinstance(sign, str) or not isinstance(text, str) or len(text.encode("utf-8")) > TEXT_LIMIT:
        return {"ok": False, "reason": "invalid-board", "path": path}
    try:
        raw, now_sign = _read(root)
    except OSError:
        return {"ok": False, "reason": "board-unreadable", "path": path}
    if now_sign != sign:
        return {"ok": False, "reason": "changed", "path": path}
    old = raw.decode("utf-8", "replace") if raw is not None else ""
    if text == old:
        return {"ok": True, "path": path, "changed": []}
    fd, scratch = tempfile.mkstemp(dir=root, prefix=".board.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(text)
        os.chmod(scratch, 0o644)
        # (the board read once more right before it is replaced: an edit that came while the text was written is not overwritten)
        if _read(root)[1] != sign:
            os.unlink(scratch)
            return {"ok": False, "reason": "changed", "path": path}
        os.replace(scratch, path)
    except BaseException:
        if os.path.exists(scratch):
            os.unlink(scratch)
        raise
    return {"ok": True, "path": path, "changed": changed_lines(old, text)}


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
