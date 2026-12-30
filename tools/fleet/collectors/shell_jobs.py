"""Shared, passive projections for native background shell jobs.

Native handles identify runtime tasks, never operating-system PIDs. This module
keeps those lifecycle facts separate from targeted process and output evidence.
"""
from __future__ import annotations

import errno
import functools
import json
import math
import os
import re
import shlex
import stat
import time
from collections import OrderedDict
from dataclasses import dataclass

from ..model import CURRENT_SHELL_EVIDENCE_MAX_AGE_S, DONE_AFTERGLOW_MIN, display_shell_jobs
from ..route_visibility import _SECRET as _SECRET_LINE


MAX_COMMAND = 120
# The input cut for one summary: several times the shown 120 characters, so
# redaction (which can stretch a value to ``[redacted]``) keeps headroom, and
# every regex pass is bounded by it however a shape costs (12-08, #2218).
MAX_SUMMARY_INPUT = 2048
MAX_READ_PER_TICK = 64 * 1024
# Cold catch-up (12-10): when a reader starts far behind EOF, one tick reads
# chunk after chunk until the entry-size snapshot is covered or the monotonic
# budget expires (checked after each chunk, so at least one chunk advances).
# Steady-state increments stay a single MAX_READ_PER_TICK read.
CATCHUP_CHUNK_BYTES = 4 * 1024 * 1024
CATCHUP_BUDGET_S = 0.5
MAX_PARTIAL_JSON_LINE = 1024 * 1024
MAX_RETAINED_TASKS = 1024
MAX_PENDING_CALLS = 512
_JSONL_LIMIT = 4096
_STREAMS = OrderedDict()
_OUTPUTS = OrderedDict()
_VERIFIED_PROCESSES = OrderedDict()
_TASKS = OrderedDict()
_CREDENTIAL_NAME = (r"(?:[A-Za-z_][A-Za-z0-9_-]*?)?"
                    r"(?:password|passwd|token|secret|api[_-]?key|authorization)"
                    r"[A-Za-z0-9_-]*")
