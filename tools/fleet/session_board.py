"""The project's memo board (12-08): ``<artifact root>/board.md``, the free notes the person and the agents keep together.

The panel's records tab has a BOARD part beside STATUS, BACKLOG and MEM, and its popup is the STATUS popup's frame: the summary
lines first (``summary_rows``: what each session of the project is doing, what the session cards say comes next, the questions and
open requests waiting, the routes and PRs that ended today; drawn from the records that already stand and never written to the file),
then the board itself (``doc_rows``). ``open_board`` and ``save_board`` are the panel's `e`: the board as it stands (made from the
template the first time), and the person's text written only over the board it was read from, so a board an agent changed
meanwhile is never overwritten. ``changed_lines`` are what the project's stewards are told. Agents edit the file as any file;
nothing here asks them to. No process is started but the read-only ``git log`` of today's merged PRs.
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
_ITEM = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+\S")


def board_path(root):
    return os.path.join(root, BOARD_NAME)


def _read(root):
    """``(bytes, sha256)`` of the board, at most ``TEXT_LIMIT`` + 1 bytes; ``(None, "")`` when there is none. A link is not followed."""
    try:
        fd = os.open(board_path(root), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return None, ""
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("board.md is not a file")
        chunks, left = [], TEXT_LIMIT + 1
        while left > 0:
            chunk = os.read(fd, min(left, 1 << 16))
            if not chunk:
                break
            chunks.append(chunk)
            left -= len(chunk)
    finally:
        os.close(fd)
    raw = b"".join(chunks)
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
    return rows + ([[("… 48 KiB", "dim")]] if len(raw) > TEXT_LIMIT else [])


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


def gather(vm, tag, cwd, now):
    """The summary's facts for the project of the session tagged ``tag`` in Fleet's view model ``vm`` (its sessions' TITLE · NOW,
    the questions waiting, the routes ended today) and the records Fleet does not hold (the cards' next steps, the open requests to
    the project's sessions, today's merged PRs)."""
    from .collectors import steward
    from .session_tags import assigned_tag
    sessions = tuple(getattr(vm, "sessions", ()) or ())
    own = next((row for row in sessions if str(row.get("tag")) == str(tag)), None)
    repo_id = own.get("repo_id") if own is not None else None
    repo = next((row for row in getattr(vm, "repos", ()) or () if repo_id is not None and row.get("id") == repo_id), None)
    repository, midnight = steward._repository_key(cwd), _midnight(now)
    keys = {"%s:%s" % (row.harness, row.session_id) for row in steward._projection_sessions()
            if repository and row.session_id and steward._repository_key(row.cwd) == repository}
    return {"sessions": [(row.get("tag"), row.get("title"), row.get("now")) for row in sessions if repo_id is not None and row.get("repo_id") == repo_id],
            "steps": _or([], lambda: card_steps(repository, now, assigned_tag) if repository else []),
            "questions": int(((repo or {}).get("status") or {}).get("questions") or 0),
            "requests": _or(0, lambda: open_requests(keys)),
            "routes": sum(1 for route in getattr(vm, "routes", ()) or () if repo_id is not None and route.get("repo") == repo_id
                          and route.get("state") == "done" and (route.get("result_at") or 0) >= midnight),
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


def open_board(root):
    """The board as the panel's `e` edits it: ``{ok, path, text, sign}``; made from the template when there is none."""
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
    if text is None:
        return {"ok": False, "reason": "board-unreadable", "path": path}
    return {"ok": True, "path": path, "text": text, "sign": sign}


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
        os.replace(scratch, path)
    except BaseException:
        if os.path.exists(scratch):
            os.unlink(scratch)
        raise
    return {"ok": True, "path": path, "changed": changed_lines(old, text)}


def changed_lines(old, new):
    """The lines taken out (``- ``) and put in (``+ ``), in order; blank lines are no change worth telling."""
    return [line[0] + " " + line[1:].strip()[:LINE_CHARS] for line in difflib.unified_diff(old.splitlines(), new.splitlines(), n=0, lineterm="")
            if line[:1] in "+-" and not line.startswith(("+++", "---")) and line[1:].strip()]


def notice(path, changed):
    """The steward's notice of the person's edit: the board's path and the changed lines."""
    shown = changed[:CHANGED_LINES]
    more = "\n… +%d" % (len(changed) - len(shown)) if len(changed) > len(shown) else ""
    return ui_text("peer.board.user_edit", path=path, lines="\n".join(shown) + more)
