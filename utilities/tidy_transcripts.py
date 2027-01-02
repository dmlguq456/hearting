#!/usr/bin/env python3
"""Read the three harnesses' conversation records for session-tidy.

What this adds over ``tools/fleet/refresh_title.read_delta`` /
``read_opencode_delta`` (whose text parsers it reuses, unmodified):

* it reads a **bounded chunk of whole rows** after a cursor and returns the cursor
  of the last row it really consumed.  ``read_delta`` keeps only the last N
  characters of a long delta, so advancing a cursor from it would silently lose the
  front of a long conversation;
* it extracts the **question tool calls with the user's answer text** (Claude
  ``AskUserQuestion``, Codex ``request_user_input``, OpenCode ``question``), one
  record per question;
* it finds the conversation records of the same seat over the last three days;
* it keeps the per-session watermark: the **ranges still unread** (``pending``) inside
  the snapshot it last saw. ``read_pending`` fills a conversation text budget from
  unread ranges, newest first. ``mark_applied`` removes only what a successful apply covered.
  A new append becomes its own range; an old unread front is never overwritten by a
  newer end-of-file.

Position meaning: a byte offset into the JSONL file (Claude, Codex), or for OpenCode
the ``part`` rowid (V1) or the ``session_message`` seq (OpenCode 2), both read through
``opencode_runtime.read_session_parts``; a range is half-open ``[from, to)``.  A row that could not be read
whole (a half-written last line, an unanswered question still open) stays unread.

Public functions (all return plain dicts / dataclasses, never raise for a missing
or unreadable record):

    locate_transcript(harness, sid, hint=None) -> Path | None
    read_chunk(harness, source, cursor=0, sid=None, limit_bytes=DEFAULT_CHUNK_BYTES) -> Chunk
    read_pending(harness, sid, source, limit_bytes=...) -> Chunk        # unread ranges, tail first
    mark_applied(harness, sid, chunk) -> dict                           # drop that range from "unread"
    read_watermark(harness, sid) -> dict            {"cursor": int, "pending": [[from, to], ...], ...}
    write_watermark(harness, sid, cursor, **meta) -> dict               # legacy: "read up to cursor"
    describe_coverage(chunk) -> str                                     # "byte 2,880,000–3,145,728 / 전체 3,145,728"
    select_recent_sessions(seat, cwd=None, now=None, days=3) -> list[dict]
"""

from __future__ import annotations

from bisect import bisect_left
import contextlib
import dataclasses
import datetime
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import time
import unicodedata
from typing import Iterator, Optional