_CREDENTIAL_VALUE = r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,;|&]+)"""
_SECRET_ASSIGNMENT = re.compile(   # a quoted key too: JSON's ``"password": "…"``
    r"(?i)(?<![\w-])[\"']?" + _CREDENTIAL_NAME + r"[\"']?\s*[:=]\s*" + _CREDENTIAL_VALUE)
_SECRET_OPTION = re.compile(
    r"(?i)(?<![\w-])--?(?:password|passwd|token|secret|api[-_]?key|authorization)"
    r"(?:\s*=\s*" + _CREDENTIAL_VALUE + r"|\s+(?!-{1,2})" + _CREDENTIAL_VALUE
    + r"|(?=$|[\s,;|&]))")
_AUTH_HEADER = re.compile(r"(?i)(?<![\w-])authorization\s*[:=]\s*[^'\x22\x60\r\n;|&]+")
# Secrets that carry no key name (12-08, review of #2211): provider keys, a bearer token, URL credentials.
_SECRET_TOKEN = re.compile(
    r"(?i)\b(?:sk-[a-z0-9_-]{16,}|gh[pousr]_[a-z0-9]{20,}|github_pat_[a-z0-9_]{20,}|akia[0-9a-z]{16}\b"
    r"|xox[abprs]-[a-z0-9_-]{10,}|glpat-[a-z0-9_-]{10,}"
    r"|bearer\s+[a-z0-9._~+/=-]{8,})|(?<=://)(?:[^/\s:@]+)?:[^/\s@]+(?=@)")
# `-p` is a common option (ssh -p 22, mkdir -p, git log -p) and `-u` names a user
# elsewhere, so a value after one is hidden only where the command that takes it
# starts the string or a segment after ``;``/``&&``/``||``/``|`` (a leading path
# or sudo/env-style wrapper is allowed; 12-08, review of #2211). An env-style
# assignment stays inside one segment — its name never holds ``=`` or ``;|&``
# and its value stops at ``;|&`` — so the anchor cannot sweep past a separator
# nor re-split a token at every ``=`` (12-08 follow-up on #2218: both swept
# linearly per segment start and made a long command quadratic).
_SEGMENTED_COMMAND = (r"(?i)(?:^|(?<=[;&|]))\s*(?:[^\s;|&]+/)?"
                      r"(?:(?:sudo|env|nohup|nice|command|setsid|stdbuf)\s+"
                      r"|\s*[^\s=;|&]+=[^\s;|&]*\s+)*")
_PASSWORD_OPTION_COMMAND = re.compile(
    _SEGMENTED_COMMAND + r"(?:(?:mysql|mysqldump|mariadb-dump|mariadb|sshpass)\b|docker\s+login\b)")
_CURL_USER_COMMAND = re.compile(_SEGMENTED_COMMAND + r"curl\b")
_SHORT_PASSWORD_OPTION = re.compile(r"(?<![\w-])(-p)\s*(?!-)" + _CREDENTIAL_VALUE)
_CURL_USER_OPTION = re.compile(
    r"(?i)(?<![\w-])(-u|--user)(\s+|=)((?:(?:[^\s;|&'\"]+|\"[^\"]*\"|'[^']*'))+)")


@dataclass(frozen=True)
class ProcObservation:
    """One typed /proc read; missing and inaccessible are different facts."""

    state: str
    value: object = None
    reason: str | None = None


def valid_epoch(value, *, milliseconds=False):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        result = float(value) / (1000.0 if milliseconds else 1.0)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) and result >= 0 else None


def parse_time(value):
    """Parse native ISO timestamps without treating malformed values as now."""
    if not isinstance(value, str) or not value:
        return None
    try:
        from datetime import datetime, timezone
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            return None
        return valid_epoch(stamp.astimezone(timezone.utc).timestamp())
    except (ValueError, TypeError, OverflowError):
        return None


def _curl_user_replacement(match):
    """``-u name:value`` keeps its name and quoting; only the value is hidden."""
    token = match.group(3)
    quote = token[:1] if token[:1] in "'\"" and token[-1:] == token[:1] else ""
    inner = token[1:-1] if quote else token
    name, colon, value = inner.partition(":")
    if not colon or not value or value.startswith("//"):   # a bare flag, an empty value, or a URL, not credentials
        return match.group(0)
    return match.group(1) + match.group(2) + quote + name + ":[redacted]" + quote


@functools.lru_cache(maxsize=4096)
def _summarize_command(text):
    """Clean, redact and bound one command string.

    The cache holds the work: the panel's ticks re-normalize the same retained
    job texts every pass (12-08, review of #2211).
    """
    value = "".join(ch if ch >= " " and ch not in "\x7f\x1b" else " " for ch in text)
    value = re.sub(r"\s+", " ", value).strip()
    value = _AUTH_HEADER.sub("[redacted]", value)
    value = _SECRET_OPTION.sub("[redacted]", value)
    value = _SECRET_ASSIGNMENT.sub("[redacted]", value)
    value = _SECRET_TOKEN.sub("[redacted]", value)
    if _PASSWORD_OPTION_COMMAND.search(value):
        value = _SHORT_PASSWORD_OPTION.sub(r"\g<1>[redacted]", value)
    if _CURL_USER_COMMAND.search(value):
        value = _CURL_USER_OPTION.sub(_curl_user_replacement, value)
    return value[:MAX_COMMAND] + ("…" if len(value) > MAX_COMMAND else "") if value else None


def _summary_input(value):
    """What ``command_summary`` reads of this value, or None."""
    if isinstance(value, dict):
        value = value.get("cmd", value.get("command"))
    return value[:MAX_SUMMARY_INPUT] if isinstance(value, str) else None


def command_summary(value):
    value = _summary_input(value)
    if value is None:
        return None
    # Cut before redacting: the cut sits far beyond the 120 characters the panel shows (a redaction stretches a
    # value to `[redacted]`, never past this headroom), so a secret after the cut can never reach the screen —
    # and it bounds the regex passes below whatever a shape costs (12-08, #2218); the cache keys the cut text.
    return _summarize_command(value)


def _codex_shell_command_display(value):
    """Remove only a literal native shell ``-c`` wrapper from a Codex command.

    The inner text must parse as argv without unquoted shell operators,
    expansions, or globs.
    This is a presentation hint from a trusted native command field, never a
    process or background inference. Arbitrary tool-script source is not read.
    """
    if not isinstance(value, str):
        return None
    try:
        wrapper = shlex.split(value)
    except ValueError:
        return None
    if (len(wrapper) != 3 or os.path.basename(wrapper[0]) not in {"sh", "bash", "zsh"}
            or wrapper[1] not in {"-c", "-lc"}):
        return None
    try:
        lexer = shlex.shlex(wrapper[2], posix=True,
                            punctuation_chars=";&|<>(){}*?~")
        lexer.whitespace_split = True
        command_argv = list(lexer)
    except (ValueError, TypeError):
        return None
    if (not command_argv
            or any(token and all(char in ";&|<>(){}*?~" for char in token)
                   for token in command_argv)
            or any("$" in token or "`" in token for token in command_argv)):
        return None
    # This helper's options precede its required --; preserve the outer command
    # and summarize only a payload whose option sequence is fully recognized.
    payload = _verification_lease_payload(command_argv)
    if payload is not None:
        command_argv = payload
    return command_summary(shlex.join(command_argv))


def _verification_lease_payload(argv):
    if (len(argv) < 2 or argv[0] not in {"python", "python3"}
            or argv[1] != "utilities/verification-background-lease.py"):
        return None
    i, seen = 2, set()
    while i < len(argv) and argv[i] != "--":
        name, eq, value = argv[i].partition("=")
        if name not in ("--timeout", "--memory-budget") or name in seen:
            return None
        if not eq:
            i += 1
            if i >= len(argv):
                return None
            value = argv[i]
        if name == "--timeout" and not value.replace(".", "", 1).isdigit():
            return None
        if name == "--memory-budget" and (not value or value.startswith("-")):
            return None
        seen.add(name)
        i += 1
    if "--timeout" not in seen or i + 1 >= len(argv):
        return None
    return argv[i + 1:]


def _bounded(cache, key, value, limit):
    cache[key] = value
    cache.move_to_end(key)
    while len(cache) > limit:
        cache.popitem(last=False)


def jsonl_delta(path, cache_key, *, max_bytes=MAX_READ_PER_TICK):
    """Read a bounded append-only JSONL range and retain source-generation cursor.

    Cold readers start at byte zero and advance over later ticks. Rotation or
    truncation starts a new generation; no tail-only read silently loses an open
    task. The caller owns its reduced records and must reset them on ``reset``.

    ``max_bytes`` caps one steady-state increment. When this reader is far
    behind the entry-size snapshot, catch-up reads ``CATCHUP_CHUNK_BYTES``
    chunks until the snapshot is covered or ``CATCHUP_BUDGET_S`` (monotonic,
    checked after each chunk) expires; the entry snapshot stops at the size
    seen on entry, so growth during the read lands in the next tick. All
    chunks read from one pinned fd (entry ``fstat`` stamp/size fixed), so a
    rename mid-loop cannot splice two generations into one stream; the next
    tick sees the stamp change and resets. An in-place rewrite (same inode,
    e.g. copytruncate) during the loop is usually caught after the loop by
    comparing the head 256 bytes against the entry snapshot: on mismatch
    the whole tick is discarded (``lines=[]``, ``reset=True``, cursor
    rewound) and the next tick re-reads the new generation from byte zero;
    append-only growth never changes the head, so this cannot false-trigger
    on appends alone. Lines are delivered in file order and, apart from
    the narrow window below, exactly once: a failed chunk, boundary, or
    head-recheck read keeps the cursor at the last good end with the stored
    boundary refreshed to that end (from bytes already read), so the next
    tick does not mistake the failure for a generation change, and
    already-processed lines are returned with that read's ``unavailable``
    state. The remaining window: a same-inode rewrite that overlaps a
    chunk/boundary/head-recheck read failure, or lands between the head
    recheck and the boundary re-read, can splice the two generations into
    one tick (to be delivered or discarded with it) or store the new
    generation's boundary under the old generation's cursor, so exactly-once
    delivery is not guaranteed for a rewrite concurrent with those reads;
    a replacement whose first 256 bytes match the old generation likewise
    passes the head comparison.
    """
    identity = (str(cache_key), os.path.abspath(path))
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError as exc:
        return {"lines": [], "state": "unavailable", "reason": type(exc).__name__,
                "reset": False, "covered": False, "source": identity,
                "generation": None}
    try:
        try:
            st = os.fstat(fd)
        except OSError as exc:
            return {"lines": [], "state": "unavailable", "reason": type(exc).__name__,
                    "reset": False, "covered": False, "source": identity,
                    "generation": None}
        stamp = (st.st_dev, st.st_ino)
        size = st.st_size
        state = _STREAMS.get(identity)
        reset = not isinstance(state, dict) or state.get("stamp") != stamp or size < state.get("offset", 0)
        if isinstance(state, dict) and not reset and state.get("offset", 0) > 0:
            try:
                boundary_start = max(0, state["offset"] - 256)
                boundary = os.pread(fd, state["offset"] - boundary_start, boundary_start)
            except OSError as exc:
                return {"lines": [], "state": "unavailable", "reason": type(exc).__name__,
                        "reset": False, "covered": False, "source": identity,
                        "generation": state.get("generation")}
            reset = boundary != state.get("boundary", b"")
        if reset:
            revision = state.get("revision", 0) + 1 if isinstance(state, dict) else 0
            state = {"stamp": stamp, "offset": 0, "carry": b"", "read_error": None,
                     "revision": revision, "boundary": b""}
        start = state["offset"]
        try:
            entry_head = os.pread(fd, min(256, size), 0) if size > 0 else b""
        except OSError as exc:
            state["read_error"] = type(exc).__name__
            _bounded(_STREAMS, identity, state, _JSONL_LIMIT)
            return {"lines": [], "state": "unavailable", "reason": state["read_error"],
                    "reset": reset, "covered": False, "source": identity,
                    "generation": (stamp[0], stamp[1], state["revision"])}
        # Last <=256 bytes ending at the cursor, carried across chunks so a
        # failed chunk/boundary read can refresh the stored boundary from
        # bytes already read instead of leaving it stale.
        stream_tail = state.get("boundary", b"") if start > 0 else b""
        budget = max(1, int(max_bytes))
        catchup = size - start > budget
        chunk_bytes = CATCHUP_CHUNK_BYTES if catchup else budget
        deadline = time.monotonic() + CATCHUP_BUDGET_S if catchup else None
        offset = start
        lines = []
        state["read_error"] = None
        while offset < size:
            chunk_end = min(size, offset + max(1, int(chunk_bytes)))
            expected = chunk_end - offset
            try:
                data = b""
                while len(data) < expected:
                    part = os.pread(fd, expected - len(data), offset + len(data))
                    if not part:
                        break
                    data += part
                if len(data) != expected:
                    raise OSError("short-read")
            except OSError as exc:
                state["read_error"] = type(exc).__name__
                state["boundary"] = stream_tail
                _bounded(_STREAMS, identity, state, _JSONL_LIMIT)
                return {"lines": lines, "state": "unavailable", "reason": state["read_error"],
                        "reset": reset, "covered": False, "source": identity,
                        "generation": (stamp[0], stamp[1], state["revision"])}
            raw = state["carry"] + data
            pieces = raw.split(b"\n")
            state["carry"] = pieces.pop() if pieces else raw
            for item in pieces:
                if not item:
                    continue
                try:
                    row = json.loads(item.decode("utf-8", "replace"))
                except (ValueError, TypeError):
                    state["gap"] = state.get("gap") or "malformed-json-line"
                    continue
                if isinstance(row, dict):
                    lines.append(row)
            if len(state["carry"]) > MAX_PARTIAL_JSON_LINE:
                state["carry"] = b""
                state["gap"] = state.get("gap") or "partial-json-line-exceeds-limit"
            offset = chunk_end
            state["offset"] = offset
            stream_tail = (stream_tail + data)[-256:]
            if not catchup or offset >= size:
                break
            if time.monotonic() >= deadline:
                break
        if entry_head:
            head_error = None
            try:
                current_head = os.pread(fd, len(entry_head), 0)
            except OSError as exc:
                current_head = None
                head_error = type(exc).__name__
            if head_error is not None:
                # A transient failure of the head re-read alone is not a
                # generation change: keep this tick's lines and the cursor
                # at the last good end, with the boundary refreshed from
                # the bytes already read (as on a chunk/boundary failure),
                # so the next tick neither resets nor re-delivers.
                state["read_error"] = head_error
                state["boundary"] = stream_tail
                _bounded(_STREAMS, identity, state, _JSONL_LIMIT)
                return {"lines": lines, "state": "unavailable", "reason": head_error,
                        "reset": reset, "covered": False, "source": identity,
                        "generation": (stamp[0], stamp[1], state["revision"])}
            if current_head != entry_head:
                # Same-inode rewrite mid-loop spliced two generations into
                # this tick's stream. Discard the tick whole and rewind;
                # the next tick re-reads the current generation from zero.
                state["offset"] = 0
                state["carry"] = b""
                state["boundary"] = b""
                state["revision"] = state.get("revision", 0) + 1
                state.pop("gap", None)
                _bounded(_STREAMS, identity, state, _JSONL_LIMIT)
                return {"lines": [], "state": "partial",
                        "reason": "source-rewritten-during-read",
                        "reset": True, "covered": False, "offset": 0, "size": size,
                        "source": identity,
                        "generation": (stamp[0], stamp[1], state["revision"])}
        end = offset
        try:
            boundary_start = max(0, end - 256)
            state["boundary"] = os.pread(fd, end - boundary_start, boundary_start) if end > boundary_start else b""
        except OSError as exc:
            state["read_error"] = type(exc).__name__
            state["boundary"] = stream_tail
            _bounded(_STREAMS, identity, state, _JSONL_LIMIT)
            return {"lines": lines, "state": "unavailable", "reason": state["read_error"],
                    "reset": reset, "covered": False, "source": identity,
                    "generation": (stamp[0], stamp[1], state["revision"])}
        _bounded(_STREAMS, identity, state, _JSONL_LIMIT)
        return {"lines": lines, "state": "partial" if state.get("gap") else "observed",
                "reason": state.get("gap"),
                "reset": reset, "covered": end >= size and not state["carry"],
                "offset": end, "size": size, "source": identity,
                "generation": (stamp[0], stamp[1], state["revision"])}
    finally:
        os.close(fd)

def source_status(path, cache_key):
    """Describe exact source coverage without interpreting a miss as no jobs."""
    identity = (str(cache_key), os.path.abspath(path))
    try:
        st = os.stat(path)
    except OSError as exc:
        return {"state": "unavailable", "reason": type(exc).__name__,
                "coverage": "unavailable", "source": os.path.abspath(path)}
    cursor = _STREAMS.get(identity)
    current = (st.st_dev, st.st_ino)
    if not isinstance(cursor, dict) or cursor.get("stamp") != current:
        return {"state": "catching-up", "reason": "source-not-scanned",
                "coverage": "partial", "offset": 0, "size": st.st_size,
                "source": os.path.abspath(path)}
    if cursor.get("read_error"):
        return {"state": "unavailable", "reason": cursor["read_error"],
                "coverage": "unavailable", "offset": cursor.get("offset", 0),
                "size": st.st_size, "source": os.path.abspath(path)}
    if cursor.get("gap"):
        return {"state": "partial", "reason": cursor["gap"],
                "coverage": "partial", "offset": cursor.get("offset", 0),
                "size": st.st_size, "source": os.path.abspath(path)}
    task_state = _TASKS.get(cache_key)
    if isinstance(task_state, dict) and task_state.get("coverage_reasons"):
        reasons = list(task_state["coverage_reasons"])
        return {"state": "partial", "reason": reasons[0] if len(reasons) == 1
                else "multiple-observation-gaps", "reasons": reasons,
                "coverage": "partial", "offset": cursor.get("offset", 0),
                "size": st.st_size, "source": os.path.abspath(path)}
    if isinstance(task_state, dict) and task_state.get("overflow"):
        return {"state": "partial", "reason": "task-retention-limit",
                "coverage": "partial", "offset": cursor.get("offset", 0),
                "size": st.st_size, "source": os.path.abspath(path)}
    offset = cursor.get("offset", 0)
    complete = offset >= st.st_size and not cursor.get("carry")
    if complete and isinstance(task_state, dict) and task_state.get("calls"):
        return {"state": "partial", "reason": "native-call-result-pending",
                "coverage": "partial", "offset": offset, "size": st.st_size,
                "source": os.path.abspath(path)}
    return {"state": "observed" if complete else "catching-up",
            "reason": None if complete else "bounded-source-scan-in-progress",
            "coverage": "complete" if complete else "partial",
            "offset": offset, "size": st.st_size, "source": os.path.abspath(path)}


def _job_key(job):
    return tuple(str(job.get(key) or "") for key in (
        "harness", "session_id", "attempt_id", "source_generation",
        "source_locator", "native_id_kind", "native_id"))


def merge_jobs(*groups):
    """Merge projections of the same exact native task without cwd/time guesses."""
    merged = OrderedDict()
    for group in groups:
        for item in group or ():
            if not isinstance(item, dict) or not item.get("native_id"):
                continue
            key = tuple(str(item.get(field) or "") for field in (
                "harness", "session_id", "attempt_id", "source_generation",
                "source_locator", "native_id_kind", "native_id"))
            previous = merged.get(key, {})
            combined = {**previous, **item}
            if (previous.get("current_generation_valid") is False
                    or item.get("current_generation_valid") is False):
                combined.update(current_generation_valid=False,
                                current_execution_state="unknown",
                                current_execution_reason="source-generation-retired")
            merged[key] = combined
    return list(merged.values())


def _row_time(row):
    if not isinstance(row, dict):
        return None
    value = row.get("timestamp") or row.get("created_at") or row.get("time_created")
    parsed = parse_time(value)
    return parsed if parsed is not None else valid_epoch(
        value, milliseconds=isinstance(value, (int, float)) and value > 100_000_000_000)


def _row_time_problem(row):
    for key in ("timestamp", "created_at", "time_created"):
        if key in row:
            return "missing" if row[key] in (None, "") else "invalid"
    return "missing"


def _set_current_event(item, *, row, source, terminal=False):
    """Record event-based execution evidence without substituting collection time."""
    stamp = _row_time(row)
    item["native_event_at"] = stamp
    if item.get("current_generation_valid") is not False:
        item["current_generation_valid"] = True
    if terminal:
        item.update(current_execution_state="terminal",
                    current_execution_source=source,
                    current_execution_reason="native-terminal-event",
                    current_execution_at=None)
        return
    if stamp is None:
        item.update(current_execution_state="unknown",
                    current_execution_source=source,
                    current_execution_reason="native-event-time-" + _row_time_problem(row),
                    current_execution_at=None)
        return
    previous = valid_epoch(item.get("current_execution_at"))
    if previous is not None and stamp < previous:
        item.update(current_execution_state="unknown",
                    current_execution_source=source,
                    current_execution_reason="native-evidence-time-went-backwards",
                    current_execution_at=None)
        return
    item.update(current_execution_state="running", current_execution_source=source,
                current_execution_reason=None, current_execution_at=stamp)


def _task_cache(cache_key):
    state = _TASKS.get(cache_key)
    if not isinstance(state, dict):
        state = {"calls": OrderedDict(), "jobs": {}, "handles": {},
                 "coverage_reasons": OrderedDict()}
    if not isinstance(state.get("calls"), OrderedDict):
        state["calls"] = OrderedDict(state.get("calls") or {})
    if not isinstance(state.get("coverage_reasons"), OrderedDict):
        state["coverage_reasons"] = OrderedDict(
            (reason, None) for reason in (state.get("coverage_reasons") or ()))
    _TASKS[cache_key] = state
    _TASKS.move_to_end(cache_key)
    while len(_TASKS) > _JSONL_LIMIT:
        _TASKS.popitem(last=False)
    return state


def _mark_partial(state, reason):
    reasons = state.setdefault("coverage_reasons", OrderedDict())
    reasons.setdefault(reason, None)
    while len(reasons) > 8:
        reasons.popitem(last=False)


def _remember_call(state, call_id, call):
    calls = state["calls"]
    calls.pop(call_id, None)
    calls[call_id] = call
    while len(calls) > MAX_PENDING_CALLS:
        calls.popitem(last=False)
        _mark_partial(state, "pending-call-correlation-limit")


def _summarized_call(call):
    """A pending Bash call with the redacted texts a task record keeps (held raw until a task needs them)."""
    if not isinstance(call, dict):
        return call
    return {**call, "command": command_summary(call.get("command")),
            "description": command_summary(call.get("description"))}


def _store_task(state, key, item):
    previous = state["jobs"].get(key)
    if isinstance(previous, dict) and previous.get("current_generation_valid") is False:
        item = dict(item)
        item.update(current_generation_valid=False,
                    current_execution_state="unknown",
                    current_execution_reason="source-generation-retired")
    state["jobs"].pop(key, None)
    state["jobs"][key] = item
    while len(state["jobs"]) > MAX_RETAINED_TASKS:
        state["jobs"].pop(next(iter(state["jobs"])))
        state["overflow"] = True


# -- transcript-observed reservations (12-14): `systemd-run` timer creations seen
# by the incremental readers below, tied to the session whose transcript carried
# them — but only once that call's success names the unit. No new reads and no
# new index on disk: byproducts of rows already scanned for the SHELL box.
_UNIT_OWNERS = OrderedDict()
_MAX_UNIT_OWNERS = 512
_CONTROL_SYMBOLS = ("&&", "||", ";", "|", "\n", "\r", "$(", "`")


def _reset_transcript_reservations():
    _UNIT_OWNERS.clear()


_SHELL_QUOTING = {ord(char): None for char in "'\"\\"}


def _systemd_run_timer_unit(command):
    """The timer unit one plain ``systemd-run`` command creates, or None.

    Strict on purpose (12-14 R4): exactly one ``systemd-run``, no shell control
    symbols or conditionals anywhere in the command, and an explicit
    ``--unit``/``-u`` name. Anything richer stays unattributed; an unnamed
    transient (``run-…``) is unpredictable and likewise never tied back. The
    exact result line at finalize time is the other half of the proof."""
    if not isinstance(command, str) or "systemd-run" not in command[:4096].translate(_SHELL_QUOTING):
        return None  # (no quoting can spell a word whose letters are not there)
    try:
        argv = shlex.split(command[:4096])
    except ValueError:
        return None
    text = command[:4096]
    if (len(argv) >= 3 and os.path.basename(argv[0]) in {"sh", "bash", "zsh"}
            and argv[1] in {"-c", "-lc"}):
        text = argv[2][:4096]
        try:
            argv = shlex.split(text)
        except ValueError:
            return None
    if text.count("systemd-run") != 1:
        return None
    if any(s in text for s in _CONTROL_SYMBOLS) or re.search(r"\b(if|then)\b", text):
        return None
    while argv and "=" in argv[0] and "/" not in argv[0]:
        argv.pop(0)                               # leading VAR=value assignments
    if not argv or os.path.basename(argv[0]) != "systemd-run":
        return None
    unit = None
    i = 1
    while i < len(argv):
        tok = argv[i]
        if tok.startswith("--unit="):
            unit = tok[len("--unit="):]
        elif tok in ("--unit", "-u") and i + 1 < len(argv):
            unit = argv[i + 1]
            i += 1
        i += 1
    if not unit:
        return None
    unit = unit.strip().strip("'\"")
    if not re.fullmatch(r"[A-Za-z0-9_.@:-]+", unit):
        return None
    if unit.endswith(".timer"):
        return unit
    if unit.endswith(".service"):
        return unit[:-len(".service")] + ".timer"
    return unit + ".timer"


def _result_names_unit(text, unit):
    """True when one output line is exactly ``Running timer as unit: <unit>`` —
    a substring, or a longer unit's line containing this unit's name, is not it."""
    target = f"Running timer as unit: {unit}"
    return any(line.strip() == target for line in (text or "").splitlines())


def _add_unit_owner(unit, harness, session_id):
    """Tie a timer unit to a session — only ever called once the creating
    command's success is confirmed (see the readers' finalize steps)."""
    if not unit or not isinstance(session_id, str) or not session_id:
        return
    _UNIT_OWNERS.setdefault(unit, set()).add((harness, session_id))
    _UNIT_OWNERS.move_to_end(unit)
    while len(_UNIT_OWNERS) > _MAX_UNIT_OWNERS:
        _UNIT_OWNERS.popitem(last=False)


def transcript_unit_owners():
    """``unit -> {(harness, sid)}`` for timer creations confirmed successful in
    transcripts read so far. In-memory only: after a restart it refills as the
    incremental readers rescan, and until then those timers read unattributed."""
    return {u: set(o) for u, o in _UNIT_OWNERS.items()}


def _claude_result_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(item.get("text", "") for item in content
                          if isinstance(item, dict) and isinstance(item.get("text"), str))
    return ""


_CLAUDE_TASK_PATH = re.compile(r"(/[^\s\"'`<>]*/tasks/([A-Za-z0-9_-]{4,})\.output)")
_CLAUDE_TASK_ID = re.compile(r"(?i)\btask(?:\s+id)?\s*[:=]\s*[`\"']?([A-Za-z0-9_-]{4,})")


def _claude_task_ack(text, *, background_requested=False):
    lower = text.lower()
    background_ack = ("background" in lower
                      and any(word in lower for word in ("running", "started", "launched")))
    match = _CLAUDE_TASK_PATH.search(text)
    if match and (background_requested or background_ack):
        return match.group(2), match.group(1)
    if not background_requested or not background_ack:
        return None, None
    match = _CLAUDE_TASK_ID.search(text)
    return (match.group(1), None) if match else (None, None)


_CLAUDE_TASK_NOTIFICATION = re.compile(
    r"<task-notification>(.*?)</task-notification>", re.DOTALL)
_CLAUDE_NATIVE_ID = re.compile(r"^[A-Za-z0-9_-]{4,}$")


def _claude_task_notifications(row):
    """Parse only Claude's native, provenance-marked terminal task envelopes: the system user turn (one
    block), or the queued ``attachment`` that carries the same blocks (12-08: a third of real ends)."""
    if not isinstance(row, dict):
        return []
    attachment = row.get("attachment") if isinstance(row.get("attachment"), dict) else {}
    origin = row.get("origin") if row.get("type") == "user" else attachment.get("origin")
    # (an older release's turn marks its origin's kind alone; a `queue-operation` row has no origin and is not read)
    if (not isinstance(origin, dict) or origin.get("kind") != "task-notification"
            or origin.get("producer", "session-task") != "session-task"):
        return []
    if (row.get("type") == "user" and row.get("promptSource") == "system"
            and row.get("turnOrigin", "task_notification") == "task_notification"):
        message = row.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        blocks = _CLAUDE_TASK_NOTIFICATION.findall(content) if isinstance(content, str) else []
        blocks = blocks if len(blocks) == 1 else []
    elif row.get("type") == "attachment" and attachment.get("type") == "queued_command" and "producer" in origin:
        content = attachment.get("prompt")
        blocks = _CLAUDE_TASK_NOTIFICATION.findall(content) if isinstance(content, str) else []
    else:
        return []
    return [found for found in (_claude_notification_block(block, row) for block in blocks) if found]


def _claude_notification_block(block, row):
    fields = {}
    for name in ("task-id", "tool-use-id", "output-file", "status", "summary"):
        matches = re.findall(r"<%s>(.*?)</%s>" % (name, name), block, re.DOTALL)
        if len(matches) > 1 or (name in {"task-id", "tool-use-id", "status"}
                                and len(matches) != 1):
            return None
        fields[name] = matches[0].strip() if matches else None
    task_id, call_id, status = fields["task-id"], fields["tool-use-id"], fields["status"]
    if (not isinstance(task_id, str) or not _CLAUDE_NATIVE_ID.fullmatch(task_id)
            or not isinstance(call_id, str) or not _CLAUDE_NATIVE_ID.fullmatch(call_id)):
        return None
    statuses = {"completed": "completed", "complete": "completed",
                "failed": "failed", "error": "failed",
                "stopped": "stopped", "cancelled": "stopped", "canceled": "stopped", "killed": "stopped"}
    native_status = statuses.get((status or "").lower())
    if native_status is None:
        return None
    output_path = fields["output-file"]
    if output_path and (not os.path.isabs(output_path) or "\n" in output_path):
        return None
    summary = fields["summary"] or ""
    exit_codes = re.findall(r"\bexit code\s+(-?\d+)\b", summary, re.IGNORECASE)
    try:
        exit_code = int(exit_codes[0]) if len(exit_codes) == 1 else None
    except (ValueError, OverflowError):
        exit_code = None
    return {"task_id": task_id, "call_id": call_id, "status": native_status,
            "output_path": output_path, "exit_code": exit_code,
            "completed_at": _row_time(row)}


def _claude_row_matches_session(row, session_id):
    """Prefer Claude's native transcript SID over a conflicting runtime SID."""
    native_sid = row.get("sessionId")
    declared_sid = native_sid if isinstance(native_sid, str) and native_sid else row.get("session_id")
    return not isinstance(declared_sid, str) or declared_sid == session_id


