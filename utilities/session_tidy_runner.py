#!/usr/bin/env python3
"""session-tidy runner: queue, detached supervisor, registered memory worker, closed apply.

``session_tidy.py enqueue`` calls :func:`enqueue_item`, which writes a queue entry
and starts this file as a detached process (own session, no stdio), then returns at
once.  The detached runner:

1. waits for the server-wide ``runner.lock`` (queueing behind a running tidy, never
   refusing; after 30 minutes it leaves its entry ``queued`` and exits — the next
   scheduled tidy picks the entry up),
2. for every unfinished entry, oldest first: builds ``input_v1.json``, starts one
   *registered* headless worker through the adapter's checked dispatch wrapper,
   waits for its process to end (checked exact-identity state) and then for its output
   file, validates ``actions.json``, runs ``mem tidy-apply``, advances the watermarks and leaves one
   result line for the seat,
3. on any failure leaves the card and the watermarks as they were and leaves one
   failure line.  When the applier wrote, or may have written, part of the batch (its
   undo journal has finished or unconfirmed steps, or cannot be read) the line says so
   and carries ``mem tidy-undo <batch>`` instead of claiming the memory is untouched.  There is no operator step: the next
   scheduled tidy simply sees the same unprocessed conversation again (source keys and
   the duplicate check keep the writes that already landed from being made twice).

State (all under ``session_tidy.state_root()``): ``queue/<id>.json`` (+ ``<id>.pid``),
``runs/<batch>/{input_v1.json,actions.json,runner.log,undo.json,result.json}``,
``runner.lock``.

The worker's own files are the one exception: its sandbox allows the artifact root the
checked wrapper launches it with, not the state folder, so ``input_v1.json`` (a copy of the
exact bytes in ``runs/<batch>``), ``prompt.md`` and the one ``actions.json`` it writes live in
``<artifact root>/.runtime/session-tidy/<batch>/``.  The runner reads that file back (no symlink,
size-capped), validates it, copies the checked result into ``runs/<batch>`` for ``mem tidy-apply``,
and removes the conversation copy when the batch ends (the rest goes with the finished entry).
The worker is registered under the session's own git worktree; a session outside any git project
(``$HOME`` under a managed release, whose root is immutable and not a checkout) is registered under
the seat's home worktree, ``${XDG_DATA_HOME:-~/.local/share}/hearting/home-worktree``, made once
(:func:`home_worktree`); its artifact root is that folder's ``.agent_reports``.

Reading is tail first (``tidy_transcripts.read_pending``): the newest unread range's last whole
rows are the worker's input; only a successful apply removes that range from the unread ones, so a
long record's older front stays pending and a short result line says "일부만 읽음(범위)".  A finished
batch also refreshes the seat card's "참고할 기억" list (``session_tidy.update_memory_refs``).

Test hooks are honoured only inside a test root: ``HEARTING_TIDY_TEST_ROOT`` must
contain the state folder, and an injected executable must live under it.  They are
``HEARTING_TIDY_WORKER_CMD`` / ``HEARTING_TIDY_STATE_CMD`` / ``HEARTING_TIDY_PEER_STEWARD``
(replace the checked commands), ``HEARTING_TIDY_SLUG`` and the timing knobs in :data:`TUNABLES`.
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import dataclasses
import datetime
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
from typing import Optional

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import session_tidy as st  # noqa: E402
import tidy_decisions as td  # noqa: E402
try:  # ends a detached child with the test that started it; no-op outside tests
    from detached_lifetime import bind as end_with_test  # noqa: E402
except ImportError:  # a partial tree without it (e.g. a fixture release): no record
    def end_with_test(child):
        return child

SCHEMA = 1
UNIT = "ops/session-tidy-memory"
CAPABILITY = "session-tidy"
MODEL_PROFILE = "balanced-deep"
MODEL_ROLE = "deep editor"

TUNABLES = {
    "LOCK_WAIT": 30 * 60.0,         # runner.lock wait cap; past it the entry stays queued
    "GOVERNOR_WAIT": 20 * 60.0,     # total retry window while the governor has no free seat
    "WORKER_WAIT": 25 * 60.0,       # wait for the worker's registry row to close
    "POLL": 5.0,
    "GOVERNOR_SLEEP_MIN": 5.0,
    "GOVERNOR_SLEEP_MAX": 120.0,
    "APPLY_TIMEOUT": 40 * 60.0,
}
SESSION_CHUNK_BYTES = 192 * 1024
TOTAL_CHUNK_BYTES = 512 * 1024
MAX_TARGETS = 6
CANDIDATE_MAX = 60
CANDIDATE_BODY_CHARS = 400
CARD_CONTEXT_CHARS = 3000
PENDING_DECISIONS_MAX = 20
DUPLICATE_SIGNAL_MAX = 5
ACTIONS_MAX_BYTES = 1024 * 1024
RELATED_MAX = 20
RECENT_UNCLASSIFIED_DAYS = 21
RECENT_UNCLASSIFIED_MAX = 20
COMMON_UNFILED_MAX = 10
KEEP_FINISHED_DAYS = 14
KEEP_RUN_DAYS = 60
MAX_ITEMS_PER_RUN = 10
SUPERVISED_START_WAIT = 30.0
SUPERVISED_START_POLL = 0.5

# The worker runs on the caller's own harness where that harness's checked wrapper
# accepts a route-free support tuple under a modeless capability; OpenCode's does not
# (its capability catalog has no mode line for one), so its seats use Claude's.
WORKER_HARNESS = {"claude": "claude", "codex": "codex", "opencode": "claude"}

UNFINISHED = ("queued", "waiting-lock", "assembling", "dispatching", "waiting-worker", "validating", "applying")
ENV_DROP_KEYS = ("AGENT_SESSION_ROLE", "FLEET_TITLE_REFRESH", "MEM_DISTILL", "CLAUDE_CODE_SESSION_ID",
                 "CLAUDE_SESSION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID", "OPENCODE_SESSION_ID",
                 "TMUX_PANE")   # $TMUX (the server) stays: a tmux seat is reached through it
ENV_DROP_PREFIXES = ("AGENT_DISPATCH_", "OPENCODE_DISPATCH", "AGENT_ROUTE_", "AGENT_ARTIFACT_", "HERDR_")


class RunnerFailure(Exception):
    """One failed step; the message is the reason shown in the failure line."""


# ---------------------------------------------------------------------------
# Test hooks (valid only inside a test root) and small helpers
# ---------------------------------------------------------------------------

def test_root() -> Optional[Path]:
    raw = os.environ.get("HEARTING_TIDY_TEST_ROOT")
    if not raw or not os.path.isabs(raw):
        return None
    try:
        root = Path(raw).resolve()
        state = st.state_root().resolve()
    except OSError:
        return None
    return root if (state == root or root in state.parents) else None


def tunable(name: str) -> float:
    default = TUNABLES[name]
    if test_root() is None:
        return default
    try:
        return float(os.environ["HEARTING_TIDY_" + name])
    except (KeyError, ValueError):
        return default


def injected_executable(name: str) -> Optional[Path]:
    value, root = os.environ.get(name), test_root()
    if not value or root is None:
        return None
    path = Path(value).resolve()
    return path if root in path.parents and path.is_file() else None


def clean_env(environ=None) -> dict:
    """The environment of a detached tidy: no worker marker, session id or pane of the caller."""
    environ = os.environ if environ is None else environ
    return {k: v for k, v in environ.items() if k not in ENV_DROP_KEYS and not k.startswith(ENV_DROP_PREFIXES)}


def _now() -> float:
    return time.time()


def _queue_dir() -> Path:
    return st.state_root() / "queue"


def _runs_dir() -> Path:
    return st.state_root() / "runs"


def _item_path(qid: str) -> Path:
    return _queue_dir() / f"{qid}.json"


def new_id(now: Optional[float] = None) -> str:
    stamp = time.strftime("%Y%m%d%H%M%S", time.gmtime(_now() if now is None else now))
    return f"tidy-{stamp}-{secrets.token_hex(3)}"


def read_item(qid: str) -> Optional[dict]:
    data = st.read_json(_item_path(qid))
    return data if isinstance(data, dict) and data.get("id") == qid else None


def write_item(item: dict) -> None:
    st.atomic_write_json(_item_path(item["id"]), item)


def set_status(item: dict, status: str, **extra) -> None:
    item["status"] = status
    item["updated"] = _now()
    item.update(extra)
    write_item(item)


def list_items() -> list:
    try:
        names = sorted(_queue_dir().iterdir())
    except OSError:
        return []
    items = []
    for path in names:
        if path.suffix == ".json" and not path.name.startswith("."):
            data = st.read_json(path)
            if isinstance(data, dict) and data.get("id") and data.get("status"):
                items.append(data)
    return sorted(items, key=lambda i: (float(i.get("created", 0) or 0), i["id"]))


def _log(run_dir: Path, text: str) -> None:
    with contextlib.suppress(OSError, st.StateError):
        st.ensure_dir(run_dir)
        fd = os.open(run_dir / "runner.log", os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as handle:
            handle.write(f"{st.iso_utc(_now())} {text}\n")


def _card_seat(item: dict) -> "st.Seat":
    """Restore the exact logical author beside the queue's unchanged physical seat."""
    seat = st.seat_from_dict(item["seat"])
    return st.session_seat(seat, item.get("harness") or seat.harness,
                           item.get("sid") or seat.sid)


# ---------------------------------------------------------------------------
# enqueue: write the entry, start the detached runner, return
# ---------------------------------------------------------------------------

def _existing_operation(operation_id: str) -> Optional[dict]:
    matches = [item for item in list_items() if item.get("operation_id") == operation_id]
    return min(matches, key=lambda item: (float(item.get("created", 0) or 0), item["id"])) if matches else None


def operation_queue_id(operation_id: str) -> str:
    """Return the stable queue identity shared with a compact reservation."""
    digest = hashlib.sha256(operation_id.encode("utf-8")).hexdigest()[:32]
    return f"tidy-op-{digest}"


def _start_queued(item: dict) -> dict:
    """Best-effort launch; unfinished stages resume under the same queue/batch identity."""
    if item.get("status") not in UNFINISHED:
        return item
    pid = item.get("runner_pid")
    started = str(item.get("runner_pid_start") or "")
    import process_row
    if isinstance(pid, int) and pid > 0:
        current = process_row.row(pid)
        if current and (not started or current["start"] == started):
            return item
    try:
        pid = start_detached(item["id"])
        item.pop("runner_start_error", None)
        if pid:
            item["runner_pid"] = int(pid)
            item["runner_pid_start"] = (process_row.row(int(pid)) or {}).get("start", "")
        write_item(item)
    except (OSError, subprocess.SubprocessError) as exc:
        item["runner_start_error"] = type(exc).__name__
        write_item(item)
    return item


def enqueue_item(seat: "st.Seat", harness: str, sid: str, cwd: str, transcript: str = "", *,
                 operation_id: Optional[str] = None, queue_id: Optional[str] = None,
                 start: bool = True, origin: str = "") -> dict:
    """Durably enqueue one memory operation, optionally idempotent across hook retries.

    ``operation_id`` is used by automatic compact/idle events. Re-observing that event returns
    the same queue row and never creates a second apply. A saved queued row survives a detached
    runner launch failure so a later normal hook can start it again.
    """
    if operation_id:
        existing = _existing_operation(operation_id)
        if existing:
            return _start_queued(existing) if start else existing
    queue_seat = st.session_seat(seat, harness, sid)
    if queue_id is None and operation_id:
        queue_id = operation_queue_id(operation_id)
    if queue_id:
        existing = read_item(queue_id)
        if existing:
            if operation_id and existing.get("operation_id") not in (None, operation_id):
                raise RunnerFailure("queue-id-operation-mismatch")
            if operation_id and not existing.get("operation_id"):
                existing["operation_id"] = operation_id
                write_item(existing)
            return _start_queued(existing) if start else existing
    item = {"schema": SCHEMA, "id": queue_id or new_id(), "created": _now(), "status": "queued", "updated": _now(),
            "seat": queue_seat.as_dict(), "harness": harness, "sid": sid, "cwd": cwd, "transcript": transcript,
            "attempts": 0}
    if origin == "idle":
        item["origin"] = "idle"
    if operation_id:
        item["operation_id"] = operation_id
    with contextlib.suppress(BaseException):
        card = st.read_latest_card(_card_seat(item))
        if card:
            item["card_generation"] = int(card.get("generation", 0) or 0)   # the card this batch was queued under
    write_item(item)
    return _start_queued(item) if start else item


def reconcile_queued(seat: "st.Seat", harness: str, sid: str) -> int:
    """Restart durable queued rows for this exact session after an earlier launch miss."""
    resumed = 0
    for item in list_items():
        if item.get("status") not in UNFINISHED or (item.get("harness"), item.get("sid")) != (harness, sid):
            continue
        if st.seat_state_key(_card_seat(item)) != st.seat_state_key(
                st.session_seat(seat, harness, sid)):
            continue
        before = item.get("runner_start_error")
        started = _start_queued(item)
        if before and not started.get("runner_start_error"):
            resumed += 1
    return resumed


def reconcile_reservation_queue(seat: "st.Seat") -> bool:
    """Restart the accepted queued operation carried by this seat's clear reservation."""
    try:
        import session_tidy_clear as clear
        key = clear.booking_seat(seat).key
        req = clear.read_reservation(key)
    except BaseException:
        return False
    if not req or (req.get("seat") or {}).get("key") != key:
        return False
    qid = str(req.get("queue_id") or "")
    item = read_item(qid) if qid else None
    if (not item or (item.get("seat") or {}).get("key") != seat.key
            or item.get("operation_id") != req.get("operation_id")
            or (item.get("harness"), item.get("sid")) != (req.get("harness"), req.get("sid"))):
        return False
    before = str(item.get("runner_start_error") or "")
    started = _start_queued(item)
    return bool(before and not started.get("runner_start_error"))


def start_detached(qid: str) -> int:
    """Start ``run`` in its own session so neither /clear, a closing pane nor a harness
    process-group cleanup of the caller can take it down."""
    proc = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), "run", "--queue-id", qid],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        close_fds=True, start_new_session=True, env=clean_env(), cwd=str(st.ensure_dir(st.state_root())))
    end_with_test(proc)
    return proc.pid


# ---------------------------------------------------------------------------
# The server-wide lock
# ---------------------------------------------------------------------------

def acquire_runner_lock(wait: float) -> Optional[int]:
    path = st.state_root() / "runner.lock"
    st.ensure_dir(path.parent)
    st._reject_symlink(path)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    deadline = time.monotonic() + wait
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except OSError:
            if time.monotonic() >= deadline:
                os.close(fd)
                return None
            time.sleep(0.25)


# ---------------------------------------------------------------------------
# Input bundle
# ---------------------------------------------------------------------------

def _mem_cli(*args, cwd: str, timeout: float = 120.0) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(ROOT / "tools" / "memory" / "mem.py"), *args], cwd=cwd,
                          env=clean_env(), capture_output=True, text=True, timeout=timeout)


_SNAP_LINE = re.compile(r"^\[([^\]\s]+)\](?: [^:]*)? :: (.*)$")


def parse_snapshot(text: str) -> tuple[list, list]:
    """(candidates, allowlist ids) from ``mem curate-snapshot`` output: durable + working only."""
    section, rows, ids = "", [], []
    for line in text.splitlines():
        if line.startswith("PROTECTED PENDING"):
            section = "pending"
        elif line.startswith("DURABLE"):
            section = "durable"
        elif line.startswith("WORKING"):
            section = "working"
        elif line.startswith("ORPHAN") or line.startswith("SIGNALS"):
            section = ""
        elif line.startswith("IDS:"):
            ids = line[4:].split()
        elif section in ("durable", "working"):
            match = _SNAP_LINE.match(line)
            if match:
                rows.append({"id": match.group(1), "tier": section, "headline": match.group(2).strip()})
    allowed = set(ids)
    return [r for r in rows if r["id"] in allowed], ids