_HERE = Path(__file__).resolve().parent
_TOOLS = _HERE.parent / "tools"
for _path in (str(_HERE), str(_TOOLS)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import session_tidy  # noqa: E402
from session_tidy import iso_utc, now_epoch, read_json, atomic_write_json, ensure_dir, state_root  # noqa: E402
from fleet import refresh_title as _rt  # noqa: E402  (text parsers reused, file not modified)
import session_summary_trigger as _sst  # noqa: E402
from goal_line import own_words  # noqa: E402

HARNESSES = session_tidy.HARNESSES
DEFAULT_CHUNK_BYTES = 256 * 1024
MAX_ROW_BYTES = 8 * 1024 * 1024
COMPACT_SCAN_BYTES = 1024 * 1024
COMPACT_RECENT_BYTES = 8 * 1024
RECENT_DAYS = 3
MAX_DISCOVER_FILES = 300
HEAD_SCAN_BYTES = 64 * 1024
OPEN_QUESTION_STALE_SEC = 6 * 3600


@dataclasses.dataclass
class Chunk:
    """One bounded read.  ``cursor_to`` is where the next read must start."""

    harness: str
    source: str
    cursor_from: int
    cursor_to: int
    eof: bool = True
    rows: int = 0
    text: str = ""
    choices: list = dataclasses.field(default_factory=list)
    skipped_oversize: int = 0
    blocked: str = ""      # "open-question": stopped before an unanswered question
    said: list = dataclasses.field(default_factory=list)   # [offset in text, row time] of each ``[user]`` line
    own: list = dataclasses.field(default_factory=list)    # offsets of the ``[user]`` lines surely the person's own (``_own_line``)
    omitted: list = dataclasses.field(default_factory=list)  # user or peer pieces kept out of memory input
    error: str = ""
    unit: str = "byte"     # "byte" (Claude, Codex) | "rowid" (OpenCode V1) | "seq" (OpenCode 2)
    total: int = 0         # end of the snapshot this chunk was cut from
    pending_after: list = dataclasses.field(default_factory=list)   # ranges still unread once this one is applied
    plan: dict = dataclasses.field(default_factory=dict)            # what ``mark_applied`` needs

    def as_dict(self) -> dict:
        return dataclasses.asdict(self)


# ---------------------------------------------------------------------------
# Where the records are
# ---------------------------------------------------------------------------

def claude_projects_dir(env=None) -> Path:
    env = os.environ if env is None else env
    base = env.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude")
    return Path(base).expanduser() / "projects"


def codex_sessions_dir(env=None) -> Path:
    env = os.environ if env is None else env
    return Path(env.get("CODEX_HOME") or Path.home() / ".codex").expanduser() / "sessions"


def opencode_db_path() -> Path:
    return _sst._opencode_db()


OPENCODE_READ_TRIES = 4        # bounded recovery from transient SQLite access failures


@contextlib.contextmanager
def _opencode_view(db_path: Path) -> Iterator[sqlite3.Connection]:
    """One native read-only view for the chunk, including rows still in the WAL.

    SQLite holds a consistent snapshot across these queries while other windows
    append. Copying the live database and WAL separately instead refused every
    copy whose file signatures changed during the copy, starving a busy session.
    """
    con = sqlite3.connect(db_path.absolute().as_uri() + "?mode=ro&cache=private", uri=True, timeout=1)
    try:
        con.execute("BEGIN")
        yield con
    finally:
        con.close()


def _read_error(exc: Exception) -> str:
    detail = " ".join(str(exc).split())[:180]
    return f"unreadable: {exc.__class__.__name__}" + (f": {detail}" if detail else "")


def _opencode_retry(read, pause: float = 0.5) -> "Chunk":
    """Retry transient access failures a bounded number of times; retain the last cause."""
    chunk = read()
    for _ in range(OPENCODE_READ_TRIES - 1):
        if not chunk.error:
            break
        time.sleep(pause)
        chunk = read()
    return chunk


def locate_transcript(harness: str, sid: str, hint: Optional[str] = None) -> Optional[Path]:
    """The record for one session: a JSONL file, or the OpenCode database."""
    if hint:
        path = Path(hint).expanduser()
        if path.is_file():
            return path
    if not sid:
        return None
    if harness == "claude":
        root = claude_projects_dir()
        if root.is_dir():
            for path in root.glob(f"*/{sid}.jsonl"):
                return path
        return None
    if harness == "codex":
        return _sst._codex_transcript(sid)
    if harness == "opencode":
        db = opencode_db_path()
        return db if db.is_file() else None
    return None


def _compact_text(row: dict, harness: str) -> str:
    """Dialogue text only; tool payloads never become card context."""
    if harness == "claude":
        message = row.get("message") if isinstance(row.get("message"), dict) else {}
        content = message.get("content")
        blocks = content if isinstance(content, list) else [content]
        values = [block.get("text", "") for block in blocks
                  if isinstance(block, dict) and block.get("type") == "text"]
        if isinstance(content, str):
            values = [content]
        return "\n".join(v for v in values if isinstance(v, str)).strip()
    return ""


def _claude_compact_observation(sid: str, source: Path, anchor: dict) -> dict:
    """Read only a bounded tail of one exact Claude transcript; no watermark is consulted."""
    if source.name != f"{sid}.jsonl":
        return {"state": "unknown", "reason": "transcript-session-mismatch", "source": str(source)}
    try:
        info = source.lstat()
        if not stat.S_ISREG(info.st_mode) or source.is_symlink():
            return {"state": "unknown", "reason": "transcript-not-regular", "source": str(source)}
        expected_identity = str(anchor.get("transcript_identity") or "")
        if expected_identity and expected_identity != f"{info.st_dev}:{info.st_ino}":
            return {"state": "unknown", "reason": "transcript-identity-changed", "source": str(source)}
        size = info.st_size
        boundary = anchor.get("boundary_offset")
        if isinstance(boundary, bool) or not isinstance(boundary, int) or boundary < 0 or boundary > size:
            return {"state": "unknown", "reason": "compact-boundary-unknown", "source": str(source)}
        start = max(0, size - COMPACT_SCAN_BYTES)
        boundary_raw = b""
        boundary_start = max(0, boundary - COMPACT_SCAN_BYTES + 1)
        with source.open("rb") as handle:
            handle.seek(start)
            if start:
                handle.readline()       # the first row may start before the bounded window
                start = handle.tell()
            raw = handle.read()
            if start > boundary:
                if boundary_start:
                    handle.seek(boundary_start - 1)
                    boundary_prefix = handle.read(1)
                else:
                    boundary_prefix = b""
                handle.seek(boundary_start)
                boundary_raw = handle.read(boundary - boundary_start)
            after = os.fstat(handle.fileno())
        current = source.lstat()
        identity = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
        if (source.is_symlink()
                or (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) != identity
                or (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns) != identity):
            return {"state": "unknown", "reason": "transcript-changed-during-read", "source": str(source)}
    except OSError as exc:
        return {"state": "unknown", "reason": f"transcript-read-{type(exc).__name__}", "source": str(source)}
    if raw and not raw.endswith(b"\n"):
        tail = raw.rsplit(b"\n", 1)[-1]
        try:
            json.loads(tail)
        except (UnicodeDecodeError, ValueError, TypeError):
            return {"state": "unknown", "reason": "partial-latest-row", "source": str(source)}
    rows, offset = [], start
    for line in raw.splitlines(keepends=True):
        payload = line.rstrip(b"\r\n")
        if not payload:
            offset += len(line)
            continue
        try:
            row = json.loads(payload)
        except (UnicodeDecodeError, ValueError, TypeError):
            return {"state": "unknown", "reason": "malformed-transcript-row", "source": str(source)}
        if not isinstance(row, dict):
            return {"state": "unknown", "reason": "malformed-transcript-row", "source": str(source)}
        rows.append((offset, row))
        offset += len(line)
    main_rows = [(pos, row) for pos, row in rows
                 if row.get("type") in ("user", "assistant")
                 and row.get("isSidechain") is not True and row.get("isMeta") is not True
                 and row.get("isCompactSummary") is not True]
    boundary_rows = []
    boundary_partial = False
    if boundary_raw:
        boundary_offset = boundary_start
        boundary_lines = boundary_raw.splitlines(keepends=True)
        if boundary_start:
            # The preceding byte tells whether this bounded window starts on a row boundary.
            if boundary_prefix != b"\n" and boundary_lines:
                boundary_offset += len(boundary_lines.pop(0))
        for line in boundary_lines:
            if not line.endswith(b"\n"):
                break
            payload = line.rstrip(b"\r\n")
            if payload:
                try:
                    row = json.loads(payload)
                except (UnicodeDecodeError, ValueError, TypeError):
                    row = None
                if isinstance(row, dict):
                    boundary_rows.append((boundary_offset, row))
                else:
                    boundary_partial = True
            boundary_offset += len(line)
        boundary_rows = [(pos, row) for pos, row in boundary_rows
                         if row.get("type") in ("user", "assistant")
                         and row.get("isSidechain") is not True and row.get("isMeta") is not True
                         and row.get("isCompactSummary") is not True]
    if not main_rows:
        return {"state": "unknown", "reason": "no-main-transcript-row", "source": str(source)}
    reply_rows = sorted(main_rows + boundary_rows, key=lambda item: item[0])
    _last_pos, latest = main_rows[-1]
    message = latest.get("message") if isinstance(latest.get("message"), dict) else {}
    terminal = latest.get("type") == "assistant" and message.get("stop_reason") == "end_turn"
    # If the exact boundary has fallen before this scan window, only the latest
    # terminal row remains provable; the omitted earlier tail is reported as partial.
    partial = start > boundary or boundary_partial
    recent_rows, seen_uuids = [], set()
    def add_recent(pos, row):
        uid = str(row.get("uuid") or f"offset:{pos}")
        if uid in seen_uuids:
            return
        seen_uuids.add(uid)
        text = _compact_text(row, "claude")
        if text:
            recent_rows.append(f"[{row['type']}] {text}")
    preserved = None
    boundary_row = None
    for _pos, row in reversed(rows):
        if _pos == boundary and row.get("type") == "system" and row.get("subtype") == "compact_boundary":
            boundary_row = row
            metadata = row.get("compactMetadata")
            if isinstance(metadata, dict):
                preserved = metadata
            break
    if boundary_row is None:
        for _pos, row in reversed(rows):
            if _pos > boundary:
                continue
            if row.get("isCompactSummary") is True:
                metadata = row.get("compactMetadata")
                segment = metadata.get("preservedSegment") if isinstance(metadata, dict) else None
                if isinstance(segment, dict):
                    preserved = {"preservedSegment": segment}
                break
    if preserved is None:
        partial = True
    if isinstance(preserved, dict):
        messages = preserved.get("preservedMessages") if isinstance(preserved.get("preservedMessages"), dict) else {}
        segment = preserved.get("preservedSegment") if isinstance(preserved.get("preservedSegment"), dict) else preserved
        explicit_uuids = messages.get("uuids") if isinstance(messages.get("uuids"), list) else []
        keep_uuids = {str(uid) for uid in explicit_uuids if uid}
        start_uuid = segment.get("headUuid") or segment.get("startUuid") or segment.get("start_uuid")
        end_uuid = segment.get("tailUuid") or segment.get("endUuid") or segment.get("end_uuid")
        by_uuid = {str(row.get("uuid")): (pos, row) for pos, row in reply_rows if row.get("uuid")}
        if keep_uuids:
            kept_rows = [(pos, row) for uid in explicit_uuids for pos, row in [by_uuid.get(str(uid), (None, None))]
                         if row is not None and row.get("type") in ("user", "assistant")
                         and row.get("isSidechain") is not True and row.get("isMeta") is not True
                         and row.get("isCompactSummary") is not True]
            if len({str(row.get("uuid")) for _pos, row in kept_rows}) != len(keep_uuids):
                partial = True
            for pos, row in kept_rows:
                add_recent(pos, row)
        elif start_uuid and end_uuid and start_uuid in by_uuid and end_uuid in by_uuid:
            lo = by_uuid[start_uuid][0]
            hi = by_uuid[end_uuid][0]
            def on_lineage(uid):
                seen = set()
                current = str(uid)
                for _ in range(256):
                    if current == str(start_uuid):
                        return True
                    if current in seen or current not in by_uuid:
                        return False
                    seen.add(current)
                    current = str(by_uuid[current][1].get("parentUuid") or "")
                    if not current:
                        return False
                return False

            if lo <= hi and on_lineage(end_uuid):
                for pos, row in main_rows:
                    if lo <= pos <= hi and on_lineage(row.get("uuid") or ""):
                        add_recent(pos, row)
            else:
                partial = True
        else:
            partial = True
    preserved_recent = "\n".join(recent_rows)
    for pos, row in main_rows:
        if pos < boundary:
            continue
        add_recent(pos, row)
    recent = "\n".join(recent_rows)
    recent = recent.encode("utf-8")[-COMPACT_RECENT_BYTES:].decode("utf-8", "ignore")
    post_rows = [(pos, row) for pos, row in main_rows if pos >= boundary]
    post_recent_rows, post_seen = [], set()
    for pos, row in post_rows:
        uid = str(row.get("uuid") or f"offset:{pos}")
        if uid in post_seen:
            continue
        post_seen.add(uid)
        text = _compact_text(row, "claude")
        if text:
            post_recent_rows.append(f"[{row['type']}] {text}")
    post_recent = "\n".join(post_recent_rows).encode("utf-8")[-COMPACT_RECENT_BYTES:].decode("utf-8", "ignore")
    reply_candidates = []
    preserved_reply_uuids = keep_uuids if isinstance(preserved, dict) else set()
    for pos, row in reply_rows:
        if pos >= boundary or (preserved_reply_uuids and str(row.get("uuid") or "") not in preserved_reply_uuids):
            continue
        msg = row.get("message") if isinstance(row.get("message"), dict) else {}
        text = _compact_text(row, "claude")
        if row.get("type") == "assistant" and msg.get("stop_reason") == "end_turn" and text:
            reply_candidates.append((pos, row, text))
    if not reply_candidates:
        for pos, row in reply_rows:
            if pos >= boundary:
                continue
            msg = row.get("message") if isinstance(row.get("message"), dict) else {}
            text = _compact_text(row, "claude")
            if row.get("type") == "assistant" and msg.get("stop_reason") == "end_turn" and text:
                reply_candidates.append((pos, row, text))
    last_reply = None
    if reply_candidates:
        pos, row, text = reply_candidates[-1]
        first_line = next((line.strip() for line in text.splitlines() if line.strip()), "")
        first_line = first_line.encode("utf-8")[:1024].decode("utf-8", "ignore")
        last_reply = {"uuid": str(row.get("uuid") or ""), "byte_offset": pos,
                      "timestamp": str(row.get("timestamp") or ""), "first_line": first_line}
    return {"state": "ready" if terminal else "pending", "reason": "" if terminal else "turn-not-ended",
            "source": str(source), "boundary": boundary, "recent": recent,
            "recent_preserved": preserved_recent, "recent_post": post_recent, "last_reply": last_reply,
            "recent_partial": bool(partial or not recent_rows), "latest_type": latest.get("type"),
            "latest_stop_reason": message.get("stop_reason")}


def _decode_json(value):
    try:
        return json.loads(value) if isinstance(value, (str, bytes, bytearray)) else value
    except (ValueError, TypeError, UnicodeDecodeError):
        return None


def _opencode_compact_observation(sid: str, source: Path, anchor: dict, *, native_idle: bool) -> dict:
    """Validate summary/compaction lineage and the latest completed main turn in one RO view."""
    summary_id = str(anchor.get("summary_id") or "")
    parent_id = str(anchor.get("parent_id") or "")
    tail_start_id = str(anchor.get("tail_start_id") or "")
    if not summary_id or not parent_id:
        return {"state": "unknown", "reason": "compact-anchor-missing", "source": str(source)}
    try:
        with _opencode_view(source) as con:
            message_rows = con.execute(
                "SELECT id, data FROM message WHERE session_id = ? ORDER BY time_created DESC LIMIT 64", (sid,)
            ).fetchall()
            messages = []
            for message_id, raw in reversed(message_rows):
                info = _decode_json(raw)
                if not isinstance(info, dict):
                    return {"state": "unknown", "reason": "malformed-opencode-message", "source": str(source)}
                parts_raw = con.execute("SELECT id, data FROM part WHERE session_id = ? AND message_id = ? ORDER BY rowid",
                                        (sid, message_id)).fetchall()
                parts = []
                for part_id, data in parts_raw:
                    part = _decode_json(data)
                    if not isinstance(part, dict):
                        return {"state": "unknown", "reason": "malformed-opencode-part", "source": str(source)}
                    part.setdefault("id", part_id)
                    parts.append(part)
                messages.append({"id": str(message_id), "info": info, "parts": parts})
    except (OSError, sqlite3.Error) as exc:
        return {"state": "unknown", "reason": f"opencode-read-{type(exc).__name__}", "source": str(source)}

    by_id = {row["id"]: row for row in messages}
    summary = by_id.get(summary_id)
    parent = by_id.get(parent_id)
    if not summary or not parent:
        return {"state": "unknown", "reason": "compact-anchor-not-found", "source": str(source)}
    info = summary["info"]
    if info.get("role") != "assistant" or info.get("summary") is not True or str(info.get("parentID") or "") != parent_id:
        return {"state": "unknown", "reason": "summary-parent-mismatch", "source": str(source)}
    compact_parts = [part for part in parent["parts"] if part.get("type") == "compaction"]
    part_anchor = str(anchor.get("compaction_part_id") or "")
    matching = [part for part in compact_parts
                if not part_anchor or str(part.get("id") or "") == part_anchor]
    if not any(part.get("auto") is True or (isinstance(part.get("data"), dict)
                                             and part["data"].get("auto") is True) for part in matching):
        return {"state": "unknown", "reason": "automatic-compaction-part-not-found", "source": str(source)}

    summary_index = messages.index(summary)
    start_index = summary_index
    tail_found = not tail_start_id
    if tail_start_id:
        for index, row in enumerate(messages):
            if row["id"] == tail_start_id:
                start_index, tail_found = index, True
                break
        if not tail_found and any(str(part.get("id") or "") == tail_start_id for part in matching):
            start_index, tail_found = messages.index(parent), True
        if not tail_found:
            # Preserve only the provable post-summary tail if the runtime's retained
            # boundary is absent from this bounded view.
            start_index = summary_index
    after = messages[summary_index + 1:]
    ordinary = [row for row in after if row["info"].get("summary") is not True]
    latest_user = next((row for row in reversed(ordinary) if row["info"].get("role") == "user"), None)
    latest_assistant = next((row for row in reversed(ordinary) if row["info"].get("role") == "assistant"), None)
    if (not native_idle or not latest_user or not latest_assistant
            or latest_user["info"].get("synthetic") is True
            or any(part.get("synthetic") is True for part in latest_user["parts"])
            or latest_assistant["info"].get("synthetic") is True
            or any(part.get("synthetic") is True for part in latest_assistant["parts"])
            or str(latest_assistant["info"].get("parentID") or "") != latest_user["id"]):
        ready = False
    else:
        finish = str(latest_assistant["info"].get("finish") or "")
        pending_tools = any(part.get("type") == "tool" and
                            (part.get("state") or {}).get("status") in ("pending", "running")
                            for part in latest_assistant["parts"])
        ready = bool(finish in ("stop", "end_turn", "complete")
                     and not latest_assistant["info"].get("error")
                     and not latest_assistant["info"].get("toolCalls") and not pending_tools)
    recent_rows = []
    for row in messages[start_index:]:
        if row["id"] != summary_id and row["info"].get("summary") is not True \
                and row["info"].get("synthetic") is not True:
            role = row["info"].get("role")
            if role in ("user", "assistant"):
                for part in row["parts"]:
                    if part.get("type") == "text" and not part.get("synthetic") and isinstance(part.get("text"), str):
                        recent_rows.append(f"[{role}] {part['text']}")
    recent = "\n".join(recent_rows)
    recent = recent.encode("utf-8")[-COMPACT_RECENT_BYTES:].decode("utf-8", "ignore")
    return {"state": "ready" if ready else "pending", "reason": "" if ready else "turn-or-idle-not-confirmed",
            "source": str(source), "recent": recent, "recent_partial": not tail_found,
            "latest_assistant": latest_assistant["id"] if latest_assistant else "",
            "latest_finish": (latest_assistant or {}).get("info", {}).get("finish", "")}


def compact_observation(harness: str, sid: str, source_hint: str, anchor: dict,
                        *, native_idle: bool = False) -> dict:
    """Read-only compact evidence and a bounded conversation tail; never changes tidy watermarks."""
    source = locate_transcript(harness, sid, source_hint or None)
    if source is None:
        return {"state": "unknown", "reason": "transcript-not-found", "source": source_hint or ""}
    if harness == "claude":
        return _claude_compact_observation(sid, source, anchor)
    if harness == "codex":
        return _codex_compact_observation(sid, source, anchor)
    if harness == "opencode":
        return _opencode_compact_observation(sid, source, anchor, native_idle=native_idle)
    return {"state": "unknown", "reason": "unsupported-harness", "source": str(source)}


def _codex_compact_observation(sid: str, source: Path, anchor: dict) -> dict:
    """Confirm this Codex compacted turn from a later exact-session task_complete row."""
    try:
        info = source.lstat()
        if source.is_symlink() or not stat.S_ISREG(info.st_mode):
            return {"state": "unknown", "reason": "unsafe-transcript", "source": str(source)}
        expected_identity = str(anchor.get("transcript_identity") or "")
        identity = f"{info.st_dev}:{info.st_ino}"
        if not expected_identity or expected_identity != identity:
            return {"state": "unknown", "reason": "transcript-identity-changed", "source": str(source)}
        boundary = anchor.get("boundary_offset")
        if isinstance(boundary, bool) or not isinstance(boundary, int) or boundary < 0 or info.st_size < boundary:
            return {"state": "unknown", "reason": "compact-boundary-invalid", "source": str(source)}
        with source.open("rb") as handle:
            head = handle.read(HEAD_SCAN_BYTES)
            handle.seek(max(boundary, info.st_size - COMPACT_SCAN_BYTES))
            start = handle.tell()
            tail = handle.read(COMPACT_SCAN_BYTES)
        meta = None
        for raw in head.splitlines():
            try:
                row = json.loads(raw)
            except (ValueError, UnicodeDecodeError):
                continue
            if isinstance(row, dict) and row.get("type") == "session_meta":
                meta = row.get("payload") if isinstance(row.get("payload"), dict) else None
                break
        if (not isinstance(meta, dict) or str(meta.get("id") or meta.get("session_id") or "") != sid
                or (isinstance(meta.get("source"), dict) and meta["source"].get("subagent"))):
            return {"state": "unknown", "reason": "session-identity-changed", "source": str(source)}
        expected_turn = str(anchor.get("turn_id") or "")
        rows = tail.splitlines(keepends=True)
        if start > 0:
            with source.open("rb") as handle:
                handle.seek(start - 1)
                if handle.read(1) != b"\n":
                    rows = rows[1:]
        completed = None
        latest_input = -1
        offset = start
        for index, raw in enumerate(rows):
            line_start = offset
            offset += len(raw)
            try:
                row = json.loads(raw.rstrip(b"\r\n"))
            except (ValueError, UnicodeDecodeError):
                if index == len(rows) - 1:
                    return {"state": "pending", "reason": "transcript-incomplete", "source": str(source)}
                return {"state": "unknown", "reason": "malformed-transcript-row", "source": str(source)}
            if not isinstance(row, dict):
                return {"state": "unknown", "reason": "malformed-transcript-row", "source": str(source)}
            payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
            row_type = str(row.get("type") or "")
            if row_type == "response_item" and payload.get("type") == "message" and payload.get("role") == "user":
                latest_input = line_start
            if row_type == "event_msg" and payload.get("type") in ("task_complete", "turn_completed"):
                turn_id = str(payload.get("turn_id") or payload.get("turnId") or "")
                if expected_turn and turn_id != expected_turn:
                    continue
                completed = {"turn_id": turn_id, "offset": line_start}
        if not completed:
            return {"state": "pending", "reason": "turn-not-ended", "source": str(source),
                    "boundary": boundary, "turn_id": expected_turn}
        if latest_input > int(completed["offset"]):
            return {"state": "pending", "reason": "new-input-after-turn", "source": str(source),
                    "boundary": boundary, "turn_id": completed["turn_id"]}
        return {"state": "ready", "reason": "", "source": str(source), "boundary": boundary,
                "completion_offset": completed["offset"], "turn_id": completed["turn_id"]}
    except OSError as exc:
        return {"state": "unknown", "reason": f"transcript-{type(exc).__name__}", "source": str(source)}


# ---------------------------------------------------------------------------
# Normalizing rows (text) and pulling out question tool records
# ---------------------------------------------------------------------------

def _queued_texts(att) -> list:
    """The person's words in a mid-turn ``queued_command`` attachment; none for a task notification."""
    if not isinstance(att, dict) or att.get("type") != "queued_command":
        return []
    origin, prompt = att.get("origin"), att.get("prompt")
    kind = origin.get("kind") if isinstance(origin, dict) else origin
    parts = [b.get("text") if isinstance(b, dict) else None for b in prompt] if isinstance(prompt, list) else [prompt]
    parts = [_rt._user_text(t) for t in parts if isinstance(t, str)]
    return [] if "task-notification" in (att.get("commandMode"), kind) or any(
        t.lstrip().startswith("<task-notification") for t in parts) else parts


def _dialogue_blocks(data, harness: str, peer: bool = False) -> tuple[str, list[str]]:
    """Keep native text boundaries for tidy when a block ends in a sender tail."""
    if not isinstance(data, dict):
        return "", []
    if harness == "claude":
        if data.get("isSidechain") or data.get("isMeta"):
            return "", []
        if peer and data.get("type") == "attachment":
            texts, role = _queued_texts(data.get("attachment")), "user"
        elif data.get("type") not in ("user", "assistant"):
            return "", []
        else:
            texts, role = _rt._claude_text(data), data["type"]
    else:
        texts = _rt._codex_text(data)
        payload = data.get("payload") or {}
        role = str(payload.get("role") or ("assistant" if data.get("type") == "item.completed" else ""))
    blocks = [t.strip() for t in texts if isinstance(t, str) and t.strip()]
    text = "\n".join(blocks)
    if role == "user" and harness == "codex" and _rt._codex_bootstrap_user_text(text):
        return "", []
    if peer and role == "user" and len(blocks) > 1:
        # A native block supplies the start that a display tail alone cannot
        # identify within free text. Leave adjacent ordinary blocks joined.
        groups, pending = [], []
        for block in blocks:
            if _sender_tail(block) and "\n" in block:
                if pending:
                    groups.append("\n".join(pending))
                    pending.clear()
                groups.append(block)
            else:
                pending.append(block)
        if pending:
            groups.append("\n".join(pending))
        return role, groups
    return role, [text] if text else []


_ENVELOPE_OPEN = re.compile(r"<cross-session-message\b[^>]*>")
_ENVELOPE_CLOSE = "</cross-session-message>"
_PEER_TRAILER_LINE = re.compile(r"\((?:peer|runtime)-from:[^\n]*\)[ \t]*")
# ``runtime_turn_source`` rescans from every opener, so it judges only a row with a handful of them.
_RUNTIME_OPENER = re.compile(r"<(?:task-notification|subagent|agent-message|system-reminder|shell)")
# Claude's introduction of an ``<agent-message>`` turn, word for word: what the person adds to it is theirs.
_AGENT_INTRO = "Another Claude session sent a message:"
_LOOSE_INTRO = re.compile(r"\s*Another Claude session sent a message([^\n:]*):")
# Its fixed closing paragraph (as ``runtime_turn_source`` reads it), bounded so a long line is not rescanned.
_AGENT_NOTE = re.compile(r'\s*That "other Claude session" is an agent working inside this same session\b'
                         r"[^\n]{0,600}?that's permission laundering\.")
# Blocks whose two edges the runtime writes, by opener: their closer.
_BLOCK_OPEN = re.compile(r"<(cross-session-message|agent-message|pasted_content)\b")
_BLOCK_CLOSE = {"cross-session-message": _ENVELOPE_CLOSE, "agent-message": "</agent-message>",
                "pasted_content": "</pasted_content"}
_PASTE_OPEN = re.compile(r'<pasted_content id="([^"\r\n]+)">')


def _sender_tail(body: str) -> bool:
    last = body.rpartition("\n")[2]
    return re.fullmatch(_rt._DISPLAY_TAIL_LINE, last) is not None or _PEER_TRAILER_LINE.fullmatch(last) is not None


def _peer_row(text: str) -> bool:
    """True only when the whole user row is another session's or the runtime's: one complete cross-session
    envelope, a display form (a body ending in its ``— [d4]`` tail), a body ending in the
    sender trailer, Claude's ``<agent-message>`` turn alone, or one paste wrapper holding such a row.
    One linear look, no scan for pieces: a row with any words of the person's own is not wholly peer."""
    body = text.strip()
    wrapped = session_tidy._PROMPT_PASTE_BLOCK.fullmatch(body)
    if wrapped:
        body = wrapped.group("body").strip()
    if not body:
        return False
    if _ENVELOPE_OPEN.match(body):
        return body.find(_ENVELOPE_CLOSE) == len(body) - len(_ENVELOPE_CLOSE)
    return (_sender_tail(body)
            or ("<agent-message" in body and len(_RUNTIME_OPENER.findall(body)) <= 8
                and session_tidy.runtime_turn_source(body) == "peer" and _exact_intro(body)))


def _exact_intro(body: str) -> bool:
    """Claude's introduction, when the turn has one, carries no word of the person's (``runtime_turn_source``
    takes any words before its colon as framing)."""
    loose = _LOOSE_INTRO.match(session_tidy._RUNTIME_BLOCK.sub("", body))
    return not loose or not loose.group(1)


def _row_parts(text: str) -> list:
    """``(is_peer, piece)`` of a user row that is not wholly peer, in its order.  Only a block whose two
    edges the runtime wrote is another session's: a complete cross-session envelope, Claude's
    ``<agent-message>`` with its exact introduction and closing paragraph, or a paste holding a whole peer
    row.  The words around them stay the person's.  One forward look, never into a block: an opener without
    its own closer, or with another of its kind before it, ends the look and the rest stays the person's."""
    spans, at, pos = [], 0, 0
    while True:
        found = _BLOCK_OPEN.search(text, pos)
        if not found:
            break
        kind, start = found.group(1), found.start()
        inner = text.find(">", found.end()) + 1
        close = text.find(_BLOCK_CLOSE[kind], inner) if inner else -1
        if close < 0 or text.find("<" + kind, found.end(), close) >= 0:
            break
        end, peer = close + len(_BLOCK_CLOSE[kind]), True
        if kind == "pasted_content":
            opener = _PASTE_OPEN.fullmatch(text, start, inner)
            shut = opener and next((s for s in (">", f' id="{opener.group(1)}">') if text.startswith(s, end)), None)
            if not shut:
                break
            end, peer = end + len(shut), _peer_row(text[inner:close])
        elif kind == "agent-message":
            head = len(text[at:start].rstrip()) + at - len(_AGENT_INTRO)
            if head >= at and text.startswith(_AGENT_INTRO, head) and (head == at or text[head - 1] == "\n"):
                start = head
            note = _AGENT_NOTE.match(text, end)
            end = note.end() if note else end
        if peer:
            spans += [(False, at, start), (True, start, end)]
            at = end
        pos = end
    spans.append((False, at, len(text)))
    parts: list = []
    for peer, lo, hi in spans:
        if not text[lo:hi].strip():
            continue
        if parts and parts[-1][0] == peer:      # blocks side by side read as one line
            parts[-1][2] = hi
        else:
            parts.append([peer, lo, hi])
    return [(peer, text[lo:hi].strip()) for peer, lo, hi in parts] or [(False, text)]


OWN_LINE_MAX = 800
# Someone else's words inside a line: markup a harness or hook writes, a sender's mark, a speaker's name
# before the words, a quoted line.
_OWN_DOUBT = re.compile(r"</?[A-Za-z][\w-]*(?:[\s/>]|$)|^>|<<|\[Pasted |\((?:peer|runtime)-from:"
                        r"|— (?:\[[0-9a-f?]{1,2}\]|claude|codex|opencode)"
                        r"|^[^\s:：]{1,20}(?: [^\s:：]{1,20}){0,3} ?(?::\s|：)|^\[[^\]]{1,20}\]\s|^\S{1,20}> ")
_APOSTROPHE = re.compile(r"(?<=[A-Za-z])['’](?=[A-Za-z])")
_QUOTE_MARKS = frozenset("\"'`´＂＇｀〝〞〟❛❜❝❞〈〉⟨⟩《》≪≫「」『』｢｣【】〔〕")


def _quotes(line: str) -> bool:
    """Any quotation mark at all: a mark that closes may touch the next word (Korean particles do), so
    only an apostrophe between two Latin letters is none."""
    return any(ch in _QUOTE_MARKS or unicodedata.category(ch) in ("Pi", "Pf") for ch in _APOSTROPHE.sub("", line))


def _typed_row(harness: str, data) -> bool:
    """Whether the harness recorded this row as typed at the person's prompt.

    Claude names a row's origin and prompt source, Codex the kind of every item in it; a row without
    that mark does not say who wrote it.  OpenCode files what it writes itself under other types."""
    if harness == "opencode":
        return True
    if not isinstance(data, dict):
        return False
    if harness == "claude":
        note = data.get("attachment") if data.get("type") == "attachment" else None
        origin = (note if isinstance(note, dict) else data).get("origin")
        if (origin.get("kind") if isinstance(origin, dict) else origin) != "human" or "hookText" in data:
            return False
        return note.get("commandMode") == "prompt" if isinstance(note, dict) else \
            data.get("promptSource") in ("typed", "queued")
    meta = (data.get("payload") or {}).get("internal_chat_message_metadata_passthrough")
    kinds = meta.get("content_item_kinds") if isinstance(meta, dict) else None
    return isinstance(kinds, list) and bool(kinds) and all(kind == "user.text" for kind in kinds)


def _typed_by_hearting(line: str) -> bool:
    """A bare line Hearting itself types into a window: the two follow-ups of a session tidy.  What else it
    types carries a sender's mark, opens with a name and a colon (Codex's automatic continuation), is a slash
    command, or is longer than one line may be (the card request)."""
    import session_tidy_clear as clear  # the module that types them owns their words; it reads this one too
    return line in (clear.CONTINUE_TEXT, clear.STATUS_ONLY_TEXT)


def _own_line(text: str) -> bool:
    """One typed line with nobody else's words in it.  A Codex record marks no paste, and the others only
    one of four lines or more, so a row of several lines may hold one anywhere and never counts."""
    line = text.strip()
    from notice_text import first_line_openings
    return (0 < len(line) <= OWN_LINE_MAX and len(line.splitlines()) == 1 and not _OWN_DOUBT.search(line)
            and not line.startswith((*_rt._DELIVERY_HEADS, *first_line_openings()))   # a line of a delivery, quoted
            and not _quotes(line) and bool(_rt._human_language_text(line)) and not _typed_by_hearting(line))


def _split_answer(answer: str, labels: list, multi: bool) -> list:
    """Chosen labels out of the joined answer text; a free-text answer stays whole."""
    answer = (answer or "").strip()
    if not answer:
        return []
    if answer in labels:
        return [answer]
    if not multi:
        return [answer]
    found, rest = [], answer
    while rest:
        for label in sorted(labels, key=len, reverse=True):
            if rest == label or rest.startswith(label + ", "):
                found.append(label)
                rest = rest[len(label):].lstrip(", ").strip()
                break
        else:
            return [answer]
    return found


def _option_list(question: dict) -> list:
    out = []
    for option in question.get("options") or []:
        if isinstance(option, dict) and option.get("label") is not None:
            out.append({"label": str(option.get("label")), "description": str(option.get("description") or "")})
    return out


def _choice_record(harness, call_id, asked_at, question, answers, answer_raw, note="", index=0,
                   answered_at="") -> Optional[dict]:
    text = str(question.get("question") or "").strip()
    answers = [str(a).strip() for a in answers if str(a).strip()]
    if not text or not answers:
        return None
    return {
        "harness": harness,
        "call_id": call_id,
        "index": index,
        "asked_at": asked_at,
        "answered_at": _row_time(answered_at) if answered_at else "",   # the answer row's own time
        "header": str(question.get("header") or ""),
        "question": text,
        "options": _option_list(question),
        "multi_select": bool(question.get("multiSelect") or question.get("multiple")),
        "answers": answers,
        "answer_raw": answer_raw,
        "note": note,
    }


_CLAUDE_PAIR_RE = re.compile(r'"([^"]*)"="([^"]*)"')


def _claude_choices(data, uses: dict, lookup=None, before: int = 0) -> list:
    out = []
    message = data.get("message") if isinstance(data, dict) else None
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return out
    stamp = str(data.get("timestamp") or "")
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "tool_use" and block.get("name") == "AskUserQuestion":
            questions = (block.get("input") or {}).get("questions")
            if isinstance(questions, list):
                uses[block.get("id")] = {"questions": questions, "asked_at": stamp}
        elif block.get("type") == "tool_result":
            tid = block.get("tool_use_id")
            result = data.get("toolUseResult")
            if isinstance(result, dict) and isinstance(result.get("answers"), dict) \
                    and isinstance(result.get("questions"), list):
                questions, answers = result["questions"], result["answers"]
                notes = result.get("annotations") if isinstance(result.get("annotations"), dict) else {}
            elif not block.get("is_error") and isinstance(block.get("content"), str) and '"="' in block["content"]:
                answers = {k: v for k, v in _CLAUDE_PAIR_RE.findall(block["content"])}
                questions, notes = [], {}
            else:
                continue
            call = uses.get(tid) or (lookup(tid, before) if answers and lookup else {})
            questions = questions or call.get("questions", [])
            asked = call.get("asked_at") or stamp
            for index, question in enumerate(questions):
                if not isinstance(question, dict):
                    continue
                key = str(question.get("question") or "")
                raw = answers.get(key, answers.get(key.strip()))
                if raw is None:
                    continue
                labels = [o["label"] for o in _option_list(question)]
                note = notes.get(key) or {}
                rec = _choice_record("claude", tid or "", asked, question,
                                     _split_answer(str(raw), labels, bool(question.get("multiSelect"))),
                                     str(raw), str(note.get("notes") or "") if isinstance(note, dict) else "", index,
                                     answered_at=stamp)
                if rec:
                    out.append(rec)
    return out


def _codex_records(data, calls: dict, lookup=None, before: int = 0) -> list:
    payload = data.get("payload") if isinstance(data, dict) else None
    if not isinstance(payload, dict) or data.get("type") != "response_item":
        return []
    kind = payload.get("type")
    if kind == "function_call" and str(payload.get("name") or "").startswith("request_user_input"):
        try:
            args = json.loads(payload.get("arguments") or "{}")
        except ValueError:
            return []
        if isinstance(args, dict) and isinstance(args.get("questions"), list):
            calls[payload.get("call_id")] = {"questions": args["questions"], "asked_at": str(data.get("timestamp") or "")}
        return []
    if kind != "function_call_output":
        return []
    call_id = payload.get("call_id")
    raw = payload.get("output")
    try:
        result = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return []
    answers = result.get("answers") if isinstance(result, dict) else None
    if not isinstance(answers, dict) or not answers:
        return []
    call = calls.get(call_id) or (lookup(call_id, before) if lookup else {})
    if not call:
        return []
    out = []
    for index, question in enumerate(call["questions"]):
        if not isinstance(question, dict):
            continue
        value = answers.get(question.get("id"))
        if isinstance(value, dict):
            value = value.get("answers")
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, list):
            continue
        rec = _choice_record("codex", str(call_id), call["asked_at"], question, value,
                             json.dumps(value, ensure_ascii=False), "", index, answered_at=data.get("timestamp"))
        if rec:
            out.append(rec)
    return out