def _apply_claude_notification(state, notification, *, path, session_id,
                               attempt_id, generation):
    task_id = notification["task_id"]
    prior = state["jobs"].get(task_id)
    if (not isinstance(prior, dict) or prior.get("harness") != "claude"
            or prior.get("native_task_id") != task_id
            or prior.get("native_call_id") != notification["call_id"]
            or prior.get("session_id") != session_id
            or prior.get("attempt_id") != attempt_id
            or prior.get("source_locator") != os.path.abspath(path)
            or prior.get("source_generation") != str(generation)
            or prior.get("native_run_id")):
        return
    output_path = notification.get("output_path")
    prior_path = prior.get("output_path")
    if ((output_path and prior_path and output_path != prior_path)
            or prior.get("native_status_source") == "claude-task-notification"):
        return   # (the same end comes as a turn and as an attachment, at times twice: the first one counts)
    stamp = notification.get("completed_at")
    prior_stamp = valid_epoch(prior.get("completed_at"))
    if stamp is not None and prior_stamp is not None and stamp < prior_stamp:
        return
    updated = dict(prior)
    updated.update({"native_status": notification["status"],
                    "native_status_source": "claude-task-notification",
                    "completed_at": stamp if stamp is not None else prior.get("completed_at"),
                    "completion_time_source": "claude-task-notification.timestamp"
                    if stamp is not None else prior.get("completion_time_source"),
                    "native_event_at": stamp,
                    "current_execution_state": "terminal",
                    "current_execution_source": "claude.task-notification",
                    "current_execution_reason": "native-terminal-event",
                    "current_execution_at": None})
    if notification.get("exit_code") is not None:
        updated["exit_code"] = notification["exit_code"]
        updated["exit_code_source"] = "claude-task-notification.summary"
    if output_path and not prior_path:
        updated["output_path"] = output_path
        updated["output_reason"] = None
        updated["output_coverage"] = "sampled"
    _store_task(state, task_id, updated)


def _claude_record_kinds(prior, *record_kinds):
    kinds = prior.get("native_record_kinds")
    if not isinstance(kinds, list):
        kinds = [prior["native_record_kind"]] if prior.get("native_record_kind") else []
    for kind in record_kinds:
        if isinstance(kind, str) and kind and kind not in kinds:
            kinds.append(kind)
    return kinds


def _claude_tasks_for_call(state, call_id):
    return [item for item in state["jobs"].values()
            if isinstance(item, dict) and item.get("native_call_id") == call_id]


def _claude_native_status(value):
    statuses = {
        "running": "running", "in_progress": "running", "ongoing": "running",
        "background": "running", "completed": "completed", "complete": "completed",
        "exited": "completed", "failed": "failed", "error": "failed",
        "stopped": "stopped", "cancelled": "stopped", "canceled": "stopped",
    }
    return statuses.get(value.lower()) if isinstance(value, str) else None


def _claude_native_start(state, row, *, path, session_id, attempt_id, generation):
    if (row.get("type") != "system" or row.get("subtype") != "task_started"
            or row.get("session_id") != session_id
            or row.get("task_type") != "local_bash"
            or row.get("is_backgrounded") is not True):
        return
    task_id, run_id, call_id = (row.get("task_id"), row.get("run_id"),
                                row.get("tool_use_id"))
    if not all(isinstance(value, str) and _CLAUDE_NATIVE_ID.fullmatch(value)
               for value in (task_id, run_id, call_id)):
        return
    prior = state["jobs"].get(task_id)
    call = _summarized_call(state["calls"].get(call_id))
    call_jobs = _claude_tasks_for_call(state, call_id)
    call_job = call_jobs[0] if len(call_jobs) == 1 else None
    if (len(call_jobs) > 1
            or (call_job is not None and call_job.get("native_task_id") != task_id)
            or (call is None and call_job is None)):
        return
    if prior is not None and (
            prior.get("native_call_id") != call_id
            or prior.get("session_id") != session_id
            or prior.get("attempt_id") != attempt_id
            or prior.get("source_locator") != os.path.abspath(path)
            or prior.get("source_generation") != str(generation)
            or (prior.get("native_run_id") and prior.get("native_run_id") != run_id)):
        return
    source = "claude.system.task_started"
    item = dict(prior or {})
    status = str(item.get("native_status") or "").lower()
    terminal = status in {"completed", "complete", "exited", "failed", "error",
                          "cancelled", "canceled", "stopped", "timed_out", "timeout"}
    # task_started has no start clock; the assistant envelope timestamp is not
    # a native task start time.
    item.update({
        "harness": "claude", "session_id": session_id, "attempt_id": attempt_id,
        "source_generation": str(generation), "source_locator": os.path.abspath(path),
        "native_id": task_id, "native_task_id": task_id, "native_call_id": call_id,
        "native_run_id": run_id, "native_task_type": "local_bash",
        "native_record_kind": item.get("native_record_kind") or source,
        "native_record_kinds": _claude_record_kinds(item, source),
        "background_state": "confirmed",
        "background_source": item.get("background_source") or source,
        "background_reason": None,
        "command": item.get("command") or (call or {}).get("command"),
        "description": item.get("description") or (call or {}).get("description"),
        "command_source": item.get("command_source") or (
            "Bash.input.command" if (call or {}).get("command") else None),
        "started_at": item.get("started_at"),
        "start_source": item.get("start_source"),
        "observed_at": _row_time(row) or item.get("observed_at"),
        "native_status": item.get("native_status") if terminal else "running",
        "native_status_source": (item.get("native_status_source") if terminal else source),
        "process_state": "unknown",
        "process_reason": "native-task-event-has-no-process-identity",
        "output_path": item.get("output_path"),
        "output_reason": item.get("output_reason") or "native-output-locator-unavailable",
        "output_coverage": item.get("output_coverage") or "unavailable",
        "observation_state": "observed", "observation_reason": None,
    })
    item["native_event_at"] = _row_time(row)
    if item.get("current_generation_valid") is not False:
        item["current_generation_valid"] = True
    if item.get("current_execution_state") not in {"running", "terminal"}:
        item.update(current_execution_state="unknown",
                    current_execution_source=source,
                    current_execution_reason="native-task-start-is-not-execution-proof")
    _store_task(state, task_id, item)


def _claude_native_prior(state, row, *, path, session_id, attempt_id, generation):
    if (row.get("type") != "system" or row.get("session_id") != session_id):
        return None
    task_id, run_id = row.get("task_id"), row.get("run_id")
    if (not isinstance(task_id, str) or not _CLAUDE_NATIVE_ID.fullmatch(task_id)
            or not isinstance(run_id, str) or not _CLAUDE_NATIVE_ID.fullmatch(run_id)):
        return None
    prior = state["jobs"].get(task_id)
    if (not isinstance(prior, dict) or prior.get("harness") != "claude"
            or prior.get("native_task_id") != task_id
            or prior.get("native_run_id") != run_id
            or prior.get("native_task_type") != "local_bash"
            or not prior.get("native_call_id")
            or (row.get("tool_use_id") is not None
                and row.get("tool_use_id") != prior.get("native_call_id"))
            or prior.get("session_id") != session_id
            or prior.get("attempt_id") != attempt_id
            or prior.get("source_locator") != os.path.abspath(path)
            or prior.get("source_generation") != str(generation)):
        return None
    return prior


def _apply_claude_native_update(state, row, *, path, session_id, attempt_id, generation):
    if row.get("subtype") != "task_updated":
        return
    prior = _claude_native_prior(
        state, row, path=path, session_id=session_id,
        attempt_id=attempt_id, generation=generation)
    patch = row.get("patch")
    status = _claude_native_status(patch.get("status")) if isinstance(patch, dict) else None
    if prior is None or status is None:
        return
    source = "claude.system.task_updated"
    item = dict(prior)
    old_status = str(item.get("native_status") or "").lower()
    old_terminal = old_status in {"completed", "complete", "exited", "failed", "error",
                                  "cancelled", "canceled", "stopped", "timed_out", "timeout"}
    if old_terminal and status == "running":
        status = old_status
    item.update({
        "native_status": status,
        "native_status_source": source,
        "native_record_kinds": _claude_record_kinds(item, source),
        "observed_at": _row_time(row) or item.get("observed_at"),
    })
    terminal = status in {"completed", "failed", "stopped"}
    if terminal:
        if "end_time" not in patch:
            if valid_epoch(item.get("completed_at")) is None:
                item.update(completed_at=None, completion_time_state="missing",
                            completion_time_reason="native-task-update-has-no-end-time")
        else:
            stamp = valid_epoch(patch.get("end_time"), milliseconds=True)
            if stamp is None:
                if valid_epoch(item.get("completed_at")) is None:
                    item.update(completed_at=None, completion_time_state="invalid",
                                completion_time_reason="invalid-native-task-end-time",
                                completion_time_source=(
                                    "claude.system.task_updated.patch.end_time"))
            else:
                previous = valid_epoch(item.get("completed_at"))
                if previous is not None and stamp < previous:
                    return
                item.update(
                    completed_at=stamp,
                    completion_time_source=(
                        "claude.system.task_updated.patch.end_time"))
                item.pop("completion_time_state", None)
                item.pop("completion_time_reason", None)
    _set_current_event(item, row=row, source=source, terminal=terminal)
    _store_task(state, row["task_id"], item)