def _excerpts(ids: list, cwd: str) -> dict:
    """First part of each record body, read without touching the records (best effort)."""
    out: dict = {}
    try:
        mem = td.load_mem()
        if not mem.DB.exists():
            return out
        con = mem.get_con()
        try:
            for rid in ids:
                row = mem._visible_record(con, rid)
                if row is not None:
                    _meta, body = mem._row_to_meta(row)
                    out[rid] = " ".join(str(body).split())[:CANDIDATE_BODY_CHARS]
        finally:
            con.close()
    except BaseException:  # noqa: BLE001 - excerpts are a nicety, never a reason to fail
        return out
    return out


def _tokens(text: str) -> set:
    return {t for t in re.findall(r"[0-9A-Za-z가-힣_]{3,}", text.lower())}


def _record_topics(ids: list) -> dict:
    """Authored subject topics of each id (routing labels left out), read only, best effort."""
    out: dict = {}
    try:
        mem = td.load_mem()
        if not mem.DB.exists():
            return out
        import structure
        con = mem.get_con()
        try:
            for rid in ids:
                row = con.execute("SELECT topics FROM records WHERE id=?", (rid,)).fetchone()
                if row:
                    out[rid] = structure.subject_topics(row[0])
        finally:
            con.close()
    except BaseException:  # noqa: BLE001 - scoring help only
        return out
    return out


def _said_lines(sessions: list, choices: list) -> list:
    """What the person said in these sessions, line by line, and what they chose."""
    out = []
    for entry in sessions:
        for at, _when in entry["said"]:
            end = entry["text"].find("\n[", at)
            out += entry["text"][at + len("[user] "):end if end >= 0 else None].splitlines()
    return out + [" ".join(map(str, [*(c.get("answers") or []), c.get("note") or ""])) for c in choices]


def structure_inputs(cwd: str, existing: list, *, recent: bool = True, said=()) -> dict:
    """The structure part of a tidy input (memory-system D-90), from one read snapshot: each existing
    record's card fields, the project's topic vocabulary, the recent unclassified cards (21 days,
    oldest first), cards of linked records outside the batch, the rules of every project nearest to
    what the person ``said``, every offered id's fingerprint, and the project's parts where its user listed them.
    Records of every project that lack a part come with the parts listed for them (D-104); as a rule there are none."""
    mem = td.load_mem()
    if not mem.DB.exists():
        return {}
    import structure
    project = td.project_origin(mem, cwd)
    con = mem.get_con()
    try:
        con.execute("BEGIN")
        visible = structure.fence_ids(mem, con, project)
        hist_visible = structure.history_visible_ids(mem, con, project)
        parts = structure.part_list(mem, con, project)
        names = structure.part_names(parts)
        cards = {}
        for row in existing:
            card = structure.record_card(mem, con, row["id"], visible=visible, hist_visible=hist_visible, parts=names)
            if card:
                cards[row["id"]] = card
        since = (datetime.date.today() - datetime.timedelta(days=RECENT_UNCLASSIFIED_DAYS)).isoformat()
        recent_ids = structure.select_unclassified(mem, con, project, limit=RECENT_UNCLASSIFIED_MAX,
                                                   order="oldest", created_since=since) if recent else []
        recent_cards = [structure.record_card(mem, con, rid, visible=visible, hist_visible=hist_visible, parts=names)
                        for rid in recent_ids]
        batch_ids = [row["id"] for row in existing] + recent_ids
        linked = structure.linked_context(mem, con, batch_ids, project, visible=visible, hist_visible=hist_visible)
        vocabulary = structure.topic_vocabulary(mem, con, project, visible=visible, ids=recent_ids or batch_ids)
        common = structure.common_rules(mem, con, said) if said else []
        unfiled = structure.select_without_part(mem, con, structure.EVERY_PROJECT, limit=COMMON_UNFILED_MAX)
        common_parts = structure.part_list(mem, con, structure.EVERY_PROJECT) if unfiled else []
        unfiled_cards = [structure.title_card(mem, con, rid) for rid in unfiled]
        bases = structure.bases_of(con, [*batch_ids, *(c["id"] for c in linked), *(c["id"] for c in common), *unfiled])
        con.rollback()
    finally:
        con.close()
    return {"cards": cards, "recent_unclassified": [c for c in recent_cards if c], "linked_context": linked,
            "topic_vocabulary": vocabulary, "common_rules": common, "bases": bases,
            "project_parts": structure.offered_parts(parts), "common_unfiled": unfiled_cards,
            "common_parts": structure.offered_parts(common_parts)}


def _own_name(rows: list, cwd: str) -> list:
    """The rows under this folder's own project name or one it had before, the only ones ``mem tidy-apply`` changes.

    The snapshot also lists what the folder kept under its label before it had a git address
    (memory-system D-96). A worker that saw those would rewrite them, and its new words would be
    refused with the target instead of being added."""
    if not rows:
        return []
    mem = td.load_mem()
    con = mem.get_con()
    try:
        own = {rid for (rid,) in con.execute(f"SELECT id FROM records WHERE scope='project' AND {mem._NAMES_SQL}",
                                             (mem._names_json(td.project_origin(mem, cwd), con),))}
    finally:
        con.close()
    return [row for row in rows if row["id"] in own]


def existing_records(cwd: str, conversation: str) -> tuple[list, list]:
    """(related active records of this project, duplicate-group signals), both read only."""
    try:
        snap = _mem_cli("curate-snapshot", cwd=cwd)
    except (OSError, subprocess.SubprocessError):
        return [], []
    if snap.returncode != 0:
        return [], []
    listed, ids = parse_snapshot(snap.stdout)
    rows = _own_name(listed, cwd)
    ids = set(ids) - ({row["id"] for row in listed} - {row["id"] for row in rows})
    wanted = _tokens(conversation)
    # Topic words count with the title words (D-90): a record filed under the conversation's work ranks up.
    topics = _record_topics([r["id"] for r in rows])
    scored = sorted(rows, key=lambda r: -len(wanted & (_tokens(r["headline"]) | _tokens(" ".join(
        topics.get(r["id"], []))))))[:CANDIDATE_MAX]
    bodies = _excerpts([r["id"] for r in scored], cwd)
    for row in scored:
        row["excerpt"] = bodies.get(row["id"], "")
    groups: list = []
    try:
        life = _mem_cli("lifecycle", cwd=cwd)
        for line in life.stdout.splitlines():
            if "[dup-flag]" in line:
                try:
                    group = ast.literal_eval(line.split("[dup-flag]", 1)[1].split("  (", 1)[0].strip())
                except (ValueError, SyntaxError):
                    continue
                group = [g for g in group if isinstance(g, str) and g in ids]
                if len(group) > 1:
                    groups.append(group)
    except (OSError, subprocess.SubprocessError):
        groups = []
    return scored, groups[:DUPLICATE_SIGNAL_MAX]


def _pending_decisions(project_key: str) -> list:
    out = []
    for _path, payload in td.list_pending():
        try:
            if st.project_key_for(payload.get("cwd") or "") != project_key:
                continue
        except BaseException:  # noqa: BLE001
            continue
        out.append({"source": payload.get("source"), "question": payload.get("question"),
                    "answers": payload.get("answers"), "note": payload.get("note", "")})
    return out[:PENDING_DECISIONS_MAX]


class Bundle:
    """The assembled input.  ``exchange`` (the worker's folder under the artifact root), ``allowed_ids``
    (what ``related_existing_ids`` may name), ``unread`` (ranges left unread) and ``related`` (the
    checked ids the worker named) are filled in later and default to "none"."""

    def __init__(self, path: Path, digest: str, cursors: list, empty: bool, unread: Optional[list] = None,
                 allowed_ids: Optional[set] = None):
        self.path, self.digest, self.cursors, self.empty = path, digest, cursors, empty
        self.unread = unread or []
        self.allowed_ids = allowed_ids or set()
        self.exchange: Optional[Path] = None
        self.related: list = []
        self.unreadable: list = []      # sessions whose record could not be read (never "nothing new")
        self.idle_card_requested = False
        self.idle_card_body: Optional[str] = None
        self.mode = "conversation"
        self.fill = ""                  # "parts", "titles": a structure batch that asks for that alone


def _target_sessions(item: dict, seat) -> list:
    import tidy_transcripts as tt
    caller = {"harness": item["harness"], "sid": item["sid"], "role": "caller",
              "transcript": item.get("transcript") or ""}
    if not caller["transcript"]:
        located = tt.locate_transcript(caller["harness"], caller["sid"])
        caller["transcript"] = str(located) if located else ""
    try:
        recent = tt.select_recent_sessions(st.physical_seat(seat), cwd=item["cwd"])
    except BaseException:  # noqa: BLE001
        recent = []
    rows = [{"harness": row["harness"], "sid": row["sid"], "role": "recent", "transcript": row.get("transcript") or "",
             "skip": row.get("skip", "")} for row in recent if (row["harness"], row["sid"]) != (caller["harness"], caller["sid"])]
    # The read limit counts only what is read; sessions left to their own project cost no place in it.
    return [caller] + [t for t in rows if t["skip"]][:MAX_TARGETS] + [t for t in rows if not t["skip"]][:MAX_TARGETS - 1]


MAX_SILENT_HOPS = 16


def _unread_entry(target: dict, chunk) -> dict:
    import tidy_transcripts as tt
    return {"harness": target["harness"], "sid": target["sid"], "role": target["role"],
            "coverage": tt.describe_coverage(chunk), "blocked": chunk.blocked, "remaining": tt.unread_total(chunk)}


def assemble(item: dict, batch: str, run_dir: Path) -> Bundle:
    import tidy_transcripts as tt
    seat = st.physical_seat(st.seat_from_dict(item["seat"]))
    card_seat = _card_seat(item)
    project_key = st.project_key_for(item["cwd"])
    sessions, cursors, choices, skipped, unread = [], [], [], [], []
    remaining = TOTAL_CHUNK_BYTES
    targets = _target_sessions(item, seat)
    for target in targets:
        if target.get("skip"):
            # Another project's session: left unread (its watermark too) for that project's own tidy.
            skipped.append({"harness": target["harness"], "sid": target["sid"], "reason": target["skip"]})
            continue
        if remaining <= 0:
            break
        if not target["transcript"]:
            skipped.append({"harness": target["harness"], "sid": target["sid"], "reason": "no-record"})
            continue
        for hop in range(MAX_SILENT_HOPS + 1):
            chunk = tt.read_pending(target["harness"], target["sid"], target["transcript"],
                                    limit_bytes=min(SESSION_CHUNK_BYTES, remaining))
            if chunk.error:
                skipped.append({"harness": target["harness"], "sid": target["sid"], "reason": chunk.error})
                break
            if chunk.skipped_oversize:
                skipped.append({"harness": target["harness"], "sid": target["sid"], "reason": "oversize-row"})
            if chunk.cursor_to == chunk.cursor_from:
                if chunk.pending_after:                 # blocked at an open question: nothing readable yet
                    unread.append(_unread_entry(target, chunk))
                break                                   # (or nothing unread at all)
            if not chunk.text and not chunk.choices:
                # Nothing to tidy in this range (tool output only): it counts as read, then look further back.
                tt.mark_applied(target["harness"], target["sid"], chunk)
                if chunk.pending_after and hop < MAX_SILENT_HOPS:
                    continue
                if chunk.pending_after:
                    unread.append(_unread_entry(target, chunk))
                break
            remaining -= len(chunk.text.encode("utf-8"))
            sessions.append({"harness": target["harness"], "sid": target["sid"], "role": target["role"],
                             "unit": chunk.unit, "cursor_from": chunk.cursor_from, "cursor_to": chunk.cursor_to,
                             "total": chunk.total, "eof": chunk.eof, "pending_after": chunk.pending_after,
                             "rows": chunk.rows, "skipped_oversize": chunk.skipped_oversize,
                             "blocked": chunk.blocked, "text": chunk.text, "said": chunk.said, "own": chunk.own})
            cursors.append({"harness": target["harness"], "sid": target["sid"], "cursor": chunk.cursor_to,
                            "source": target["transcript"], "chunk": chunk})
            for choice in chunk.choices:
                choices.append({**choice, "session": target["sid"]})
            if chunk.pending_after:
                unread.append(_unread_entry(target, chunk))
            break
    from turn_change_record import supplementary_records
    automatic_records = [row for target in targets if not target.get("skip") for row in supplementary_records(
        target['harness'], target['sid'], item['cwd'])]
    pending = _pending_decisions(project_key)
    conversation = "\n".join(s["text"] for s in sessions)
    records, groups = existing_records(item["cwd"], conversation) if (sessions or pending or choices) else ([], [])
    structured: dict = {}
    if sessions or pending or choices:
        try:
            structured = structure_inputs(item["cwd"], records, said=_said_lines(sessions, choices))
        except BaseException:  # noqa: BLE001 - the structure part never stops the memory batch
            structured = {}
        # The common rules take their places from the least related records: the input grows no larger.
        records = records[:CANDIDATE_MAX - len(structured.get("common_rules") or [])]
        for row in records:
            card = (structured.get("cards") or {}).get(row["id"]) or {}
            for key in ("type", "created", "topics", "inferred", "history", "links", "source"):
                if key in card:
                    row[key] = card[key]
    card = st.read_latest_card(card_seat)
    doc = {"schema_version": 1, "batch_id": batch, "created": st.iso_utc(_now()), "cwd": item["cwd"],
           "project_key": project_key, "seat": {"kind": seat.kind, "key": seat.key},
           "caller": {"harness": item["harness"], "sid": item["sid"]},
           # Without the goal line: it must not push the writer's own lines out of this excerpt.
           "card": st.take_goal_lines((card or {}).get("body", ""))[0][:CARD_CONTEXT_CHARS],
           "sessions": sessions, "skipped_sessions": skipped, "user_choices": choices,
           "automatic_records": automatic_records,
           "pending_decisions": pending, "existing_records": records, "duplicate_groups": groups,
           "limits": {"max_new_records": 10, "max_duplicate_groups": DUPLICATE_SIGNAL_MAX}}
    if structured:
        doc.update(mode="conversation", topic_vocabulary=structured["topic_vocabulary"],
                   recent_unclassified=structured["recent_unclassified"], linked_context=structured["linked_context"],
                   common_rules=structured["common_rules"], bases=structured["bases"])
        doc.update({name: structured[name] for name in ("project_parts", "common_unfiled", "common_parts")
                    if structured[name]})
    if item.get("idle_card"):
        import session_tidy_idle_card
        try:
            card_context = session_tidy_idle_card.input_context(item, sessions)
        except (OSError, ValueError, RunnerFailure):
            # An unavailable card source leaves the ordinary memory batch intact.
            card_context = None
        if card_context is not None:
            doc["idle_card"] = card_context
    path = run_dir / "input_v1.json"
    st.atomic_write_json(path, doc)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    empty = not (sessions or choices or pending or doc.get("idle_card"))
    allowed = {r["id"] for r in records} | {c["id"] for c in structured.get("recent_unclassified") or []} | {
        c["id"] for c in structured.get("linked_context") or []}
    bundle = Bundle(path, digest, cursors, empty, unread, allowed)
    bundle.idle_card_requested = "idle_card" in doc
    bundle.unreadable = [s for s in skipped if str(s.get("reason", "")).startswith("unreadable")]
    return bundle


def coverage_note(bundle: Bundle) -> str:
    """"일부만 읽음(범위)" when part of a record was left unread, else ""; never reads as "nothing to tidy"."""
    if not bundle.unread:
        return ""
    t = st._ui_translator()
    first = bundle.unread[0]
    more = t("tidy.runner.partial_more", count=len(bundle.unread) - 1) if len(bundle.unread) > 1 else ""
    why = t("tidy.runner.partial_blocked") if first.get("blocked") else ""
    return t("tidy.runner.partial", why=why, coverage=first["coverage"], more=more)


# ---------------------------------------------------------------------------
# Registered worker
# ---------------------------------------------------------------------------