def _question_calls(harness: str, path: Path):
    """Look up calls before an answer, indexing the prefix at most once per read."""
    tool = b"AskUserQuestion" if harness == "claude" else b"request_user_input"
    extract = _claude_choices if harness == "claude" else _codex_records
    calls, scanned = {}, False

    def lookup(call_id, before):
        nonlocal scanned
        if not call_id or before <= 0:
            return {}
        if not scanned:
            scanned = True
            try:
                with open(path, "rb") as handle:
                    position = 0
                    for line in handle:
                        position += len(line)
                        if position > before:
                            break
                        if tool in line:
                            found: dict = {}
                            try:
                                extract(json.loads(line), found)
                            except ValueError:
                                continue
                            for key, call in found.items():
                                calls.setdefault(key, (position, call))
            except OSError:
                pass
        position, call = calls.get(call_id, (0, {}))
        return call if position <= before else {}

    return lookup


def _opencode_choices(part: dict) -> list:
    state = part.get("state") if isinstance(part.get("state"), dict) else {}
    if part.get("tool") != "question" or state.get("status") != "completed":
        return []
    questions = (state.get("input") or {}).get("questions")
    answers = (state.get("metadata") or {}).get("answers")
    if not isinstance(questions, list) or not isinstance(answers, list):
        return []
    started = (state.get("time") or {}).get("start")
    asked = iso_utc(started / 1000) if isinstance(started, (int, float)) else ""
    out = []
    for index, question in enumerate(questions):
        if not isinstance(question, dict) or index >= len(answers):
            continue
        value = answers[index]
        value = [value] if isinstance(value, str) else value
        if not isinstance(value, list):
            continue
        rec = _choice_record("opencode", str(part.get("callID") or ""), asked, question, value,
                             json.dumps(value, ensure_ascii=False), "", index)
        if rec:
            out.append(rec)
    return out