def _apply_claude_native_notification(state, row, *, path, session_id,
                                      attempt_id, generation):
    if row.get("subtype") != "task_notification":
        return
    prior = _claude_native_prior(
        state, row, path=path, session_id=session_id,
        attempt_id=attempt_id, generation=generation)
    call_id = row.get("tool_use_id")
    status = _claude_native_status(row.get("status"))
    if (prior is None or call_id != prior.get("native_call_id")
            or status not in {"completed", "failed", "stopped"}):
        return
    source = "claude.system.task_notification"
    item = dict(prior)
    item.update({
        "native_status": status,
        "native_status_source": source,
        "native_record_kinds": _claude_record_kinds(item, source),
    })
    _set_current_event(item, row=row, source=source, terminal=True)
    if valid_epoch(item.get("completed_at")) is None and not item.get("completion_time_state"):
        item.update(completion_time_state="missing",
                    completion_time_reason="task-notification-has-no-timestamp")
    output_path = row.get("output_file")
    if isinstance(output_path, str) and output_path:
        if os.path.isabs(output_path) and "\n" not in output_path:
            prior_path = item.get("output_path")
            if not prior_path or prior_path == output_path:
                item.update(output_path=output_path, output_reason=None,
                            output_coverage="sampled")
        elif not item.get("output_path"):
            item["output_reason"] = "invalid-native-output-locator"
    summary = row.get("summary")
    exit_codes = (re.findall(r"\bexit code\s+(-?\d+)\b", summary, re.IGNORECASE)
                  if isinstance(summary, str) else [])
    if len(exit_codes) == 1:
        try:
            item["exit_code"] = int(exit_codes[0])
            item["exit_code_source"] = "claude.system.task_notification.summary"
        except (ValueError, OverflowError):
            pass
    _store_task(state, row["task_id"], item)


def read_claude_jobs(path, *, session_id, attempt_id=None, now=None):
    """Read exact Claude Bash acknowledgements from an incrementally scanned transcript."""
    source_key = ("claude", os.path.abspath(path), session_id, attempt_id)
    state = _task_cache(source_key)
    delta = jsonl_delta(path, source_key)
    if delta.get("reset"):
        if state["jobs"]:
            retired = list(state.get("retired_jobs", ()))
            for old in state["jobs"].values():
                item = dict(old)
                item.update(observation_state="unknown",
                            observation_reason="source-generation-changed",
                            process_state="unknown",
                            process_reason="source-generation-changed",
                            current_generation_valid=False,
                            current_execution_state="unknown",
                            current_execution_reason="source-generation-retired")
                retired.append(item)
            state["overflow"] = state.get("overflow", False) or len(retired) > 256
            state["retired_jobs"] = retired[-256:]
        state["calls"].clear()
        state["coverage_reasons"].clear()
        state["jobs"].clear()
    for row in delta.get("lines", ()):
        if not isinstance(row, dict):
            continue
        if row.get("type") == "system":
            _claude_native_start(
                state, row, path=path, session_id=session_id,
                attempt_id=attempt_id, generation=delta.get("generation"))
            _apply_claude_native_update(
                state, row, path=path, session_id=session_id,
                attempt_id=attempt_id, generation=delta.get("generation"))
            _apply_claude_native_notification(
                state, row, path=path, session_id=session_id,
                attempt_id=attempt_id, generation=delta.get("generation"))
            continue
        if not _claude_row_matches_session(row, session_id):
            continue
        stamp = _row_time(row)
        row_type = row.get("type")
        message = row.get("message") if isinstance(row.get("message"), dict) else row
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list) and row_type in ("assistant", "user"):
            result_parts = [part for part in content if isinstance(part, dict)
                            and part.get("type") == "tool_result"]
            metadata_candidates = []
            metadata_conflict = False
            if row_type == "user" and len(result_parts) == 1:
                for key, source in (
                        ("toolUseResult", "claude.toolUseResult.backgroundTaskId"),
                        ("tool_use_result", "claude.tool_use_result.backgroundTaskId")):
                    metadata = row.get(key)
                    if (key == "tool_use_result" and row.get("session_id") != session_id):
                        continue
                    candidate = metadata.get("backgroundTaskId") if isinstance(metadata, dict) else None
                    if isinstance(candidate, str) and _CLAUDE_NATIVE_ID.fullmatch(candidate):
                        metadata_candidates.append((candidate, source))
                if len({candidate for candidate, _source in metadata_candidates}) > 1:
                    metadata_conflict = True
            structured_task_id = (metadata_candidates[0][0] if metadata_candidates
                                  and not metadata_conflict else None)
            structured_sources = [source for candidate, source in metadata_candidates
                                  if candidate == structured_task_id]
            for part in content:
                if not isinstance(part, dict):
                    continue
                if row_type == "assistant" and part.get("type") == "tool_use" and part.get("name") == "Bash":
                    call_id = part.get("id")
                    inputs = part.get("input") if isinstance(part.get("input"), dict) else {}
                    if isinstance(call_id, str) and call_id:
                        _remember_call(state, call_id, {
                            # Summarized when its result names a background task; most name none.
                            "command": _summary_input(inputs.get("command")),
                            "description": _summary_input(inputs.get("description")),
                            "started_at": stamp,
                            "run_in_background": inputs.get("run_in_background") is True,
                        })
                    # A named systemd-run timer is only a claim until its result
                    # confirms success (finalized in the tool_result branch).
                    pending_unit = _systemd_run_timer_unit(inputs.get("command"))
                    if pending_unit and isinstance(call_id, str) and call_id:
                        pending_units = state.setdefault("systemd_calls", {})
                        pending_units[call_id] = pending_unit
                        while len(pending_units) > 64:
                            pending_units.pop(next(iter(pending_units)))
                elif row_type == "user" and part.get("type") == "tool_result":
                    if metadata_conflict:
                        continue
                    call_id = part.get("tool_use_id")
                    pending_unit = (state.get("systemd_calls", {}).pop(call_id, None)
                                    if isinstance(call_id, str) else None)
                    if pending_unit and part.get("is_error") is not True and _result_names_unit(
                            _claude_result_text(part.get("content")), pending_unit):
                        _add_unit_owner(pending_unit, "claude", session_id)
                    call = state["calls"].pop(call_id, None)
                    if not isinstance(call, dict):
                        continue
                    text_task_id, text_output_path = _claude_task_ack(
                        _claude_result_text(part.get("content")),
                        background_requested=call.get("run_in_background") is True)
                    if structured_task_id:
                        task_id = structured_task_id
                        output_path = (text_output_path if text_task_id in (None, task_id)
                                       else None)
                    else:
                        task_id, output_path = text_task_id, text_output_path
                    if not task_id:
                        continue
                    call = _summarized_call(call)
                    call_jobs = _claude_tasks_for_call(state, call_id)
                    prior = state["jobs"].get(task_id)
                    if (len(call_jobs) > 1
                            or (call_jobs and call_jobs[0].get("native_task_id") != task_id)
                            or (prior is not None and prior.get("native_call_id") != call_id)):
                        continue
                    ack_kind = "claude.background-bash-task-ack"
                    record_kinds = _claude_record_kinds(
                        prior or {}, *(structured_sources or [ack_kind]))
                    if ack_kind not in record_kinds:
                        record_kinds = _claude_record_kinds(
                            dict(prior or {}, native_record_kinds=record_kinds), ack_kind)
                    native_record_kind = ((prior or {}).get("native_record_kind")
                                          or (structured_sources[0] if structured_sources
                                              else ack_kind))
                    background_confirmed = bool(structured_task_id) or (
                        (prior or {}).get("background_state") == "confirmed")
                    background_source = ((prior or {}).get("background_source")
                                         or (structured_sources[0] if structured_sources else None))
                    snake_metadata = any(source.startswith(
                        "claude.tool_use_result.") for source in structured_sources)
                    started_at = (prior or {}).get("started_at")
                    start_source = (prior or {}).get("start_source")
                    if started_at is None and not snake_metadata:
                        started_at = call.get("started_at")
                        start_source = ("Bash.tool_use.timestamp"
                                        if started_at is not None else None)
                    prior_status = str((prior or {}).get("native_status") or "").lower()
                    terminal = prior_status in {
                        "completed", "complete", "exited", "failed", "error",
                        "cancelled", "canceled", "stopped", "timed_out", "timeout"}
                    item = dict(prior or {})
                    item.update({
                        "harness": "claude", "session_id": session_id,
                        "attempt_id": attempt_id, "source_generation": str(delta.get("generation")),
                        "source_locator": os.path.abspath(path), "native_id": task_id,
                        "native_record_kind": native_record_kind,
                        "native_record_kinds": record_kinds,
                        "background_state": "confirmed" if background_confirmed else "unknown",
                        "background_source": background_source if background_confirmed else None,
                        "background_reason": (None if background_confirmed else
                                              "claude-native-background-task-metadata-unavailable"),
                        "native_call_id": call_id, "native_task_id": task_id,
                        "native_run_id": (prior or {}).get("native_run_id"),
                        "native_task_type": (prior or {}).get("native_task_type"),
                        "command": (prior or {}).get("command") or call.get("command"),
                        "description": (prior or {}).get("description") or call.get("description"),
                        "command_source": ((prior or {}).get("command_source")
                                           or ("Bash.input.command" if call.get("command") else None)),
                        "started_at": started_at, "start_source": start_source,
                        "native_event_at": stamp, "observed_at": stamp,
                        "native_status": ((prior or {}).get("native_status")
                                          if terminal or prior_status == "running"
                                          else "acknowledged"),
                        "native_status_source": ((prior or {}).get("native_status_source")
                                                 if terminal or prior_status == "running"
                                                 else "claude.tool_result.acknowledgement"),
                        "process_state": "unknown",
                        "process_reason": "task-ack-is-not-process-proof",
                        "output_path": ((prior or {}).get("output_path") or output_path),
                        "output_reason": (None if (prior or {}).get("output_path") or output_path
                                          else "ack-has-no-exact-output-path"),
                        "output_coverage": ("sampled" if (prior or {}).get("output_path")
                                            or output_path else "unavailable"),
                        "observation_state": delta.get("state"),
                        "observation_reason": delta.get("reason"),
                    })
                    if item.get("current_generation_valid") is not False:
                        item["current_generation_valid"] = True
                    if item.get("current_execution_state") not in {"running", "terminal"}:
                        item.update(current_execution_state="unknown",
                                    current_execution_source="claude.tool_result.acknowledgement",
                                    current_execution_reason="background-acknowledgement-is-not-execution-proof")
                    _store_task(state, task_id, item)
        for notification in (_claude_task_notifications(row) if row.get("sessionId") == session_id else ()):
            _apply_claude_notification(
                state, notification, path=path, session_id=session_id,
                attempt_id=attempt_id, generation=delta.get("generation"))
    result = []
    collection_at = valid_epoch(now) if now is not None else None
    collection_at = time.time() if collection_at is None else collection_at
    for item in list(state.get("retired_jobs", ())) + list(state["jobs"].values()):
        current = dict(item)
        current["observed_at"] = collection_at
        if delta.get("state") != "observed":
            current["observation_state"] = delta.get("state")
            current["observation_reason"] = delta.get("reason")
        normalized = normalize_job(current, now=now)
        if normalized is not None:
            result.append(normalized)
    return result


def _codex_payload(row):
    if not isinstance(row, dict):
        return None
    payload = row.get("payload")
    return payload if isinstance(payload, dict) else row


def _terminal_job(item):
    if not isinstance(item, dict):
        return False
    status = str(item.get("native_status") or "").lower()
    return (status in {"completed", "complete", "exited", "failed", "error",
                       "cancelled", "canceled", "stopped", "timed_out", "timeout"}
            or item.get("completed_at") is not None
            or (isinstance(item.get("exit_code"), int)
                and not isinstance(item.get("exit_code"), bool)))


def _json_object(value):
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else None
        except (ValueError, TypeError):
            return None
    return None


def _codex_output_objects(value):
    # Only a structured native result object carries tool metadata provenance.
    # Text and input_text blocks may be arbitrary command/script stdout.
    return [value] if isinstance(value, dict) else []


# Codex 0.171 runs commands inside ``exec`` cells. Codex itself writes the status line
# before ``Wall time``/``Output:``; command output never stands on that first line.
_CODEX_CELL_STATUS = re.compile(r"^Script (?:running with cell ID (\S{1,32})|(completed|failed))\s*$")
_CODEX_CELL_TURN_END = "codex.task_complete.command-session-exited"
_CODEX_CELL_HOST_END = "codex.exec.cell-generation-replaced"
_CODEX_CELL_GENERATION = re.compile(r"(?:g([1-9][0-9]*):)?[1-9][0-9]*")
_CODEX_SINGLE_POLL = re.compile(
    r"\s*const\s+(?P<result>[A-Za-z_]\w*)\s*=\s*await\s+"
    r"tools\.write_stdin\s*\(\s*\{(?P<args>.*)\}\s*\)\s*;\s*"
    r"text\s*\(\s*(?:(?P=result)\.output|JSON\.stringify\(\s*(?P=result)\s*\))\s*\)\s*;?\s*",
    re.ASCII | re.DOTALL,
)
_CODEX_JSON_STRING = r'"(?:[^"\\\x00-\x1f]|\\.)*"'
_CODEX_LITERAL_ARG = re.compile(
    rf'\s*(?P<key>[A-Za-z_]\w*|{_CODEX_JSON_STRING})\s*:\s*'
    rf'(?P<value>{_CODEX_JSON_STRING}|-?(?:0|[1-9][0-9]*)|true|false|null)\s*(?:,|$)',
    re.ASCII,
)