def write_prompt(run_dir: Path, batch: str, bundle: Bundle) -> Path:
    where = bundle.exchange or run_dir          # the worker's own folder when there is one
    actions = where / "actions.json"
    text = (
        "Session-tidy memory worker. Follow the unit instructions (ops/session-tidy-memory).\n"
        + ("mode: structure — classify only (see \"Structure\" in the unit)\n" if bundle.mode == "structure" else "")
        + {"parts": "fill: parts — give each record its `parts` alone, no topics\n",
           "titles": "fill: titles — give each record its `short_title` alone (see \"Short titles\" in the unit)\n",
           }.get(bundle.fill, "")
        + "\n"
        f"batch_id: {batch}\n"
        f"input (read only): {where / 'input_v1.json' if bundle.exchange else bundle.path}\n"
        f"input_digest: {bundle.digest}\n"
        f"output (write exactly this one file): {actions}\n\n"
        "Read the input, write actions.json (JSON only), then stop. Do not call any memory write command.\n\n"
        "Final message: exactly the three handoff lines with `artifact: -`, then `verdict: PASS` (or FAIL) and\n"
        "`blocker: none` (or one line). The output file above is a private handoff to the runner, not a\n"
        "durable artifact, so its path does not go in the artifact field.\n")
    if bundle.exchange:
        path = bundle.exchange / "prompt.md"
        _write_private(path, text.encode("utf-8"))
    else:
        path = run_dir / "prompt.md"
        st.atomic_write(path, text.encode("utf-8"))
    return path


HOME_WORKTREE_PARTS = ("hearting", "home-worktree")
HOME_WORKTREE_README = (
    "# hearting home worktree\n\n"
    "The stand-in git worktree for sessions that run outside any git project (for example in $HOME).\n"
    "The session-tidy memory worker is registered under it, and its exchange folder lives in\n"
    "`.agent_reports/.runtime/session-tidy/` here; everything but this file is ignored by git.\n"
    "Nothing else is written or committed. It is safe to delete; the next tidy makes it again.\n")
HOME_WORKTREE_IGNORE = "*\n!.gitignore\n!README.md\n"