# ---------------------------------------------------------------------------
# Chunked readers
# ---------------------------------------------------------------------------

def _complete_rows(path: Path, cursor: int, limit: int) -> tuple[list, int, bool, int]:
    """Whole JSONL rows after ``cursor``: ``(rows, new_cursor, eof, skipped_oversize)``.

    Reads at most ``limit`` bytes (a single longer row is read whole, up to
    ``MAX_ROW_BYTES``) and cuts at the last newline, so ``new_cursor`` always sits
    on a row boundary.  A last row without a newline counts only when it parses
    (a half-written row stays for the next read); a row over ``MAX_ROW_BYTES`` is
    stepped over and counted, so one giant tool output cannot stall the cursor.
    """
    with open(path, "rb") as handle:
        size = os.fstat(handle.fileno()).st_size
        if cursor >= size:
            return [], cursor, True, 0
        handle.seek(cursor)
        buf = handle.read(limit)
        end = buf.rfind(b"\n")
        rows = [r for r in buf[:end].split(b"\n") if r.strip()] if end >= 0 else []
        new_cursor = cursor + end + 1 if end >= 0 else cursor
        tail = buf[end + 1:]
        skipped = 0
        if tail and end < 0 and cursor + len(buf) < size:
            # One row longer than the limit: keep reading until its newline.
            while b"\n" not in tail and len(tail) < MAX_ROW_BYTES:
                more = handle.read(min(1 << 20, MAX_ROW_BYTES - len(tail)))
                if not more:
                    break
                tail += more
            if b"\n" in tail:
                row = tail[:tail.index(b"\n") + 1]
                rows, new_cursor, tail = [row.rstrip(b"\n")], cursor + len(row), b""
            elif cursor + len(tail) < size:
                skip_to = cursor + len(tail)
                handle.seek(skip_to)
                while True:
                    more = handle.read(1 << 20)
                    if not more:
                        break
                    if b"\n" in more:
                        new_cursor, skipped, tail = skip_to + more.index(b"\n") + 1, 1, b""
                        break
                    skip_to += len(more)
        # ``tail`` (if still set) starts exactly at ``new_cursor``. It is the file's last
        # row without a newline when it reaches the end and parses as JSON.
        if tail.strip() and new_cursor + len(tail) >= size:
            try:
                json.loads(tail)
                rows.append(tail)
                new_cursor += len(tail)
            except ValueError:
                pass                        # half-written: leave it for the next read
        return rows, new_cursor, new_cursor >= size, skipped