def _codex_single_poll_handle(script):
    """Recognize one awaited poll with literal arguments and a synchronous print."""
    if not isinstance(script, str) or len(script) > 8192:
        return None
    match = _CODEX_SINGLE_POLL.fullmatch(script)
    if not match:
        return None
    literals = match["args"].strip()
    args = {}
    offset = 0
    try:
        while offset < len(literals):
            arg = _CODEX_LITERAL_ARG.match(literals, offset)
            if arg is None:
                return None
            key = arg["key"]
            args[json.loads(key) if key.startswith('"') else key] = json.loads(arg["value"])
            offset = arg.end()
    except ValueError:
        return None
    if type(args.get("session_id")) is int and args.get("chars", "") == "":
        return str(args["session_id"])
    return None


@dataclass
class _CodexCommandSession:
    """One handle between its appearance in native world state and its removal."""

    absent_at: float
    running_at: float
    exited_at: float | None = None
    completion: tuple[str, str, float, int] | None = None
    ambiguous: bool = False

    def record_completion(self, item_id, turn_id, started, completed, code):
        if started < self.absent_at:
            return   # a late event for an older allocation of the same handle
        if (started == self.absent_at or started > self.running_at
                or (self.completion and self.completion[0] != item_id)):
            self.ambiguous = True
        elif self.completion is None:
            self.completion = (item_id, turn_id, completed, code)


def _codex_command_sessions(state, payload, stamp):
    """Apply the native world-state delta. A removed handle loses its identity."""
    world = payload.get("state")
    update = world.get("command_sessions") if isinstance(world, dict) else None
    sessions = state.setdefault("codex_command_sessions", {})
    if payload.get("full") is True:
        sessions.clear()
        state.pop("codex_sessions_at", None)
        state.pop("codex_sessions_incomplete", None)
    if isinstance(world, dict) and "command_sessions" in world and update is None:
        sessions.clear()
        state.pop("codex_sessions_at", None)
    if not isinstance(update, dict) or stamp is None:
        return
    flags = state.setdefault("codex_sessions_incomplete", {})
    flags.update({key: update[key] for key in ("omitted", "polling_unavailable") if key in update})
    if any(flags.values()):
        sessions.clear()
        state.pop("codex_sessions_at", None)
        return
    prior_at = state.get("codex_sessions_at")
    if prior_at is not None and stamp <= prior_at:
        return
    changes = update.get("sessions")
    if "sessions" in update and changes is None:
        sessions.clear()
    if isinstance(changes, dict):
        for handle, change in changes.items():
            if not isinstance(change, dict):
                sessions.pop(handle, None)
            elif "session_id" in change:
                # A complete entry denotes an addition or a new snapshot. A delta
                # of the same live entry only carries the fields that changed.
                was_present = handle in sessions
                sessions[handle] = None
                if (not was_present and prior_at is not None and prior_at < stamp
                        and str(change["session_id"]) == handle and change.get("status") == "Running"):
                    sessions[handle] = _CodexCommandSession(prior_at, stamp)
            elif (session := sessions.get(handle)) is not None:
                if change.get("status") == "Exited":
                    session.exited_at = stamp
                elif change.get("status") == "Running" and session.exited_at is not None:
                    sessions[handle] = None
    state["codex_sessions_at"] = stamp


def _codex_observe_cell_host(state, call, cell, job_key, row, stamp):
    """Infer a replacement only from a new tag at an ordered, uncontested boundary."""
    if state.get("codex_cell_host_uncertain"):
        return
    match = _CODEX_CELL_GENERATION.fullmatch(cell)
    started_at = call.get("started_at")
    binding = state["handles"].get("cell:" + cell, job_key)
    if not match or stamp is None or started_at is None or stamp < started_at or binding != job_key:
        state["codex_cell_host_uncertain"] = True
        return
    generation = match[1] or "1"  # Codex emits bare IDs for generation 1.
    current = state.get("codex_cell_host")
    seen = state.setdefault("codex_cell_generations", set())
    if current and generation != current[0]:
        if (generation in seen or started_at <= current[1]
                or any(pending["name"] == "exec" for pending in state["calls"].values())):
            # A tag can be reused, and asynchronously delivered yields can straddle a reset.
            state["codex_cell_host_uncertain"] = True
            return
        for key, prior in list(state["jobs"].items()):
            if prior.get("_cell_host_generation") != current[0] or _terminal_job(prior):
                continue
            job = dict(prior, native_status="stopped", native_status_source=_CODEX_CELL_HOST_END,
                       completed_at=stamp)
            _set_current_event(job, row=row, source=_CODEX_CELL_HOST_END, terminal=True)
            _store_task(state, key, job)
    state["codex_cell_host"] = (generation, max(stamp, current[1]) if current else stamp)
    seen.add(generation)
    return generation


def _codex_cell_status(output):
    if isinstance(output, list):
        output = next((part.get("text") for part in output if isinstance(part, dict)
                       and isinstance(part.get("text"), str)), None)
    match = _CODEX_CELL_STATUS.match(output.split("\n", 1)[0]) if isinstance(output, str) else None
    return match.groups() if match else (None, None)


def _codex_cell_result(state, call, payload, row, stamp, common):
    """Apply the cell's own status, which can supersede an inferred end."""
    cell, ended = _codex_cell_status(payload.get("output"))
    args = call.get("args") if isinstance(call.get("args"), dict) else {}
    is_exec = call.get("name") == "exec"
    if is_exec:
        job_key = "cell:%s:%s" % (cell, call.get("call_id")) if cell else None
        generation = (_codex_observe_cell_host(state, call, cell, job_key, row, stamp)
                      if cell and row.get("type") == "response_item"
                      and state.get("codex_cli_version") == "0.171.0" else None)
    else:
        requested = args.get("cell_id")
        if not isinstance(requested, str):
            return
        cell = cell or (requested if ended else None)
        if cell != requested:
            return
        # A reused cell ID cannot identify a wait that had no target when issued.
        job_key = call.get("job_key")
    prior = state["jobs"].get(job_key, {}) if job_key else {}
    inferred = prior.get("native_status_source") in {_CODEX_CELL_TURN_END, _CODEX_CELL_HOST_END}
    if not job_key or (_terminal_job(prior) and not inferred):
        return
    job = dict(prior, **common)
    if inferred:
        job.pop("exit_code", None)
    if is_exec:
        job["_cell_host_generation"] = generation
        if "poll_session" in call:
            job["_cell_poll"] = call["poll_session"]
    else:
        job.pop("_cell_poll", None)
    job.update({
        "native_id": job_key, "cell_id": cell, "native_record_kind": "codex.exec-cell",
        "native_call_id": prior.get("native_call_id") or call.get("call_id"),
        "started_at": prior.get("started_at") or call.get("started_at"),
        "start_source": "codex.exec.custom_tool_call.timestamp",
        "cell_yield_at": prior.get("cell_yield_at") or stamp,
        "native_event_at": stamp, "observed_at": stamp,
        "native_status": ended or "running",
        "native_status_source": "codex.%s.cell-status-line" % call.get("name"),
        "completed_at": stamp if ended else None,
        "background_state": "confirmed", "background_source": "codex.exec.cell-running-response",
        "background_reason": None, "process_state": "unknown", "process_reason": "codex-cell-is-not-a-pid",
        "output_coverage": "unavailable", "output_reason": "codex-cell-has-no-output-file"})
    if ended and isinstance(job.get("cell_exit_code"), int):
        job["exit_code"] = job["cell_exit_code"]
    if job.get("current_generation_valid") is not False:
        job["current_generation_valid"] = True
    _set_current_event(job, row=row if _row_time(row) is not None else payload,
                       source=job["native_status_source"], terminal=bool(ended))
    _store_task(state, job_key, job)
    if is_exec:
        handle = "cell:" + cell
        previous = state["handles"].get(handle, job_key)
        state["handles"][handle] = None if state.get("codex_cell_host_uncertain") and previous != job_key else job_key


def _codex_cell_command(state, event, *, native_event):
    """Name the one cell whose yield this completed command spanned (the record carries no cell id)."""
    item = event.get("item")
    argv = item.get("command") if isinstance(item, dict) else None
    started = valid_epoch(event.get("started_at_ms"), milliseconds=True)
    completed = valid_epoch(event.get("completed_at_ms"), milliseconds=True)
    if (started is None or completed is None or not isinstance(argv, list) or not argv
            or not all(isinstance(part, str) for part in argv)
            or item.get("source") not in (None, "unified_exec_startup")):
        return
    code = item.get("exit_code")
    item_id = item.get("id")
    turn_id = event.get("turn_id")
    if (native_event and item.get("source") == "unified_exec_startup"
            and isinstance(item_id, str) and item_id and type(code) is int and started < completed
            and isinstance(turn_id, str) and turn_id
            and item.get("status") in ("completed", "failed")):
        session = state.get("codex_command_sessions", {}).get(str(item.get("process_id")))
        if session is not None:
            session.record_completion(item_id, turn_id, started, completed, code)
    cells = [(key, job) for key, job in state["jobs"].items()
             if job.get("native_record_kind") == "codex.exec-cell"
             and job.get("native_status_source") != _CODEX_CELL_TURN_END
             and valid_epoch(job.get("cell_yield_at")) is not None
             and started <= job["cell_yield_at"] + 0.5 <= completed + 1
             and (valid_epoch(job.get("completed_at")) is None or completed <= job["completed_at"] + 1)]
    if len(cells) != 1:
        return
    key, job = cells[0][0], dict(cells[0][1])
    script = argv[2] if len(argv) == 3 and argv[1] in ("-c", "-lc") else shlex.join(argv)
    job.update(command=command_summary(script), command_source="codex.CommandExecution.command",
               command_display=_codex_shell_command_display(shlex.join(argv)), command_reason=None)
    if isinstance(code, int) and not isinstance(code, bool):
        # A shell exit stays separate from the cell's execution state.
        job.update({"exit_code" if valid_epoch(job.get("completed_at")) is not None else "cell_exit_code": code,
                    "exit_code_source": "codex.CommandExecution.exit_code"})
    _store_task(state, key, job)


def _codex_complete_turn_cells(state, row, turn_id):
    """Settle a single poll once its own command allocation exits and the turn ends."""
    stamp = _row_time(row)
    if stamp is None or state.get("codex_cell_host_uncertain"):
        return
    for key, prior in list(state["jobs"].items()):
        poll = prior.get("_cell_poll")
        if poll is None or poll[0] != turn_id or _terminal_job(prior):
            continue
        session = poll[1]
        if session.ambiguous or session.completion is None or session.exited_at is None:
            continue
        _, command_turn, completed, code = session.completion
        last_cell_status_at = valid_epoch(prior.get("native_event_at"))
        if (command_turn != turn_id or last_cell_status_at is None
                or not last_cell_status_at <= completed <= session.exited_at <= stamp):
            continue
        job = dict(prior, native_status="completed", native_status_source=_CODEX_CELL_TURN_END,
                   completed_at=stamp, exit_code=code, cell_exit_code=code,
                   exit_code_source="codex.CommandExecution.exit_code")
        job.pop("_cell_poll")
        _set_current_event(job, row=row, source=_CODEX_CELL_TURN_END, terminal=True)
        _store_task(state, key, job)


