"""The routes popup's work basis (이번 작업 근거): what each worker of one route was handed, what the same
memory records say now, and where that comes from. Read-only, built only when the person opens it.

Delivery evidence is the prompt the launcher keeps beside each attempt's log (``worker_bootstrap``); what a
record says now comes through ``mem.record_evidence``, the memory's default read fence for the panel's own
project. A record outside that fence is absent from every line, count and group. Where there is no kept
input, the screen says so and nothing is inferred from what memory holds now.
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
from datetime import datetime
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
for _part in (_ROOT / "utilities", _ROOT / "tools" / "memory"):
    if str(_part) not in sys.path:
        sys.path.insert(0, str(_part))

from .config import ui_text  # noqa: E402
from .explorer.grid import cell_width, clip_cells  # noqa: E402

MAX_ATTEMPTS = 40
MAX_RECORDS = 24
MAX_ROWS = 150          # under the popup's own row limit, so records are left off whole and counted
MAX_BYTES = 52 * 1024   # the same for what one popup answer may weigh, its frame left aside
_NOTICE_ROWS, _NOTICE_BYTES = 5, 1024       # kept free for the line that counts the records left off
BODY_LINES = 6
_PROMPT_LIMIT = 4 * 1024 * 1024
_FIELD_NAMES = ("state", "now", "given", "earlier_body", "changed", "ground", "source")
_TRUNCATED = " … (truncated)"


def _text(name, **fields):
    return ui_text("fleet.work_basis." + name, **fields)


def _jobs_paths():
    from .collectors.dispatch import _candidate_jobs_paths
    return _candidate_jobs_paths()


def _row(line):
    fields = line.split("\t")
    if len(fields) != 6:
        return None
    meta = dict(part.split("=", 1) for part in fields[5].split(",") if "=" in part)
    return {"time": fields[0], "slug": fields[4], "meta": meta}


def route_attempts(route_id, jobs_paths):
    """One entry per attempt of ``route_id``, in the order first registered; the latest row's facts.
    Settled rows the registry moved to its archive count too (read in place, never restored)."""
    from dispatch_registry_archive import archived_rows
    found = {}
    for jobs in jobs_paths:
        lines = list(archived_rows(jobs, route_id))
        try:
            lines += Path(jobs).read_text(encoding="utf-8", errors="replace").splitlines()
        except FileNotFoundError:
            pass
        for line in lines:
            row = _row(line) if route_id in line else None
            if row is None:
                continue
            meta = row["meta"]
            attempt = meta.get("attempt_id")
            if not attempt or route_id not in (meta.get("route_id"), meta.get("owner_route_id")):
                continue
            first = found.get(attempt, {}).get("time") or row["time"]
            found[attempt] = {"attempt": attempt, "time": first, "slug": row["slug"], "meta": meta, "jobs": jobs}
    return sorted(found.values(), key=lambda item: item["time"])


def _kept_prompt(item):
    """``(bytes, state)`` of the input kept for one attempt; only the registered adapter's own sibling of
    its log, inside that registry's state root, never a path from a request."""
    from dispatch_contract_roots import validate_dispatch_log_dir
    from dispatch_log_retention import _prompt_name_for_log_name
    meta = item["meta"]
    log = Path(str(meta.get("log_file") or ""))
    name = _prompt_name_for_log_name(log.name, meta.get("harness")) if log.name else None
    if not name:
        return None, "missing"
    try:
        if not log.is_absolute() or validate_dispatch_log_dir(item["jobs"], log.parent) != log.parent:
            return None, "unreadable"
        fd = os.open(log.with_name(name), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return None, "unreadable"
            data = handle.read(_PROMPT_LIMIT + 1)
    except FileNotFoundError:
        return None, "missing"
    except Exception:  # noqa: BLE001 -- one unreadable attempt never costs the others
        return None, "unreadable"
    if len(data) > _PROMPT_LIMIT:
        return None, "unreadable"
    return data, "kept"


def attempt_input(item):
    """What one attempt's kept input proves. ``state``: ``confirmed`` (a fresh session's input),
    ``resumed`` (a later turn: only its own corrections are in it), ``not-started``, or an ``unknown-*``."""
    import worker_bootstrap as WB
    meta = item["meta"]
    result = {"state": "unknown-copy", "older": False, "whole": False, "records": {}, "changes": []}
    launched = WB.attempt_launch_evidence(meta)
    if launched is False:
        return dict(result, state="not-started")
    data, kept = _kept_prompt(item)
    if data is None:
        return dict(result, state="unknown-copy" if kept == "missing" else "unknown-unreadable")
    if launched is None:
        return dict(result, state="unknown-start")
    digest = meta.get("input_sha256")
    if digest and hashlib.sha256(data).hexdigest() != digest:
        return dict(result, state="unknown-torn")   # cut or changed since the launcher wrote it
    try:
        text = data.decode("utf-8")     # damaged bytes are never compared as if they were delivered text
    except UnicodeDecodeError:
        return dict(result, state="unknown-unreadable")
    resumed = meta.get("session") == "resumed"
    head = WB.memory_turn_head(text, resumed)
    if head is None:
        return dict(result, state="unknown-torn")
    delivered = (WB.parse_delivered_memory(head, item["attempt"]) if resumed
                 else WB.fresh_memory_input(head, item["attempt"], bool(digest)))
    if delivered is None:
        return dict(result, state="unknown-torn")
    if delivered["evidence"] == "ambiguous":
        return dict(result, state="unknown-format")
    changes = WB.parse_memory_changes(head, item["attempt"])
    if resumed and not changes and delivered["evidence"] == "none" and WB._carried_memory_baselines(head, item["attempt"]) is None:
        return dict(result, state="unknown-torn")
    records = {record["id"]: record for record in delivered["records"]}
    return dict(result, state="resumed" if resumed else "confirmed", older=delivered["evidence"] == "older-format",
                whole=bool(digest), records=records, changes=changes)


def _input_ids(attempts):
    """First mention in the supplied inputs, preserving display order."""
    ids = {}
    for item in attempts:
        data = item["input"]
        ids.update(dict.fromkeys(data["records"]))
        for change in data["changes"]:
            ids[change["id"]] = None
            if change["to"]:
                ids[change["to"]] = None
    return list(ids)


def collect(route_id, *, cwd, jobs_paths=None):
    """``{"attempts": [...], "records": [(id, entry)], "readable": bool}`` for one route, read once.
    Everything about a record the panel's project may not see is dropped here, before any drawing."""
    import mem
    attempts = route_attempts(route_id, jobs_paths if jobs_paths is not None else _jobs_paths())
    dropped = max(0, len(attempts) - MAX_ATTEMPTS)
    attempts = attempts[dropped:]
    for item in attempts:
        item["input"] = attempt_input(item)
    # A correction's two ids are read only when both are visible; a delivered record stands on its own.
    direct = dict.fromkeys(rid for item in attempts for rid in item["input"]["records"])
    pairs = []
    for item in attempts:
        for change in item["input"]["changes"]:
            if change["to"]:
                pairs.append((change["id"], change["to"]))
            else:
                direct[change["id"]] = None
    try:
        visible = mem.record_evidence(list(direct), project=mem.project_key(Path(cwd)), together=pairs)
        readable = True
    except Exception:  # noqa: BLE001 -- unreadable memory shows no record at all, and says it could not read
        visible, readable = {}, False
    for item in attempts:
        data = item["input"]
        data["records"] = {rid: record for rid, record in data["records"].items() if rid in visible}
        data["changes"] = [change for change in data["changes"]
                           if change["id"] in visible and (not change["to"] or change["to"] in visible)]
        # Without the launcher's digest only a shown delivery says anything about the input, so a block
        # holding nothing visible reads like no block at all.
        if data["state"] == "confirmed" and not data["whole"] and not data["records"]:
            data["state"] = "unknown-format"
        data["older"] = data["older"] and bool(data["records"])
    # A notice with a hidden endpoint must not create or reorder even a visible row.
    records = [(rid, visible[rid]) for rid in _input_ids(attempts)]
    return {"attempts": attempts, "records": records, "readable": readable, "earlier": dropped}


def _current_text(entry):
    """The instruction in force now for this record, or None when there is none or it is not settled."""
    if entry["state"] == "active":
        return entry["body"]
    return entry["successor"]["body"] if entry["successor"] else None


def _mentioned_earlier(item, rid, by_attempt):
    """An earlier input can prove a mention, but cannot tell us what the current turn kept."""
    from worker_bootstrap import memory_predecessor
    seen = {item["attempt"]}
    while item["input"]["state"] == "resumed":
        item = by_attempt.get(memory_predecessor(item["meta"]))
        if item is None or item["attempt"] in seen:
            break
        seen.add(item["attempt"])
        data = item["input"]
        if data["older"]:
            break
        if rid in data["records"] or any(rid in (c["id"], c["to"]) for c in data["changes"]):
            return True
    return False


def delivery(rid, entry, attempts, earlier=0):
    """``[(kind, detail, numbers)]``: how ``rid`` stood in each attempt's input, equal answers grouped.
    ``detail`` is ``(delivered text or None, earlier version's time or "")``. ``earlier`` attempts of the
    route come before these, so numbers stay the route's own."""
    by_attempt = {item["attempt"]: item for item in attempts}
    current, groups = _current_text(entry), {}

    def add(kind, number, text=None, version=""):
        groups.setdefault((kind, text, version), []).append(number)

    for number, item in enumerate(attempts, earlier + 1):
        data = item["input"]
        if data["state"] == "not-started":
            add("not-started", number)
            continue
        if data["state"] not in ("confirmed", "resumed"):
            add("unknown", number)
            continue
        change = next((c for c in data["changes"] if rid in (c["id"], c["to"])), None)
        own = data["records"].get(rid)
        if change:
            add("notice-title" if change["title_only"] else "notice", number, change["text"])
        elif own is None:
            if data["older"]:       # an older block is read only in part, so a missing id proves nothing
                add("unknown", number)
            elif data["state"] == "confirmed":
                add("absent", number)
            else:
                add("earlier" if _mentioned_earlier(item, rid, by_attempt) else "unknown", number)
        elif data["older"]:
            add("unconfirmed", number)
        elif own["form"] == "title":
            add("title", number)
        elif own["body"] is None:
            add("unconfirmed", number)
        elif current is not None and own["body"] == current:
            add("same-excerpt" if current.endswith(_TRUNCATED) else "same", number)
        else:
            version = next((kept["replaced_at"] for kept in entry["history"] if kept["body"] == own["body"]), "")
            add("differs" if current is not None else "received", number, own["body"], version)
    # The newest attempt may share an answer with the oldest one.
    return [(kind, (text, version), numbers) for (kind, text, version), numbers
            in sorted(groups.items(), key=lambda group: group[1][-1])]


def _when(value):
    """``MM-DD HH:MM`` in the reader's time zone, from a registry, preference or history time."""
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return ""
    return (moment.astimezone() if moment.tzinfo else moment).strftime("%m-%d %H:%M")


def wrap(text, room, lines=BODY_LINES):
    """``text`` in rows of at most ``room`` cells, broken at spaces where one stands (Korean words stay
    whole when they fit); past ``lines`` rows the last one ends in ``…``. Returns ``(rows, cut)``."""
    room = max(8, room)
    out = []
    for paragraph in str(text).split("\n"):
        line = ""
        for word in paragraph.split():
            joined = f"{line} {word}" if line else word
            if cell_width(joined) <= room:
                line = joined
                continue
            if line:
                out.append(line)
            line, used = "", 0
            for char in word:
                width = cell_width(char)
                if used + width > room:
                    out.append(line)
                    if len(out) > lines:
                        break
                    line, used = "", 0
                line += char
                used += width
            if len(out) > lines:
                break
        if line:
            out.append(line)
        if len(out) > lines:
            break
    if len(out) <= lines:
        return out, False
    return out[:lines - 1] + [clip_cells(out[lines - 1] + " …", room)], True


class _Page:
    def __init__(self, width):
        self.width, self.rows = max(16, width), []

    def blank(self):
        if self.rows and self.rows[-1]:
            self.rows.append([])

    def put(self, text, key="soft", indent=0, lines=BODY_LINES):
        drawn, cut = wrap(text, self.width - indent, lines)
        for line in drawn:
            self.rows.append([(" " * indent + line, key)])
        return cut

    def field(self, name, text, key="soft", lines=BODY_LINES):
        """``name  value``, the value wrapped under itself; a narrow page puts the value below its name."""
        label = _text(name) if name else ""
        # One value column for every field, a space clear of the longest name in the screen's language.
        column = max(8, *(cell_width(_text(each)) + 2 for each in _FIELD_NAMES)) if self.width >= 40 else 2
        start = len(self.rows)
        if label and column < cell_width(label) + 2:
            self.put(label, "dim", 1)
            label = ""
        cut = self.put(text, key, column, lines)
        if label and len(self.rows) > start:
            body = self.rows[start][0][0][column:]
            self.rows[start] = [(" " + label + " " * (column - 1 - cell_width(label)), "dim"), (body, key)]
        return cut


def _ranges(numbers):
    """``1-3,5`` for attempt numbers, so a long list stays one short token."""
    runs = []
    for number in numbers:
        if runs and number == runs[-1][1] + 1:
            runs[-1][1] = number
        else:
            runs.append([number, number])
    return ",".join(str(a) if a == b else f"{a}{',' if b == a + 1 else '-'}{b}" for a, b in runs)


def _attempt_name(item):
    meta = item["meta"]
    role = meta.get("route_node") or meta.get("worker_type") or "?"
    if meta.get("worker_type") == "owner" and meta.get("dispatch_depth") == "1":
        role = "owner"
    return " · ".join(part for part in (role, meta.get("harness"), _when(item["time"])) if part)


_INPUT_TONE = {"confirmed": "done", "resumed": "done", "not-started": "dim"}


def _attempts(page, attempts, earlier):
    page.blank()
    page.put(_text("inputs"), "branch_s")
    edges = [len(page.rows)]
    if earlier:
        page.put(_text("earlier_attempts", count=earlier), "dim", 1)
    for number, item in enumerate(attempts, earlier + 1):
        data = item["input"]
        state = data["state"]
        word = _text("input_" + state.replace("-", "_"))
        line = f"{number}  {_attempt_name(item)}"
        tone = _INPUT_TONE.get(state, "lvl_y")
        if cell_width(line) + cell_width(word) + 4 <= page.width:
            page.rows.append([(" " + line + "  ", "soft"), (word, tone)])
        else:
            page.put(line, "soft", 1)
            page.put(word, tone, 4)
        edges.append(len(page.rows))
    return edges


_STATE_TONE = {"active": "done", "conflict": "lvl_r", "expired": "lvl_y", "superseded": "lvl_y",
               "merged": "lvl_y", "retired": "lvl_y"}


def _record(page, rid, entry, attempts, earlier):
    """Draw once and return the row boundaries of the removable delivery groups."""
    page.blank()
    scope = _text("scope_global" if entry["scope"] == "global" else "scope_project")
    page.put(f"◆ {rid}", "branch_s")
    page.put(f"{scope} · {entry['type']}", "dim", 2)
    state = entry["state"]
    page.field("state", _text("state_" + state), _STATE_TONE.get(state, "soft"))
    cut = False
    successor = entry["successor"]
    if state == "active":
        cut |= page.field("now", entry["body"], "soft")
    elif successor:
        cut |= page.field("now", f"{successor['id']}: {successor['body']}", "soft")
    else:
        page.field("now", _text("now_unknown" if state == "conflict" else "now_none"), "dim")
    first = "given"
    edges = [len(page.rows)]
    for kind, (text, version), numbers in delivery(rid, entry, attempts, earlier):
        who = _ranges(numbers)
        word = _text("given_" + kind.replace("-", "_"))
        if version:
            word += " " + _text("earlier_version", when=_when(version))
        tone = {"same": "done", "same-excerpt": "done", "differs": "lvl_y", "unknown": "lvl_y"}.get(kind, "soft")
        page.field(first, f"[{who}] {word}" + (f": {text}" if text else ""), tone, BODY_LINES)
        first = ""
        edges.append(len(page.rows))
    if state == "superseded" or state == "merged":
        cut |= page.field("earlier_body", entry["body"], "dim", 3)
    for index, kept in enumerate(entry["history"]):
        cut |= page.field("changed" if not index else "", _text("replaced", when=_when(kept["replaced_at"]),
                                                                    body=kept["body"]), "dim", 3)
    ground = []
    if entry["origin"]:
        ground.append(_text("origin_" + entry["origin"]) + (f" {_when(entry['said'])}" if entry["said"] else ""))
    ground += entry["grounds"][:3]
    page.field("ground", " · ".join(ground) if ground else _text("ground_none"), "dim", 4)
    command = f"mem show {rid}" + (" --include-superseded" if entry["replaced"] else "") + " --no-touch"
    page.field("source", command, "dim", 12)
    if entry["history"]:
        page.field("", f"mem history {rid}", "dim", 12)
    return edges


def _weight(rows):
    return sum(8 + sum(16 + len(json.dumps(text, ensure_ascii=False).encode()) for text, _key in row)
               for row in rows)


def _fits(rows, counted):
    """Reserve the omission notice when the page has more records."""
    return (len(rows) <= MAX_ROWS - (_NOTICE_ROWS if counted else 0)
            and _weight(rows) <= MAX_BYTES - (_NOTICE_BYTES if counted else 0))


def _trim_earliest(page, edges, counted, earlier=None):
    """Remove whole groups, keeping the newest and all fixed rows, including source commands.

    The boundaries belong to the page as drawn. Trim later sections first so earlier offsets hold.
    """
    if len(edges) < 3 or _fits(page.rows, counted):
        return
    start = edges[0]
    size = _weight(page.rows)
    for count, end in enumerate(edges[1:-1], 1):
        size -= _weight(page.rows[edges[count - 1]:end])
        notice = _Page(page.width)
        if earlier is None:
            notice.field("given", _text("given_omitted", count=count), "dim")
        else:
            notice.put(_text("earlier_attempts", count=earlier + count), "dim", 1)
        remaining = len(page.rows) - (end - start) + len(notice.rows)
        if (remaining <= MAX_ROWS - (_NOTICE_ROWS if counted else 0)
                and size + _weight(notice.rows) <= MAX_BYTES - (_NOTICE_BYTES if counted else 0)):
            break
    page.rows[start:end] = notice.rows


def rows(data, width, title=""):
    """The page as rows of ``(text, style key)``, no row wider than ``width`` cells."""
    page = _Page(width)
    page.put(_text("title") + (f" · {title}" if title else ""), "branch_s", lines=2)
    page.put(_text("note"), "dim", lines=6)
    attempts = data["attempts"]
    if not attempts:
        page.blank()
        page.put(_text("no_inputs"), "lvl_y", lines=6)
        return page.rows
    earlier = data.get("earlier", 0)
    inputs = _attempts(page, attempts, earlier)
    if not data["readable"] or not data["records"]:
        page.blank()
        if data["readable"]:
            page.put(_text("no_records"), "dim", lines=6)
        else:
            page.put(_text("memory_unreadable"), "lvl_r", lines=4)
        _trim_earliest(page, inputs, False, earlier)
        return page.rows
    # What moved first (a changed or ended record, or a worker handed something else), so a long page keeps it.
    ordered = sorted(data["records"], key=lambda item: not _moved(*item, attempts))
    for shown, (rid, entry) in enumerate(ordered):
        before = len(page.rows)
        counted = shown + 1 < len(ordered)
        if shown < MAX_RECORDS:
            deliveries = _record(page, rid, entry, attempts, earlier)
            if not shown:
                _trim_earliest(page, deliveries, counted)
                _trim_earliest(page, inputs, counted, earlier)
            if _fits(page.rows, counted):
                continue
        del page.rows[before:]
        page.blank()
        page.put(_text("more_records", count=len(ordered) - shown), "dim", lines=4)
        break
    return page.rows


def _moved(rid, entry, attempts):
    return entry["state"] != "active" or bool(entry["history"]) or any(
        kind in ("differs", "notice", "notice-title") for kind, _detail, _numbers in delivery(rid, entry, attempts))


def page(route_id, *, cwd, width, title="", jobs_paths=None):
    """The popup's rows for one route, or the refusal line for a caller that may not read this detail."""
    import worker_bootstrap as WB
    if WB.memory_reader_refusal():
        refused = _Page(width)
        refused.put(_text("refused"), "lvl_y", lines=4)
        return refused.rows
    return rows(collect(route_id, cwd=cwd, jobs_paths=jobs_paths), width, title)