def _add_dialogue(chunk: Chunk, texts: list, role: str, text: str, stamp, peer: bool, typed: bool = False,
                  memory: bool = False, whole: bool = True) -> None:
    """Record the time of every user part before rendering. Fleet keeps the original row.
    ``typed`` is the native input mark. Evidence also requires one whole native text."""
    if role != "user":
        if not memory or role == "assistant":
            texts.append(f"[{role}] {text}" if role else text)
        return
    when = _row_time(stamp)
    parts = [(False, text)]
    if peer:
        parts = [(True, text)] if _peer_row(text) else _row_parts(text)
    for is_peer, piece in parts:
        if memory and (is_peer or not typed or not own_words(piece) or _typed_by_hearting(piece)):
            chunk.omitted.append(piece)
            continue
        if not is_peer:
            if peer and typed and whole and parts == [(False, text.strip())] and _own_line(text):
                chunk.own.append(len(texts))
            chunk.said.append([len(texts), when])
        texts.append(f"[{'peer' if is_peer else 'user'}] {piece}")


def _join_lines(chunk: Chunk, texts: list) -> None:
    """``chunk.text`` from its lines; ``said`` and ``own`` then hold their lines' offsets in that text."""
    starts, at = [], 0
    for line in texts:
        starts.append(at)
        at += len(line) + 1
    chunk.said = [[starts[index], stamp] for index, stamp in chunk.said]
    chunk.own = [starts[index] for index in chunk.own]
    chunk.text = "\n".join(texts)


def _row_time(stamp) -> str:
    """A row's time (ISO with its zone, or OpenCode epoch milliseconds) as UTC
    ``YYYY-MM-DDTHH:MM:SS.mmmZ``; anything else, or out of range, is ""."""
    try:
        if isinstance(stamp, int) and not isinstance(stamp, bool) and stamp > 0:
            moment = datetime.datetime.fromtimestamp(stamp / 1000, datetime.timezone.utc)
        else:
            moment = datetime.datetime.fromisoformat(str(stamp).strip().replace("Z", "+00:00"))
        if moment.tzinfo is None:
            return ""
        return moment.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    except (ValueError, OverflowError, OSError):
        return ""


def _digest_rows(harness: str, path: Path, lines: list, before: int, chunk: Chunk, peer: bool = False,
                 lookup=None, memory: bool = False) -> None:
    """Fill ``chunk`` (rows, text, choices) from whole JSONL rows; ``before`` is where they start."""
    texts: list = []
    uses: dict = {}
    calls: dict = {}
    if lookup is None and path:
        lookup = _question_calls(harness, path)
    for raw in lines:
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        chunk.rows += 1
        role, blocks = _dialogue_blocks(data, harness, peer)
        typed = peer and role == "user" and _typed_row(harness, data)
        for text in blocks:
            _add_dialogue(chunk, texts, role, text, data.get("timestamp"), peer, typed, memory, whole=len(blocks) == 1)
        if harness == "claude":
            chunk.choices.extend(_claude_choices(data, uses, lookup, before))
        else:
            chunk.choices.extend(_codex_records(data, calls, lookup, before))
    _join_lines(chunk, texts)


def _read_jsonl(harness: str, path: Path, cursor: int, limit: int, peer: bool = False) -> Chunk:
    chunk = Chunk(harness, str(path), cursor, cursor)
    try:
        lines, new_cursor, eof, skipped = _complete_rows(path, cursor, limit)
    except OSError as exc:
        chunk.error = f"unreadable: {exc.__class__.__name__}"
        return chunk
    _digest_rows(harness, path, lines, cursor, chunk, peer)
    chunk.cursor_to, chunk.eof, chunk.skipped_oversize = new_cursor, eof, skipped
    return chunk


def _opencode_session(db_path: Path, session_id: str, after: int = 0, limit: Optional[int] = None,
                      sized: bool = True):
    """``(unit, rows, error)`` of one exact OpenCode session after ``after``.

    The shared generation-aware reader (``opencode_runtime.read_session_parts``)
    picks the V1 ``part`` rows or the OpenCode 2 ``session_message`` rows from
    one read-only snapshot; a session found in both is refused there. Each row
    becomes ``(cursor, updated_ms, size, role, parts, source)`` with V1-shaped parts.
    ``limit`` uses that reader's existing row budget (the oldest ``limit`` rows).
    With ``sized=False`` the size is left ``None`` for ``_row_size`` to fill on demand.
    """
    import opencode_runtime
    snapshot = opencode_runtime.read_session_parts(session_id, db_path=db_path, after_cursor=after, limit=limit)
    if snapshot.get("state") != "observed":
        reason = str(snapshot.get("reason") or "unknown")
        if reason == "exact-session-not-found":
            return "rowid", [], ""                      # nothing written for this session yet
        detail = " ".join(str(snapshot.get("detail") or "").split())[:180]
        return "rowid", [], f"unreadable: {reason}" + (f": {detail}" if detail else "")
    generation = snapshot.get("generation")
    rows = []
    for row in snapshot["parts"]:
        data, raw = row.get("data"), row.get("raw")
        source = raw if isinstance(raw, (str, bytes)) else data
        size = _row_size((None, None, None, None, None, source)) if sized else None
        role = str(row.get("role") or "")
        if generation == "v2":
            parts = _opencode_v2_parts(role, data)
        else:
            parts = [data] if isinstance(data, dict) else []
        rows.append((int(row["cursor"]), int(row.get("updated") or 0), size, role, parts, source,
                     row.get("created")))
    return ("seq" if generation == "v2" else "rowid"), rows, ""


def _row_size(row) -> int:
    """The budget size of one ``_opencode_session`` row: its native JSON length."""
    if row[2] is not None:
        return row[2]
    source = row[5]
    return len(source) if isinstance(source, (str, bytes)) else len(json.dumps(source, ensure_ascii=False))


OPENCODE_CHUNK_PAGE = 16          # first page of rows a bounded chunk asks the shared reader for
OPENCODE_CHUNK_PAGE_MAX = 512


def _opencode_v2_parts(role: str, data) -> list:
    """OpenCode 2 message rows as the V1 part shapes the readers below already parse."""
    if not isinstance(data, dict):
        return []
    if role == "user":
        return [{"type": "text", "text": data["text"]}] if isinstance(data.get("text"), str) else []
    if role != "assistant" or not isinstance(data.get("content"), list):
        return []
    parts = []
    for part in data["content"]:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "tool":
            state = dict(part.get("state")) if isinstance(part.get("state"), dict) else {}
            started = (part.get("time") or {}).get("created") if isinstance(part.get("time"), dict) else None
            if started is not None and not isinstance(state.get("time"), dict):
                state["time"] = {"start": started}
            part = {**part, "tool": part.get("name"), "callID": part.get("id"), "state": state}
        parts.append(part)
    return parts


def _open_question(part, updated_ms) -> bool:
    """A question still waiting for its answer (an old one stops blocking)."""
    return (isinstance(part, dict) and part.get("tool") == "question"
            and (part.get("state") or {}).get("status") in ("pending", "running", "streaming")
            and now_epoch() - float(updated_ms or 0) / 1000 < OPEN_QUESTION_STALE_SEC)


def _digest_opencode(rows, chunk: Chunk, peer: bool = False, memory: bool = False) -> None:
    """Fill ``chunk`` (rows, text, choices) from ``_opencode_session`` rows, oldest first."""
    texts = []
    for row in rows:
        role, parts = row[3], row[4]
        chunk.rows += 1
        for part in parts:
            chunk.choices.extend(_opencode_choices(part))
            if part.get("type") != "text" or part.get("synthetic") or part.get("ignored"):
                continue
            text = _rt._opencode_text(part).strip()
            if text:  # when its message was made (``time_created``), never when the row last changed
                _add_dialogue(chunk, texts, role, text, row[6] if len(row) > 6 else None, peer,
                              typed=_typed_row("opencode", part), memory=memory)
    if memory and texts and role == "assistant":
        texts = ["[assistant] " + "\n".join(text.removeprefix("[assistant] ") for text in texts)]
    _join_lines(chunk, texts)


def _read_opencode(db_path: Path, session_id: str, cursor: int, limit: int,
                   cursor_unit: Optional[list] = None, peer: bool = False) -> Chunk:
    chunk = Chunk("opencode", str(db_path), cursor, cursor)
    if not session_id:
        chunk.error = "no session id"
        return chunk
    # Read only the rows this budget can take: small pages through the shared reader's row
    # limit, doubling while the budget lasts, so a long session is not decoded per chunk.
    # A nonzero cursor means something only in the unit (generation) that issued it, so every
    # page of every attempt must stay in the unit the first page saw; ``cursor_unit`` carries it
    # across the retries of one chunk. Cursor 0 belongs to no unit and reads any one from the start.
    held = cursor_unit if cursor_unit is not None and cursor else []
    used, last, taken, exhausted, page = 0, int(cursor), [], True, OPENCODE_CHUNK_PAGE
    unit = held[0] if held else None
    while True:
        page_unit, rows, error = _opencode_session(db_path, session_id, last, page)
        if unit is not None and page_unit != unit:
            # The generation changed (an empty page included): the cursor no longer names this
            # session, so the read fails like an ambiguous one (only a cursor-0 retry reads the new one).
            error = "unreadable: session-generation-ambiguous"
        if error:
            chunk.error = error
            return chunk
        if unit is None:
            unit = page_unit
            held.append(unit)
        stopped = False
        for row in rows:
            if used and used + row[2] > limit:
                stopped = True
                break
            if any(_open_question(part, row[1]) for part in row[4]):
                chunk.blocked, stopped = "open-question", True
                break
            used += row[2]
            last = row[0]
            taken.append(row)
        if stopped:
            exhausted = False
            break
        if len(rows) < page:
            break
        page = min(page * 2, OPENCODE_CHUNK_PAGE_MAX)
    _digest_opencode(taken, chunk, peer)
    chunk.cursor_to, chunk.eof, chunk.unit = last, exhausted, unit
    return chunk


def read_chunk(harness: str, source, cursor: int = 0, sid: Optional[str] = None,
               limit_bytes: int = DEFAULT_CHUNK_BYTES, peer: bool = False) -> Chunk:
    """A bounded read of whole rows after ``cursor``; ``cursor_to`` covers exactly what was read.
    ``peer`` tags a wholly peer user row ``[peer]``, as the tidy input does; Fleet's views leave it off."""
    limit = max(1, int(limit_bytes))
    cursor = max(0, int(cursor or 0))
    if harness == "opencode":
        cursor_unit: list = []          # the unit the first page saw, kept for every retry
        return _opencode_retry(lambda: _read_opencode(Path(source), sid or "", cursor, limit, cursor_unit, peer))
    if harness in ("claude", "codex"):
        return _read_jsonl(harness, Path(source), cursor, limit, peer)
    return Chunk(harness, str(source), cursor, cursor, error="unknown harness")


# Current-turn observations for automatic change records. This reads no tidy watermark
# and writes nothing: the recorder owns its existing state and evidence lifecycle.
TURN_SCAN_BYTES = 2 * 1024 * 1024