def _is_git_worktree(path: str) -> bool:
    try:
        done = subprocess.run(["git", "-C", path, "rev-parse", "--show-toplevel"],
                              capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0 and bool(done.stdout.strip())


def data_home() -> Path:
    return Path(os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share"))


def home_worktree() -> str:
    """``${XDG_DATA_HOME:-~/.local/share}/hearting/home-worktree``: the seat's stand-in worktree for a
    session that runs outside any git project, when the harness root is not one either (a managed release
    is immutable and not a checkout).  Made once -- ``git init`` plus one commit, so the checked wrapper
    can resolve a top level and a HEAD -- and ignored by git below its README, so the worker's exchange
    folder under its artifact root never makes it dirty.  A folder that cannot be made ends the tidy with
    its one failure line."""
    path = data_home().joinpath(*HOME_WORKTREE_PARTS)
    if _is_git_worktree(str(path)):
        return str(path)
    try:
        path.mkdir(parents=True, exist_ok=True)
        git = ["git", "-C", str(path), "-c", "user.name=hearting", "-c", "user.email=hearting@localhost",
               "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null"]
        subprocess.run(git + ["init", "-q"], check=True, capture_output=True, text=True, timeout=30)
        for name, text in (("README.md", HOME_WORKTREE_README), (".gitignore", HOME_WORKTREE_IGNORE)):
            if not (path / name).exists():
                (path / name).write_text(text, encoding="utf-8")
        subprocess.run(git + ["add", "--", "README.md", ".gitignore"], check=True, capture_output=True,
                       text=True, timeout=30)
        subprocess.run(git + ["commit", "-q", "--allow-empty", "-m", "hearting home worktree"],
                       check=True, capture_output=True, text=True, timeout=30)
    except subprocess.CalledProcessError as exc:
        detail = ((exc.stderr or exc.stdout or "").strip().splitlines() or ["git failed"])[-1][:60]
        raise RunnerFailure(f"cannot make the home worktree: {detail}") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise RunnerFailure(f"cannot make the home worktree: {type(exc).__name__}") from exc
    if not _is_git_worktree(str(path)):
        raise RunnerFailure(f"cannot make the home worktree: not a git worktree after init: {path}")
    return str(path)


def _git_worktree(cwd: str) -> str:
    """The worktree the worker is registered under: the session's own project, else the harness checkout
    (dev activation), else the seat's home worktree (``home_worktree``)."""
    for candidate in (cwd, str(ROOT)):
        if _is_git_worktree(candidate):
            return candidate
    return home_worktree()


def launch_worktree(item: dict) -> str:
    """The ``--worktree`` the checked wrapper registers the worker under (it derives its artifact root from it)."""
    return item["cwd"] if injected_executable("HEARTING_TIDY_WORKER_CMD") else _git_worktree(item["cwd"])


def artifact_root_for(worktree: str) -> Path:
    """The artifact root the wrapper launches that worktree's worker with: the same ``artifact-root.sh``
    on the same worktree, in the same cleaned environment.  Nothing else is ever substituted; a root
    that cannot be resolved ends the tidy with its one failure line."""
    try:
        done = subprocess.run([str(ROOT / "utilities" / "artifact-root.sh"), worktree], env=clean_env(),
                              capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RunnerFailure(f"no artifact root for the worker's files: {type(exc).__name__}") from exc
    value = done.stdout.strip()
    if done.returncode != 0 or not value or not os.path.isabs(value):
        detail = (done.stderr or done.stdout or "unresolved").strip().splitlines()[-1][:80]
        raise RunnerFailure(f"no artifact root for the worker's files: {detail}")
    return Path(value)


EXCHANGE_PARTS = (".runtime", "session-tidy")


def _write_private(path: Path, data: bytes) -> None:
    """Atomic 0600 write of a file in the worker's folder (outside the state root, so not ``st.atomic_write``)."""
    tmp = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def prepare_exchange(item: dict, batch: str, bundle: Bundle) -> Path:
    """``<artifact root>/.runtime/session-tidy/<batch>/`` (0700) holding an exact copy of the input.

    The folder is where the worker may read and write; the state folder is not.  A symlink on the way
    is refused.  The root is created when the project has none yet (the wrapper's own launch needs it too).
    """
    root = artifact_root_for(launch_worktree(item))
    try:
        root.mkdir(parents=True, exist_ok=True)
        current = root
        for part in (*EXCHANGE_PARTS, batch):
            current = current / part
            if current.is_symlink():
                raise RunnerFailure(f"the worker's folder is a symlink: {current}")
            current.mkdir(mode=0o700, exist_ok=True)
            if part != EXCHANGE_PARTS[0]:
                os.chmod(current, 0o700)
        _write_private(current / "input_v1.json", bundle.path.read_bytes())
    except OSError as exc:
        raise RunnerFailure(f"cannot prepare the worker's folder: {type(exc).__name__}") from exc
    bundle.exchange = current
    return current


def _gone(path: Path) -> bool:
    """True only when ``path`` is known to be absent; a path that cannot be looked at may still be there."""
    try:
        path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False
    return False


def _remove_file(path: Path) -> bool:
    with contextlib.suppress(OSError):
        os.unlink(path)
    return _gone(path)


def remove_exchange(path, only_conversation: bool = False) -> bool:
    """Delete a batch's worker folder (or just the conversation copy and the prompt) if it is the real one.

    Returns whether what was to go is gone.  An error, a folder that cannot even be looked at
    included, never escapes: the caller still writes its status and says the removal did not finish.
    """
    if not path:
        return True
    folder = Path(path)
    if folder.parent.name != EXCHANGE_PARTS[1] or folder.parent.parent.name != EXCHANGE_PARTS[0]:
        return True
    # lstat, not is_symlink()/is_dir(): those turn an unreachable folder into "absent" on newer Pythons.
    try:
        mode = folder.lstat().st_mode
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False
    if not stat.S_ISDIR(mode):                 # a link or a file is not the worker's folder
        return True
    if only_conversation:
        return all([_remove_file(folder / name) for name in ("input_v1.json", "prompt.md")])
    shutil.rmtree(folder, ignore_errors=True)
    return _gone(folder)


def launch_command(item: dict, prompt: Path, slug: str) -> list:
    injected = injected_executable("HEARTING_TIDY_WORKER_CMD")
    harness = WORKER_HARNESS.get(item["harness"], "claude")
    if injected:
        base = [str(injected)]
    else:
        base = [sys.executable, str(ROOT / "adapters" / harness / "bin" / "dispatch-headless.py")]
    return base + [
        "--start", "--worktree", launch_worktree(item),
        "--slug", slug, "--capability", CAPABILITY, "--capability-mode", "default",
        "--intensity", "standard", "--dispatch-depth", "1", "--worker-type", "support",
        "--unit", UNIT, "--owner", CAPABILITY, "--assigned-contract", "session-tidy-memory",
        "--model-profile", MODEL_PROFILE, "--model-role", MODEL_ROLE, "--prompt-file", str(prompt)]


def parse_receipt(text: str) -> dict:
    fields: dict = {}
    for line in text.splitlines():
        if "=" in line and not line.startswith(("#", " ")):
            key, _, value = line.partition("=")
            fields[key.strip()] = value.strip()
    return fields


def dispatch_worker(item: dict, batch: str, run_dir: Path, bundle: Bundle) -> dict:
    prompt = write_prompt(run_dir, batch, bundle)
    slug = os.environ.get("HEARTING_TIDY_SLUG") if test_root() else None
    slug = re.sub(r"[^a-z0-9-]", "-", (slug or f"session-{batch}").lower())[:64]
    command = launch_command(item, prompt, slug)
    deadline = time.monotonic() + tunable("GOVERNOR_WAIT")
    attempt = 0
    while True:
        try:
            done = subprocess.run(command, env=clean_env(), cwd=str(run_dir), capture_output=True,
                                  text=True, timeout=300)
        except (OSError, subprocess.SubprocessError) as exc:
            raise RunnerFailure(f"worker launch failed: {exc}") from exc
        receipt = parse_receipt(done.stdout)
        _log(run_dir, f"launch rc={done.returncode} reason={receipt.get('reason', '-')} "
                      f"registered={receipt.get('registered', '-')} started={receipt.get('started', '-')}")
        if (done.returncode == 0 and receipt.get("registered") == "1" and receipt.get("started") == "1"
                and receipt.get("child_spawned") == "1" and receipt.get("attempt_id", "-") != "-"):
            record_caller_observation(item, receipt)
            return receipt
        reason = receipt.get("reason") or (done.stderr.strip().splitlines() or ["unknown"])[-1]
        if reason == "model-worker-governor-denied" or receipt.get("retryable") == "1":
            if time.monotonic() >= deadline:
                raise RunnerFailure("no free worker seat within the wait limit (governor)")
            try:
                hint = float(receipt.get("retry_after_seconds", ""))
            except ValueError:
                hint = 15.0 * (2 ** min(attempt, 4))
            time.sleep(min(max(hint, tunable("GOVERNOR_SLEEP_MIN")), tunable("GOVERNOR_SLEEP_MAX"),
                           max(0.0, deadline - time.monotonic())))
            attempt += 1
            continue
        raise RunnerFailure(f"worker was not started: {reason}")


def record_caller_observation(item: dict, receipt: dict) -> None:
    """Publish the known caller without granting parent/delivery authority.

    Failure to publish display metadata must not fail a successfully launched tidy.
    The exact attempt annotation leaves all execution and completion fields alone.
    """
    from dispatch_contract import annotate_attempt_row
    if not receipt.get("job_registry") or not receipt.get("attempt_id"):
        return
    values = {"caller_harness": item.get("harness") or "", "caller_sid": item.get("sid") or "",
              "caller_pane": (item.get("seat") or {}).get("pane") or "",
              "caller_cwd": item.get("cwd") or ""}
    try:
        annotate_attempt_row(Path(receipt["job_registry"]), receipt["attempt_id"], values)
    except (OSError, ValueError):
        pass


def attempt_state(receipt: dict) -> str:
    """The worker's process state from the checked exact-identity classifier
    (``dispatch-registry.py attempt-state``): ``working``, ``dead``, ``done`` or ``unknown``."""
    injected = injected_executable("HEARTING_TIDY_STATE_CMD")
    base = [str(injected)] if injected else [sys.executable, str(ROOT / "utilities" / "dispatch-registry.py")]
    command = base + ["--jobs", receipt["job_registry"], "--attempt", receipt["attempt_id"],
                      "--pid", receipt.get("child_pid", ""), "--pid-start", receipt.get("child_pid_start", ""),
                      "attempt-state"]
    try:
        done = subprocess.run(command, env=clean_env(), capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    for line in done.stdout.splitlines():
        if line.startswith("state="):
            return line.partition("=")[2].strip() or "unknown"
    return "unknown"


def wait_worker(receipt: dict, run_dir: Path, actions: Optional[Path] = None) -> None:
    """Wait until the registered worker's process is gone (checked exact-identity state, polled
    with a limit), then require its output file.  The model's stdout is never read.

    A route-free support worker has no terminal commit, so its registry row is not closed by
    the checked join (``settle_finished_attempt`` answers ``not-route-bound``); the process
    state is the end signal and ``actions.json`` (``actions``, else the one in ``run_dir``) is the result.
    """
    if not (receipt.get("job_registry") and receipt.get("child_pid") and receipt.get("child_pid_start")):
        raise RunnerFailure("the launch receipt carries no exact worker identity")
    deadline = time.monotonic() + tunable("WORKER_WAIT")
    while True:
        state = attempt_state(receipt)
        if state in ("dead", "done"):
            break
        if time.monotonic() >= deadline:
            raise RunnerFailure("worker did not finish within the wait limit")
        time.sleep(tunable("POLL"))
    _log(run_dir, f"worker process state={state}")
    if not (actions or run_dir / "actions.json").is_file():
        raise RunnerFailure("worker finished without writing actions.json")


# ---------------------------------------------------------------------------
# actions.json check, apply, finish
# ---------------------------------------------------------------------------

def _read_worker_file(path: Path, limit: int) -> bytes:
    """The worker's output, read without following a symlink and only if it is a regular file of sane size."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        raise RunnerFailure(f"actions.json cannot be read: {type(exc).__name__}") from exc
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise RunnerFailure("actions.json is not a regular file")
        if info.st_size > limit:
            raise RunnerFailure("actions.json is too large")
        return handle.read(limit + 1)


def validate_actions(run_dir: Path, batch: str, bundle: Bundle) -> None:
    """Check the worker's ``actions.json`` (in its folder when there is one) and leave the checked
    result in ``run_dir`` for ``mem tidy-apply``; the worker's copy is never what gets applied."""
    source = (bundle.exchange / "actions.json") if bundle.exchange else run_dir / "actions.json"
    raw = _read_worker_file(source, ACTIONS_MAX_BYTES)
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise RunnerFailure(f"actions.json is not valid JSON: {exc}") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("actions"), list):
        raise RunnerFailure("actions.json must be an object with an actions list")
    if any(not isinstance(a, dict) for a in doc["actions"]):
        raise RunnerFailure("every action must be an object")
    body = doc.pop("card", None)
    if getattr(bundle, "idle_card_requested", False) and isinstance(body, str) and body.strip():
        bundle.idle_card_body = body
    # The runner owns the identity of the batch; the worker's copies are not trusted.
    doc["schema_version"], doc["batch_id"], doc["input_digest"] = 1, batch, bundle.digest
    doc["mode"] = getattr(bundle, "mode", "conversation")
    # Optional: which existing records of this project the conversation relates to (ids only).
    named = doc.get("related_existing_ids")
    related: list = []
    for rid in named if isinstance(named, list) else []:
        if isinstance(rid, str) and rid in bundle.allowed_ids and rid not in related:
            related.append(rid)
    doc["related_existing_ids"] = related[:RELATED_MAX]
    bundle.related = doc["related_existing_ids"]
    st.atomic_write_json(run_dir / "actions.json", doc)


def apply_actions(item: dict, run_dir: Path, bundle: Bundle) -> str:
    try:
        done = _mem_cli("tidy-apply", str(run_dir / "actions.json"), "--input", str(bundle.path),
                        "--cwd", item["cwd"], cwd=item["cwd"], timeout=tunable("APPLY_TIMEOUT"))
    except (OSError, subprocess.SubprocessError) as exc:
        raise RunnerFailure(f"apply {'stopped' if any(applied_writes(run_dir)) else 'did not run'}: {exc}") from exc
    lines = [ln for ln in done.stdout.splitlines() if ln.strip()]
    summary = next((ln for ln in reversed(lines) if ln.startswith("[tidy]")), "")
    _log(run_dir, f"apply rc={done.returncode} {summary or (done.stderr.strip().splitlines() or [''])[-1]}")
    if done.returncode != 0:
        detail = summary or (done.stderr.strip().splitlines() or ["apply failed"])[-1]
        raise RunnerFailure(detail.removeprefix("[tidy]").strip())
    return summary or "[tidy] " + st._ui_translator()("tidy.runner.done")


def advance_watermarks(bundle: Bundle) -> None:
    """Take the ranges this batch covered off the unread ones (and nothing more)."""
    import tidy_transcripts as tt
    for entry in bundle.cursors:
        if entry.get("chunk") is not None:
            tt.mark_applied(entry["harness"], entry["sid"], entry["chunk"])
        else:
            tt.write_watermark(entry["harness"], entry["sid"], entry["cursor"], source=entry["source"])


def notify(item: dict, text: str, level: str = "") -> None:
    """``level`` ``"done"``: the tidy ended well and leaves the person nothing to do."""
    if item.get("origin") == "idle":
        return  # Idle completion has one card+compaction notice, no memory-work details.
    with contextlib.suppress(BaseException):
        stable = str(item.get("id") or item.get("operation_id") or "")
        st.write_notice(_card_seat(item), text, author_harness=item["harness"],
                        author_sid=item["sid"], notice_id=f"tidy:{stable}" if stable else "", level=level)


def applied_writes(run_dir: Path) -> tuple:
    """``(finished, unconfirmed)`` writes of this batch, read from its undo journal.

    The applier records each step before taking it, so no journal means nothing was
    written: ``(0, 0)``.  A step left as ``intent`` may have landed before the journal
    could say so, and an unreadable journal is ``(0, -1)`` -- both unknown, never
    "untouched"; ``mem tidy-undo`` checks such steps against the store itself.
    """
    path = run_dir / "undo.json"
    if not os.path.lexists(path):
        return 0, 0
    try:
        ops = st.read_json(path)["ops"]
        return (sum(1 for op in ops if op.get("state") == "done"),
                sum(1 for op in ops if op.get("state") == "intent"))
    except Exception:  # noqa: BLE001 - an unreadable journal is "unknown", not "nothing"
        return 0, -1


def journal_ids(run_dir: Path) -> list:
    """``[(id, kind)]`` of what this batch's undo journal says really landed, new and changed first."""
    doc = st.read_json(run_dir / "undo.json")
    ops = [op for op in (doc.get("ops") if isinstance(doc, dict) else None) or []
           if isinstance(op, dict) and op.get("state") == "done"]
    out = [(op["id"], "새") for op in ops if op.get("op") == "add" and op.get("id")]
    out += [(op["new_id"], "갱신") for op in ops if op.get("op") == "supersede" and op.get("new_id")]
    out += [(op["id"], "갱신") for op in ops if op.get("op") == "update" and op.get("id")]
    out += [(op["id"], "강화") for op in ops if op.get("op") == "reinforce" and op.get("id")]
    first: dict = {}
    for rid, kind in out:
        first.setdefault(rid, kind)  # one line per record, its first kind
    return list(first.items())


def _current_headlines(ids: list) -> dict:
    """Read each active reference's title and full body digest from one snapshot."""
    out: dict = {}
    if not ids:
        return out
    try:
        mem = td.load_mem()
        if not mem.DB.is_file():
            return out
        with contextlib.closing(sqlite3.connect(mem.DB.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as con:
            con.execute("BEGIN")
            for rid in ids:
                row = con.execute("SELECT headline, body FROM records WHERE id=? AND status='active'",
                                  (rid,)).fetchone()
                if row:
                    headline, body = row
                    out[rid] = (" ".join(str(headline or "").split())[:120], mem.reference_digest(body))
    except BaseException:  # noqa: BLE001 - the list is a nicety, never a reason to fail the tidy
        return out
    return out


def memory_refs(run_dir: Path, bundle: Optional[Bundle]) -> tuple:
    """``(refs, more)``: records this batch touched (from the journal, so only what landed) first,
    then the existing records the worker named as related; at most 8 and 1,200 UTF-8 bytes."""
    entries = list(journal_ids(run_dir))
    seen = {rid for rid, _ in entries}
    entries += [(rid, "관련") for rid in (bundle.related if bundle else []) if rid not in seen]
    heads = _current_headlines([rid for rid, _ in entries])
    refs, used, total = [], 0, 0
    for rid, kind in entries:
        if rid not in heads:
            continue
        total += 1
        headline, digest = heads[rid]
        line = f"- {rid} [{kind}] {headline}"
        size = len(line.encode("utf-8")) + 1
        if len(refs) < st.MEMORY_REFS_MAX and used + size <= st.MEMORY_REFS_BYTES:
            refs.append({"id": rid, "kind": kind, "headline": headline, "body_sha256": digest})
            used += size
    return refs, total - len(refs)


def publish_memory(item: dict, batch: str, run_dir: Path, bundle: Optional[Bundle], status: str,
                   detail: str = "") -> None:
    """Refresh the seat card's "참고할 기억" list (never touches the card itself); best effort."""
    with contextlib.suppress(BaseException):
        refs, more = memory_refs(run_dir, bundle) if status != "failed" or journal_ids(run_dir) else ([], 0)
        seat = _card_seat(item)
        st.update_memory_refs(seat, batch=batch, status=status, refs=refs, more=more,
                              coverage=coverage_note(bundle) if bundle else "", detail=detail,
                              result_path=str(run_dir / "result.json"),
                              source_generation=item.get("card_generation"),
                              project_from_card=True)


def _undo_cut(line: str) -> tuple:
    """``(text, " — <undo hint>")``: the apply summary ends with the undo command in either language."""
    at = line.rfind("mem tidy-undo")
    cut = line.rfind(" — ", 0, at) if at >= 0 else -1
    return (line[:cut], line[cut:]) if cut >= 0 else (line, "")


def failure_line(reason: str, batch: str = "", applied: tuple = (0, 0)) -> str:
    reason = " ".join(_undo_cut(str(reason))[0].split())[:80]
    t = st._ui_translator()
    done, unconfirmed = applied
    if batch and (done or unconfirmed):
        # Something may have landed: say so and keep the undo command; never claim memory is untouched.
        landed = (t("tidy.runner.landed_unknown") if unconfirmed < 0
                  else t("tidy.runner.landed", count=done)
                  + (t("tidy.runner.landed_unconfirmed", count=unconfirmed) if unconfirmed else ""))
        return t("tidy.runner.stopped", landed=landed, reason=reason, batch=batch)
    return t("tidy.runner.not_finished", reason=reason)


def _with_coverage(line: str, note: str) -> str:
    """Put the coverage note before the undo command so a cut never takes the undo away."""
    if not note:
        return line
    head, undo = _undo_cut(line)
    return f"{head} · {note}{undo}"


def end_batch_files(item: dict, run_dir: Path, clean: bool) -> None:
    """The conversation copy and the prompt go in every case; the rest of the worker's folder goes
    with a clean finish (a failed batch keeps its actions.json until the entry is pruned).

    A file that could not be removed never stops the status written next: the entry then carries
    ``cleanup="incomplete"`` (and runner.log says so), and pruning the entry takes what is left."""
    gone = all([_remove_file(run_dir / name) for name in ("input_v1.json", "prompt.md")])
    gone = remove_exchange(item.get("exchange"), only_conversation=not clean) and gone
    if gone:
        item.pop("cleanup", None)
    elif item.get("cleanup") != "incomplete":
        item["cleanup"] = "incomplete"
        _log(run_dir, "cleanup incomplete: a conversation copy could not be removed or reached")


def process_item(item: dict) -> None:
    attempts = int(item.get("attempts", 0))
    # An interrupted operation keeps the same tidy-apply batch. The apply journal and
    # source keys then make replay after an unknown completion idempotent.
    batch = str(item.get("batch") or item["id"])
    item["attempts"] = attempts + 1
    run_dir = st.ensure_dir(_runs_dir() / batch)
    set_status(item, "assembling", batch=batch)
    bundle = None
    finished = False
    try:
        bundle = assemble(item, batch, run_dir)
        if bundle.empty and bundle.unreadable:
            # A record that could not be read says nothing about what is in it.
            raise RunnerFailure(st._ui_translator()("tidy.runner.unreadable",
                                                    reason=bundle.unreadable[0].get("reason", "unreadable")))
        if bundle.empty:
            # The notice goes first: a terminal status means "the notice was left".
            note = coverage_note(bundle)
            # Unread ranges left means the read part had nothing to tidy, never "nothing new".
            notify(item, st._ui_translator()("tidy.runner.nothing_in_range", note=note) if note
                   else st._ui_translator()("tidy.runner.nothing_new"), level="done")
            end_batch_files(item, run_dir, True)
            set_status(item, "notified", result="nothing-in-range" if note else "nothing-new")
            finished = True
            return
        set_status(item, "dispatching", exchange=str(prepare_exchange(item, batch, bundle)))
        receipt = dispatch_worker(item, batch, run_dir, bundle)
        set_status(item, "waiting-worker", attempt_id=receipt["attempt_id"])
        wait_worker(receipt, run_dir, bundle.exchange / "actions.json")
        set_status(item, "validating")
        validate_actions(run_dir, batch, bundle)
        if item.get("idle_card") and isinstance(getattr(bundle, "idle_card_body", None), str):
            import session_tidy_idle_card
            # Card persistence is independent of a later memory-apply failure.
            # The existing booking helper can now perform native compaction.
            try:
                session_tidy_idle_card.publish(item, bundle.idle_card_body)
            except (OSError, ValueError, RunnerFailure):
                # Card failure skips automatic compact; valid memory still applies.
                pass
        set_status(item, "applying")
        line = apply_actions(item, run_dir, bundle)
        result = st.read_json(run_dir / "result.json")
        over = int(result.get("discarded_over_budget") or 0) if isinstance(result, dict) else 0
        if over:
            # Proposals beyond the batch's ten were dropped: that conversation is read again next time.
            line = _with_coverage(line, st._ui_translator()("tidy.runner.over_limit"))
        else:
            advance_watermarks(bundle)
            line = _with_coverage(line, coverage_note(bundle))
        publish_memory(item, batch, run_dir, bundle, "applied" if not over else "partial",
                       "상한 초과 제안 폐기" if over else "")
        # A partly applied batch or a failed deletion check is no quiet result.
        applied_status = result.get("status") if isinstance(result, dict) else ""
        notify(item, line, level="" if applied_status in ("partial", "integrity-violation") else "done")
        # A terminal status is written last: whoever reads it sees the folder as it stays.
        end_batch_files(item, run_dir, True)
        set_status(item, "notified", result="applied")
        finished = True
    except RunnerFailure as exc:
        _log(run_dir, f"failed: {exc}")
        applied = applied_writes(run_dir)
        publish_memory(item, batch, run_dir, bundle, "failed", str(exc)[:80])
        notify(item, failure_line(str(exc), batch, applied))
        end_batch_files(item, run_dir, False)
        set_status(item, "failed", error=str(exc), applied=list(applied))
    except BaseException as exc:  # noqa: BLE001 - nothing may leave an entry half-done
        _log(run_dir, f"failed: internal {type(exc).__name__}: {exc}")
        applied = applied_writes(run_dir)
        publish_memory(item, batch, run_dir, bundle, "failed", f"internal {type(exc).__name__}")
        notify(item, failure_line(f"internal {type(exc).__name__}", batch, applied))
        end_batch_files(item, run_dir, False)
        set_status(item, "failed", error=f"internal {type(exc).__name__}", applied=list(applied))
    finally:
        # Each end above removes the files before its status; this covers an end that did not get there.
        end_batch_files(item, run_dir, finished)


def prune_finished() -> None:
    cutoff = _now() - KEEP_FINISHED_DAYS * 86400
    for item in list_items():
        if item["status"] in UNFINISHED or float(item.get("updated", _now()) or 0) >= cutoff:
            continue
        remove_exchange(item.get("exchange"))
        for suffix in (".json", ".pid"):
            with contextlib.suppress(OSError):
                os.unlink(_queue_dir() / f"{item['id']}{suffix}")
    run_cutoff = _now() - KEEP_RUN_DAYS * 86400
    with contextlib.suppress(OSError):
        for path in _runs_dir().iterdir():
            if path.is_dir() and not path.is_symlink() and path.stat().st_mtime < run_cutoff:
                shutil.rmtree(path, ignore_errors=True)


def run(qid: str) -> int:
    st.atomic_write(_queue_dir() / f"{qid}.pid", f"{os.getpid()}\n".encode("ascii"))
    fd = acquire_runner_lock(tunable("LOCK_WAIT"))
    if fd is None:
        return 0        # the entry stays queued; the next tidy continues from the queue
    try:
        for _ in range(MAX_ITEMS_PER_RUN):
            todo = [i for i in list_items() if i["status"] in UNFINISHED]
            if not todo:
                break
            process_item(todo[0])
        prune_finished()
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    return 0


# ---------------------------------------------------------------------------
# handoff: deliver the card to a peer session through peer-steward only
# ---------------------------------------------------------------------------

def _handoff_steward():
    import importlib.util
    spec = importlib.util.spec_from_file_location("tidy_handoff_steward", HERE / "peer-steward.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def validate_handoff_receiver(row, caller, *, steward=None):
    """Read-only check shared by receiver guidance and explicit acceptance."""
    try:
        seat, harness, sid = caller
    except (TypeError, ValueError):
        raise ValueError("handoff-successor-mismatch") from None
    steward = steward or _handoff_steward()
    peer = steward.peer_message
    context, predecessor, successor, requester, target = _handoff_context(row, peer=peer)
    recipient = peer.pending_delivery_recipient(row)
    if (not isinstance(recipient, dict)
            or (recipient.get("harness"), recipient.get("session_id")) != (harness, sid)
            or (successor.get("harness"), successor.get("session_id")) != (harness, sid)):
        raise ValueError("handoff-successor-mismatch")
    if not successor.get("pane"):
        # resolve_caller supplied the exact native identity; no physical effect is authorized.
        return context, successor
    namespace = row.get("namespace")
    if getattr(seat, "kind", None) != "pane" and (pane := steward._proven_pane(harness, sid)):
        # OpenCode runs a command in its shared service, outside the window its session is shown in;
        # that session's own process names the window, checked below like any other.
        seat = st._pane_seat_of(pane, endpoint=st._endpoint_scope(os.environ),
                                socket_path=os.environ.get("HERDR_SOCKET_PATH", ""))
    caller_socket = getattr(seat, "socket_path", "")
    if (getattr(seat, "kind", None) != "pane" or seat.pane != successor["pane"]
            or (namespace and caller_socket and os.path.realpath(caller_socket) != os.path.realpath(namespace))
            or (steward._HERDR_SESSION or "default") != successor.get("server")):
        raise ValueError("handoff-successor-seat-mismatch")
    if not steward._handoff_lifetime_valid(successor.get("foreground")):
        return context, successor  # Native acceptance succeeds; retirement remains deferred.
    old_server, old_namespace = steward._HERDR_SESSION, steward._PEER_NAMESPACE
    steward._HERDR_SESSION = None if successor["server"] == "default" else successor["server"]
    steward._PEER_NAMESPACE = namespace or old_namespace
    try:
        target_observation = steward._retire_target(successor["pane"])
        current, reason = steward._prompt_current_candidate(
            successor["pane"], expected_harness=harness, expected_sid=sid,
            require_process_session=True, target_observation=target_observation)
        if current is None:
            raise ValueError(reason or "handoff-successor-lifetime-unverified")
        foreground = steward._retire_foreground(
            successor["pane"], harness, strict=False, info=current["_pane_info"])
        observed_identity = dict(current["_identity"], session_id=current["session_id"])
        observed = steward._retire_request_identity(observed_identity, foreground)
    except (KeyError, TypeError, ValueError, OSError):
        raise ValueError("handoff-successor-lifetime-unverified") from None
    finally:
        steward._HERDR_SESSION, steward._PEER_NAMESPACE = old_server, old_namespace
    for identity in (successor, observed):
        foreground = identity.get("foreground")
        if (not steward._handoff_lifetime_valid(foreground)
                or not steward._pid_identity_ok(foreground["pid"], foreground["start"])):
            raise ValueError("handoff-successor-lifetime-unverified")
    if peer._valid_pane_bound_endpoint(row["to"]):
        # The same native acquired a session after the card was sealed. Its
        # attachment now names that SID instead of the unselected seat.
        keys = ("pid", "start", "shell_pid", "shell_start")
        same_foreground = all(observed["foreground"].get(k) == successor["foreground"].get(k) for k in keys)
    else:
        same_foreground = steward._same_window(observed["foreground"], successor["foreground"])
    if not same_foreground or any(observed.get(k) != successor.get(k)
                                  for k in ("server", "pane", "harness", "session_id")):
        raise ValueError("handoff-successor-lifetime-mismatch")
    return context, successor


def handoff_as_read(row):
    """The sealed handoff of ``row`` with what its acceptance read later than the send.

    A window whose process the send could not read is sealed with none and that seal never changes:
    the process found since (``windows``) is kept with the acceptance, as is a same-seat card's
    ``capture``. A known process is never replaced."""
    context = row.get("handoff") if isinstance(row, dict) else None
    later = row.get("acceptance") if isinstance(row, dict) else None
    if not isinstance(context, dict) or not isinstance(later, dict):
        return context
    context = dict(context)
    for side, window in (later.get("windows") or {}).items():
        sealed = context.get(side)
        if (isinstance(sealed, dict) and sealed.get("foreground") is None and isinstance(window, dict)
                and all(window.get(key) == sealed.get(key) for key in ("server", "pane", "harness", "session_id"))):
            context[side] = window
    if later.get("capture") and not context.get("capture"):
        context["capture"] = later["capture"]
    return context


def _handoff_context(row, *, peer):
    """Validate the stored typed relation without observing a current pane."""
    context = handoff_as_read(row)
    original_from = row.get("from") if isinstance(row, dict) else None
    original_to = row.get("to") if isinstance(row, dict) else None
    if not isinstance(context, dict) or not isinstance(original_from, dict) or not isinstance(original_to, dict):
        raise ValueError("handoff-successor-mismatch")
    predecessor = context.get("predecessor")
    successor = context.get("successor")
    requester = context.get("requester")
    target = context.get("target")
    if not isinstance(predecessor, dict) or not isinstance(successor, dict) or not isinstance(requester, dict):
        raise ValueError("handoff-context-invalid")
    def valid_pane(value):
        return (isinstance(value, str) and 0 < len(value) <= 512
                and not any(ord(ch) < 32 for ch in value))
    def valid_server(value):
        return isinstance(value, str) and bool(value) and not any(ord(ch) < 32 for ch in value)
    pane_bound = peer._valid_pane_bound_endpoint(original_to)
    if peer._valid_transfer_endpoint(original_to):
        transfer_recipient = original_to
    elif pane_bound:
        transfer_recipient = peer.pending_delivery_recipient(row)
        proof = peer.pending_first_input_process(row)
        foreground = successor.get("foreground") or {}
        if (not isinstance(transfer_recipient, dict) or proof is None
                or proof.get("harness") != original_to.get("harness")
                or proof.get("pane_id") != original_to.get("pane_id")
                or transfer_recipient.get("pane_id") != original_to.get("pane_id")
                or (foreground.get("pid"), str(foreground.get("start") or ""))
                   != (proof.get("pid"), proof.get("start"))):
            raise ValueError("handoff-context-invalid")
    else:
        raise ValueError("handoff-successor-mismatch")
    if (not peer._valid_transfer_endpoint(original_from)
            or not isinstance(transfer_recipient, dict)
            or not peer._valid_transfer_endpoint(transfer_recipient)
            or any(predecessor.get(k) != original_from.get(k) for k in ("harness", "session_id"))
            or any(successor.get(k) != transfer_recipient.get(k) for k in ("harness", "session_id"))
            or any(requester.get(k) != successor.get(k) for k in ("harness", "session_id", "pane", "server"))
            or predecessor.get("pane") != target):
        raise ValueError("handoff-context-invalid")
    for endpoint in (predecessor, successor):
        if endpoint.get("foreground") is not None:
            foreground = endpoint["foreground"]
            if (not isinstance(foreground, dict) or type(foreground.get("pid")) is not int
                    or foreground["pid"] <= 0 or not isinstance(foreground.get("start"), str)
                    or not foreground["start"].isdigit()):
                raise ValueError("handoff-successor-lifetime-unverified")
        if endpoint.get("pane") and (not valid_pane(endpoint["pane"]) or not valid_server(endpoint.get("server"))):
            raise ValueError("handoff-context-invalid")
    if predecessor.get("pane") and predecessor.get("pane") == successor.get("pane"):
        raise ValueError("handoff-context-invalid")
    if pane_bound and (successor.get("harness"), successor.get("pane")) != (
            transfer_recipient.get("harness"), transfer_recipient.get("pane_id")):
        raise ValueError("handoff-context-invalid")
    return context, predecessor, successor, requester, target


def _handoff_context_deferral(row, context):
    reason, snapshot = _handoff_context_change(row, context)
    if not snapshot:
        return reason
    update = (row.get("acceptance") or {}).get("captured_update") or {}
    if update.get("digest") != snapshot["digest"]:
        return reason
    from dispatch_seat_handover import _peer_message
    return _captured_delivery(row, context, snapshot["directory"], update, _peer_message())


def _handoff_context_change(row, context, *, peer=None, source_gone=False):
    """Compare current source context with the content explicitly accepted.

    What came after the card is carried to the successor, whichever handoff it is; only a
    same-seat one stays open for the person who goes on typing in the old window. Absence is
    compatible with preserved content; unreadable observations are not a zero prompt frontier
    or an absent card. Legacy contexts keep their existing acceptance path when no source seat
    was recorded.
    """
    if not isinstance(context.get("source_seat"), dict) or "prompt_seq" not in context:
        return "", None
    try:
        seat = st.seat_from_dict(context["source_seat"])
        predecessor = context["predecessor"]
        if st.session_identity(seat) != (predecessor["harness"], predecessor["session_id"]):
            raise ValueError("source-card-identity-mismatch")
        directory = st.handoff_capture_path(seat, context["capture"]) if context.get("capture") else None
        if source_gone:
            # The capture belongs to this accepted card. The mutable card and
            # prompt frontier may now belong to a reopened session.
            if directory is None:
                return "", None
            sequences = sorted(int(path.stem) for path in directory.glob("*.txt")
                               if re.fullmatch(r"[1-9][0-9]*", path.stem)
                               and int(path.stem) > context["prompt_seq"])
            return _captured_handoff_context(
                row, context, seat, {"seq": max(sequences, default=context["prompt_seq"])},
                None, row["source_sha256"], peer, directory, sequences=sequences)
        if st._native_address_status(seat) == "conflict":
            raise ValueError("source-card-conflict")
        if directory is not None and (os.path.lexists(directory / "input-unobserved")
                                      or st._active_handoff_capture(seat) != directory):
            return "handoff-context-input-unobserved", None
        try:
            frontier = json.loads(st._prompt_seq_path(seat).read_text(encoding="utf-8"))
        except FileNotFoundError:
            frontier = {"seq": 0}
        if (not isinstance(frontier, dict) or type(frontier.get("seq")) is not int
                or frontier["seq"] < 0):
            raise ValueError("source-frontier-invalid")
        sealed_seq = context["prompt_seq"]
        if type(sealed_seq) is not int or sealed_seq < 0:
            raise ValueError("source-frontier-invalid")
        human_seq = frontier.get("last_human_seq")
        if (context.get("same_seat") and frontier["seq"] != sealed_seq
                and (type(human_seq) is not int or not 0 <= human_seq <= sealed_seq)):
            return _PERSON_TYPED, None
        digest = row.get("source_sha256")
        try:
            card = json.loads(st.card_json_path(seat).read_text(encoding="utf-8"))
        except FileNotFoundError:
            card = None  # The sealed, accepted payload already preserves the card.
        else:
            author = card.get("author") if isinstance(card, dict) else None
            if (not isinstance(card, dict) or card.get("schema") != st.SCHEMA
                    or not isinstance(card.get("body"), str) or not isinstance(author, dict)
                    or (author.get("harness"), author.get("sid")) != st.session_identity(seat)):
                raise ValueError("source-card-invalid")
            digest = hashlib.sha256(card["body"].rstrip("\n").encode("utf-8")).hexdigest()
        if directory is None:  # sent without a capture: what its session still has saved tells
            directory = st._recent_handoff_inputs(seat)
        return _captured_handoff_context(row, context, seat, frontier, card, digest, peer, directory)
    except (OSError, ValueError, TypeError, KeyError):
        return "handoff-context-unreadable", None


def _successor_wrote(saved, context, peer):
    """Whether the successor itself wrote this input (its acceptance reply and wait notices
    included): there is nothing in it the successor lacks."""
    sender, ref = saved.get("sender"), saved.get("ref")
    if sender is None and isinstance(ref, str) and re.fullmatch(r"[0-9a-f]{32}", ref):
        if peer is None:
            from dispatch_seat_handover import _peer_message
            peer = _peer_message()
        sender = (peer._read_pending(ref) or {}).get("from")  # saved before the evidence named its sender
    return isinstance(sender, dict) and all(sender.get(key) == context["successor"][key]
                                            for key in ("harness", "session_id"))


def _handoff_file_hash(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError("handoff-original-not-private")
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        current = path.lstat()
        fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
        return digest if all(getattr(info, key) == getattr(current, key) for key in fields) else ""


def _captured_handoff_entry(context, path, saved, peer):
    if not isinstance(saved, dict):
        return "handoff-context-history-pending", None
    try:
        if _handoff_file_hash(path) != saved.get("sha256"):
            return "handoff-context-original-changed", None
        if _successor_wrote(saved, context, peer):
            return "", None
        entry = {"path": str(path), "sha256": saved["sha256"]}
        if path.stem.isdigit():
            entry["sequence"] = int(path.stem)
        if saved.get("attachments_omitted") is True:
            entry["attachments_omitted"] = True
        if payload_digest := saved.get("payload"):
            payload = path.with_suffix(".payload.txt")
            if _handoff_file_hash(payload) != payload_digest:
                return "handoff-context-original-changed", None
            entry["payload"] = {"path": str(payload), "sha256": payload_digest}
    except FileNotFoundError:
        return "handoff-context-history-pending", None
    return "", entry


def _captured_handoff_context(row, context, seat, frontier, card, digest, peer, directory, *, sequences=None):
    """Read the originals after the card. A closed source can only give what was captured."""
    since, current = context["prompt_seq"], frontier["seq"]
    identity = st.session_identity(seat)
    if (since > current
            or (frontier.get("harness", identity[0]), frontier.get("sid", identity[1])) != identity):
        return "handoff-context-unreadable", None
    newer = card if digest != row.get("source_sha256") else None
    if directory is None:
        return ("handoff-context-history-pending" if current != since or newer else ""), None
    written = context.get("card_at", row["created"])
    numbered = {path.stem: st.read_json(path) for path in directory.glob("*.json") if path.stem.isdigit()}
    oldest, received_from = (st.read_json(directory / name) for name in ("recent-from.json", "received-from.json"))
    if sequences is None and (type(oldest) is int and since + 1 < oldest
                              or type(received_from) in (int, float) and written < received_from):
        return "handoff-context-history-expired", None
    late = [(directory / f"{sequence}.txt", numbered.get(str(sequence)))
            for sequence in (range(since + 1, current + 1) if sequences is None else sequences)]
    # What came in as no prompt of its own has no number: only its time tells whether the card knew it.
    prompts = {saved.get("ref") for saved in numbered.values() if isinstance(saved, dict)}
    late += [(path.with_suffix(".txt"), saved) for path in directory.glob("received-*.json")
             if isinstance(saved := st.read_json(path), dict)
             and saved["at"] > written and saved["ref"] not in prompts]
    inputs = []
    for path, saved in sorted(late, key=lambda item: (item[1] or {}).get("at") or 0):
        reason, entry = _captured_handoff_entry(context, path, saved, peer)
        if reason and sequences is None:
            return reason, None
        if entry is not None:
            inputs.append(entry)
    if not inputs and not newer:
        return "", None
    manifest = {"harness": identity[0], "session_id": identity[1], "after": since, "inputs": inputs}
    if newer:
        card_path = directory / f"card-{digest}.txt"
        manifest["card"] = {"path": str(card_path), "sha256": digest}
        if card_path.exists() and _handoff_file_hash(card_path) != digest:
            return "handoff-context-original-changed", None
    payload = json.dumps(manifest, ensure_ascii=False, sort_keys=True).encode("utf-8")
    manifest_digest = hashlib.sha256(payload).hexdigest()
    update = (row.get("acceptance") or {}).get("captured_update") or {}
    if newer and update.get("digest") == manifest_digest and not card_path.exists():
        return "handoff-context-history-pending", None
    return "handoff-context-carrying", {
        "directory": directory, "digest": manifest_digest,
        "payload": payload, "card": newer, "card_path": card_path if newer else None,
        "seq": max([since, *(entry["sequence"] for entry in inputs if "sequence" in entry)]),
    }


def _captured_delivery(row, context, directory, update, peer, *, steward=None):
    """Prove both the unchanged manifest and its exact receipt by the successor."""
    digest = update["digest"]
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        return "handoff-context-unreadable"
    try:
        if _handoff_file_hash(directory / f"manifest-{digest}.json") != digest:
            return "handoff-context-original-changed"
    except FileNotFoundError:
        return "handoff-context-history-pending"
    message = peer._read_pending(update["ref"])
    successor = context["successor"]
    if (not message or message.get("body_sha256") != update["body_sha256"]
            or message.get("refs") != ["handoff-context-followup", update.get("card_ref", row["ref"])]
            or not peer._same_transfer_session(message.get("from"), context["predecessor"])
            or not peer._same_transfer_session(message.get("to"), successor)):
        return "handoff-context-transfer-pending"
    if message["state"] == "received":
        proof = peer._validated_pending_receiver_proof(message) or {}
        return "" if peer._same_transfer_session(proof.get("effective_recipient"), successor) \
            else "handoff-context-transfer-pending"
    if steward is not None and steward._schedule_message_obligation(
            message, successor.get("pane") or "", successor.get("pane")) is None:
        return "handoff-context-transfer-pending"
    return "handoff-context-carrying"


def _named_handoff_message(ref, kind, body, sender, recipient, *, steward, context=None, manifest=None):
    """Retain a handoff message on the existing courier and reuse any already sealed copy."""
    peer = steward.peer_message
    refs = ["handoff-context-" + kind, ref]
    source, target = ({k: endpoint[k] for k in ("harness", "session_id")} for endpoint in (sender, recipient))
    hashes = {hashlib.sha256(body.rstrip("\n").encode("utf-8")).hexdigest()}
    if manifest is not None:
        ui = st._ui_module()
        # Existing messages keep the catalog rendering's source hash after receipt.
        hashes.update(hashlib.sha256(ui.text("handoff.context.manifest", lang, **manifest)
                                      .rstrip("\n").encode("utf-8")).hexdigest()
                      for lang in ui.LANGUAGES)

    def matches(row):
        if (not peer._same_transfer_session(row.get("from"), source)
                or not peer._same_transfer_session(row.get("to"), target)):
            return False
        same_body = row.get("source_sha256") in hashes
        if row.get("refs") == refs:
            return same_body
        old_refs = row.get("refs") or []
        if len(old_refs) != 2 or old_refs[0] != refs[0] or (manifest is None and not same_body):
            return False
        old = peer._read_pending(old_refs[1]) or {}
        old_context = handoff_as_read(old) or {}
        accepted = old.get("acceptance") or {}
        if (accepted.get("read_and_accepted") is not True
                or not all(peer._same_transfer_session(old_context.get(side), context[side])
                           and _same_handoff_window(old_context[side], context[side])
                           for side in ("predecessor", "successor"))):
            return False
        if manifest is None:
            return same_body
        if (old_context.get("capture") != context["capture"]
                or not all(steward._handoff_lifetime_valid(context[side].get("foreground"))
                           for side in ("predecessor", "successor"))):
            return False
        update = accepted.get("captured_update") or {}
        return same_body or (update.get("digest") == manifest["digest"]
                             and update.get("ref") == row["ref"]
                             and update.get("body_sha256") == row.get("body_sha256"))
    # A hook may already have received a row published just before an interrupted acceptance.
    row = next((r for r in peer._pending_rows(recipient=target, sender=source, received_match=matches)
                if matches(r)), None)
    if row is None:
        _text, message_ref = peer.prepare_peer_message(body, source, target, refs=refs, defer=True,
                                                      receipt="handoff-context-" + kind)
        row = peer._read_pending(message_ref)
    if not row or not matches(row):
        raise ValueError("handoff-context-message-unavailable")
    return row


def _carry_named_context(ref, row, context, acceptance, *, steward, source_gone=False):
    peer = steward.peer_message
    reason, snapshot = _handoff_context_change(row, context, peer=peer, source_gone=source_gone)
    if not snapshot:
        return reason
    if not context.get("capture"):
        return "handoff-context-transfer-pending"  # no originals of its own to list yet; the next look opens them
    if _handoff_window_gone(context["successor"], steward):
        return "handoff-context-transfer-pending"
    directory, digest = snapshot["directory"], snapshot["digest"]
    pending_ref = None
    if update := acceptance.get("captured_update"):
        waiting = _captured_delivery(row, context, directory, update, peer, steward=steward)
        if update["digest"] == digest or waiting and not source_gone:
            return waiting
        if waiting:
            pending_ref = update["ref"]
    path = directory / f"manifest-{digest}.json"
    if snapshot["card"]:
        st.publish_handoff_file(snapshot["card_path"], snapshot["card"]["body"].rstrip("\n").encode("utf-8"))
    st.publish_handoff_file(path, snapshot["payload"])
    manifest = {"path": str(path), "digest": digest, "after": context["prompt_seq"], "through": snapshot["seq"]}
    body = st._ui_translator()("handoff.context.manifest", **manifest)
    first_kept = st.read_json(directory / "recent-from.json") if context.get("same_seat") else None
    if type(first_kept) is int and first_kept > context["prompt_seq"] + 1:
        body += " " + st._ui_translator()("handoff.context.not_kept", first=context["prompt_seq"] + 1,
                                          last=first_kept - 1)
    try:
        # Two acceptances can hold different card locks for the same publication.
        with steward._retire_source_lock(context["predecessor"]):
            message = _named_handoff_message(ref, "followup", body, context["predecessor"], context["successor"],
                                             steward=steward, context=context, manifest=manifest)
            update = {"ref": message["ref"], "digest": digest, "body_sha256": message["body_sha256"],
                      "card_ref": message["refs"][1], "reserve": not snapshot["card"]}
            if pending_ref:
                update["prior_ref"] = pending_ref
            acceptance["captured_update"] = update
            peer._save_pending(row)
    except (OSError, ValueError):
        return "handoff-context-transfer-pending"
    return _captured_delivery(row, context, directory, update, peer, steward=steward)


def _tell_named_handoff_wait(ref, row, context, reason, *, steward):
    peer = steward.peer_message
    predecessor, successor = context["predecessor"], context["successor"]
    with steward._retire_source_lock(predecessor):
        if _handoff_window_gone(predecessor, steward):
            return
        waits = row["acceptance"].setdefault("context_wait", {})
        told = waits.setdefault(reason, {})
        text = "handoff.context." + ("refresh_notice" if reason in _HANDOFF_HELD else "wait_notice")
        body = st._ui_translator()(text, why=_named_retire_why(reason, steward))
        for side, sender, recipient in (("source", successor, predecessor), ("successor", predecessor, successor)):
            if side == "successor" and _handoff_window_gone(recipient, steward):
                continue
            message = peer._read_pending(told[side]) if side in told else None
            if not message:
                message = _named_handoff_message(ref, "wait", body, sender, recipient,
                                                 steward=steward, context=context)
                told[side] = message["ref"]
                peer._save_pending(row)
            if message["state"] != "received" and not peer.handoff_message_settled(message):
                steward._schedule_message_obligation(message, recipient.get("pane") or "", recipient.get("pane"))


# Why no exit is booked although the seat moved on: a window that is not known at all (a person closes
# it), or one whose process is not read yet (every later look reads it again).
_NO_WINDOW, _WINDOW_UNREAD = "handoff-physical-endpoint-unavailable", "handoff-original-lifetime-unavailable"


def _handoff_window_wait(context, steward):
    """Which of the two keeps this handoff's exit unbooked, else ``""``."""
    windows = [context["predecessor"], context["successor"]]
    if not all(window.get("pane") for window in windows):
        return _NO_WINDOW
    return "" if all(steward._handoff_lifetime_valid(window.get("foreground")) for window in windows) \
        else _WINDOW_UNREAD


def _reread_handoff_windows(row, context, *, steward):
    """Look again at the windows whose process is still missing: ``(context, source_gone)``.

    A process found now is kept with the acceptance and is this handoff's own from then on."""
    accepted, found, source_gone = row.get("acceptance") or {}, {}, False
    if not accepted.get("settled"):
        old_namespace = steward._PEER_NAMESPACE
        steward._PEER_NAMESPACE = row.get("namespace") or old_namespace
        try:
            for side in ("predecessor", "successor"):
                if not steward._handoff_lifetime_valid(context[side].get("foreground")):
                    state, exact = steward._reread_window(context[side], row["created"])
                    if state == "same":
                        found[side] = exact
                    elif side == "predecessor":
                        source_gone = state == "gone"
        finally:
            steward._PEER_NAMESPACE = old_namespace
    if found:
        row["acceptance"] = dict(accepted, windows={**(accepted.get("windows") or {}), **found})
        steward.peer_message._save_pending(row)
        context = _handoff_context(row, peer=steward.peer_message)[0]
    return context, source_gone


def _handoff_window_gone(endpoint, steward):
    return bool(endpoint.get("pane")) and steward._retire_subject_state(
        {"intent": {"identity": endpoint}}) == "gone"


def _same_handoff_window(left, right):
    return (all(left.get(key) == right.get(key) for key in ("server", "pane"))
            and all((left.get("foreground") or {}).get(key) == (right.get("foreground") or {}).get(key)
                    for key in ("pid", "start")))


def _settle_handoff_messages(ref, acceptance, predecessor, successor, *, peer, source_gone):
    if source_gone:
        peer.settle_handoff_message(acceptance.get("reply_ref") or peer.acceptance_reply_ref(ref),
                                    [ref], successor, predecessor)
    for notice in (acceptance.get("context_wait") or {}).values():
        for side, sender, recipient in (("source", successor, predecessor), ("successor", predecessor, successor)):
            if (source_gone or side == "successor") and notice.get(side):
                # A second card can refer to the first card's single wait.
                peer.settle_handoff_message(notice[side], ["handoff-context-wait"], sender, recipient)


def _capture_from_saved(ref, context, acceptance, *, live):
    """A card whose handoff opened no capture (the last version's same-seat ones): what its session still has saved stands in."""
    if not context.get("capture") and (live or context.get("same_seat")):
        if kept := st.keep_recent_handoff_inputs(context, ref, live=live):
            acceptance["capture"] = kept
            return dict(context, capture=kept)
    return context


def _completed_handoff_retire(acceptance, context, steward):
    if acceptance.get("settled") and acceptance.get("retire_result") == "target-already-gone":
        return "target-already-gone"
    retire_id = acceptance.get("retire_id")
    if not retire_id:
        return None
    duty = steward.peer_obligations.ObligationStore().get(retire_id)
    intent = (duty or {}).get("intent") or {}
    identity = intent.get("identity") or {}
    if (duty and duty.get("state") == "complete" and intent.get("kind") == "retire"
            and duty.get("result") in {"normal-exit", "target-already-gone"}
            and all(identity.get(k) == context["predecessor"].get(k)
                    for k in ("server", "pane", "harness", "session_id"))
            and (context.get("same_seat") or not isinstance(context.get("source_seat"), dict)
                 or _same_handoff_window(identity, context["predecessor"]))
            and steward._retire_requester_matches(duty, context["requester"])):
        return duty["result"]
    return None


def _settle_accepted_handoff(ref, row, context, successor, *, steward, replay=False):
    """Replay the existing accepted row through its writer, reply, and retire duties."""
    peer = steward.peer_message
    if (row.get("acceptance") or {}).get("read_and_accepted") is not True:
        raise ValueError("handoff-acceptance-not-recorded")
    context, source_gone = _reread_handoff_windows(row, context, steward=steward)
    predecessor, successor = context["predecessor"], context["successor"]
    previous_acceptance = row["acceptance"]
    acceptance = dict(previous_acceptance)
    store = steward.peer_obligations.ObligationStore()
    # Whatever reaches the old window until it ends goes on to the successor, so that end settles the
    # handoff. A row from before the source seat was recorded is settled by its booked retire alone.
    carries, same_seat = isinstance(context.get("source_seat"), dict), bool(context.get("same_seat"))
    settles = carries or any(row["handoff"][side].get("foreground") is None for side in ("predecessor", "successor"))
    if carries and not acceptance.get("retire_id"):
        with contextlib.suppress(ValueError):  # another requester's close is not this handoff's
            other = steward._matching_handoff_retire(store, predecessor, context["requester"])
            closed = ((other or {}).get("intent") or {}).get("identity") or {}
            if (other and other.get("state") == "complete"
                    and steward._same_window(closed.get("foreground"), predecessor.get("foreground"))):
                acceptance["retire_id"] = other["id"]  # a newer card of the same two windows closed it
    completed = _completed_handoff_retire(acceptance, context, steward) if settles else None
    source_gone = source_gone or settles and (completed is not None or _handoff_window_gone(predecessor, steward))
    if settles and (source_gone or _handoff_window_gone(successor, steward)):
        _settle_handoff_messages(ref, acceptance, predecessor, successor, peer=peer, source_gone=source_gone)
    if replay and not source_gone and predecessor.get("pane") and successor.get("pane"):
        with steward._retire_source_lock(predecessor):
            steward._bind_existing_handoff_retire(store, predecessor, context["requester"], ref)
    successor_pane = successor.get("pane") or ""
    if steward._schedule_message_obligation(row, successor_pane, successor_pane,
                                           handoff_acceptance=True) is None:
        raise ValueError("handoff-acceptance-continuation-unavailable")
    import dispatch_seat_handover as handover
    if successor_pane:
        seat_env = steward._herdr_env_for_server(successor.get("server") or "default")
        successor_seat = st._pane_seat_of(successor_pane, endpoint=st._endpoint_scope(seat_env),
                                         socket_path=seat_env.get("HERDR_SOCKET_PATH", ""))
    else:
        successor_seat = st.session_seat(st.seat_for_project(successor["harness"], ""),
                                         successor["harness"], successor["session_id"])
    try:
        relation = handover.record_retire_handover(
            predecessor_sid=context["predecessor"]["session_id"],
            predecessor_harness=context["predecessor"]["harness"],
            successor_sid=successor["session_id"], successor_harness=successor["harness"],
            env=os.environ, successor_seat=successor_seat, after=context.get("after"),
            again=row["created"] if context.get("same_seat") and "supervision_moved" not in acceptance else None)
    except handover.RegistryUnreadable as exc:
        # The acceptance itself is already durable. Its binding handover is
        # unknown, not empty, so leave the continuation unsettled: the existing
        # accepted-duty replay retries it on the next observation.
        raise ValueError("handoff-registry-unreadable") from exc

    if relation is None and not source_gone:
        raise ValueError("handoff-source-not-holder")
    if relation is not None and not acceptance.get("supervision_moved"):
        # Every handoff closes its predecessor, a new window in its seat or one already open, so the
        # supervision goes too; a request or a delegation is no handoff and reaches nothing here.
        # Once per acceptance: what a predecessor that goes on working takes up later is its own. The work
        # has moved now (False), the role below has not (True): a replay for the role moves no work again.
        acceptance["supervision_moved"] = False
        row["acceptance"] = acceptance
        peer._save_pending(row)
        sources = [(context["predecessor"]["harness"], context["predecessor"]["session_id"]),
                   st._handover_origin(relation)]  # a successor that ended held the seat until this one
        try:
            if "supervision_named" not in acceptance:  # accepted before an acceptance named it
                acceptance["supervision_named"] = steward.supervision_scope(predecessor)
                peer._save_pending(row)
            for harness, sid in dict.fromkeys(source for source in sources if source):
                source = {"harness": harness, "session_id": sid}
                # Any other source is over and takes nothing up: what it holds now is what it held.
                steward.hand_over_role(source, successor, successor_seat, acceptance["supervision_named"]
                                       if sid == predecessor["session_id"] else steward.supervision_scope(source))
        except (OSError, ValueError, RuntimeError, st.StateError) as exc:
            raise ValueError("handoff-role-unsettled") from exc  # replayed like an unread registry
        acceptance["supervision_moved"] = True
        del acceptance["supervision_named"]  # in the one save that says it moved
    if source_gone:
        if (relation is not None and completed != "normal-exit" and not acceptance.get("settled")
                and not _handoff_window_gone(successor, steward)):
            context = _capture_from_saved(ref, context, acceptance, live=False)
            row["acceptance"] = acceptance
            # Publish saved originals before closing the capture. The courier
            # keeps its own receipt duty after the physical handoff settles.
            if _carry_named_context(ref, row, context, acceptance, steward=steward, source_gone=True) \
                    == "handoff-context-transfer-pending":
                raise ValueError("handoff-context-transfer-pending")
        st.retire_handoff_capture(context, cancelled_ref=None if completed == "normal-exit" else ref)
        if context.get("same_seat") and completed is None and predecessor.get("name"):
            # No retire runs for this window; its follow-up is what gives the seat's name on.
            steward._take_seat_name({"intent": {"requester": context["requester"], "handoff_ref": ref}}, predecessor)
        acceptance["settled"] = True
        if completed != "normal-exit":
            acceptance["retire_result"] = "target-already-gone"
        acceptance.pop("retire_reason", None)
        row["acceptance"] = acceptance
        if acceptance != previous_acceptance:
            peer._save_pending(row)
        return acceptance
    acceptance["reply_ref"] = peer.schedule_acceptance_reply(
        ref, peer.pending_delivery_recipient(row), row["from"])
    row["acceptance"] = acceptance
    if not carries or acceptance["reply_ref"] != previous_acceptance.get("reply_ref"):
        peer._save_pending(row)
    reply = peer._read_pending(acceptance["reply_ref"])
    if ((not carries or reply["state"] != "received") and steward._schedule_message_obligation(
            reply, context.get("target") or "", context["predecessor"].get("pane")) is None):
        raise ValueError("handoff-reply-continuation-unavailable")
    duty = store.get(acceptance["retire_id"]) if carries and acceptance.get("retire_id") else None
    completed = _completed_handoff_retire(acceptance, context, steward)
    deferred = ""
    if duty and duty.get("state") in {"cancelled", "failed"}:
        # The existing retire controller has settled this window's lifetime. A replay
        # must not open a new retire after the successor has given up the seat.
        acceptance["retire_reason"] = (duty.get("observation") or {}).get("reason") or "retire-stopped"
        acceptance["settled"] = True
        st.retire_handoff_capture(context, cancelled_ref=ref)
    elif not completed:
        deferred = _handoff_window_wait(context, steward)
        if carries and not deferred:
            try:
                if not context.get("capture") and _handoff_context_change(row, context)[0] not in ("", _PERSON_TYPED):
                    context = _capture_from_saved(ref, context, acceptance, live=True)
                deferred = _carry_named_context(ref, row, context, acceptance, steward=steward)
            except (OSError, ValueError, KeyError, TypeError):
                deferred = "handoff-context-unreadable"
        elif same_seat and (held := _handoff_context_deferral(row, context)) in {_PERSON_TYPED, *_HANDOFF_HELD}:
            deferred = held  # only a person ends it, so it is said even while a window is unread
        context_pending = acceptance.get("captured_update") or {}
        can_reserve = deferred == "handoff-context-carrying" and context_pending.get("reserve") is True
        if (not deferred or can_reserve) and not duty:
            acceptance["retire_id"] = steward.reserve_handoff_retire(
                context["target"], context["predecessor"], context["requester"], handoff_ref=ref)
        # The existing acceptance duty continues to carry late input until the
        # retire exits. The retire still checks the frontier immediately before its key.
        acceptance["settled"] = not carries and not deferred and bool(acceptance.get("retire_id"))
        if deferred:
            acceptance["retire_reason"] = deferred
        else:
            acceptance.pop("retire_reason", None)
        observed = ((duty or {}).get("observation") or {}).get("reason") or ""
        # A same-seat successor's own line said what clears by itself; both windows hear only what does not.
        if carries and (deferred in _HANDOFF_HELD - {_NO_WINDOW} if same_seat else
                        deferred or observed.startswith(("bound-registered-work", "registered-"))):
            with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
                _tell_named_handoff_wait(ref, row, context, deferred or observed, steward=steward)
    else:
        acceptance["settled"] = True
        acceptance.pop("retire_reason", None)
        if carries:
            st.retire_handoff_capture(context)
    row["acceptance"] = acceptance
    if not carries or acceptance != previous_acceptance:
        peer._save_pending(row)
    return acceptance


def resume_handoff_acceptance(ref, *, steward=None):
    """Finish a durable explicit acceptance after interruption, without a new identity claim."""
    steward = steward or _handoff_steward()
    peer = steward.peer_message
    with peer.pending_lock(ref):
        row = peer._read_pending(ref)
        context, _predecessor, successor, _requester, _target = _handoff_context(row, peer=peer)
        return _settle_accepted_handoff(ref, row, context, successor, steward=steward, replay=True)


def _handoff_delivered(row):
    """Whether the card was handed to the successor's input at all.

    A ``pending`` row was never given to any carrier. Once queued, steered or
    written, the successor can see it before its receipt is confirmed (OpenCode
    confirms ``received`` from native history after the turn), so only a row
    still ``pending`` counts as undelivered.
    """
    return row.get("state") != "pending"


# The person typed in the old window of a same-seat handoff after its card: only another handoff closes it.
_PERSON_TYPED = "handoff-context-new-input"
# The user's words for what an old window still waits on, by the retire's own reason families.
_HANDOFF_WAITS = {"draft": "draft", "draft-unknown": "draft", "form": "form", "work": "work",
                  "process-live": "work", "route-open": "work", "delivery-unread": "work"}
# No later look clears these, so no line promises the old window closes by itself; the why says what to do.
_HANDOFF_HELD = frozenset((
    "handoff-context-history-pending", "handoff-context-history-expired", "handoff-context-input-unobserved",
    "handoff-context-original-changed", "handoff-context-unreadable", _NO_WINDOW))


def _with_unread_window(said, wait):
    """``said`` plus what a missing window or process (``_handoff_window_wait``) means for the old window."""
    key = {_WINDOW_UNREAD: "retrying", _NO_WINDOW: "by_hand"}.get(wait)
    return " ".join(filter(None, (said, key and st._ui_translator()("handoff.unread." + key))))


def _seat_taken_line(state, reason, steward):
    """The one line a same-seat successor shows the user: the old window closes, or why not yet."""
    t = st._ui_translator()
    if state in ("waiting", "kept") and reason in _HANDOFF_HELD:
        return t("handoff.say.held", why=_named_retire_why(reason, steward))
    if reason == _PERSON_TYPED:
        return t("handoff.say.stale")
    if state == "waiting" or reason in ("handoff-context-carrying", "handoff-context-transfer-pending"):
        return t("handoff.say.waiting", why=_named_retire_why(reason, steward))
    return t("handoff.say." + state, reason=reason)


def _named_retire_why(reason, steward):
    family = {
        "handoff-context-carrying": "context_carrying",
        "handoff-context-history-pending": "context_history",
        "handoff-context-history-expired": "context_expired",
        "handoff-context-input-unobserved": "context_unobserved",
        "handoff-context-original-changed": "context_changed",
        "handoff-context-unreadable": "context_unconfirmed",
        "handoff-context-transfer-pending": "context_transfer",
        _NO_WINDOW: "context_unconfirmed",
        _WINDOW_UNREAD: "other",
    }.get(reason)
    if not family:
        family = ("turn" if reason.startswith(("agent-", "native-turn"))
                  else "work" if reason.startswith(("bound-registered-work", "registered-"))
                  else _HANDOFF_WAITS.get(steward._RETIRE_WAITS.get(reason, ""), "other"))
    return st._ui_translator()("handoff.why." + family, reason=reason)


def accept_handoff(ref, caller, *, steward=None):
    """The agent explicitly asserts it read the card/docs and accepts this transfer."""
    seat, harness, sid = caller
    steward = steward or _handoff_steward()
    peer = steward.peer_message
    row = peer._read_pending(ref)
    if isinstance(row, dict) and peer.pending_delivery_recipient(row) is None:
        # A new Codex shows its thread only after its first prompt hook ran, so that hook could not
        # tie the card to the session. The same receipt, with the same window proof, is asked again.
        peer.receive_peer_message(row.get("text") or "", {"harness": harness, "session_id": sid})
    with peer.pending_lock(ref):
        row = peer._read_pending(ref)
        context, successor = validate_handoff_receiver(row, caller, steward=steward)
        if (row.get("acceptance") or {}).get("read_and_accepted") is not True \
                and not _handoff_delivered(row):
            # Acceptance says the successor read this card; a card that never
            # reached it is not recorded as read. The courier keeps delivering it.
            line = "accepted=false reason=handoff-not-delivered"
            if not context.get("same_seat"):
                line += "\nsay=" + st._ui_translator()("handoff.named.awaiting_delivery")
            return line, 5
        # Receipt callbacks never set this. Keep progress in the existing row.
        # Register recovery before recording acceptance. Until that explicit
        # record exists the runner waits; it can never infer agent approval.
        if steward._schedule_message_obligation(row, successor.get("pane") or "", successor.get("pane"),
                                                handoff_acceptance=True) is None:
            raise ValueError("handoff-acceptance-continuation-unavailable")
        acceptance = dict(row.get("acceptance") or {}, read_and_accepted=True)
        predecessor = context["predecessor"]
        if (row.get("acceptance") or {}).get("read_and_accepted") is not True:
            try:  # in the one record with the acceptance: what the old window takes up after it stays its own
                acceptance["supervision_named"] = steward.supervision_scope(predecessor)
            except (OSError, ValueError, RuntimeError, st.StateError) as exc:
                raise ValueError("handoff-role-unsettled") from exc  # not accepted: nothing has moved
        with steward._retire_source_lock(predecessor):
            # Publish the card guard before acceptance can become visible to a
            # normal retire already waiting or between a phase claim and input.
            if (predecessor.get("pane") and successor.get("pane")
                    and (context.get("same_seat") or not isinstance(context.get("source_seat"), dict)
                         or not _handoff_window_gone(predecessor, steward))):
                steward._bind_existing_handoff_retire(steward.peer_obligations.ObligationStore(),
                                                      predecessor, context["requester"], ref)
            row["acceptance"] = acceptance
            peer._save_pending(row)
        acceptance = _settle_accepted_handoff(ref, row, context, successor, steward=steward)
    # Courier/retire runner owns delivery and safe idle execution, separately.
    result = _completed_handoff_retire(acceptance, context, steward)
    retiring = acceptance.get("retire_id") and (not acceptance.get("retire_reason")
               or acceptance["retire_reason"] != _PERSON_TYPED and not acceptance.get("settled"))
    if result or retiring:
        reply = "scheduled" if acceptance.get("reply_ref") and result != "target-already-gone" else "not-required"
        line = f"accepted=true reply={reply} retire=" + (f"complete reason={result}" if result else "reserved")
        if acceptance.get("retire_id"):
            line += " request_id=" + acceptance["retire_id"]
        state, reason = ("closed" if result else "closing"), ""
        if not result:
            try:
                reason = acceptance.get("retire_reason") or steward.retire_waits_on(acceptance["retire_id"])
            except (OSError, ValueError, TypeError, KeyError):
                reason = "observation-unavailable"
            state = "waiting" if reason else state
    else:
        state, reason = "kept", acceptance.get("retire_reason", "handoff-retire-unsettled")
        line = "accepted=true reply=scheduled retire=deferred reason=" + reason
    if state == "kept" and reason == _WINDOW_UNREAD:
        said = st._ui_translator()("handoff.unread.taken")
    elif not context.get("same_seat") and state != "closed":
        why = _named_retire_why(reason, steward) if reason else ""
        key = "say.held" if state == "waiting" and reason in _HANDOFF_HELD else "named." + state
        said = st._ui_translator()("handoff." + key, why=why)
    else:
        said = _seat_taken_line(state, reason, steward)
    if state == "kept" and reason not in _HANDOFF_HELD:  # those lines already say what a person does
        said = _with_unread_window(said, _handoff_window_wait(_handoff_context(row, peer=peer)[0], steward))
    return line + "\nsay=" + said, 0


# How a send's line says that a window or its process was not known when its card was sealed.
_SENT_WINDOW_WAITS = {_WINDOW_UNREAD: "old_window=rechecking", _NO_WINDOW: "old_window=by-hand"}


def sent_window_wait(line):
    """The wait (``_handoff_window_wait``) a send's own line reports, else ``""``."""
    return next((wait for wait, field in _SENT_WINDOW_WAITS.items() if field in line.split()), "")


def named_handoff_report_line(line):
    """Describe the card's transport result before the receiver's explicit acceptance."""
    t = st._ui_translator()
    fields = dict(re.findall(r"(?:^|\s)(prompted|reason|detail)=([^\s]+)", line))
    if fields.get("detail") == "recipient-is-predecessor":
        return t("handoff.named.predecessor")
    reason = fields.get("reason", "unknown")
    outcome = fields.get("prompted")
    unread = sent_window_wait(line)
    if outcome in {"true", "queued"} and unread == _NO_WINDOW:
        return t("handoff.unread.sent_by_hand")  # the lines below promise a close by itself
    if outcome == "true":
        return _with_unread_window(t("handoff.named.sent"), unread)
    if outcome == "queued":
        return _with_unread_window(t("handoff.named.queued", reason=reason), unread)
    if outcome in {"unverified", "unknown", None} and reason != "handoff-registry-unreadable":
        return _with_unread_window(t("handoff.named.unverified", reason=reason), unread)
    return t("handoff.named.refused", reason=reason)


def handoff(seat: "st.Seat", target: str, *, caller=None, card=None) -> tuple[str, int]:
    """(one report line, exit code); the verdict is peer-steward's own typed answer."""
    line, code, _lineage = _handoff_send(seat, target, caller=caller, card=card)
    return line, code


def _handoff_refusal(source, target, after):
    """Why ``source`` cannot hand its seat to ``target`` now (both ``(harness, sid)``), else "". Read only: the
    acceptance is what hands the seat on, and a card that is refused or never arrives has moved nothing."""
    import dispatch_seat_handover as handover
    held, heir = (handover.resolve_recipient("seat-successor", harness=harness, session=sid)
                  for harness, sid in (source, target))
    try:
        handover.current_bindings(*source)  # the registry the acceptance will read
    except (OSError, ValueError):
        return "prompted=unverified reason=handoff-registry-unreadable"
    if "unreadable" in (held.state, heir.state):
        return "prompted=unverified reason=handoff-registry-unreadable"
    if target != source and (heir.harness, heir.session_id) == source:
        return "prompted=false reason=handoff-source-not-holder detail=recipient-is-predecessor"
    if heir.session_id == source[1] or (held.harness, held.session_id) not in (source, target, tuple(after or ())):
        return "prompted=false reason=handoff-source-not-holder"
    return ""


def _handoff_send(seat: "st.Seat", target: str, *, caller=None, sender=None,
                  relayed_by=None, steward=None, successor_candidate=None,
                  same_seat=False, after=None, card=None) -> tuple[str, int, str]:
    with contextlib.ExitStack() as capture:
        return _deliver_handoff(seat, target, caller=caller, sender=sender, relayed_by=relayed_by,
                                steward=steward, successor_candidate=successor_candidate,
                                same_seat=same_seat, after=after, card=card, capture=capture)


def _deliver_handoff(seat, target, *, caller, sender, relayed_by, steward,
                     successor_candidate, same_seat, after, card, capture):
    """Deliver one typed handoff; the seat and its work move when the successor accepts it.

    ``sender`` is the observed predecessor identity for a supervisor-issued
    handoff; it must agree with ``caller`` when both are given. ``steward`` lets
    the caller reuse one peer-steward module instance (and its endpoint state)
    for resolution, start, and this send. The third value says when the ledger
    row is made: ``at-accept``, or ``none`` when no card was made for it.
    """
    injected = injected_executable("HEARTING_TIDY_PEER_STEWARD")
    if injected and sender is not None:
        return "prompted=false reason=handoff-relay-unsupported", 5, "none"
    lineage = "none"
    if not injected:
        steward = steward or _handoff_steward()
        if successor_candidate is None:
            successor_candidate, error, _panes = steward._resolve_prompt_target(target, allow_unselected=True)
            if successor_candidate is None:
                return f"prompted=false reason={error or 'target-identity-unverified'}", 5, "none"
        successor_candidate = dict(successor_candidate, session_id=steward.peer_message.usable_session_id(
            successor_candidate.get("session_id")))
        if sender is not None:
            sender_sid, sender_harness = sender.get("session_id"), sender.get("harness")
            if (caller is not None and (caller[2], caller[1]) != (sender_sid, sender_harness)) \
                    or (sender.get("pane") and seat.pane and sender["pane"] != seat.pane):
                return "prompted=false reason=handoff-predecessor-mismatch", 5, "none"
        else:
            sender_sid, sender_harness = (caller[2], caller[1]) if caller else steward._current_session_identity()
        if not sender_sid or sender_harness not in st.HARNESSES:
            return "prompted=false reason=handoff-predecessor-mismatch", 5, "none"
    supplied = card is not None
    capture_id = (card or {}).get("_handoff_capture")
    if not injected:
        source_seat = st.session_seat(seat, sender_harness, sender_sid)
        if not capture_id:
            # A card that cannot open one still goes: what its session has saved stands in at the acceptance.
            with contextlib.suppress(OSError, ValueError, st.StateError), st.session_state_lock(source_seat):
                if not supplied:
                    card = st.read_latest_card(seat)
                if card and st._native_session_key(sender_harness, sender_sid):
                    capture_id = capture.enter_context(st.handoff_capture_locked(source_seat))
    elif not supplied:
        card = st.read_latest_card(seat)
    if not card or not st.sanitize_body(card.get("body", "")):
        return "prompted=false reason=no-card", 1, "none"   # nothing is sent, so nothing is handed on
    if not injected:
        lineage = "at-accept"
        if successor_candidate.get("session_id"):
            refusal = _handoff_refusal((sender_harness, sender_sid),
                                       (successor_candidate["harness"], successor_candidate["session_id"]), after)
            if refusal:
                return refusal, 5, "none"
    path = st.state_root() / "handoff" / f"{new_id()}.md"
    st.atomic_write(path, (card["body"].rstrip() + "\n").encode("utf-8"))
    prepared_refs = []
    try:
        if injected:
            done = subprocess.run([str(injected), "prompt", target, "--body-file", str(path)],
                                  capture_output=True, text=True, timeout=120)
        else:
            import io
            predecessor = {"harness": sender_harness, "session_id": sender_sid,
                           "pane": seat.pane or "", "name": None}
            source_window = steward._retire_request_identity(predecessor, None)
            if seat.pane:
                source_current, _source_error = steward._prompt_current_candidate(
                    seat.pane, expected_harness=sender_harness, expected_sid=sender_sid,
                    require_process_session=True)
                if source_current and source_current.get("_native_session_id") == sender_sid:
                    predecessor = dict(source_current["_identity"], session_id=sender_sid)
                    source_window = steward._read_window_identity(predecessor, info=source_current["_pane_info"])
            successor = dict(successor_candidate["_identity"],
                             session_id=successor_candidate["session_id"])
            successor_foreground = successor_candidate.get("_handoff_foreground")
            if successor_foreground is None:
                successor_foreground = steward._handoff_successor_foreground(successor_candidate)
            context = {"card_generation": card.get("generation"),
                "card_body_sha256": hashlib.sha256(card["body"].rstrip("\n").encode("utf-8")).hexdigest(),
                "target": seat.pane,
                "source_seat": dict(seat.as_dict(), session={"harness": sender_harness, "sid": sender_sid}),
                "prompt_seq": (card.get("prompt_seq", st.read_prompt_seq(seat)) if same_seat
                               else card.get("handoff_prompt_seq", card.get("prompt_seq"))),
                "card_at": st.card_covers_until(card),
                "predecessor": source_window,
                "successor": steward._retire_request_identity(successor, successor_foreground),
                "requester": {"harness": successor["harness"], "session_id": successor["session_id"],
                    "pane": successor["pane"], "server": (steward._HERDR_SESSION or "default")}}
            if relayed_by is not None:
                context["relayed_by"] = {
                    "harness": relayed_by[1] or "unknown",
                    "session_id": relayed_by[0] or None}
            if same_seat:
                context["same_seat"] = True
            if capture_id:
                context["capture"] = capture_id
            if after:
                context["after"] = after
            def prepared(ref):
                peer = steward.peer_message
                with peer.pending_lock(ref):
                    row = peer._read_pending(ref)
                    if row.get("handoff") not in (None, context):
                        raise ValueError("handoff-transfer-conflict")
                    row["handoff"] = context
                    peer._save_pending(row)
                    prepared_refs.append(ref)
                    if capture_id:
                        st.retain_handoff_capture(source_seat, capture_id, ref)
            args = argparse.Namespace(target=target, body_file=str(path), body_stdin=False,
                text=None, no_verify=False, no_trailer=False, wait_idle_ms=0,
                verify_timeout_ms=5000, ref=[])
            prompt_kwargs = dict(
                expected_recipient=(successor["harness"], successor["session_id"]),
                on_prepared=prepared, handoff=context,
                resolved_recipient=successor_candidate)
            if sender is not None:
                prompt_kwargs["sender"] = {"harness": sender_harness, "session_id": sender_sid,
                                           "pane": seat.pane or "", "cwd": sender.get("cwd")}
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = steward.cmd_prompt(args, **prompt_kwargs)
            done = subprocess.CompletedProcess([], code, output.getvalue(), "")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        outcome = "unverified" if not same_seat and (injected or prepared_refs) else "failed"
        return f"prompted={outcome} reason=peer-steward-unavailable detail={type(exc).__name__}", 1, lineage
    finally:
        with contextlib.suppress(OSError):
            os.unlink(path)
    lines = [ln.strip() for ln in done.stdout.splitlines() if ln.strip()]
    verdict = next((ln for ln in lines if ln.startswith("prompted=")), lines[-1] if lines else "prompted=unknown")
    outcome = verdict.split()[0]
    retained, note = False, ""
    if not injected and outcome in ("prompted=queued", "prompted=unverified"):
        for ref in prepared_refs:
            try:
                row = steward.peer_message._read_pending(ref)
            except (OSError, ValueError):
                row = None
            if (row and row.get("handoff") == context
                    and all(row["from"].get(k) == predecessor.get(k) for k in ("harness", "session_id"))
                    and all(row["to"].get(k) == successor.get(k) for k in ("harness", "session_id"))):
                retained = True
                break
    if (done.returncode == 0 and outcome == "prompted=true") or retained:
        if supplied:
            st.mark_card_handed_off(seat, generation=card["generation"])
        else:
            st.mark_card_handed_off(seat)
        if not injected and (wait := _handoff_window_wait(context, steward)):
            note = " " + _SENT_WINDOW_WAITS[wait]
    return f"{verdict} exit={done.returncode}{note}", done.returncode, lineage


def _supervised_line(*, started="false", pane="-", session_id="-", source="-",
                     source_state="-", card="none", transcript="none",
                     lineage="none", verdict):
    """The one result line of a supervisor-issued transfer (D8)."""
    return (f"started={started} pane={pane} session_id={session_id} source={source} "
            f"source_state={source_state} card={card} transcript={transcript} "
            f"lineage={lineage} {verdict}")


def _start_receipt_fields(text):
    return {key: value for key, value in
            re.findall(r"(?:^|\s)(started|pane|session_id)=([^\s]+)", text or "")}


def _handoff_source_cwd(steward, seat, harness, sid):
    """The source session's working directory: its ledger row, then the live pane, then None."""
    row = st.session_summary(seat).get((harness, sid)) or {}
    cwd = row.get("cwd")
    if isinstance(cwd, str) and cwd and os.path.isdir(cwd):
        return cwd
    try:
        cwd = steward._payload_cwd(steward._run_herdr_get(seat.pane))
    except (OSError, TypeError, ValueError):
        cwd = None
    return cwd if isinstance(cwd, str) and cwd and os.path.isdir(cwd) else None


def _supervised_card_plan(seat, harness, sid, *, state):
    """Read-only card/transcript decision before any start (D5/D6).

    Returns ``(body_to_seal, card_status, transcript_status, prompt_seq)``.
    ``body_to_seal`` is None when the existing card goes out unchanged.
    """
    summary = st.session_summary(seat).get((harness, sid)) or {}
    hint = summary.get("transcript") if isinstance(summary.get("transcript"), str) else ""
    transcript = st._lineage_transcript(harness, sid, hint)
    attached = (isinstance(transcript, dict) and transcript.get("status") == "available"
                and bool(transcript.get("path")))
    card = st.read_latest_card(seat)
    card_ok = bool(card and st.sanitize_body(card.get("body", "")))
    frontier = st.read_prompt_seq(seat)
    card_seq = card.get("prompt_seq") if card_ok else None
    card_seq = card_seq if type(card_seq) is int and card_seq >= 0 else None
    working_line = ""
    if state == "working":
        working_line = st._ui_translator()("tidy.runner.still_working", harness=harness, sid=sid[:8])
    previous_line = st.previous_transcript_line(harness, sid, transcript) if attached else ""
    if not card_ok:
        if not attached:
            return None, "none", "none", frontier
        body = "\n".join(part for part in (working_line, previous_line) if part)
        return body, "composed", "attached", frontier
    stale = card_seq is not None and card_seq < frontier
    if stale and attached:
        body = "\n".join(part for part in (working_line, previous_line, card["body"]) if part)
        return body, "composed", "attached", frontier
    if working_line:
        # A working source always changes the body, so it needs its own sealed generation.
        body = "\n".join(part for part in (working_line, card["body"]) if part)
        return body, "composed", "none", card_seq if card_seq is not None else frontier
    if stale:
        return None, "kept-stale", "none", card_seq
    return None, "current", "none", card_seq if card_seq is not None else frontier


def own_seat_handoff(caller, *, kind=None, name=None) -> tuple[str, int]:
    """The calling session hands its own seat to one successor of ``kind`` (its own by default)."""
    _seat, harness, sid = caller
    steward = _handoff_steward()
    # A Codex command runs in the shared service, outside its window: the session's own record has it.
    source = steward._caller_pane() or steward._proven_pane(harness, sid) or f"{harness}:{sid}"
    line, code = supervised_handoff(source, kind=kind or harness, name=name, own=True, named=kind is not None)
    t, started = st._ui_translator(), line.startswith("started=") and not line.startswith("started=false")
    # No lineage at all means it stopped before any card was made for the new session.
    sent = "lineage=none" not in line and (
        code == 0 or "prompted=queued" in line or "prompted=unverified" in line)
    reason = (re.search(r"\breason=(\S+)", line) or [None, "unknown"])[1]
    # Hearting types nothing into a Claude window outside the session shell: its first input brings the card.
    waits = reason == "awaiting-native-callback" and "to_harness=claude" in line
    said = t("handoff.say." + ("needs_input" if sent and waits else "sent" if sent else
                               "not_sent" if started else "not_started"), reason=reason)
    return line + "\nsay=" + _with_unread_window(said, sent_window_wait(line)), code


def _window_awaiting_acceptance(steward, harness, sid, kind):
    """The pane of the newest window still there that has a card of this session's own handoff and has not taken
    the seat over, or None. ``kind``: only one of the harness the person named."""
    peer = steward.peer_message
    cards = [row for row in peer._pending_rows(sender={"harness": harness, "session_id": sid},
                                               received_match=lambda row: bool(row.get("handoff")))
             if (row.get("handoff") or {}).get("same_seat") and not peer._closed_undeliverable(row)]
    for row in sorted(cards, key=lambda card: card["created"], reverse=True):
        window = row["handoff"]["successor"]
        process = window.get("foreground") or {}
        over = (steward._heir_ended(window) if window.get("session_id") else  # one with no session yet: its process
                not (steward._handoff_lifetime_valid(process)
                     and steward._pid_identity_ok(process["pid"], process["start"])))
        if kind in (None, window["harness"]) and not over:
            return window.get("pane")
    return None


def supervised_handoff(source: str, *, kind=None, target=None, name=None, own=False,
                       named=True) -> tuple[str, int]:
    """One seat transfer: name the source and its successor harness.

    ``own``: the source runs this itself (`own_seat_handoff`); it is mid-turn by definition and
    does not supervise the window it starts. ``named``: the person chose ``kind``; an
    unnamed one is the source's own. Steps are: resolve the source, judge
    card/transcript state read-only, start the successor in the source's own cell (``--kind``;
    a source that already has its successor sends that one the newer card instead),
    re-resolve that successor, seal a card
    generation only when the body changed, then run the existing typed handoff.
    A start failure writes no card generation, lineage row, pending message or
    retry notice, and this function never retries on its own.
    """
    steward = _handoff_steward()
    relayed_by = steward._current_session_identity()
    candidate, error, _panes = steward._resolve_prompt_target(source)
    if candidate is None:
        return _supervised_line(
            verdict=f"prompted=false reason={error or 'target-identity-unverified'}"), 5
    observed, _observed_error = steward._prompt_current_candidate(
        candidate["pane"], expected_harness=candidate["harness"],
        expected_sid=candidate["session_id"], require_process_session=True,
        target_observation=(candidate["state"], candidate.get("_identity")))
    if observed is None:
        return _supervised_line(
            source=f"{candidate['harness']}:{str(candidate.get('session_id') or '')[:8]}",
            source_state=candidate.get("state") or "-",
            verdict="prompted=false reason=handoff-predecessor-mismatch"), 5
    p_harness, p_sid, p_pane = observed["harness"], observed["session_id"], observed["pane"]
    p_seat = st.session_seat(
        st._pane_seat_of(p_pane, endpoint=st._endpoint_scope(os.environ)), p_harness, p_sid)
    source_label = f"{p_harness}:{p_sid[:8]}"
    state, _state_source = steward._effective_retire_state(observed["state"], observed["_identity"])
    cwd = _handoff_source_cwd(steward, p_seat, p_harness, p_sid)
    try:
        planned = st.now_epoch()
        body, card_status, transcript_status, prompt_seq = _supervised_card_plan(
            p_seat, p_harness, p_sid, state="idle" if own else state)
    except (OSError, ValueError, TypeError):
        return _supervised_line(source=source_label, source_state=state,
                                verdict="prompted=false reason=handoff-card-unreadable"), 5
    if card_status == "none":
        return _supervised_line(source=source_label, source_state=state,
                                verdict="prompted=false reason=no-card"), 1

    started = "existing"
    successor = None
    start_sid = None
    same_seat, after = kind is not None, None
    if same_seat:
        import dispatch_seat_handover as handover
        heir = handover.resolve_recipient("seat-successor", session=p_sid, harness=p_harness)
        own_window = {"server": steward._HERDR_SESSION or "default", "pane": p_pane,
                      "harness": p_harness, "session_id": p_sid}
        if heir.state == "confirmed" and steward._session_ended(heir.harness, heir.session_id):
            # That handoff was taken back by closing its window: this one starts over from there. Asked
            # once: the runtime starting below can leave the same question unanswered for a moment.
            after = [heir.harness, heir.session_id]
            steward.end_heirless_retires(own_window)
        elif heir.state == "confirmed":
            kind, target = None, steward._proven_pane(heir.harness, heir.session_id)
            if target is None:  # handed on already, to a session with no window now: open no second one
                return _supervised_line(source=source_label, source_state=state, card=card_status,
                                        transcript=transcript_status,
                                        verdict="prompted=false reason=handoff-source-not-holder"), 5
            steward.end_heirless_retires(own_window, (heir.harness, heir.session_id))
        elif waiting := _window_awaiting_acceptance(steward, p_harness, p_sid, kind if named else None):
            kind, target = None, waiting
    if kind is not None:
        start_args = argparse.Namespace(
            name=name or steward.successor_placeholder(kind, p_sid), kind=kind, pane=None, beside=p_pane,
            cwd=cwd, permission_mode=None, same_cell=True, own_seat=own)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = steward.cmd_start(start_args, retain_failure=False)
        receipt = output.getvalue()
        fields = _start_receipt_fields(receipt)
        start_pane = fields.get("pane") or "-"
        start_sid = fields.get("session_id")
        start_sid = None if start_sid in (None, "-") else start_sid
        if code != 0:
            lines = [ln.strip() for ln in receipt.splitlines() if ln.strip()]
            failure = next((ln for ln in lines if ln.startswith("started=")), "")
            for line in lines:
                if line != failure:
                    print(line)
            return (failure or "started=false reason=start-unknown"), 1
        started = "true"
        for line in receipt.splitlines():
            if line.strip() and not line.strip().startswith("started="):
                print(line.strip())
        deadline = time.monotonic() + SUPERVISED_START_WAIT
        while True:
            successor, resolve_error, _ = steward._resolve_prompt_target(start_pane)
            if successor is not None:
                successor["session_id"] = steward.peer_message.usable_session_id(successor.get("session_id"))
                if (successor["harness"] != kind
                        or (start_sid and successor.get("session_id") not in (None, start_sid))):
                    successor, resolve_error = None, "target-identity-changed"
                elif successor.get("session_id"):
                    break
                elif not start_sid:
                    foreground = steward._handoff_successor_foreground(successor)
                    if steward._handoff_lifetime_valid(foreground):
                        successor["_handoff_foreground"] = foreground
                        break
                    successor, resolve_error = None, "target-identity-unverified"
                else:
                    successor, resolve_error = None, "target-identity-unverified"
            if resolve_error not in ("target-observation-unavailable", "target-identity-unverified"):
                break
            if time.monotonic() >= deadline:
                break
            time.sleep(SUPERVISED_START_POLL)
        if successor is None:
            return _supervised_line(
                started=started, pane=start_pane, session_id=start_sid or "-",
                source=source_label, source_state=state, card=card_status,
                transcript=transcript_status,
                verdict=f"prompted=false reason={resolve_error or 'target-observation-unavailable'}"), 5
    else:
        successor, error, _ = steward._resolve_prompt_target(target, allow_unselected=True)
        if successor is None:
            return _supervised_line(
                source=source_label, source_state=state, card=card_status,
                transcript=transcript_status,
                verdict=f"prompted=false reason={error or 'target-identity-unverified'}"), 5
        successor["session_id"] = steward.peer_message.usable_session_id(successor.get("session_id"))

    with contextlib.ExitStack() as capture:
        saved = None
        if card_status == "composed":
            try:
                saved = st.write_session_card(p_seat, p_harness, p_sid, body, cwd=cwd or "",
                                              prompt_seq=prompt_seq, capture=None if same_seat else capture,
                                              # Without the conversation file these are the earlier card's words.
                                              covers_until=planned if transcript_status == "attached" else
                                              min(planned, st.card_covers_until(st.read_latest_card(p_seat) or {})))
            except (OSError, ValueError):
                return _supervised_line(
                    started=started, pane=successor["pane"],
                    session_id=successor.get("session_id") or start_sid or "-",
                    source=source_label, source_state=state, card=card_status,
                    transcript=transcript_status,
                    verdict="prompted=false reason=handoff-card-write-failed"), 1

        line, code, lineage = _handoff_send(
            p_seat, successor["pane"], caller=(p_seat, p_harness, p_sid),
            sender={"harness": p_harness, "session_id": p_sid, "pane": p_pane, "cwd": cwd},
            relayed_by=None if own else relayed_by, steward=steward, successor_candidate=successor,
            same_seat=same_seat, after=after, card=None if same_seat else saved)
    verdict = line if " exit=" in line else f"{line} exit={code}"
    return _supervised_line(
        started=started, pane=successor["pane"],
        session_id=successor.get("session_id") or start_sid or "-",
        source=source_label, source_state=state, card=card_status,
        transcript=transcript_status, lineage=lineage, verdict=verdict), code


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="session_tidy_runner.py", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    runner = sub.add_parser("run", help="process the queue (started detached by enqueue)")
    runner.add_argument("--queue-id", required=True)
    args = parser.parse_args(argv)
    try:
        return run(args.queue_id)
    except BaseException:  # noqa: BLE001 - a detached runner has nobody to tell
        return 0


if __name__ == "__main__":
    sys.exit(main())