def read_codex_jobs(path, *, session_id, attempt_id=None, now=None):
    """Project native command_execution events and structured direct Codex results."""
    source_key = ("codex", os.path.abspath(path), session_id, attempt_id)
    state = _task_cache(source_key)
    delta = jsonl_delta(path, source_key)
    if delta.get("reset"):
        if state["jobs"]:
            retired = list(state.get("retired_jobs", ()))
            for old in state["jobs"].values():
                item = dict(old)
                item.update(observation_state="unknown",
                            observation_reason="source-generation-changed",
                            process_state="unknown",
                            process_reason="source-generation-changed",
                            current_generation_valid=False,
                            current_execution_state="unknown",
                            current_execution_reason="source-generation-retired")
                retired.append(item)
            state["overflow"] = state.get("overflow", False) or len(retired) > 256
            state["retired_jobs"] = retired[-256:]
        state["calls"].clear()
        state["coverage_reasons"].clear()
        state["jobs"].clear()
        state["handles"].clear()
        for key in ("codex_turn_id", "codex_cli_version", "codex_cell_host", "codex_cell_generations",
                    "codex_cell_host_uncertain",
                    "codex_command_sessions", "codex_sessions_at", "codex_sessions_incomplete"):
            state.pop(key, None)
    for row in delta.get("lines", ()):
        event = _codex_payload(row)
        event_type = event.get("type") if isinstance(event, dict) else None
        item = event.get("item") if isinstance(event, dict) else None
        if (event_type in {"item.started", "item.completed"}
                and isinstance(item, dict) and item.get("type") == "command_execution"):
            declared_sid = (row.get("thread_id") or row.get("session_id")
                            or event.get("thread_id") or event.get("session_id"))
            if isinstance(declared_sid, str) and declared_sid != session_id:
                continue
            item_id = item.get("id")
            if not isinstance(item_id, str) or not item_id:
                _mark_partial(state, "native-command-event-missing-item-id")
                continue
            stamp = _row_time(row) or _row_time(event)
            job_key = "item:" + item_id
            prior = state["jobs"].get(job_key, {})
            completed = event_type == "item.completed"
            command_display = _codex_shell_command_display(item.get("command"))
            output_seen = isinstance(item.get("aggregated_output"), str) and bool(
                item.get("aggregated_output"))
            exit_code = item.get("exit_code")
            job = dict(prior)
            job.update({
                "harness": "codex", "session_id": session_id, "attempt_id": attempt_id,
                "source_generation": str(delta.get("generation")),
                "source_locator": os.path.abspath(path), "native_id": job_key,
                "native_item_id": item_id,
                "native_record_kind": "codex.command_execution",
                "command": command_summary(item.get("command")) or prior.get("command"),
                "command_display": command_display or prior.get("command_display"),
                "command_display_source": (
                    "codex.native-shell-command.argv"
                    if command_display
                    else prior.get("command_display_source")),
                "command_source": "codex.command_execution.command" if item.get("command")
                else prior.get("command_source"),
                "command_reason": None if item.get("command") or prior.get("command")
                else "native-command-unavailable",
                "started_at": (prior.get("started_at") or stamp) if not completed
                else prior.get("started_at"),
                "start_source": prior.get("start_source") or (
                    "codex.item.started.timestamp" if not completed and stamp is not None else None),
                "native_event_at": stamp, "observed_at": stamp,
                "native_status": "completed" if completed else "running",
                "native_status_source": "codex.item.completed" if completed
                else "codex.item.started",
                "completed_at": stamp if completed else prior.get("completed_at"),
                "exit_code": exit_code if isinstance(exit_code, int)
                and not isinstance(exit_code, bool) else prior.get("exit_code"),
                "process_state": "unknown",
                "process_reason": "native-command-event-has-no-process-identity",
                "background_state": "unknown",
                "background_source": None,
                "background_reason": "native-command-event-does-not-expose-background-mode",
                "output_coverage": "sampled",
                "output_reason": "native-command-output-is-sampled" if output_seen
                else "native-output-not-present",
                "last_output_at": stamp if output_seen else prior.get("last_output_at"),
                "last_output_observed_at": stamp,
                "observation_state": delta.get("state"),
                "observation_reason": delta.get("reason"),
            })
            if _terminal_job(prior):
                for field in ("native_status", "native_status_source", "completed_at",
                              "exit_code", "process_state", "process_reason"):
                    if field in prior:
                        job[field] = prior[field]
                job.update(current_execution_state="terminal",
                           current_execution_reason="native-terminal-cache-prevents-resurrection")
            if job.get("current_generation_valid") is not False:
                job["current_generation_valid"] = True
            job.setdefault("current_execution_state", "unknown")
            job.setdefault("current_execution_source", "codex.command_execution")
            job.setdefault("current_execution_reason",
                           "app-server-command-record-does-not-confirm-background-execution")
            _store_task(state, job_key, job)
            if completed and exit_code == 0:
                unit = _systemd_run_timer_unit(item.get("command"))
                output = item.get("aggregated_output")
                if unit and isinstance(output, str) and _result_names_unit(output, unit):
                    _add_unit_owner(unit, "codex", session_id)
            continue
        if (event_type == "item_completed" and isinstance(item, dict)
                and item.get("type") == "CommandExecution"):
            if event.get("thread_id") in (None, session_id):
                _codex_cell_command(state, event, native_event=row.get("type") == "event_msg")
            continue
        payload = _codex_payload(row)
        if not isinstance(payload, dict):
            continue
        declared_sid = (row.get("thread_id") or row.get("session_id")
                        or payload.get("thread_id")) if isinstance(row, dict) else None
        if isinstance(declared_sid, str) and declared_sid != session_id:
            continue
        kind = payload.get("type")
        if row.get("type") == "session_meta" and payload.get("id") == session_id:
            state["codex_cli_version"] = payload.get("cli_version")
        if row.get("type") == "world_state":
            _codex_command_sessions(state, payload, _row_time(row))
            continue
        if row.get("type") == "event_msg" and kind in {"task_started", "task_complete", "turn_aborted"}:
            turn_id = payload.get("turn_id")
            if kind == "task_started":
                state["codex_turn_id"] = turn_id if isinstance(turn_id, str) and turn_id else None
            elif turn_id and turn_id == state.get("codex_turn_id"):
                if kind == "task_complete":
                    _codex_complete_turn_cells(state, row, turn_id)
                state.pop("codex_turn_id", None)
            continue
        call_id = payload.get("call_id") or payload.get("id")
        name = payload.get("name")
        stamp = _row_time(row) or _row_time(payload)
        if kind in {"custom_tool_call", "function_call"} and isinstance(call_id, str):
            args = _json_object(payload.get("input", payload.get("arguments")))
            if name in {"exec_command", "command_execution", "shell", "write_stdin",
                        "functions.exec", "functions.write_stdin", "exec", "wait"}:
                handle = args.get("session_id") if isinstance(args, dict) else None
                target = state["handles"].get(str(handle)) if handle is not None else None
                call = {
                    "call_id": call_id, "name": name, "args": args,
                    "started_at": stamp,
                    "handle": str(handle) if handle is not None else None,
                    "job_key": target,
                }
                if name == "wait" and isinstance(args, dict) and isinstance(args.get("cell_id"), str):
                    call["job_key"] = state["handles"].get("cell:" + args["cell_id"])
                if name == "exec" and kind == "custom_tool_call" and state.get("codex_turn_id"):
                    poll_handle = _codex_single_poll_handle(payload.get("input"))
                    session = state.get("codex_command_sessions", {}).get(poll_handle)
                    if (session is not None and session.exited_at is None
                            and stamp is not None and session.running_at <= stamp):
                        call["poll_session"] = (state["codex_turn_id"], session)
                _remember_call(state, call_id, call)
                if name in {"functions.exec", "functions.write_stdin"}:
                    _mark_partial(state, "outer-functions-exec-output-untrusted" if
                                  name == "functions.exec" else
                                  "outer-functions-write-stdin-output-untrusted")
        elif kind in {"custom_tool_call_output", "function_call_output"}:
            if not isinstance(call_id, str) or not call_id:
                _mark_partial(state, "native-call-result-missing-call-id")
                continue
            call = state["calls"].pop(call_id, None)
            if not isinstance(call, dict):
                if not state.get("coverage_reasons"):
                    _mark_partial(state, "native-call-result-without-retained-call")
                continue
            if call.get("name") in {"functions.exec", "functions.write_stdin"}:
                _mark_partial(state, "outer-functions-exec-output-untrusted" if
                              call.get("name") == "functions.exec" else
                              "outer-functions-write-stdin-output-untrusted")
                continue
            if call.get("name") in {"exec", "wait"}:
                _codex_cell_result(state, call, payload, row, stamp, {
                    "harness": "codex", "session_id": session_id, "attempt_id": attempt_id,
                    "source_generation": str(delta.get("generation")),
                    "source_locator": os.path.abspath(path),
                    "observation_state": delta.get("state"),
                    "observation_reason": delta.get("reason")})
                continue
            if call.get("name") not in {"exec_command", "write_stdin"}:
                _mark_partial(state, "codex-command-result-provenance-unavailable")
                continue
            raw_output = payload.get("output")
            objects = _codex_output_objects(raw_output)
            if not objects:
                _mark_partial(state, "codex-native-result-not-structured")
                continue
            args = call.get("args") if isinstance(call.get("args"), dict) else {}
            for detail in objects:
                exit_code = detail.get("exit_code")
                status_value = str(detail.get("status") or "").lower()
                terminal = ((isinstance(exit_code, int) and not isinstance(exit_code, bool))
                            or (call.get("name") not in {"functions.exec", "functions.write_stdin"}
                                and status_value in {"exited", "completed", "failed",
                                                     "cancelled", "canceled"}))
                handle_value = detail.get("session_id")
                # The installed tool envelope uses an integer exec session handle.
                # Never reinterpret a model thread id, cell id, or arbitrary string as it.
                handle = (str(handle_value) if isinstance(handle_value, int)
                          and not isinstance(handle_value, bool) else call.get("handle"))
                if handle is None and not terminal:
                    _mark_partial(state, "codex-native-result-lifecycle-unavailable")
                    continue
                job_key = ("handle:" + handle if handle is not None
                           else call.get("job_key") or "call:" + str(call_id))
                prior = state["jobs"].get(job_key, {})
                command = (args.get("cmd", args.get("command"))
                           if isinstance(args, dict) else None)
                if not command:
                    command = prior.get("command")
                returned_handle = (str(handle_value) if isinstance(handle_value, int)
                                   and not isinstance(handle_value, bool) else None)
                ongoing_status = status_value in {"", "running", "in_progress", "ongoing"}
                request_handle = args.get("session_id") if isinstance(args, dict) else None
                continuation_matches = bool(
                    returned_handle and not terminal and ongoing_status
                    and (call.get("name") == "exec_command"
                         or (call.get("name") == "write_stdin"
                             and isinstance(request_handle, int)
                             and not isinstance(request_handle, bool)
                             and str(request_handle) == returned_handle
                             and call.get("handle") == returned_handle)))
                background_state = "confirmed" if continuation_matches else (
                    "confirmed" if prior.get("background_state") == "confirmed" else "unknown")
                background_source = (
                    "codex.exec_command.native-continuation-handle"
                    if continuation_matches and call.get("name") == "exec_command"
                    else "codex.write_stdin.native-continuation-handle"
                    if continuation_matches and call.get("name") == "write_stdin"
                    else prior.get("background_source"))
                background_reason = (None if background_state == "confirmed" else
                                    "native-result-has-no-exact-ongoing-continuation-handle")
                command_display = _codex_shell_command_display(command) or prior.get(
                    "command_display")
                nested_output = detail.get("output")
                output_seen = isinstance(nested_output, str) and bool(nested_output)
                if not objects or detail == {}:
                    if call.get("name") != "write_stdin":
                        output_seen = False
                started = prior.get("started_at") or call.get("started_at")
                job = dict(prior)
                job.update({
                    "harness": "codex", "session_id": session_id, "attempt_id": attempt_id,
                    "source_generation": str(delta.get("generation")),
                    "source_locator": os.path.abspath(path), "native_id": job_key,
                    "native_record_kind": prior.get("native_record_kind") or
                    "codex." + str(call.get("name") or "command-result"),
                    "native_call_id": call_id, "continuation_handle": handle,
                    "command": command_summary(command),
                    "command_display": command_display,
                    "command_display_source": (
                        "codex.native-shell-command.argv" if command_display
                        and _codex_shell_command_display(command) else
                        prior.get("command_display_source")),
                    "command_source": prior.get("command_source") or (
                        ("exec_command.arguments.cmd" if args.get("cmd") is not None
                         else "exec_command.arguments.command") if command else None),
                    "command_reason": None if command else "nested-command-unavailable",
                    "started_at": started, "start_source": "native-call.timestamp",
                    "native_event_at": stamp, "observed_at": stamp,
                    "native_status": "completed" if terminal else "running" if handle is not None else "unknown",
                    "native_status_source": "codex." + str(call.get("name")) + ".structured-result",
                    "background_state": background_state,
                    "background_source": background_source,
                    "background_reason": background_reason,
                    "completed_at": stamp if terminal else prior.get("completed_at"),
                    "exit_code": exit_code if isinstance(exit_code, int) and not isinstance(exit_code, bool)
                    else prior.get("exit_code"),
                    "process_state": "unknown", "process_reason": "codex-handle-is-not-a-pid",
                    "output_coverage": "sampled", "output_reason": "poll-response-is-sampled",
                    "last_output_at": stamp if output_seen else prior.get("last_output_at"),
                    "last_output_observed_at": stamp,
                    "observation_state": delta.get("state"),
                    "observation_reason": delta.get("reason"),
                })
                if job.get("current_generation_valid") is not False:
                    job["current_generation_valid"] = True
                event_time_row = row if _row_time(row) is not None else payload
                if _terminal_job(prior):
                    for field in ("native_status", "native_status_source", "completed_at",
                                  "exit_code", "process_state", "process_reason"):
                        if field in prior:
                            job[field] = prior[field]
                    job.update(current_execution_state="terminal",
                               current_execution_source=prior.get("current_execution_source"),
                               current_execution_reason="native-terminal-cache-prevents-resurrection",
                               current_execution_at=None)
                elif terminal:
                    _set_current_event(job, row=event_time_row,
                                       source=job["native_status_source"],
                                       terminal=True)
                elif continuation_matches:
                    _set_current_event(job, row=event_time_row, source=background_source)
                elif job.get("current_execution_state") not in {"running", "terminal"}:
                    job.update(current_execution_state="unknown",
                               current_execution_source=background_source,
                               current_execution_reason=(
                                   "native-result-has-no-exact-ongoing-continuation"))
                _store_task(state, job_key, job)
                if handle is not None:
                    state["handles"][handle] = job_key
    result = []
    collection_at = valid_epoch(now) if now is not None else None
    collection_at = time.time() if collection_at is None else collection_at
    for item in list(state.get("retired_jobs", ())) + list(state["jobs"].values()):
        current = dict(item)
        current.pop("_cell_poll", None)
        current.pop("_cell_host_generation", None)
        current["observed_at"] = collection_at
        if state.get("overflow"):
            current["observation_state"] = "partial"
            current["observation_reason"] = "task-retention-limit"
        if state.get("coverage_reasons"):
            current["observation_state"] = "partial"
            current["observation_reason"] = next(iter(state["coverage_reasons"]))
        if delta.get("state") != "observed":
            current["observation_state"] = delta.get("state")
            current["observation_reason"] = delta.get("reason")
        normalized = normalize_job(current, now=now)
        if normalized is not None:
            result.append(normalized)
    return result