def _turn_prompt(harness, row):
    message = row.get('message') or row.get('payload') or {}
    if not isinstance(message, dict):
        return False
    if harness == 'codex':
        return (row.get('type') == 'event_msg' and message.get('type') == 'user_message' or
                message.get('type') == 'message' and message.get('role') == 'user')
    content = message.get('content')
    return message.get('role') == 'user' and (isinstance(content, str) or
        isinstance(content, list) and any(isinstance(b, dict) and b.get('type') == 'text' for b in content))


def turn_anchor(harness, sid, hint=None, *, at=None):
    """Locate this exact native session and remember its current prompt boundary.

    Called in the existing detached child, never in Stop. A bounded tail also
    includes tools that started before the start child got CPU. Missing native
    clues preserve the old Git record with unknown observations.
    """
    source = locate_transcript(harness, sid, hint)
    if source is None:
        return {'error': 'native source unavailable'}
    anchor = {'source': str(source), 'session_id': sid, 'harness': harness}
    if harness != 'opencode' and sid not in source.name:
        return {**anchor, 'error': 'native source session mismatch'}
    try:
        if harness == 'opencode':
            with _opencode_view(source) as con:
                if at is not None:
                    row = con.execute("SELECT MAX(rowid) FROM part WHERE session_id=? AND time_created<?",
                                      (sid, int(at * 1000))).fetchone()
                    anchor['cursor'] = int(row[0] or 0)
                    return anchor
                row = con.execute("SELECT MIN(p.rowid) FROM part p WHERE p.session_id=? AND p.message_id=("
                    "SELECT id FROM message WHERE session_id=? AND json_extract(data,'$.role')='user' "
                    "ORDER BY rowid DESC LIMIT 1)", (sid, sid)).fetchone()
                anchor['cursor'] = max(0, int(row[0] or 1) - 1)
        else:
            with source.open('rb') as stream:
                info = os.fstat(stream.fileno())
                anchor['identity'] = f'{info.st_dev}:{info.st_ino}'
                start = max(0, info.st_size - DEFAULT_CHUNK_BYTES)
                stream.seek(start)
                raw = stream.read(DEFAULT_CHUNK_BYTES)
            cursor = info.st_size
            offset = start
            for line in raw.splitlines(keepends=True):
                try:
                    row = json.loads(line)
                    if isinstance(row, dict):
                        if at is None and _turn_prompt(harness, row):
                            cursor = offset
                        elif at is not None:
                            from datetime import datetime
                            stamp = row.get('timestamp')
                            try:
                                stamp = datetime.fromisoformat(str(stamp).replace('Z', '+00:00')).timestamp()
                            except (ValueError, TypeError):
                                stamp = 0
                            if stamp >= at and cursor == info.st_size:
                                cursor = offset
                except (ValueError, UnicodeError):
                    pass
                offset += len(line)
            anchor['cursor'] = cursor
            if at is not None and start and cursor == start:
                anchor['coverage'] = 'bounded start; earlier native rows unknown'
    except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
        anchor['error'] = _read_error(exc)
    return anchor


def _codex_patch(value) -> str:
    """Patch blocks with file headers inside a Codex exec call, decoding line escapes as needed."""
    text = value if isinstance(value, str) else json.dumps(value) if isinstance(value, (dict, list)) else ""
    file_header = re.compile(r'^\*\*\* (?:Add|Update|Delete) File: ', re.MULTILINE)
    blocks, start = [], text.find('*** Begin Patch')
    while start >= 0:  # every patch the call applies, not only the first
        end = text.find('*** End Patch', start)
        end = len(text) if end < 0 else end + len('*** End Patch')
        patch = text[start:end]
        start = text.find('*** Begin Patch', end)
        if not file_header.search(patch):
            patch = patch.replace('\\n', '\n')
            if not file_header.search(patch):
                continue
        blocks.append(patch)
    return '\n'.join(blocks)


def turn_observations(harness, sid, anchor, payload=None, *, until=None):
    """Bounded native facts, not a test verdict. Full stdout stays at its source."""
    from work_intent import redact_secrets

    payload = payload or {}
    result = {'commands': [], 'writes': [], 'reply': '', 'terminal': 'stop-observed',
              'coverage': 'unknown', 'source': anchor.get('source', ''), 'error': anchor.get('error', '')}
    def text(value, cap=1200):
        return redact_secrets(value if isinstance(value, str) else '')[:cap]
    def command(name, key, args, ref):
        try:
            args = json.loads(args) if isinstance(args, str) else args
        except ValueError:
            args = {}
        args = args if isinstance(args, dict) else {}
        label = args.get('cmd') or args.get('command') or ''
        item = {'tool': name, 'id': str(key), 'command': text(label, 240),
                'state': 'unknown', 'exit_codes': [], 'reference': ref}
        result['commands'].append(item)
        return item
    def write(name, key, args, ref):
        """A file-write tool call: the paths its input names (never its content), or None."""
        import route_presence_gate
        if isinstance(args, str):
            try:
                parsed = json.loads(args)
                args = parsed if isinstance(parsed, dict) else args
            except ValueError:
                pass  # a freeform patch stays text
        targets = route_presence_gate.write_targets(name, args)
        if targets is None:
            return None
        # A path computed in code (`${...}`) is no readable path: the call stays, its path unknown.
        item = {'tool': name, 'id': str(key), 'targets': [target[:4096] for target in targets if '${' not in target],
                'state': 'unknown', 'reference': ref}
        result['writes'].append(item)
        return item
    def output(item, value, *, failed=False):
        codes, running = [], False
        def visit(value):
            nonlocal running
            if isinstance(value, dict):
                code = value.get('exit_code')
                if isinstance(code, int) and not isinstance(code, bool):
                    codes.append(code)
                if isinstance(value.get('session_id'), int) and code is None:
                    running = True
                for key in ('structuredContent', 'value', 'result', 'results'):
                    if key in value:
                        visit(value[key])
                # content/text/stdout/output are text carriers, never exit fields.
            elif isinstance(value, list):
                for part in value:
                    if isinstance(part, dict) and not part.get('type'):
                        visit(part)
                    elif isinstance(part, dict) and 'structuredContent' in part:
                        visit(part['structuredContent'])
        if isinstance(value, str) and item['tool'].rsplit('.', 1)[-1] in ('exec_command', 'write_stdin'):
            try:
                value = json.loads(value)  # whole native process-result object only
            except ValueError:
                value = None
        visit(value)
        item.update(exit_codes=codes, state='running' if running else 'failed' if failed else 'exited' if codes else 'unknown')
    try:
        if result['error'] or anchor.get('session_id') != sid or anchor.get('harness') != harness:
            raise ValueError(result['error'] or 'native session boundary unavailable')
        source = Path(anchor['source'])
        cursor = int(anchor['cursor'])
        rows = []
        if harness == 'opencode':
            used = 0
            with _opencode_view(source) as con:
                for rowid, raw, message_raw in con.execute(
                    "SELECT p.rowid,p.data,m.data FROM part p LEFT JOIN message m ON m.id=p.message_id "
                    "WHERE p.session_id=? AND p.rowid>? AND p.rowid<=? ORDER BY p.rowid",
                    (sid, cursor, until if until is not None else 2**63-1)):
                    used += len(raw)
                    if used > TURN_SCAN_BYTES:
                        result['coverage'] = 'bounded; remaining native rows unknown'
                        break
                    rows.append((f'{source}#session={sid}&rowid={rowid}', json.loads(raw), json.loads(message_raw or '{}')))
                else:
                    result['coverage'] = 'current-turn'
        else:
            with source.open('rb') as stream:
                info = os.fstat(stream.fileno())
                if f'{info.st_dev}:{info.st_ino}' != anchor.get('identity') or info.st_size < cursor:
                    raise ValueError('native source replaced or truncated')
                stop = min(info.st_size, until if until is not None else info.st_size)
                stream.seek(cursor)
                raw = stream.read(min(TURN_SCAN_BYTES, max(0, stop - cursor)))
            result['coverage'] = anchor.get('coverage') or ('current-turn' if cursor + len(raw) == stop else 'bounded; remaining native rows unknown')
            offset = cursor
            for line in raw.splitlines(keepends=True):
                if not line.endswith(b'\n'):
                    result['coverage'] = 'partial row; native tail unknown'
                    break
                try:
                    rows.append((f'{source}#byte={offset}', json.loads(line), {}))
                except ValueError:
                    result['coverage'] = 'malformed row; partial observations'
                offset += len(line)
        calls, writes = {}, {}
        for ref, row, message in rows:
            if not isinstance(row, dict):
                continue
            if harness == 'opencode':
                if row.get('type') == 'tool' and row.get('tool') in ('bash', 'shell'):
                    state = row.get('state') or {}
                    item = command(row['tool'], row.get('callID', ''), state.get('input'), ref)
                    code = (state.get('metadata') or {}).get('exit')
                    item.update(state='running' if state.get('status') in ('pending', 'running') else
                        'failed' if state.get('status') == 'error' else 'exited' if isinstance(code, int) else 'unknown',
                        exit_codes=[code] if isinstance(code, int) and not isinstance(code, bool) else [])
                elif row.get('type') == 'tool':
                    state = row.get('state') or {}
                    item = write(row.get('tool'), row.get('callID', ''), state.get('input'), ref)
                    if item is not None:
                        item['state'] = {'error': 'failed', 'completed': 'completed'}.get(state.get('status'), 'unknown')
                if row.get('type') == 'text' and message.get('role') == 'assistant' and not row.get('synthetic'):
                    result.update(reply=text(row.get('text')), reply_reference=ref)
            elif harness == 'claude':
                # Conversation rows only: an `api-request-blob` row replays earlier turns' tool
                # calls (attempt_view._HIDDEN_TYPES keeps such rows out the same way).
                if row.get('type') not in ('assistant', 'user'):
                    continue
                msg = row.get('message') or {}
                if not isinstance(msg, dict):
                    continue
                for block in msg.get('content') or []:
                    if not isinstance(block, dict):
                        continue
                    if block.get('type') == 'tool_use' and block.get('name') in ('Bash', 'bash', 'shell'):
                        calls[block.get('id')] = command(block['name'], block.get('id'), block.get('input'), ref)
                    elif block.get('type') == 'tool_use':
                        item = write(block.get('name'), block.get('id'), block.get('input'), ref)
                        if item is not None:
                            writes[block.get('id')] = item
                    elif block.get('type') == 'tool_result' and block.get('tool_use_id') in calls:
                        item = calls[block['tool_use_id']]
                        output(item, row.get('toolUseResult') or block.get('content'), failed=block.get('is_error', False))
                        item['result_reference'] = ref
                    elif block.get('type') == 'tool_result' and block.get('tool_use_id') in writes:
                        writes[block['tool_use_id']]['state'] = 'failed' if block.get('is_error') else 'completed'
                    elif block.get('type') == 'text' and msg.get('role') == 'assistant':
                        result.update(reply=text(block.get('text')), reply_reference=ref)
            else:
                p = row.get('payload') or {}
                if not isinstance(p, dict):
                    continue
                kind = p.get('type')
                if kind in ('function_call', 'custom_tool_call') and re.search(r'(?:^|\.)(?:exec|exec_command|write_stdin|wait)$', p.get('name', '')):
                    calls[p.get('call_id')] = command(p['name'], p.get('call_id'), p.get('arguments') or p.get('input'), ref)
                    # Codex writes files with apply_patch inside these calls: a patch's own file
                    # headers name them. Whether it applied is not known from this output.
                    patch = _codex_patch(p.get('arguments') or p.get('input'))
                    if patch:
                        write(p['name'] + ' (apply_patch)', p.get('call_id'), patch, ref)
                elif kind in ('function_call', 'custom_tool_call'):
                    item = write(p.get('name'), p.get('call_id'), p.get('arguments') or p.get('input'), ref)
                    if item is not None:
                        writes[p.get('call_id')] = item
                elif kind in ('function_call_output', 'custom_tool_call_output') and p.get('call_id') in calls:
                    item = calls[p['call_id']]
                    output(item, p.get('output'))
                    item['result_reference'] = ref
                elif kind in ('function_call_output', 'custom_tool_call_output') and p.get('call_id') in writes:
                    try:  # only the native exit field decides; any other output stays unknown
                        code = (json.loads(p.get('output')).get('metadata') or {}).get('exit_code')
                    except (ValueError, TypeError, AttributeError):
                        code = None
                    if isinstance(code, int) and not isinstance(code, bool):
                        writes[p['call_id']]['state'] = 'completed' if code == 0 else 'failed'
                elif kind == 'message' and p.get('role') == 'assistant' and p.get('channel') in (None, 'final'):
                    result.update(reply=text('\n'.join(_rt._codex_text(row))), reply_reference=ref)
                elif kind in ('turn_aborted', 'task_aborted'):
                    result['terminal'] = 'interrupted'
                elif kind == 'task_complete' and p.get('last_agent_message'):
                    result.update(reply=text(p['last_agent_message']), reply_reference=ref)
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as exc:
        result['error'] = _read_error(exc)
    if isinstance(payload.get('last_assistant_message'), str):
        result.update(reply=text(payload['last_assistant_message']), reply_reference='native Stop.last_assistant_message')
    if payload.get('interrupted') or payload.get('hook_event_name') == 'StopFailure':
        result['terminal'] = 'interrupted'
    result['turn_id'] = payload.get('turn_id', '')
    return result


# ---------------------------------------------------------------------------
# Watermarks
# ---------------------------------------------------------------------------

def watermark_path(harness: str, sid: str) -> Path:
    return state_root() / "watermarks" / f"{harness}-{session_tidy._digest(sid, size=16)}.json"


def read_watermark(harness: str, sid: str) -> dict:
    data = read_json(watermark_path(harness, sid))
    if isinstance(data, dict) and isinstance(data.get("cursor"), int) and data["cursor"] >= 0:
        return data
    return {"cursor": 0}


def write_watermark(harness: str, sid: str, cursor: int, *, source: str = "",
                    now: Optional[float] = None) -> dict:
    """Record the last cursor whose actions were applied (the runner calls this)."""
    info: dict = {}
    if source and harness != "opencode":
        with_stat = _stat(source)
        if with_stat:
            info = {"size": with_stat.st_size, "inode": with_stat.st_ino}
    value = {"schema": 1, "harness": harness, "sid": sid, "cursor": int(cursor),
             "updated": iso_utc(now_epoch() if now is None else now), **info}
    ensure_dir(state_root() / "watermarks")
    atomic_write_json(watermark_path(harness, sid), value)
    return value


def _stat(path) -> Optional[os.stat_result]:
    try:
        return os.stat(path)
    except OSError:
        return None


# ---------------------------------------------------------------------------
# Unread ranges: newest first
# ---------------------------------------------------------------------------

MAX_BACK_SCAN = 64 * 1024 * 1024


def _merge_ranges(ranges) -> list:
    """Sorted, non-empty, non-touching ``[from, to)`` ranges."""
    out: list = []
    for a, b in sorted((int(a), int(b)) for a, b in ranges if int(b) > int(a)):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def _subtract(ranges, lo: int, hi: int) -> list:
    out: list = []
    for a, b in ranges:
        if b <= lo or a >= hi:
            out.append([a, b])
            continue
        if a < lo:
            out.append([a, lo])
        if b > hi:
            out.append([hi, b])
    return out


def _row_end(path, size: int) -> int:
    """End of the last whole row: a file ending in a newline, or whose last row parses, is whole."""
    if size <= 0:
        return 0
    with open(path, "rb") as handle:
        handle.seek(size - 1)
        if handle.read(1) == b"\n":
            return size
        start, buf = size, b""
        while start > 0 and b"\n" not in buf:
            if len(buf) >= MAX_ROW_BYTES:
                raise OSError("last row too long to judge")
            step = min(64 * 1024, start)
            start -= step
            handle.seek(start)
            buf = handle.read(step) + buf
    tail = buf[buf.rfind(b"\n") + 1:]
    try:
        json.loads(tail)
        return size
    except ValueError:
        return size - len(tail)               # half-written: stays unread until it is whole


def _tail_rows(handle, lo: int, hi: int, limit: int):
    """Yield complete raw rows and their offsets, newest first, within the scan window."""
    start = max(lo, hi - limit)
    handle.seek(start)
    buf = handle.read(hi - start)
    # The first row may straddle the scan boundary. Leave it for the next read.
    floor = buf.find(b"\n") + 1 if start > lo else 0
    if start > lo and not floor:
        return
    end = len(buf)
    while end > floor:
        at = buf.rfind(b"\n", floor, end - (buf[end - 1] == 10)) + 1
        at = max(at, floor)
        yield start + at, buf[at:end]
        end = at


def _pending_ranges(mark: dict) -> list:
    return [list(r) for r in mark["pending"] if isinstance(r, list) and len(r) == 2
            and (mark.get("schema") != 2 or r[1] == mark["end"])]


def _plan_jsonl(path, mark: dict) -> dict:
    """The unread ranges of a Claude/Codex record (new appends join; a replaced file starts over)."""
    info = os.stat(path)
    end = _row_end(path, info.st_size)
    inode = info.st_ino
    pending = mark.get("pending")
    if isinstance(pending, list) and mark.get("unit") == "byte" and isinstance(mark.get("end"), int):
        if (mark.get("inode") in (None, 0, inode)) and mark["end"] <= end:
            ranges = _pending_ranges(mark)
            if end > mark["end"]:
                ranges.append([mark["end"], end])
            return {"unit": "byte", "end": end, "ranges": _merge_ranges(ranges), "inode": inode, "size": info.st_size}
    elif isinstance(mark.get("cursor"), int) and not isinstance(pending, list):
        cursor = mark["cursor"]                                   # schema 1: "read up to cursor"
        if cursor <= end and (not mark.get("inode") or mark["inode"] == inode):
            return {"unit": "byte", "end": end, "ranges": _merge_ranges([[cursor, end]]), "inode": inode,
                    "size": info.st_size}
    return {"unit": "byte", "end": end, "ranges": _merge_ranges([[0, end]]), "inode": inode, "size": info.st_size}


def _plan_opencode(unit: str, rows: list, mark: dict) -> dict:
    """The unread cursor ranges of one OpenCode session, from one read-only snapshot.

    Cursors are V1 ``part`` rowids or OpenCode 2 ``session_message`` seqs (``unit``);
    a watermark of the other unit starts the session over.
    """
    end = rows[-1][0] + 1 if rows else 0
    snapshot_ms = max((row[1] for row in rows), default=0)
    pending = mark.get("pending")
    if isinstance(pending, list) and mark.get("unit") == unit and isinstance(mark.get("end"), int) \
            and mark["end"] <= end:
        ranges = _pending_ranges(mark)
        if end > mark["end"]:
            ranges.append([mark["end"], end])
        if mark.get("snapshot_ms") and mark.get("schema") != 2:
            # A row that changed after the last snapshot (a tool part that was still running) is read again.
            ranges += [[row[0], row[0] + 1] for row in rows
                       if row[0] < mark["end"] and row[1] > int(mark["snapshot_ms"])]
    elif unit == "rowid" and isinstance(mark.get("cursor"), int) and not isinstance(pending, list):
        ranges = [[mark["cursor"] + 1, end]]                      # schema 1: last rowid consumed
    else:
        ranges = [[0, end]]
    return {"unit": unit, "end": end, "ranges": _merge_ranges(ranges), "snapshot_ms": snapshot_ms}


def _take_tail(chunk: Chunk, rows, limit: int, memory: bool) -> Chunk:
    """Take rendered rows newest first, then restore their text and offsets to chronological order."""
    plan = chunk.plan
    chunk.cursor_from = chunk.cursor_to = plan["ranges"][-1][1] if plan["ranges"] else plan["end"]
    used, taken, edge = 0, [], None
    for lo, row in rows:
        if memory:
            if lo != edge:
                edge, latest, needs_reply = lo, None, False
                frontier = chunk.cursor_from, chunk.rows, chunk.skipped_oversize, len(taken)
            if row.text.startswith("[assistant] "):
                reply = "[assistant] " + row.text.removeprefix("[assistant] ")[-1500:]
                if needs_reply:
                    row.text, needs_reply = reply, False
                else:
                    if latest is None:
                        latest = reply
                    row.text = ""
            elif row.said and latest:
                row.text += "\n" + latest
        size = len(row.text.encode("utf-8")) + bool(used and row.text)
        if size and used and used + size > limit:
            if memory and row.said and latest:
                # Keep this range's closing reply with its first prompt for the next read.
                chunk.cursor_from, chunk.rows, chunk.skipped_oversize, keep = frontier
                del taken[keep:]
            break
        if memory and row.said:
            latest, needs_reply = "", True
        used += size
        chunk.cursor_from = row.cursor_from
        chunk.rows += row.rows
        chunk.skipped_oversize += row.skipped_oversize
        if row.text or row.choices or row.omitted:
            taken.append(row)
    texts, offset = [], 0
    for row in reversed(taken):
        chunk.choices.extend(row.choices)
        chunk.omitted.extend(row.omitted)
        if row.text:
            chunk.said.extend([offset + at, when] for at, when in row.said)
            chunk.own.extend(offset + at for at in row.own)
            texts.append(row.text)
            offset += len(row.text) + 1
    chunk.text = "\n".join(texts)
    chunk.pending_after = _subtract(plan["ranges"], chunk.cursor_from, chunk.cursor_to)
    chunk.eof = not chunk.pending_after
    return chunk


def _opencode_tail_rows(rows, chunk, memory):
    scanned = 0
    for lo, hi in reversed(chunk.plan["ranges"]):
        inside = rows[bisect_left(rows, lo, key=lambda r: r[0]):bisect_left(rows, hi, key=lambda r: r[0])]
        blocked = next((r[0] for r in inside if any(_open_question(part, r[1]) for part in r[4])), None)
        if blocked is not None:
            chunk.blocked = "open-question"
            if hi != chunk.cursor_to:  # Do not span an open question in an older range.
                return
            chunk.cursor_from = chunk.cursor_to = blocked
            inside = inside[:bisect_left(inside, blocked, key=lambda r: r[0])]
        for row in reversed(inside):
            source = row[5]
            size = len(source.encode("utf-8")) if isinstance(source, str) else _row_size(row)
            if scanned and scanned + size > MAX_BACK_SCAN:
                return
            scanned += size
            part = Chunk(chunk.harness, chunk.source, row[0], row[0] + 1)
            _digest_opencode([row], part, peer=True, memory=memory)
            yield lo, part
        yield lo, Chunk(chunk.harness, chunk.source, lo, lo)  # Include gaps between native cursors.


def _read_opencode_tail(db_path: Path, sid: str, mark: dict, limit: int, memory: bool = False) -> Chunk:
    chunk = Chunk("opencode", str(db_path), 0, 0, unit="rowid")
    if not sid:
        chunk.error = "no session id"
        return chunk
    unit, rows, chunk.error = _opencode_session(db_path, sid, sized=False)
    if chunk.error:
        return chunk
    chunk.plan = _plan_opencode(unit, rows, mark)
    chunk.total, chunk.unit = chunk.plan["end"], unit
    return _take_tail(chunk, _opencode_tail_rows(rows, chunk, memory), limit, memory)