def normalize_job(job, *, now=None):
    """Sanitize a native projection and compute time/output advisory fields."""
    if not isinstance(job, dict):
        return None
    now = time.time() if now is None else valid_epoch(now)
    if now is None:
        return None
    result = dict(job)
    result["command"] = command_summary(result.get("command"))
    result["command_display"] = command_summary(result.get("command_display"))
    result["description"] = command_summary(result.get("description"))
    record_kind = result.get("native_record_kind")
    result["native_record_kind"] = (record_kind if isinstance(record_kind, str)
                                    and record_kind else None)
    background_source = result.get("background_source")
    if (result.get("background_state") == "confirmed"
            and isinstance(background_source, str) and background_source):
        result["background_state"] = "confirmed"
        result["background_reason"] = None
    else:
        result["background_state"] = "unknown"
        result["background_source"] = None
        reason = result.get("background_reason")
        result["background_reason"] = (reason if isinstance(reason, str) and reason
                                       else "native-background-evidence-unavailable")
    result["started_at"] = valid_epoch(result.get("started_at"))
    observed_at = valid_epoch(result.get("observed_at"))
    result["observed_at"] = observed_at if observed_at is not None else now
    result["observation_time_state"] = (
        "future" if observed_at is not None and observed_at > now
        else "valid" if observed_at is not None else "collection-time")
    result["observation_time_reason"] = (
        "future-observation-time" if observed_at is not None and observed_at > now
        else "missing-or-invalid-observation-time" if observed_at is None else None)
    raw_event_at = result.get("native_event_at")
    native_event_at = valid_epoch(raw_event_at)
    result["native_event_at"] = native_event_at
    result["native_event_time_state"] = (
        "missing" if raw_event_at is None else
        "invalid" if native_event_at is None else
        "future" if native_event_at > now else "valid")
    result["native_event_time_reason"] = (
        "native-event-time-missing" if raw_event_at is None else
        "native-event-time-invalid" if native_event_at is None else
        "native-event-time-future" if native_event_at > now else None)
    generation_valid = result.get("current_generation_valid")
    if not isinstance(generation_valid, bool):
        generation_valid = None
    result["current_generation_valid"] = generation_valid
    execution_state = result.get("current_execution_state")
    execution_source = result.get("current_execution_source")
    raw_execution_at = result.get("current_execution_at")
    execution_at = valid_epoch(raw_execution_at)
    result["current_execution_at"] = execution_at
    if generation_valid is False:
        result.update(current_execution_state="unknown",
                      current_execution_reason="source-generation-retired")
    elif execution_state == "running":
        if not isinstance(execution_source, str) or not execution_source:
            result.update(current_execution_state="unknown",
                          current_execution_reason="current-evidence-source-missing")
        elif execution_at is None:
            result.update(current_execution_state="unknown",
                          current_execution_reason=("current-evidence-time-missing"
                              if raw_execution_at is None else "current-evidence-time-invalid"))
        elif execution_at > now:
            result.update(current_execution_state="unknown",
                          current_execution_reason="current-evidence-time-future")
        elif now - execution_at > CURRENT_SHELL_EVIDENCE_MAX_AGE_S:
            result.update(current_execution_state="unknown",
                          current_execution_reason="current-execution-evidence-stale")
        else:
            result.update(current_execution_state="running", current_execution_reason=None)
    elif execution_state == "terminal":
        result.update(current_execution_state="terminal",
                      current_execution_reason=(result.get("current_execution_reason")
                                                or "native-terminal-event"))
    else:
        result["current_execution_state"] = "unknown"
        reason = result.get("current_execution_reason")
        result["current_execution_reason"] = (
            reason if isinstance(reason, str) and reason else "current-execution-evidence-unavailable")
    raw_completed_at = result.get("completed_at")
    completed_at = valid_epoch(raw_completed_at)
    started = result["started_at"]
    result["completed_at"] = completed_at
    if raw_completed_at is None:
        previous_state = result.get("completion_time_state")
        previous_reason = result.get("completion_time_reason")
        if (previous_state in {"invalid", "future", "missing"}
                and isinstance(previous_reason, str) and previous_reason):
            completion_state, completion_reason = previous_state, previous_reason
        else:
            completion_state, completion_reason = "missing", "missing-completion-time"
    elif completed_at is None:
        completion_state, completion_reason = "invalid", "invalid-completion-time"
    elif completed_at > now:
        completion_state, completion_reason = "future", "future-completion-time"
    elif started is not None and completed_at < started:
        completion_state, completion_reason = "invalid", "completion-before-start"
    else:
        completion_state, completion_reason = "valid", None
    result["completion_time_state"] = completion_state
    result["completion_time_reason"] = completion_reason
    if result.get("exit_code") is not None and (
            not isinstance(result["exit_code"], int) or isinstance(result["exit_code"], bool)):
        result["exit_code"] = None
        result["exit_code_reason"] = "invalid-exit-code"
    reason = result.get("observation_reason")
    if started is None:
        result["time_state"] = "start-unavailable"
        result["time_reason"] = reason or "missing-or-invalid-start"
    elif started > now:
        result["time_state"] = "invalid"
        result["time_reason"] = "future-start"
    else:
        result["time_state"] = "valid"
        result["time_reason"] = None

    status = str(result.get("native_status") or "unknown").lower()
    terminal = status in {"completed", "complete", "exited", "failed", "error",
                          "cancelled", "canceled", "stopped", "timed_out", "timeout"}
    if completion_state == "valid" or terminal or result.get("exit_code") is not None:
        result["lifecycle_state"] = "completed"
    elif status in {"running", "in_progress", "ongoing", "background"}:
        result["lifecycle_state"] = "running"
    else:
        result["lifecycle_state"] = "unknown"
    if result["lifecycle_state"] == "completed":
        result["elapsed_s"] = (max(0, int(completed_at - started))
                               if completion_state == "valid" and started is not None
                               and started <= completed_at else None)
    else:
        result["elapsed_s"] = (max(0, int(now - started))
                               if started is not None and started <= now else None)

    output_path = result.get("output_path")
    output_reason = result.get("output_reason")
    if isinstance(output_path, str) and output_path:
        try:
            st = os.stat(output_path)
            if not stat.S_ISREG(st.st_mode):
                raise OSError("not-regular-file")
            output_id = _job_key(result) + (output_path,)
            sequence = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
            previous = _OUTPUTS.get(output_id)
            continuous = bool(previous and previous[0][:2] == sequence[:2]
                              and st.st_size >= previous[0][2])
            changed = not previous or previous[0] != sequence
            observed = now
            mtime = valid_epoch(st.st_mtime)
            previous_time_valid = bool(previous and len(previous) > 4 and previous[4])
            previous_mtime = previous[5] if previous and len(previous) > 5 else None
            clock_went_back = bool(previous and len(previous) > 3 and observed < previous[3])
            mtime_went_back = bool(previous_time_valid and previous_mtime is not None
                                   and mtime is not None and mtime < previous_mtime)
            if clock_went_back:
                output_time_state, output_time_reason = "invalid", "observer-clock-went-backwards"
            elif mtime_went_back:
                output_time_state, output_time_reason = "invalid", "output-mtime-went-backwards"
            elif mtime is None:
                output_time_state, output_time_reason = "invalid", "invalid-output-mtime"
            elif mtime > now:
                output_time_state, output_time_reason = "future", "future-output-mtime"
            else:
                output_time_state, output_time_reason = "valid", None
            valid_output_time = output_time_state == "valid"
            last_output = mtime if valid_output_time and st.st_size > 0 else None
            reset_quiet_window = (not valid_output_time or not previous_time_valid
                                  or not previous or previous[0][:2] != sequence[:2]
                                  or st.st_size < previous[0][2])
            if reset_quiet_window:
                quiet_since = max(started or observed, observed)
            else:
                quiet_since = previous[2] if previous and continuous else observed
            # The end of the file is read again only when its size changed (one read of 4 KiB at most).
            tail = (previous[6] if previous and len(previous) > 6 and previous[0][:3] == sequence[:3]
                    else _output_tail(output_path, st.st_size))
            _bounded(_OUTPUTS, output_id,
                     (sequence, last_output, quiet_since, observed, valid_output_time, mtime, tail),
                     _JSONL_LIMIT * 8)
            result.update(output_coverage="continuous-file" if continuous else "sampled",
                          output_state="observed", output_size=st.st_size, output_tail=list(tail),
                          output_identity={"device": st.st_dev, "inode": st.st_ino},
                          last_output_at=last_output,
                          last_output_observed_at=observed,
                          quiet_since=quiet_since,
                          output_time_state=output_time_state,
                          output_time_reason=output_time_reason,
                          output_reason=None)
        except OSError as exc:
            result.update(output_coverage="unavailable", output_state="unavailable",
                          output_reason=type(exc).__name__, last_output_observed_at=now)
    else:
        result.update(output_coverage=result.get("output_coverage") or "unavailable",
                      output_state="unavailable",
                      output_reason=output_reason or "native-output-source-unavailable",
                      last_output_observed_at=now)
    process_state = result.get("process_state")
    if process_state not in {"alive", "dead", "unknown"}:
        result["process_state"] = "unknown"
        result["process_reason"] = "process-state-invalid"
    last_output = valid_epoch(result.get("last_output_at"))
    quiet_since = valid_epoch(result.get("quiet_since"))
    output_age = now - last_output if last_output is not None else None
    observation_age = now - quiet_since if quiet_since is not None else None
    quiet_age = (min(output_age, observation_age) if output_age is not None
                 and observation_age is not None else observation_age)
    result["quiet_suspected"] = bool(
        result["lifecycle_state"] != "completed"
        and result.get("output_coverage") == "continuous-file"
        and result.get("output_time_state") == "valid"
        and result.get("output_size", 0) > 0 and last_output is not None
        and (result.get("process_state") == "alive"
             or result.get("lifecycle_state") == "running")
        and quiet_age is not None and quiet_age >= 600
        and quiet_since is not None and quiet_since <= now)
    result.setdefault("process_state", "unknown")
    result.setdefault("process_reason", "native-handle-is-not-a-pid")
    result["elapsed_s"] = result.get("elapsed_s")
    return result


_TERMINAL_ESCAPE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b\r\n]*(?:\x07|\x1b\\)?|[@-Z\\-_])")
OUTPUT_TAIL_BYTES, OUTPUT_TAIL_LINES = 4096, 3


def _output_tail(path, size):
    """The output's last lines (after ``\\n`` or ``\\r``), cleaned and redacted as a command is."""
    try:   # (a path that turned into a FIFO after its stat neither blocks the open nor is read)
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0))
    except OSError:
        return ()
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return ()
        os.lseek(fd, max(0, size - OUTPUT_TAIL_BYTES), os.SEEK_SET)
        data = os.read(fd, OUTPUT_TAIL_BYTES)
    except OSError:
        return ()
    finally:
        os.close(fd)
    lines = re.split(r"[\r\n]", _TERMINAL_ESCAPE.sub("", data.decode("utf-8", "replace")))
    if size > OUTPUT_TAIL_BYTES:
        del lines[0]                             # a cut first line is not a line
    tail = []
    for line in reversed(lines):   # the last non-empty lines first: only they are cleaned (12-08, review of #2211)
        if not line or not line.strip():
            continue
        cleaned = command_summary(line)
        if not cleaned:
            continue
        tail.append("[redacted]" if _SECRET_LINE.search(cleaned) else cleaned)
        if len(tail) == OUTPUT_TAIL_LINES:
            break
    tail.reverse()
    return tuple(tail)


def _observe_proc_value(pid, kind):
    """Read one process identity fact without collapsing absence and access failure."""
    try:
        root = "/proc/self" if pid == "self" else f"/proc/{int(pid)}"
        if kind == "start":
            with open(root + "/stat", encoding="ascii") as stream:
                raw = stream.read()
            tail = raw[raw.rfind(")") + 2:].split()
            if len(tail) <= 19:
                return ProcObservation("unavailable", reason="malformed-proc-stat")
            value = tail[19]
        elif kind == "pid_namespace":
            value = os.readlink(root + "/ns/pid")
        elif kind == "mount_namespace":
            value = os.readlink(root + "/ns/mnt")
        else:
            return ProcObservation("unavailable", reason="unsupported-proc-identity-kind")
        return ProcObservation("observed", str(value))
    except OSError as exc:
        state = "missing" if exc.errno in {errno.ENOENT, errno.ESRCH} else "unavailable"
        return ProcObservation(state, reason=type(exc).__name__)
    except (TypeError, ValueError, IndexError):
        return ProcObservation("unavailable", reason="invalid-proc-identity")


def _observer_context():
    self_start = _observe_proc_value("self", "start")
    pid_ns = _observe_proc_value("self", "pid_namespace")
    mount_ns = _observe_proc_value("self", "mount_namespace")
    if any(value.state != "observed" for value in (self_start, pid_ns, mount_ns)):
        failed = next(value for value in (self_start, pid_ns, mount_ns)
                      if value.state != "observed")
        return ProcObservation("unavailable", reason=failed.reason
                               or "observer-identity-unavailable")
    return ProcObservation("observed", (os.getpid(), self_start.value,
                                        pid_ns.value, mount_ns.value))


def _pid_namespace(pid):
    observation = _observe_proc_value(pid, "pid_namespace")
    return observation.value if observation.state == "observed" else None


def _proc_start(pid):
    observation = _observe_proc_value(pid, "start")
    return observation.value if observation.state == "observed" else None


def _fd_is_writer(pid, output_path):
    try:
        target = os.stat(output_path)
        for fd in os.listdir(f"/proc/{int(pid)}/fd"):
            try:
                opened = os.stat(f"/proc/{int(pid)}/fd/{fd}")
                if (opened.st_dev, opened.st_ino) != (target.st_dev, target.st_ino):
                    continue
                with open(f"/proc/{int(pid)}/fdinfo/{fd}", encoding="ascii") as stream:
                    info = stream.read()
                flags_line = next((line for line in info.splitlines() if line.startswith("flags:")), None)
                flags = int(flags_line.split()[1], 8) if flags_line else 0
                if flags & os.O_ACCMODE in (os.O_WRONLY, os.O_RDWR):
                    return True
            except (OSError, ValueError, IndexError):
                continue
    except (OSError, TypeError, ValueError):
        return False
    return False