def _jsonl_tail_rows(path, chunk, memory):
    remaining = MAX_BACK_SCAN
    lookup = _question_calls(chunk.harness, path)
    with open(path, "rb") as handle:
        for lo, hi in reversed(chunk.plan["ranges"]):
            for at, raw in _tail_rows(handle, lo, hi, remaining):
                part = Chunk(chunk.harness, chunk.source, at, at + len(raw))
                if len(raw.rstrip(b"\n")) > MAX_ROW_BYTES:
                    part.skipped_oversize = 1
                else:
                    _digest_rows(chunk.harness, path, [raw], at, part, peer=True, lookup=lookup, memory=memory)
                yield lo, part
            remaining -= hi - lo
            if remaining <= 0:
                return


def _read_jsonl_tail(harness: str, path: Path, mark: dict, limit: int, memory: bool = False) -> Chunk:
    chunk = Chunk(harness, str(path), 0, 0)
    try:
        chunk.plan = _plan_jsonl(path, mark)
        chunk.total = chunk.plan["end"]
        if chunk.plan["ranges"]:
            _take_tail(chunk, _jsonl_tail_rows(path, chunk, memory), limit, memory)
            if chunk.cursor_from == chunk.cursor_to:
                raise OSError("no complete row in scan window")
        else:
            chunk.cursor_from = chunk.cursor_to = chunk.total
    except OSError as exc:
        chunk.error = f"unreadable: {exc.__class__.__name__}"
    return chunk


def read_pending(harness: str, sid: str, source, limit_bytes: int = DEFAULT_CHUNK_BYTES, *, memory=False) -> Chunk:
    """Fill a UTF-8 conversation budget newest first, returning only unread rows in order.

    The cursor bounds span the rows read, including any gaps already read. ``pending_after``
    records what stays unread on successful apply. In memory mode the budget counts directly
    typed words and selected reply tails. Reading alone does not advance the mark.
    """
    mark = read_watermark(harness, sid)
    limit = max(1, int(limit_bytes))
    if harness == "opencode":
        return _opencode_retry(lambda: _read_opencode_tail(Path(source), sid or "", mark, limit, memory))
    if harness in ("claude", "codex"):
        return _read_jsonl_tail(harness, Path(source), mark, limit, memory)
    return Chunk(harness, str(source), 0, 0, error="unknown harness")


def mark_applied(harness: str, sid: str, chunk: Chunk, *, now: Optional[float] = None) -> dict:
    """Record that ``chunk``'s range was applied: it leaves the unread ranges, nothing else does.

    The ranges come from the snapshot the chunk was cut from, so a later append is not lost
    and an old unread front is never overwritten.  A record replaced since the read writes nothing.
    """
    plan = chunk.plan or {}
    if not plan or chunk.error:
        return {}
    if harness != "opencode":
        info = _stat(chunk.source)
        if info is None or info.st_size < plan["end"] or (plan.get("inode") and plan["inode"] != info.st_ino):
            return {}
    ranges = _subtract(plan["ranges"], chunk.cursor_from, chunk.cursor_to)
    value = {"schema": 3, "harness": harness, "sid": sid, "unit": plan["unit"],
             "cursor": ranges[0][0] if ranges else plan["end"], "end": plan["end"], "pending": ranges,
             "updated": iso_utc(now_epoch() if now is None else now)}
    for key in ("inode", "size", "snapshot_ms"):
        if plan.get(key):
            value[key] = plan[key]
    ensure_dir(state_root() / "watermarks")
    atomic_write_json(watermark_path(harness, sid), value)
    return value


def describe_coverage(chunk: Chunk) -> str:
    """``byte 2,880,000–3,145,728 / 전체 3,145,728`` (rowid for OpenCode): what this chunk covered."""
    return f"{chunk.unit} {chunk.cursor_from:,}–{chunk.cursor_to:,} / 전체 {chunk.total:,}"


def unread_total(chunk: Chunk) -> int:
    return sum(b - a for a, b in chunk.pending_after)


# ---------------------------------------------------------------------------
# Recent sessions of one seat
# ---------------------------------------------------------------------------

def exact_session_cwd(harness: str, sid: str, source: str | Path | None = None) -> str:
    """Read the cwd from one unambiguous native record's metadata."""
    if not re.fullmatch(r"[A-Za-z0-9_-]+", sid) or harness not in HARNESSES:
        return ""
    try:
        if harness == "claude":
            path, = claude_projects_dir().glob(f"*/{sid}.jsonl")
            if path.parent.is_symlink():
                return ""
        elif harness == "codex":
            path, = codex_sessions_dir().rglob(f"rollout-*-{sid}.jsonl")
            path = _sst._validated_codex_transcript(sid, path.absolute())
        else:
            path = opencode_db_path()
        if not path or not path.is_file() or (source and Path(source).expanduser().absolute() != path.absolute()):
            return ""
        if harness == "opencode":
            with _opencode_view(path) as con:
                tables = con.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                     "AND name IN ('session','session_v2')").fetchall()
                cwds = [directory for table, in tables for directory, in con.execute(
                    f"SELECT directory FROM {table} WHERE id COLLATE BINARY = ? LIMIT 2", (sid,))]
            cwd, = cwds
        else:
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as handle:
                if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                    return ""
                lines = handle.read(HEAD_SCAN_BYTES).split(b"\n")[:-1]
            cwd = ""
            for line in lines:
                row = json.loads(line) if line.strip() else None
                if not isinstance(row, dict):
                    continue
                if harness == "codex" and row.get("type") == "session_meta":
                    meta, id_field = row.get("payload"), "id"
                elif (harness == "claude" and row.get("type") in ("user", "assistant")
                      and not (row.get("isSidechain") or row.get("isMeta") or row.get("isCompactSummary"))):
                    meta, id_field = row, "sessionId"
                else:
                    continue
                if not isinstance(meta, dict) or meta.get(id_field) != sid:
                    return ""
                if value := meta.get("cwd"):
                    if cwd and cwd != value:
                        return ""
                    cwd = value
        return cwd if isinstance(cwd, str) and os.path.isabs(cwd) and os.path.isdir(cwd) else ""
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        return ""


def _head_cwd_claude(path: Path) -> str:
    try:
        with open(path, "rb") as handle:
            head = handle.read(HEAD_SCAN_BYTES)
    except OSError:
        return ""
    for line in head.splitlines():
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("cwd"):
            return str(data["cwd"])
    return ""


def _head_meta_codex(path: Path) -> tuple[str, str]:
    try:
        with open(path, "rb") as handle:
            first = handle.readline(HEAD_SCAN_BYTES)
        payload = (json.loads(first) or {}).get("payload") or {}
    except (OSError, ValueError, AttributeError):
        return "", ""
    return str(payload.get("cwd") or ""), str(payload.get("id") or payload.get("session_id") or "")


def _codex_sid_from_name(path: Path) -> str:
    match = re.search(r"-([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl$", path.name)
    return match.group(1) if match else ""


def _discover(harness: str, horizon: float) -> Iterator[dict]:
    if harness == "claude":
        root = claude_projects_dir()
        files = [(p, _stat(p)) for p in root.glob("*/*.jsonl")] if root.is_dir() else []
        files = [(p, s) for p, s in files if s and s.st_mtime >= horizon]
        for path, info in sorted(files, key=lambda x: -x[1].st_mtime)[:MAX_DISCOVER_FILES]:
            yield {"harness": "claude", "sid": path.stem, "transcript": str(path),
                   "cwd": _head_cwd_claude(path), "last_active": info.st_mtime}
    elif harness == "codex":
        root = codex_sessions_dir()
        files = [(p, _stat(p)) for p in root.rglob("rollout-*.jsonl")] if root.is_dir() else []
        files = [(p, s) for p, s in files if s and s.st_mtime >= horizon]
        for path, info in sorted(files, key=lambda x: -x[1].st_mtime)[:MAX_DISCOVER_FILES]:
            cwd, sid = _head_meta_codex(path)
            yield {"harness": "codex", "sid": sid or _codex_sid_from_name(path), "transcript": str(path),
                   "cwd": cwd, "last_active": info.st_mtime}
    elif harness == "opencode":
        db = opencode_db_path()
        if not db.is_file():
            return
        rows = []
        try:
            with _opencode_view(db) as con:
                tables = {row[0] for row in con.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('session','session_v2')")}
                # OpenCode 2 keeps its sessions in ``session_v2``; an upgraded home still has ``session``.
                for table in ("session_v2", "session"):
                    if table in tables:
                        rows += con.execute(
                            f"SELECT id, directory, time_updated FROM {table} WHERE time_updated >= ? "
                            "AND parent_id IS NULL ORDER BY time_updated DESC LIMIT ?",
                            (int(horizon * 1000), MAX_DISCOVER_FILES)).fetchall()
        except (OSError, sqlite3.Error):
            return
        rows = sorted(rows, key=lambda row: -float(row[2] or 0))[:MAX_DISCOVER_FILES]
        for sid, directory, updated in rows:
            yield {"harness": "opencode", "sid": sid, "transcript": str(db),
                   "cwd": directory or "", "last_active": float(updated) / 1000}


def select_recent_sessions(seat, cwd=None, now: Optional[float] = None, days: int = RECENT_DAYS) -> list:
    """Sessions of ``seat`` active within ``days`` days, newest first.

    The seat ledger decides.  A past record the ledger never saw is added only when
    it is confirmed to belong to the seat: the seat has no pane (harness + project
    key) and the record's own cwd resolves to the same project key.  Nothing is
    guessed from a path alone, and a pane seat gets no unledgered record at all.
    A ledger session whose own cwd is another project than ``cwd`` comes back with
    ``skip: other-project``: its conversation belongs to that project's tidy.
    """
    now = now_epoch() if now is None else now
    horizon = now - days * 86400
    found: dict = {}
    batch_key = session_tidy.project_key_for(cwd) if cwd else ""
    for row in session_tidy.session_summary(seat).values():
        transcript = row["transcript"] or ""
        located = locate_transcript(row["harness"], row["sid"], transcript or None)
        info = _stat(located) if located and row["harness"] != "opencode" else None
        last = max(float(row["last_seen"] or 0), info.st_mtime if info else 0.0)
        if last >= horizon:
            entry = found[(row["harness"], row["sid"])] = {
                "harness": row["harness"], "sid": row["sid"], "transcript": str(located or transcript),
                "cwd": row["cwd"], "last_active": last, "source": "ledger"}
            # A folder that is gone answers only from the key stored while it was there; none, read as before.
            own_key = ("" if not (batch_key and row["cwd"]) else session_tidy.project_key_for(row["cwd"])
                       if os.path.isdir(row["cwd"]) else session_tidy.cached_project_key(row["cwd"]))
            if batch_key and not row["cwd"] and located:
                if native_cwd := exact_session_cwd(row["harness"], row["sid"], transcript or located):
                    own_key = session_tidy.project_key_for(native_cwd)
            if own_key and own_key != batch_key:
                entry["skip"] = "other-project"
    if seat.kind == "project" and seat.harness in HARNESSES:
        for item in _discover(seat.harness, horizon):
            key = (item["harness"], item["sid"])
            if not item["sid"] or key in found or not item["cwd"]:
                continue
            if session_tidy.project_key_for(item["cwd"]) != (batch_key or seat.project_key):
                continue
            item["source"] = "project-key"
            found[key] = item
    return sorted(found.values(), key=lambda r: -r["last_active"])


if __name__ == "__main__":  # tiny manual probe: tidy_transcripts.py <harness> <source> [cursor] [sid]
    if len(sys.argv) < 3:
        sys.exit("usage: tidy_transcripts.py <harness> <source> [cursor] [sid]")
    result = read_chunk(sys.argv[1], sys.argv[2], int(sys.argv[3]) if len(sys.argv) > 3 else 0,
                        sys.argv[4] if len(sys.argv) > 4 else None)
    print(json.dumps(result.as_dict(), ensure_ascii=False, indent=1))