def correlate_output_writers(job, candidates, *, namespace=None, root_pid=None):
    """Bind a job only to a writable FD on an exact, identity-checked descendant.

    The candidate itself is preferred, but a verified ancestor in its chain
    (root excluded) that holds the writable FD also counts: a wrapping shell
    (``zsh -c 'cmd > out'``) keeps the session's output file on its own stdout
    while the inner command's stdout is redirected elsewhere, so the leaf
    candidate never holds it. Every ancestor tested here passed the same
    start-time and namespace checks as the candidate above. Matches are
    folded before counting: one (pid, start) reached through several
    candidates is a single writer, and any leaf holding the file itself
    outranks ancestor matches (also across candidates, so a pipeline stage
    that never holds the file cannot re-count the wrapper above the stage
    that does); ancestor matches count only when no leaf holds it.
    """
    path = job.get("output_path") if isinstance(job, dict) else None
    if not isinstance(path, str) or not path:
        return {"process_state": "unknown", "process_reason": "no-exact-output-writer-locator"}
    if isinstance(namespace, ProcObservation):
        if namespace.state != "observed":
            return {"process_state": "unknown",
                    "process_reason": "parent-pid-namespace-unavailable:" +
                    str(namespace.reason)}
        namespace = namespace.value
    if not isinstance(namespace, str) or not namespace:
        return {"process_state": "unknown", "process_reason": "parent-pid-namespace-unavailable"}
    leaf_writers = {}
    ancestor_writers = {}
    observation_gaps = []

    def writer_identity(candidate, chain_pid, chain_start, namespace_value):
        return {"pid": chain_pid, "start": chain_start,
                "namespace": namespace_value,
                "observer_context": _observer_context().value,
                "ancestry": candidate.get("ancestry")}
    for candidate in candidates or ():
        if not isinstance(candidate, dict) or candidate.get("ownership_verified") is not True:
            continue
        ancestry = candidate.get("ancestry") if isinstance(candidate.get("ancestry"), list) else []
        if (not ancestry or not all(isinstance(item, dict) for item in ancestry)
                or ancestry[0].get("pid") != root_pid
                or ancestry[-1].get("pid") != candidate.get("pid")
                or candidate.get("root_pid") != root_pid):
            continue
        pid, start = candidate.get("pid"), candidate.get("proc_start")
        current_start = _observe_proc_value(pid, "start") if pid else ProcObservation(
            "unavailable", reason="candidate-pid-unavailable")
        current_namespace = _observe_proc_value(pid, "pid_namespace") if pid else ProcObservation(
            "unavailable", reason="candidate-pid-unavailable")
        if not pid or not start:
            continue
        if current_start.state != "observed":
            observation_gaps.append("candidate-start-" + current_start.state + ":" +
                                    str(current_start.reason))
            continue
        if current_start.value != str(start):
            observation_gaps.append("candidate-generation-mismatch")
            continue
        if current_namespace.state != "observed":
            observation_gaps.append("candidate-namespace-" + current_namespace.state + ":" +
                                    str(current_namespace.reason))
            continue
        ancestry_namespaces = [_observe_proc_value(item.get("pid"), "pid_namespace")
                               for item in ancestry
                               if isinstance(item, dict) and item.get("pid")]
        if any(value.state != "observed" for value in ancestry_namespaces):
            failed = next(value for value in ancestry_namespaces if value.state != "observed")
            observation_gaps.append("ancestry-namespace-" + failed.state + ":" +
                                    str(failed.reason))
            continue
        if current_namespace.value != namespace or any(
                value.value != namespace for value in ancestry_namespaces):
            observation_gaps.append("candidate-namespace-mismatch")
            continue
        # Chain deepest-first: the candidate, then its verified ancestors
        # (excluding the session root at ancestry[0]). A wrapping shell can
        # be the only process holding the output file writable.
        chain = [(pid, str(start))]
        for item in reversed(ancestry[1:-1]):
            anc_pid = item.get("pid") if isinstance(item, dict) else None
            anc_start = item.get("start") if isinstance(item, dict) else None
            if not anc_pid or not anc_start:
                observation_gaps.append("ancestry-start-unavailable")
                continue
            anc_observation = _observe_proc_value(anc_pid, "start")
            if anc_observation.state != "observed":
                observation_gaps.append("ancestry-start-" + anc_observation.state + ":" +
                                        str(anc_observation.reason))
                continue
            if anc_observation.value != str(anc_start):
                observation_gaps.append("ancestry-generation-mismatch")
                continue
            chain.append((anc_pid, anc_observation.value))
        # Fold matches per tier instead of per candidate: the same
        # (pid, start) reached through several candidates is one writer,
        # and a leaf holding the file itself (chain[0], deepest first)
        # outranks ancestor matches found through any candidate.
        leaf_pid, leaf_start = chain[0]
        if _fd_is_writer(leaf_pid, path):
            leaf_writers.setdefault(
                (leaf_pid, leaf_start),
                writer_identity(candidate, leaf_pid, leaf_start,
                                current_namespace.value))
            continue
        for chain_pid, chain_start in chain[1:]:
            if _fd_is_writer(chain_pid, path):
                ancestor_writers.setdefault(
                    (chain_pid, chain_start),
                    writer_identity(candidate, chain_pid, chain_start,
                                    current_namespace.value))
                break
    # Ancestor matches count only when no leaf holds the file; distinct
    # leaves that each hold it still count separately, below.
    matched = list(leaf_writers.values()) or list(ancestor_writers.values())
    if len(matched) == 1:
        identity = matched[0]
        _bounded(_VERIFIED_PROCESSES, _job_key(job), identity, _JSONL_LIMIT * 8)
        return {"process_state": "alive", "process_reason": "exact-descendant-writable-output-fd",
                "process_identity": identity}
    if len(matched) > 1:
        return {"process_state": "unknown", "process_reason": "multiple-output-writers"}
    previous = _VERIFIED_PROCESSES.get(_job_key(job))
    if previous:
        observer = _observer_context()
        saved_observer = previous.get("observer_context")
        if observer.state != "observed":
            return {"process_state": "unknown",
                    "process_reason": "observer-identity-unavailable:" + str(observer.reason),
                    "process_identity": previous}
        if not saved_observer or observer.value != tuple(saved_observer):
            return {"process_state": "unknown", "process_reason": "observer-context-changed",
                    "process_identity": previous}
        current_start = _observe_proc_value(previous.get("pid"), "start")
        if current_start.state == "missing":
            return {"process_state": "dead", "process_reason": "verified-process-disappeared",
                    "process_identity": previous}
        if current_start.state != "observed":
            return {"process_state": "unknown",
                    "process_reason": "verified-process-start-unavailable:" +
                    str(current_start.reason), "process_identity": previous}
        if current_start.value != str(previous.get("start")):
            return {"process_state": "dead",
                    "process_reason": "verified-process-generation-replaced",
                    "process_identity": previous}
        current_namespace = _observe_proc_value(previous.get("pid"), "pid_namespace")
        if current_namespace.state != "observed":
            return {"process_state": "unknown",
                    "process_reason": "verified-process-namespace-unavailable:" +
                    str(current_namespace.reason), "process_identity": previous}
        if current_namespace.value != previous.get("namespace"):
            return {"process_state": "unknown", "process_reason": "verified-process-namespace-changed",
                    "process_identity": previous}
        if observation_gaps:
            return {"process_state": "unknown",
                    "process_reason": "proc-identity-unavailable:" + observation_gaps[0],
                    "process_identity": previous}
    if observation_gaps:
        return {"process_state": "unknown",
                "process_reason": "proc-identity-unavailable:" + observation_gaps[0]}
    return {"process_state": "unknown", "process_reason": "exact-writer-not-observed"}


def observe_jobs(jobs, *, now=None, parent_pid=None, parent_start=None, attempt_id=None,
                 tree=None, kids=None):
    """Normalize jobs and add only targeted exact output-writer process evidence."""
    jobs = list(jobs or ())
    now = valid_epoch(now) if now is not None else None
    now = time.time() if now is None else now
    normalized = []
    for raw in jobs:
        item = normalize_job(raw, now=now)
        if item is not None:
            if item.get("lifecycle_state") != "completed":
                # A prior alive sample is not current evidence. Each collection
                # must repeat the exact writer correlation before keeping it.
                item["process_state"] = "unknown"
                item["process_reason"] = "process-not-observed-this-collection"
                if item.get("current_execution_source") == (
                        "process.exact-descendant-writable-output-fd"):
                    item.update(current_execution_state="unknown",
                                current_execution_reason="exact-writer-not-observed-this-collection")
            normalized.append(item)
    visible = display_shell_jobs(normalized, now=now)
    candidates = []
    needs_candidates = any(
        job.get("output_path") and job.get("lifecycle_state") != "completed"
        and job.get("process_state") != "dead" for job in visible)
    parent_namespace = ProcObservation("unavailable", reason="parent-identity-not-observed")
    if needs_candidates and parent_pid and parent_start and tree is not None and kids is not None:
        try:
            parent_namespace = _observe_proc_value(parent_pid, "pid_namespace")
            from . import procscan
            candidates = procscan.exec_children(
                parent_pid, tree=tree, kids=kids, min_age=0, expected_start=parent_start,
                attempt_id=attempt_id)
        except Exception as exc:
            candidates = []
            parent_namespace = ProcObservation("unavailable", reason=type(exc).__name__)
    for item in visible:
        if item.get("current_generation_valid") is False:
            item.update(process_state="unknown",
                        process_reason="source-generation-retired")
        elif (item.get("output_path") and item.get("lifecycle_state") != "completed"
                and item.get("process_state") != "dead"):
            process_evidence = correlate_output_writers(
                item, candidates, namespace=parent_namespace, root_pid=parent_pid)
            item.update(process_evidence)
            if (process_evidence.get("process_state") == "alive"
                    and process_evidence.get("process_reason") ==
                    "exact-descendant-writable-output-fd"):
                item.update(current_execution_state="running",
                            current_execution_source="process.exact-descendant-writable-output-fd",
                            current_execution_reason=None,
                            current_execution_at=now)
    return visible


def shell_job_strip_label(job):
    """Compact, safe display text shared by interactive and dispatch rows."""
    command = job.get("command_display") or job.get("command") or "command unavailable"
    status = ("exit %s" % job["exit_code"] if job.get("exit_code") is not None
              else "complete" if job.get("lifecycle_state") == "completed"
              else "alive" if job.get("process_state") == "alive"
              else "process dead" if job.get("process_state") == "dead"
              else "live ?")
    background = ("confirmed" if job.get("background_state") == "confirmed" else "unknown")
    parts = [command, "background " + background]
    started = valid_epoch(job.get("started_at"))
    if started is not None:
        try:
            parts.append("start " + time.strftime("%H:%M", time.localtime(started)))
        except (OverflowError, OSError, ValueError):
            parts.append("start ?")
    else:
        parts.append("start ?")
    elapsed = job.get("elapsed_s")
    if isinstance(elapsed, int) and not isinstance(elapsed, bool):
        parts.append("%ds" % elapsed if elapsed < 60 else "%dm" % (elapsed // 60))
    parts.append(status)
    if job.get("quiet_suspected") and job.get("lifecycle_state") != "completed":
        parts.append("quiet ≥10m?")
    elif job.get("output_coverage") == "sampled":
        parts.append("output sampled")
    elif job.get("output_coverage") == "unavailable":
        parts.append("output ?")
    elif job.get("last_output_at") is not None:
        parts.append("output sampled" if job.get("output_coverage") == "sampled"
                     else "output observed")
    return " · ".join(parts)


PANEL_SHELL_ROWS = 12
_FAILED = {"failed", "error", "stopped", "cancelled", "canceled", "timed_out", "timeout"}
# 12-09: the kind of a SHELL box row, from the job's own fields (the panel words it): a Claude Bash confirmed in the
# background, else plain Bash; Codex's native call that began the job; OpenCode's `!` shell, its foreground shell
# tool, or its background tool.
_PANEL_KINDS = {("codex", "codex.exec_command"): "exec_command", ("codex", "codex.write_stdin"): "write_stdin",
                ("codex", "codex.exec-cell"): "exec", ("codex", "codex.command_execution"): "shell",
                ("opencode", "session-message-shell"): "shell", ("opencode", "assistant-shell-tool-part"): "background",
                ("opencode", "assistant-shell-tool-part-foreground"): "shell"}


def panel_shell_kind(job):
    """The row's kind token (``background``, ``bash``, ``exec_command``, ``write_stdin``, ``exec``, ``shell``), or None where the
    job's fields do not tell it."""
    if job.get("harness") == "claude":
        return "background" if job.get("background_state") == "confirmed" else "bash"
    return _PANEL_KINDS.get((job.get("harness"), job.get("native_record_kind")))


def panel_shell_rows(jobs, *, now=None):
    """The rows of the shell panel's SHELL box: what runs first (newest first), then the unknown, then
    what ended within Fleet's 15 minutes, newest first. Values only; the panel words and draws them."""
    def printable(value):
        return "".join(c if c.isprintable() else " " for c in value)[:320] if isinstance(value, str) and value else None

    now, rows = time.time() if now is None else now, []
    for job in display_shell_jobs([job for job in jobs or () if isinstance(job, dict)], now=now):
        state = ("done" if job.get("lifecycle_state") == "completed" else
                 "running" if job.get("current_generation_valid") is not False
                 and "running" in (job.get("current_execution_state"), job.get("lifecycle_state")) else "unknown")
        seen = [valid_epoch(job.get(name)) for name in ("started_at", "native_event_at", "current_execution_at", "last_output_at")]
        if state == "unknown" and now - max(filter(None, seen), default=0) > DONE_AFTERGLOW_MIN * 60:
            continue   # an unknown one leaves Fleet's 15 minutes after its last evidence
        code, elapsed = job.get("exit_code"), job.get("elapsed_s")
        whole = lambda x: x if isinstance(x, int) and not isinstance(x, bool) else None
        rows.append({"state": state, "exit": whole(code), "failed": str(job.get("native_status") or "").lower() in _FAILED,
                     "description": printable(job.get("description")),
                     "command": printable(job.get("command_display") or job.get("command")),
                     "kind": panel_shell_kind(job),
                     "cell": printable(job.get("cell_id")), "output": printable(job.get("output_path")),
                     "started_at": valid_epoch(job.get("started_at")), "completed_at": valid_epoch(job.get("completed_at")),
                     "elapsed_s": whole(elapsed) if state == "done" else None,
                     "tail": [line for line in map(printable, job.get("output_tail") or ()) if line][-OUTPUT_TAIL_LINES:]})
    rank = {"running": 0, "unknown": 1, "done": 2}
    rows.sort(key=lambda row: (rank[row["state"]], -(row["completed_at"] or row["started_at"] or 0)))
    return rows[:PANEL_SHELL_ROWS]
