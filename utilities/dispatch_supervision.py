"""Shared wait ownership and durable, non-terminal parent handback.

The canonical registry owns outcomes. This controller schedules bounded recovery
and keeps waiting; its timeout never authorizes killing a worker or retrying it.
The existing pending-delivery queue owns a notice until a carrier accepts it.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from collections import OrderedDict
import base64
import threading
import hashlib
import glob
import fcntl
import json
import math
import os
from pathlib import Path
import re
import shlex
import sys
import tempfile
import time
from typing import Callable, Iterable

from dispatch_attempt_policy import decide_attempt, terminal_conflict_digest
from dispatch_receipt_identity import receipt_digest
from dispatch_registry_cache import registry_view
from foreground_activity import BLOCKING_COMMAND_MAX_SECONDS
import dispatch_pending_delivery as pending_delivery
import notice_text
from capacity_auto_resume import UNIT_CAPACITY_PAUSE

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

KIND = "supervision"
REASONS = frozenset({"owner-input-undelivered", "no-progress", "attempt-stalled", "process-unverifiable", "join-deadline", "supervisor-exited", "join-observer-failed", "terminal-evidence-conflict", "workflow-completion-pending", "closure-blocked", "watch-deadline", "receiver-unavailable", "answer-awaiting-parent", "parent-session-ended", UNIT_CAPACITY_PAUSE})
# Notices that only say "still waiting / cannot classify": confirmed execution is not a reason to ask anyone.
CONFIRMED_WAIT_REASONS = frozenset({"join-deadline", "process-unverifiable"})
# Notices a closure judgement writes about a completed execution.
CLOSURE_REASONS = frozenset({"workflow-completion-pending", "closure-blocked"})
# Another session answered a BLOCKED owner; only the route's parent launches the continuation.
ANSWER_AWAITING_PARENT = "answer-awaiting-parent"


class SupervisionError(ValueError):
    pass


class StopWaiting(RuntimeError):
    """Abort a managed wait without recording a delivery notice or row change."""


_ROUTE_ATTENTION_READ = ContextVar("supervision_route_attention_read", default=None)
_PASSIVE_ROUTE_DOCUMENTS = OrderedDict()
_PASSIVE_ROUTE_LOCK = threading.RLock()


def _read_route_document(path):
    """Borrow only pure JSON/hash work; no dynamic advisory result is cached."""
    if _ROUTE_ATTENTION_READ.get() is None:
        return json.loads(path.read_text(encoding='utf-8')), None
    def signature():
        st = path.stat()
        return (st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    key, before = str(path), signature()
    with _PASSIVE_ROUTE_LOCK:
        previous = _PASSIVE_ROUTE_DOCUMENTS.get(key)
        if previous is not None and previous['signature'] == before:
            _PASSIVE_ROUTE_DOCUMENTS.move_to_end(key)
            return previous['document'], previous
    document = json.loads(path.read_text(encoding='utf-8'))
    entry = {'signature': before, 'document': document, 'hash': None}
    if before == signature() and before[3] <= 1024 * 1024:
        with _PASSIVE_ROUTE_LOCK:
            _PASSIVE_ROUTE_DOCUMENTS[key] = entry
            _PASSIVE_ROUTE_DOCUMENTS.move_to_end(key)
            while (len(_PASSIVE_ROUTE_DOCUMENTS) > 128
                   or sum(value['signature'][3] for value in _PASSIVE_ROUTE_DOCUMENTS.values()) > 16 * 1024 * 1024):
                _PASSIVE_ROUTE_DOCUMENTS.popitem(last=False)
    return document, entry


def passive_read_context():
    """The current display scan's context; None outside its explicit scope."""
    return _ROUTE_ATTENTION_READ.get()


@contextmanager
def route_attention_read_scope():
    """Reuse lineage only within one passive display scan, never across effects."""
    if _ROUTE_ATTENTION_READ.get() is not None:
        yield
        return
    from peer_read_context import PeerReadContext
    context = PeerReadContext()
    token = _ROUTE_ATTENTION_READ.set(context)
    try:
        with context.pinned_lineage():
            yield
    finally:
        _ROUTE_ATTENTION_READ.reset(token)


def scoped_file_signature(metadata, worktree=""):
    """Bounded signature of declared write-scope paths; never reads file prose."""
    entries = []
    roots = []
    for raw_root in (worktree, metadata.get("artifact_root", "")):
        root = Path(raw_root)
        if root.is_absolute() and root not in roots:
            roots.append(root)
    declared = metadata.get("write_scope", "").split(";")
    route_file = Path(metadata.get("route_file", ""))
    if route_file.is_absolute() and route_file.is_file():
        cycle_root = route_file.parent.parent if route_file.parent.name == "_internal" else route_file.parent
        if cycle_root not in roots:
            roots.append(cycle_root)
        try:
            route, _entry = _read_route_document(route_file)
            node = next((item for item in route.get("nodes", [])
                         if item.get("id") == metadata.get("route_node")), {})
            declared.extend(str(item) for item in node.get("outputs", []))
        except (OSError, TypeError, ValueError):
            pass
    for raw in declared:
        raw = raw.strip()
        if not raw:
            continue
        relative = not Path(raw).is_absolute()
        if relative and ".." in Path(raw).parts:
            continue
        patterns = [raw] if not relative else [str(root / raw) for root in roots]
        for pattern in patterns:
            candidates = glob.iglob(pattern, recursive=True) if glob.has_magic(pattern) else iter((pattern,))
            for candidate in candidates:
                item = Path(candidate)
                nested = item.rglob("*") if item.is_dir() and not glob.has_magic(pattern) else (item,)
                for item in nested:
                    if not item.is_file():
                        continue
                    if relative:
                        try:
                            resolved = item.resolve(strict=False)
                            if not any(_inside_root(resolved, root) for root in roots):
                                continue
                        except OSError:
                            continue
                    try:
                        stat = item.stat()
                    except OSError:
                        continue
                    entries.append((str(item), stat.st_size, stat.st_mtime_ns))
                    if len(entries) >= 256:
                        break
                if len(entries) >= 256:
                    break
            if len(entries) >= 256:
                break
        if len(entries) >= 256:
            break
    if not entries:
        return ""
    return hashlib.sha256(json.dumps(sorted(entries), separators=(",", ":")).encode()).hexdigest()


def _inside_root(path, root):
    try:
        path.relative_to(root.resolve(strict=False))
        return True
    except ValueError:
        return False


def _tool_event_source(metadata, log_path):
    """The file that carries the owner's tool rows.

    A supervised Claude owner's attempt log is a receipt log with control rows
    only; it announces the child session whose own transcript has the tool
    rows. The summary follower already resolves that transcript the same way.
    """
    try:
        from dispatch_summary import announced_session, session_transcript
        decided, announced = announced_session(log_path)
        if (not decided or not isinstance(announced, dict) or announced.get("invalid")
                or announced.get("runtime")):
            return log_path
        runtime_home = metadata.get("runtime_home") or None
        return session_transcript(announced, runtime_home=runtime_home) or log_path
    except (ImportError, OSError, ValueError, TypeError):
        return log_path


def runtime_tool_progress(metadata, previous=None):
    """Read only the latest bounded native tool identity, never transcript prose.

    A call still in flight outranks a later sibling's result: parallel calls
    (two subagents, or a subagent beside a quick command) write the quick
    result last while the long call is still running. A Claude call belongs to
    one model message; the next message starts only after every call of the
    previous one returned, so a new message settles them.
    """
    latest = previous or None
    in_flight = {}
    raw_path = metadata.get("log_file", "")
    if not raw_path or not Path(raw_path).is_absolute():
        return latest
    try:
        with _tool_event_source(metadata, Path(raw_path)).open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            start = max(0, handle.tell() - 262144)
            handle.seek(start)
            if start:
                handle.readline()
            lines = handle.read(262144).splitlines()
    except OSError:
        return latest
    for line in lines:
        try:
            event = json.loads(line)
        except (ValueError, UnicodeDecodeError):
            continue
        if not isinstance(event, dict):
            continue
        kind, item = event.get("type"), event.get("item")
        if kind in {"turn.completed", "turn.failed"}:
            in_flight = {key: value for key, value in in_flight.items() if key[0] != "codex"}
        if kind in {"item.started", "item.completed"} and isinstance(item, dict):
            if item.get("type") in {"command_execution", "file_change", "mcp_tool_call", "web_search"} and item.get("id"):
                latest = ["codex", str(item["id"])[:256], kind]
                if kind == "item.started":
                    in_flight[("codex", latest[1])] = (latest, "")
                else:
                    in_flight.pop(("codex", latest[1]), None)
        if kind in {"assistant", "user"} and isinstance(event.get("message"), dict):
            message_id = str(event["message"].get("id") or "")
            if kind == "assistant" and not event.get("isSidechain"):
                in_flight = {key: value for key, value in in_flight.items()
                             if key[0] != "claude" or value[1] == message_id}
            content = event["message"].get("content")
            for block in content if isinstance(content, list) else []:
                if not isinstance(block, dict):
                    continue
                block_type = block.get("type")
                identity = block.get("id") if block_type == "tool_use" else block.get("tool_use_id")
                if block_type in {"tool_use", "tool_result"} and identity:
                    latest = ["claude", str(identity)[:256], block_type]
                    if block_type == "tool_use":
                        in_flight[("claude", latest[1])] = (latest, message_id)
                    else:
                        in_flight.pop(("claude", latest[1]), None)
        part = event.get("part")
        if kind == "tool_use" and isinstance(part, dict) and part.get("type") == "tool":
            state = part.get("state")
            status = state.get("status") if isinstance(state, dict) else None
            identity = part.get("callID") or part.get("id")
            if identity and status in {"pending", "running", "completed", "error"}:
                latest = ["opencode", str(identity)[:256], status]
                if status in {"pending", "running"}:
                    in_flight[("opencode", latest[1])] = (latest, "")
                else:
                    in_flight.pop(("opencode", latest[1]), None)
    if in_flight:
        return next(reversed(in_flight.values()))[0]
    return latest


# Rows a runtime appends as its own turn or step moves, in each harness's shape. Bare
# speech rows (``text``) and the supervisor's ``dispatch.supervisor.*`` bookkeeping are not
# turns, so long talk or a supervisor's own writes never read as progress. The one
# exception is ``dispatch.supervisor.step_tokens``: a supervised OpenCode owner's log keeps
# no native step rows, and this row is written only when a native step finishes.
_TURN_EVENT_TYPES = frozenset({
    "turn.started", "turn.completed", "turn.failed", "item.started", "item.completed",  # codex
    "assistant", "user",  # claude transcript
    "step_start", "step_finish", "tool_use",  # opencode, written by its own flow
    "dispatch.supervisor.step_tokens"})  # opencode, supervised owner: one per finished step


def runtime_turn_mark(metadata):
    """Where the worker's own newest turn/step row sits in its event source, plus what its
    subagents have written, or ``None``.

    A live worker's new turn is progress even when it ran no tool, and so is the activity of
    a subagent it started and waits on. Only a byte offset and file sizes are read; never prose.
    """
    raw_path = metadata.get("log_file", "")
    if not raw_path or not Path(raw_path).is_absolute():
        return None
    source = _tool_event_source(metadata, Path(raw_path))
    mark = None
    try:
        with source.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            start = max(0, handle.tell() - 262144)
            handle.seek(start)
            if start:
                start += len(handle.readline())
            data = handle.read(262144)
        offset = start
        for line in data.splitlines(keepends=True):
            try:
                event = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                event = None
            if isinstance(event, dict) and event.get("type") in _TURN_EVENT_TYPES:
                mark = offset
            offset += len(line)
    except OSError:
        pass
    subagents = _subagent_signature(source)
    return [mark, subagents] if subagents else mark


def _subagent_signature(source):
    """(name, size) of the session's subagent transcripts, or ``None`` when it has none.

    Claude writes each subagent of a session to ``<session>/subagents/*.jsonl`` beside the
    session transcript; a growing file is that subagent's new event. Codex and OpenCode keep
    a child in its own thread/session, which this attempt's log does not point to, so nothing
    is read for them here.
    """
    try:
        folder = source.parent / source.stem / "subagents"
        entries = []
        for item in folder.iterdir():
            if item.suffix == ".jsonl" and not item.is_symlink():
                entries.append((item.name, item.stat().st_size))
                if len(entries) >= 64:
                    break
        return sorted(entries) or None
    except OSError:
        return None


# Retry waits each supervisor writes (`session_supervisor_decisions.wait_transient_retry`,
# Codex `run_turn`): Codex names its turn by thread/turn id, Claude and OpenCode by turn ordinal.
_TRANSIENT_WAIT_REASONS = {"codex": {"transient-capacity", "transient-edge-block"},
                           "claude": {"transient-edge-block"},
                           "opencode": {"transient-edge-block"}}


def _transient_wait_turn(harness, row):
    """The waiting turn's identity in this harness's own event shape, else ``None``."""
    if harness == "codex":
        thread, turn = row.get("thread_id"), row.get("turn_id")
        return (thread, turn) if isinstance(thread, str) and thread and isinstance(turn, str) and turn else None
    ordinal = row.get("turn_ordinal")
    return ((ordinal,) if isinstance(ordinal, int) and not isinstance(ordinal, bool) and ordinal >= 1
            else None)


def _transient_retry_wait_active(metadata, attempt_id):
    """Recognize only an exact-attempt bounded retry wait its supervisor still runs."""
    return _transient_retry_scan(metadata, attempt_id)[0]


def _registered_process_live(metadata) -> bool:
    """The attempt's recorded launch process (the supervisor's own) lives: PID and start time."""
    from dispatch_contract import process_identity_is_live
    raw_pid = str(metadata.get("pid", ""))
    return raw_pid.isdigit() and process_identity_is_live(int(raw_pid), str(metadata.get("pid_start", "")))


def _transient_retry_scan(metadata, attempt_id):
    """``(waiting, resumed)`` from this attempt's own retry-wait events.

    ``waiting``: an exact-attempt bounded retry wait its supervisor still runs.
    ``resumed``: the monotonic time the latest finished wait handed the same session
    back -- its next turn's own start time, else the wait's deadline -- or ``None``.
    """
    harness = metadata.get("harness")
    raw_path = metadata.get("log_file", "")
    if harness not in _TRANSIENT_WAIT_REASONS or not raw_path or not Path(raw_path).is_absolute():
        return False, None
    try:
        with Path(raw_path).open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            start = max(0, handle.tell() - 1024 * 1024)
            handle.seek(start)
            if start:
                handle.readline()
            data = handle.read(1024 * 1024)
    except OSError:
        return False, None
    if b"transient-wait.started" not in data:
        return False, None
    lines = data.splitlines()
    clock = time.monotonic()
    active = None
    finished = None  # the deadline of a wait that ended, until its next turn starts
    resumed = None
    for line in lines:
        try:
            row = json.loads(line)
        except (ValueError, UnicodeDecodeError):
            continue
        if not isinstance(row, dict):
            continue
        kind = row.get("type")
        if kind == "dispatch.supervisor.transient-wait.started":
            turn = _transient_wait_turn(harness, row)
            if (turn is not None
                    and row.get("parent_attempt_id") == attempt_id
                    and row.get("reason_code") in _TRANSIENT_WAIT_REASONS.get(harness, ())
                    and isinstance(row.get("ordinal"), int)
                    and not isinstance(row.get("ordinal"), bool)
                    and 1 <= row["ordinal"] <= 5):
                try:
                    deadline = float(row.get("deadline_monotonic"))
                except (TypeError, ValueError, OverflowError):
                    active = None
                    continue
                active = ((turn, deadline)
                          if math.isfinite(deadline) and deadline - clock <= 960
                          else None)
                finished = None
            else:
                active = None
        elif kind in {"dispatch.supervisor.transient-wait.ended",
                      "dispatch.supervisor.turn.started", "turn.completed",
                      "dispatch.supervisor.turn-started", "dispatch.supervisor.turn-completed",
                      "dispatch.supervisor.error"}:
            if kind == "dispatch.supervisor.transient-wait.ended":
                if (active is not None
                        and row.get("parent_attempt_id") == attempt_id
                        and _transient_wait_turn(harness, row) == active[0]):
                    # Its end hands the session back; the wait never outlasts its deadline.
                    finished = resumed = active[1]
                    active = None
                continue
            deadline = active[1] if active is not None else finished
            if deadline is not None and (
                    (harness == "codex" and kind == "dispatch.supervisor.turn.started")
                    or (harness != "codex" and kind == "dispatch.supervisor.turn-started"
                        and row.get("parent_attempt_id") == attempt_id)):
                # The next turn of the same session: progress from its own start time.
                resumed = deadline
                started_ns = row.get("monotonic_ns")
                if isinstance(started_ns, int) and not isinstance(started_ns, bool):
                    if deadline - 960 <= started_ns / 1e9 <= clock:
                        resumed = started_ns / 1e9
            active = finished = None
    return active is not None and clock < active[1], resumed


def verification_process_digest(pid):
    """Hash the exact live argv without trusting the lease's copied command."""
    try:
        if sys.platform == "darwin":
            from process_row import argv
            raw = b"\0".join(argv(pid) or ())
        else:
            raw = (Path("/proc") / str(pid) / "cmdline").read_bytes().rstrip(b"\0")
    except OSError:
        return ""
    if not raw:
        return ""
    return hashlib.sha256(raw).hexdigest()


def verification_lease(jobs, attempt_id, route_id, route_node, now):
    """Return one exact live runtime verification lease, else ``None``."""
    from dispatch_contract import dispatch_state_root, process_start_ticks, process_state
    path = (dispatch_state_root(jobs) / "verification-leases"
            / f"{attempt_id.replace('/', '_')}.json")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    digest, pid, pgid, deadline = (value.get("command_digest"), value.get("pid"),
                                   value.get("pgid"), value.get("deadline"))
    if (value.get("schema_version") != 1 or value.get("attempt_id") != attempt_id
            or value.get("route_id") != route_id or value.get("route_node") != route_node
            or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
            or not isinstance(pid, int) or not isinstance(pgid, int) or pid <= 0 or pgid != pid
            or not isinstance(deadline, (int, float)) or deadline < now
            or process_start_ticks(pid) != str(value.get("pid_start") or "")
            or process_state(pid) == "Z" or verification_process_digest(pid) != digest):
        return None
    try:
        if os.getpgid(pid) != pgid:
            return None
    except OSError:
        return None
    return value


def _observation_lock(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


def _observation_read(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _observation_write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, sort_keys=True, separators=(",", ":"))
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def _attempt_human_wait(metadata, jobs):
    route_file = metadata.get("owner_route_file") or metadata.get("route_file") or ""
    if not route_file:
        return None
    path = Path(route_file)
    if not path.is_absolute() or path.is_symlink():
        return None
    try:
        route = json.loads(path.read_text(encoding="utf-8"))
        expected = metadata.get("owner_route_id") or metadata.get("route_id")
        expected_hash = metadata.get("owner_route_hash") or metadata.get("route_hash")
        if (route.get("route_id") != expected
                or (expected_hash and route.get("route_hash") != expected_hash)):
            return None
        from human_gate_observation import pending_human_waits
        return bool(pending_human_waits(route, jobs=jobs))
    except (OSError, UnicodeError, ValueError, TypeError):
        return None


def _safe_receipt_text(value, limit=2048):
    if not isinstance(value, str) or len(value) > limit or any(ord(char) < 32 for char in value):
        return ""
    return value


def _route_needs_attention(metadata, jobs, now):
    """Read a recent needs-attention receipt from its exact effective parent."""
    try:
        route_file = metadata.get("owner_route_file") or metadata.get("route_file") or ""
        route_path = Path(route_file)
        expected_route_id = metadata.get("owner_route_id") or metadata.get("route_id")
        expected_route_hash = metadata.get("owner_route_hash") or metadata.get("route_hash")
        if (not route_path.is_absolute() or route_path.is_symlink() or not route_path.is_file()
                or not expected_route_id or not expected_route_hash):
            return None
        route, cached_route = _read_route_document(route_path)
        from route_identity import route_hash
        if (route.get("route_id") != expected_route_id
                or route.get("route_hash") != expected_route_hash):
            return None
        actual_hash = cached_route.get('hash') if cached_route is not None else None
        if actual_hash is None:
            actual_hash = route_hash(route)
            if cached_route is not None:
                cached_route['hash'] = actual_hash
        if actual_hash != expected_route_hash:
            return None
        route_node = metadata.get("route_node")
        if (route_node and route_node != "_owner"
                and not any(item.get("id") == route_node
                            for item in route.get("nodes", []) if isinstance(item, dict))):
            return None
        from dispatch_seat_handover import resolve_recipient
        recipient = resolve_recipient("job-holder", metadata=metadata, jobs=jobs,
                                      read_context=_ROUTE_ATTENTION_READ.get())
        parent, harness = recipient.session_id, recipient.harness
        if not parent or harness not in {"claude", "codex", "opencode"}:
            return None
        key = hashlib.sha256(f"{harness}\0{parent}".encode()).hexdigest()
        path = Path(jobs).resolve(strict=False).parent / "start-receipts" / f"{key}.json"
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 4_000_000:
            return None
        value = json.loads(path.read_text(encoding="utf-8"))
        if (value.get("schema") != "start_receipt_v1"
                or value.get("harness") != harness or value.get("session_id") != parent):
            return None
        saved_at = value.get("saved_at")
        if type(saved_at) not in {int, float} or not math.isfinite(saved_at) or not 0 <= now - saved_at <= 3600:
            return None
        receipt = value.get("receipt")
        if (not isinstance(receipt, dict) or receipt.get("state") != "needs-attention"
                or receipt.get("route_id") != expected_route_id
                or (receipt.get("route_hash") and receipt["route_hash"] != expected_route_hash)):
            return None
        bound_attempt = receipt.get("owner_attempt_id") or receipt.get("attempt_id")
        allowed_attempts = {metadata.get("attempt_id"), metadata.get("parent_attempt_id"),
                            metadata.get("owner_attempt_id")}
        allowed_attempts.discard(None)
        if bound_attempt and bound_attempt not in allowed_attempts:
            return None
        reason = _safe_receipt_text(receipt.get("reason"), 128)
        action = _safe_receipt_text(receipt.get("required_action"), 128)
        if not reason:
            return None
        command_kind = next((key.removesuffix("_command")
                             for key in ("recovery_command", "resume_command", "parent_next_command")
                             if _safe_receipt_text(receipt.get(key), 2048)), "")
        command = _safe_receipt_text(receipt.get(command_kind + "_command"), 2048) if command_kind else ""
        return {"reason": reason, "required_action": action,
                "command": command, "command_kind": command_kind,
                "next_step": _safe_receipt_text(receipt.get("next_step"), 512),
                "gate": _safe_receipt_text(receipt.get("gate"), 128),
                "parent_harness": harness, "parent_session_id": parent}
    except (OSError, UnicodeError, ValueError, TypeError, KeyError, RuntimeError):
        return None


_TOOL_SHELLS = frozenset({"sh", "bash", "zsh", "dash"})
_PROGRAM_NAME = re.compile(r"[A-Za-z0-9._+-]{1,40}")


def _comm(pid):
    """The kernel's executable name for pid; never its arguments or environment."""
    try:
        return (Path("/proc") / str(pid) / "comm").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return ""


def _running_tool_command(metadata):
    """(start epoch, program) of what the attempt's oldest live tool shell is running now.

    Read only from the attempt's existing process census at the moment of the notice: the
    tool shell is the topmost shell below the runtime, and the program is the kernel name of
    that shell's oldest live child. The shell's command text is never read. None whenever
    the runtime is not observed live, the shell has no child, or nothing can be read.
    """
    try:
        from dispatch_contract import attempt_execution_observation, attempt_tagged_descendants
        execution = attempt_execution_observation(metadata)
        if execution.state != "active":
            return None
        runtimes = {int(identity[0]) for identity in execution.identities}
        members = {int(pid): start for pid, start, _state in attempt_tagged_descendants(metadata).members}

        def stat(pid):
            raw = (Path("/proc") / str(pid) / "stat").read_text(encoding="utf-8")
            tail = raw[raw.rfind(")") + 2:].split()
            return (int(tail[1]), int(tail[19])) if tail[19] == members[pid] else None

        stats = {}
        for pid in members:
            try:
                observed = stat(pid)
            except OSError:
                continue  # exited since the census
            if observed:
                stats[pid] = observed
        with open("/proc/stat", encoding="utf-8") as handle:
            boot = next(float(line.split()[1]) for line in handle if line.startswith("btime "))
        ticks = os.sysconf("SC_CLK_TCK")
        shells = {pid for pid in stats if pid not in runtimes and _comm(pid) in _TOOL_SHELLS}
        found = []
        for shell in shells:
            # The tool shell the runtime started: its nearest observed ancestor is the runtime.
            seen, current = set(), stats[shell][0]
            while current in stats and current not in runtimes and current not in seen:
                seen.add(current)
                current = stats[current][0]
            if current not in runtimes or seen & shells:
                continue
            children = sorted((start, pid) for pid, (parent, start) in stats.items() if parent == shell)
            if not children:
                continue
            start, child = children[0]
            name = _comm(child)
            try:
                alive = stat(child) == (shell, start)
            except OSError:
                alive = False
            if alive and _PROGRAM_NAME.fullmatch(name):
                found.append((boot + start / ticks, name))
        return min(found) if found else None
    except (ImportError, OSError, ValueError, TypeError, IndexError, StopIteration, AttributeError):
        return None


def _running_tool_text(metadata):
    running = _running_tool_command(metadata)
    if not running:
        return ""
    started, program = running
    return (f"; a tool command started {time.strftime('%H:%M', time.localtime(started))} "
            f"is still running: {program}")


def _call_command_running(metadata, since):
    """The attempt's live tool command started at or after ``since`` (epoch seconds)."""
    running = _running_tool_command(metadata)
    return bool(running) and running[0] >= since


def _runtime_tool_active(event):
    if not isinstance(event, list) or len(event) != 3:
        return False
    harness, _identity, state = event
    return ((harness == "codex" and state == "item.started")
            or (harness == "claude" and state == "tool_use")
            or (harness == "opencode" and state in {"pending", "running"}))


def _owned_child_executing(jobs, attempt_id, metadata, now) -> bool:
    """True when a direct child holds the owner's wait: it executes, or it ended and its
    result is being settled. The child's own row bounds that settlement and carries its one
    notice, so the owner's quiet windows do not report the same wait again."""
    if metadata.get("worker_type") != "owner":
        return False
    try:
        rows = _owned_rows(jobs, attempt_id)
    except (OSError, ValueError, SupervisionError):
        return False
    for child, row in rows.items():
        if (child == attempt_id or row[0] not in {"open", "running"}
                or row[1].get("worker_type") == "owner"):
            continue
        try:
            observation = update_attempt_stall_observation(jobs, child, persist=False, row=row, now=now)
        except (OSError, ValueError, SupervisionError):
            continue
        if observation and (observation.get("state") == "active"
                            or observation.get("reason") == "settlement-unresolved"):
            return True
    return False


def _resource_handed_to(jobs, attempt_id, metadata, run) -> bool:
    """The run's launching owner was replaced and this owner is its verified consumer.

    A normal handoff leaves the run and owner records naming the predecessor; the
    resource wait's own reader answers it from the lineage: a proven pin handoff to
    this owner's route, or the replacement claim on the same route. A run of an
    unrelated owner, or a holder that cannot be read, is not this owner's.
    """
    try:
        from dispatch_resource_wait import current_responsibility
        route = {"route_id": metadata.get("owner_route_id") or metadata.get("route_id") or "",
                 "route_hash": metadata.get("owner_route_hash") or metadata.get("route_hash") or ""}
        return current_responsibility(run, route=route, owner_attempt_id=attempt_id,
                                      session_id=None, jobs=str(jobs)) is not None
    except Exception:  # an unread lineage is unconfirmed, never a crash of the pass
        return False


def _owner_resource_working(jobs, attempt_id, metadata) -> bool:
    """True while a resource run armed for this owner runs under its exact process identity,
    or a file wait it registered is being looked at by a live supervisor.

    The owner route's armed watches name the exact runs it waits on (the records the
    resource wait and parent close read); the run registry's exact identity says whether
    one still runs. The run is this owner's when it launched it or a verified handoff
    moved it here. A missing, finished, foreign, or unreadable run is not running.
    An owner launched on its route's own node (``one-shot``) names it only as ``route_id``.
    """
    route_id = metadata.get("owner_route_id") or metadata.get("route_id") or ""
    if not route_id:
        return False
    try:
        from workflow_state import WorkflowLedger
        from resource_run_registry import FILE_WAIT_POLICY, classify_identity
        root = WorkflowLedger(route_id, metadata.get("owner_route_hash") or metadata.get("route_hash") or "", jobs=jobs).root
        armed = root / "armed"
        registries = {}
        for watch_file in [*sorted([*armed.glob("*.json"), *armed.glob("resource-runs/**/*.json")])[:64],
                           *sorted(root.glob("file-waits/*.json"))[:64]]:
            watch = json.loads(watch_file.read_text(encoding="utf-8"))
            if not isinstance(watch, dict) or watch.get("predecessor_kind") != "resource":
                continue
            registry = Path(str(watch.get("resource_registry") or ""))
            if not registry.is_absolute() or registry.is_symlink():
                continue
            if registry not in registries:
                registries[registry] = json.loads(registry.read_text(encoding="utf-8")).get("runs")
            runs = registries[registry]
            run = runs.get(str(watch.get("predecessor_id") or "")) if isinstance(runs, dict) else None
            if not isinstance(run, dict):
                continue
            owner = run.get("owner_wait") if isinstance(run.get("owner_wait"), dict) else {}
            if (run.get("resource_policy") in {"supervised-owner", FILE_WAIT_POLICY} and run.get("status") == "running"
                    and not run.get("cancel_requested") and run.get("jobs") in {None, "", str(jobs)}
                    and classify_identity(run)[0] == "working"
                    and (attempt_id in {run.get("parent_attempt_id"), owner.get("parent_attempt_id")}
                         or _resource_handed_to(jobs, attempt_id, metadata, run))):
                return True
    except (ImportError, OSError, ValueError, TypeError, AttributeError):
        return False
    return False


def _supervised_owner_wait(jobs, attempt_id, metadata, now) -> str:
    """How the owner's own runtime holds it between turns; "" when it does not.

    ``supervisor-live``: a parked, deliverable, or recovery phase under the held outer
    supervisor lease (the verdict the orphan watch uses). The lease shows only that the
    supervisor lives, not that anything progresses. ``target-running``: parked, and the
    exact work it waits on runs now -- a direct child whose own observation reads
    active or settling, or a resource run armed for it (launched by it or handed to it)
    whose exact process is live. A wait on nothing or on unconfirmed work keeps the
    owner's quiet windows.
    """
    if metadata.get("worker_type") != "owner":
        return ""
    try:
        from dispatch_completion_join import read_supervisor_phase_state
        from dispatch_contract import dispatch_state_root, supervisor_lease_is_held
        state = read_supervisor_phase_state(
            dispatch_state_root(jobs) / "supervisor-state" / f"{attempt_id}.json", attempt_id)
        if (state is None or state.phase not in {"parked", "deliverable", "recovery"}
                or not supervisor_lease_is_held(jobs, metadata)):
            return ""
    except (ImportError, OSError, ValueError, TypeError, KeyError):
        return ""
    if state.phase == "parked" and (_owned_child_executing(jobs, attempt_id, metadata, now)
                                    or _owner_resource_working(jobs, attempt_id, metadata)):
        return "target-running"
    return "supervisor-live"


def _launch_unpublished(metadata) -> bool:
    """A registered row whose launcher has recorded no process yet (`launch_claimed` 0/1).

    Only the row's existing launch fields decide: once a process identity or the fence's
    `launch_started` is recorded, an absent process is a real stall again."""
    from dispatch_contract import _has_persisted_process_identity
    return (metadata.get("launch_claimed") in {"0", "1"}
            and metadata.get("launch_started") != "1"
            and not _has_persisted_process_identity(metadata))


def _result_taker_live(jobs, attempt_id, metadata) -> bool:
    """An ended worker's result is still with the live party whose step settles its row.

    A stage worker's row stays open from its last event until its owner's join takes the
    result: the owner is that party while its own process, or its exact supervisor lease,
    is live. A unit leg has no owner; its recorded post-exit watcher drains and closes it.
    A gone, finished or unreadable party takes nothing, and an owner row settles itself.
    """
    from dispatch_contract import _parent_liveness_evidence, process_observation
    if metadata.get("worker_type") == "owner":
        return False
    try:
        parent = metadata.get("parent_attempt_id")
        if parent not in (None, "", "-"):
            status, owner = _rows(jobs, {attempt_id}).get(parent, ("", {}))
            return status in {"open", "running"} and _parent_liveness_evidence(jobs, owner)[0]
        watcher = metadata.get("reap_watch_pid", "")
        if metadata.get("reap_watch") != "post-exit" or not watcher.isdecimal() or int(watcher) <= 0:
            return False
        visibility, _start, state = process_observation(int(watcher))
        return visibility == "present" and state != "Z"
    except (OSError, ValueError, RuntimeError):
        return False


def _execution_confirmed(jobs, aid, status, metadata, *, now=None, decision=None) -> bool:
    """대기(확인된 실행): the existing observers show the attempt running or draining.

    An open/running row is confirmed when the stall observation (live exact runtime
    command plus progress inside the existing window) reads ``active``. A terminal row
    whose exact process is still live is a normal end draining. Anything else -- no
    process, no progress past the window, unobservable state -- is not confirmed here
    and keeps its existing classification.
    """
    try:
        if status in {"open", "running"}:
            observation = update_attempt_stall_observation(
                jobs, aid, persist=False, row=(status, metadata), now=now)
            return bool(observation) and observation.get("state") == "active"
        if decision is not None and decision.action == "wait":
            return decision.reason == "registry-terminal-process-live"
    except (OSError, ValueError, SupervisionError):
        return False
    return False


def confirmed_execution_attempts(jobs, attempts) -> set[str]:
    """Attempts of this batch that are confirmed executing (read-only, existing observers)."""
    try:
        rows = _rows(Path(jobs), set(attempts))
    except (OSError, ValueError, SupervisionError):
        return set()
    confirmed = set()
    for aid in attempts:
        if aid not in rows:
            continue
        status, meta = rows[aid]
        try:
            _proof, decision = _settlement_decision(status, meta)
        except (OSError, ValueError, SupervisionError):
            continue
        if _execution_confirmed(Path(jobs), aid, status, meta, decision=decision):
            confirmed.add(aid)
    return confirmed


def running_batch_evidence(jobs, attempts):
    """What the next join judges a wholly running batch by; None when a member needs that full look.

    Each member's registry row, its exact process judged live as the join judges it, and its route's
    journal, where a raised gate or a parent's close is written first. While this stays equal a join
    can only say "still running" again, so its caller may rest on it instead of proving the route,
    the lineage and every process of the host once more. It never scans the host itself: a member
    whose recorded launch process is gone is a full look's to judge.
    """
    from dispatch_contract import observed_attempt_liveness
    from runtime_observation import file_generation
    from workflow_state import WorkflowLedger
    try:
        rows, evidence = _rows(Path(jobs), attempts), []
        for aid in sorted(attempts):
            status, meta = rows[aid]
            # The end of its log says nothing while that process lives, so it is not read.
            if (status not in {"open", "running"} or not _registered_process_live(meta)
                    or observed_attempt_liveness(status, meta, terminal_receipt_gate=True).state != "alive"):
                return None
            route = meta.get("owner_route_id") or meta.get("route_id")
            try:
                journal = route and file_generation(WorkflowLedger(
                    route, meta.get("owner_route_hash") or meta.get("route_hash", ""), jobs=jobs).journal_path)
            except FileNotFoundError:
                journal = None
            evidence.append((aid, status, meta, journal))
        return evidence
    except (OSError, ValueError, KeyError):
        return None


_REASON_PID = re.compile(r"^(proc\w*-\w+):\d+:")


def _reason_kind(reason) -> str:
    """An observation's reason without the pid it names: a wait that moves to another process is the same wait."""
    return _REASON_PID.sub(r"\1:", str(reason or ""))


def update_attempt_stall_observation(jobs, attempt_id, *, now=None,
                                     progress_window_seconds=300.0,
                                     max_quiet_windows=2, persist=True, worktree=None,
                                     row=None):
    """Update one advisory observation without invoking watchdog terminal policy."""
    from dispatch_contract import (
        attempt_execution_observation, dispatch_state_root, supervisor_lease_is_held,
    )
    from tools.fleet.model import ATTEMPT_CLASSIFIER_SOURCE, deterministic_progress_fingerprint
    jobs = Path(jobs).resolve(strict=True)
    now = time.time() if now is None else float(now)
    if row is None:
        rows = _rows(jobs, {attempt_id})
        row = rows.get(attempt_id)
    if not row:
        return None
    status, metadata = row
    if status not in {"open", "running"}:
        return None
    route_id = metadata.get("owner_route_id") or metadata.get("route_id") or ""
    route_node = metadata.get("route_node") or ("_owner" if metadata.get("worker_type") == "owner" else "")
    if not route_id or not route_node:
        return {"state": "unknown", "reason": "route-binding-unavailable",
                "attempt_id": attempt_id, "route_id": route_id, "route_node": route_node}
    state_root = dispatch_state_root(jobs)
    name = attempt_id.replace("/", "_")
    heartbeat_path = state_root / "heartbeats" / f"{name}.json"
    watchdog_path = state_root / "watchdog" / f"{name}.json"
    lock_path = state_root / "watchdog" / f"{name}.lock"
    hb = _observation_read(heartbeat_path)
    fd = _observation_lock(lock_path) if persist else None
    try:
        state = _observation_read(watchdog_path)
        tool_event = runtime_tool_progress(metadata, state.get("runtime_tool_event"))
        lease = verification_lease(jobs, attempt_id, route_id, route_node, now)
        fingerprint = deterministic_progress_fingerprint({
            "attempt_id": attempt_id, "route_id": route_id, "route_node": route_node,
            "heartbeat": hb or None, "tool": tool_event,
            "turn": runtime_turn_mark(metadata),
            "registry_transition": {"status": status, "note": metadata.get("note", "")},
            "file_signature": scoped_file_signature(
                metadata, worktree if worktree is not None else metadata.get("_stall_worktree", "")),
            "artifact_signature": metadata.get("artifact_sha256") or None,
            "background_verification": ({
                "command_digest": lease.get("command_digest"), "pid": lease.get("pid"),
                "pid_start": lease.get("pid_start"), "deadline": lease.get("deadline"),
            } if lease else None),
        })
        same_binding = (state.get("schema_version") == 1
                        and state.get("attempt_id") == attempt_id
                        and state.get("route_id") == route_id
                        and state.get("route_node") == route_node)
        try:
            last_progress = float(state.get("last_progress_at")) if same_binding else now
            last_window = float(state.get("last_window_at", last_progress)) if same_binding else now
            quiet = max(0, int(state.get("quiet_windows", 0))) if same_binding else 0
        except (TypeError, ValueError, OverflowError):
            last_progress, last_window, quiet = now, now, 0
            same_binding = False
        if not same_binding:
            try:
                baseline = float(hb.get("updated_at"))
                if not math.isfinite(baseline):
                    baseline = now
            except (TypeError, ValueError, OverflowError):
                baseline = now
            last_progress = last_window = baseline
            quiet = 0
        elif fingerprint != state.get("fingerprint"):
            last_progress, last_window, quiet = now, now, 0
        else:
            elapsed_windows = max(0, int((now - last_window) // max(1.0, progress_window_seconds)))
            if elapsed_windows:
                quiet += elapsed_windows
                last_window += elapsed_windows * max(1.0, progress_window_seconds)
        retry_waiting, retry_resumed = _transient_retry_scan(metadata, attempt_id)
        if retry_resumed is not None:
            # A retry wait's end and the next turn it hands back are progress at their own
            # time, seen or not: the windows count from there, never from the last sample.
            resumed_at = now - max(0.0, time.monotonic() - retry_resumed)
            if resumed_at > last_progress:
                window = max(1.0, progress_window_seconds)
                quiet = max(0, int((now - resumed_at) // window))
                last_progress = resumed_at
                last_window = resumed_at + quiet * window
        # When this exact tool event was first seen: an unfinished call is backed only by
        # a command that started for it, never by an older resident shell.
        try:
            tool_since = (float(state.get("runtime_tool_since", last_progress))
                          if same_binding and state.get("runtime_tool_event") == tool_event else now)
            if not math.isfinite(tool_since):
                tool_since = now
        except (TypeError, ValueError, OverflowError):
            tool_since = now
        if lease:
            last_progress = last_window = now
            quiet = 0

        execution = attempt_execution_observation(metadata)
        human_wait = _attempt_human_wait(metadata, jobs)
        route_attention = _route_needs_attention(metadata, jobs, now)
        resource_wait = (metadata.get("worker_type") == "resource"
                         or metadata.get("resource_run_id")
                         or metadata.get("resource_id"))
        tool_active = _runtime_tool_active(tool_event)
        supervised = _supervised_owner_wait(jobs, attempt_id, metadata, now)
        if human_wait is None:
            observation_state, reason = "unknown", "human-gate-observation-unverifiable"
        elif human_wait:
            observation_state, reason = "waiting", "raised-human-gate"
        elif route_attention:
            observation_state, reason = "stalled", "route-needs-attention"
        elif resource_wait:
            observation_state, reason = "waiting", "resource-watch-owns-progress"
        elif lease:
            observation_state, reason = "active", "exact-verification-lease"
        elif supervised == "target-running":
            # Parked by its own runtime on a child or resource run that runs now: that
            # work owns the progress. A dead owner holds no lease and keeps the branches below.
            observation_state, reason = "active", "supervised-owner-parked"
        elif execution.state == "absent" and supervised != "supervisor-live":
            # A held supervisor lease is a live supervisor between turns, not an absent
            # owner; its unconfirmed wait falls to the quiet windows below.
            if tool_active:
                observation_state, reason = "unknown", "runtime-tool-active-process-absent"
            elif _launch_unpublished(metadata):
                # Registered, but no launcher has recorded a process yet: absence is the
                # start gap, not a stall. It stays unverified under the existing windows.
                observation_state, reason = "unknown", execution.reason or "execution-unverifiable"
            else:
                from codex_dispatch_terminal import terminal_envelope_observed
                if terminal_envelope_observed(metadata.get("log_file")):
                    # It ended with its result. Until its live taker settles the row this is
                    # the ordinary step between two stages, under the same bounded window an
                    # unverified execution has; past it, or with nobody left, it is a stall.
                    observation_state = ("settling" if _result_taker_live(jobs, attempt_id, metadata)
                                         else "stalled")
                    reason = "settlement-unresolved"
                else:
                    observation_state, reason = "stalled", "execution-absent"
        elif (execution.state in {"active", "unknown"} and retry_waiting
              and supervisor_lease_is_held(jobs, metadata)
              and _registered_process_live(metadata)):
            # Its own supervisor, holding the exact lease, waits out a bounded retry and
            # then resumes the same session: working, not quiet. Between turns that
            # supervisor is the unclassified carrier, so "unknown" counts. The lease shows
            # only that someone holds the file, so the attempt's recorded process must
            # also live; past the deadline, or either unconfirmed, the branches below apply.
            observation_state, reason = "waiting", "registered-transient-retry-backoff"
        elif (execution.state == "unknown" and tool_active and quiet < max_quiet_windows
              and any(len(identity) >= 3 and str(identity[2]).startswith("unclassified:")
                      for identity in execution.identities)):
            observation_state, reason = "active", "native-tool-process-live"
        elif execution.state == "unknown" and _owned_child_executing(jobs, attempt_id, metadata, now):
            # A supervised owner parks its own runtime while its worker runs; the carrier
            # that remains cannot be classified. The worker's confirmed execution is the
            # owner's progress (an absent owner is a different branch and still stalls).
            observation_state, reason = "active", "owned-child-executing"
        elif execution.state == "unknown":
            observation_state, reason = "unknown", execution.reason or "execution-unverifiable"
        elif tool_active and (quiet < max_quiet_windows or _call_command_running(
                metadata, tool_since - max(1.0, progress_window_seconds))):
            # An unfinished call record is not progress by itself: it counts inside the
            # quiet windows, or while the exact tool command started for it still runs.
            observation_state, reason = "active", "native-tool-active"
        elif (quiet >= max_quiet_windows and now - last_progress < BLOCKING_COMMAND_MAX_SECONDS
              and _call_command_running(
                  metadata, last_progress - max(1.0, progress_window_seconds))):
            # One blocking command (a CI watch) that started after the last event and still
            # runs is the worker's wait, whether or not its call row is still in flight, for
            # as long as one command may run (the headless Bash maximum); past that, a
            # stuck command is quiet like any other and the notice names its program. An
            # older resident shell is not a wait: it started before the last event.
            observation_state, reason = "active", "tool-command-running"
        elif quiet >= max_quiet_windows:
            observation_state, reason = "stalled", "no-comparable-progress"
        else:
            observation_state, reason = "active", "within-progress-window"
        if reason in {"supervised-owner-parked", "owned-child-executing",
                      "registered-transient-retry-backoff"}:
            # A wait on its own work or retry is not quiet: the owner resumes with a fresh
            # window instead of the windows its children, resource run, or retry delay spent.
            last_progress = last_window = now
            quiet = 0

        prior = state.get("stall_observation") if isinstance(state.get("stall_observation"), dict) else {}
        # Recorded only while a bounded state holds, so a same-reason value is this state's start.
        unknown_since = prior.get("unknown_since") if _reason_kind(prior.get("reason")) == _reason_kind(reason) else now
        if observation_state in {"unknown", "settling"}:
            try:
                persisted_unknown_since = float(unknown_since)
            except (TypeError, ValueError):
                persisted_unknown_since = now
            if now - persisted_unknown_since < progress_window_seconds * max_quiet_windows:
                unresolved_state = "observing"
            else:
                unresolved_state = "unknown" if observation_state == "unknown" else "stalled"
        else:
            persisted_unknown_since = None
            unresolved_state = observation_state
        if unresolved_state in {"stalled", "unknown"}:
            if prior.get("state") in {"stalled", "unknown"} and prior.get("episode_id"):
                episode_id = prior["episode_id"]
                first_observed_at = prior.get("first_observed_at", now)
            else:
                episode_seed = json.dumps([attempt_id, route_id, route_node, now,
                                           last_progress, unresolved_state], separators=(",", ":"))
                episode_id = "stall-" + hashlib.sha256(episode_seed.encode()).hexdigest()[:32]
                first_observed_at = now
        else:
            episode_id = prior.get("episode_id", "")
            first_observed_at = prior.get("first_observed_at", now)
        observation = {
            "schema_version": 1, "attempt_id": attempt_id,
            "route_id": route_id, "route_node": route_node,
            "state": unresolved_state, "reason": reason,
            "execution_state": execution.state, "execution_reason": execution.reason,
            "execution_identities": [list(item) for item in execution.identities],
            "route_attention": route_attention,
            "progress_fingerprint": fingerprint,
            "last_progress_at": last_progress, "quiet_windows": quiet,
            "observed_at": now, "first_observed_at": first_observed_at,
            "unknown_since": persisted_unknown_since, "episode_id": episode_id,
        }
        state.update({"schema_version": 1, "attempt_id": attempt_id,
                      "route_id": route_id, "route_node": route_node,
                      "classifier_source": ATTEMPT_CLASSIFIER_SOURCE,
                      "fingerprint": fingerprint, "runtime_tool_event": tool_event,
                      "runtime_tool_since": tool_since,
                      "last_progress_at": last_progress, "last_window_at": last_window,
                      "quiet_windows": quiet, "warning": int(quiet >= 1),
                      "observed_at": now, "stall_observation": observation})
        if persist and _observation_changed(_observation_read(watchdog_path), state):
            _observation_write(watchdog_path, state)
        if unresolved_state not in {"stalled", "unknown"}:
            return observation
        return observation
    finally:
        if fd is not None:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)


def _observation_changed(before, after):
    """Ignore observation timestamps when deciding whether durable state changed."""
    old = dict(before)
    new = dict(after)
    old.pop("observed_at", None)
    new.pop("observed_at", None)
    old_stall = dict(old.get("stall_observation") or {})
    new_stall = dict(new.get("stall_observation") or {})
    old_stall.pop("observed_at", None)
    new_stall.pop("observed_at", None)
    if old_stall:
        old["stall_observation"] = old_stall
    if new_stall:
        new["stall_observation"] = new_stall
    return old != new


def _open_attempt_rows(jobs):
    jobs = Path(jobs).resolve(strict=False)
    if not jobs.is_file():
        return []
    view = registry_view(jobs)
    result = []
    seen = set()
    for record in view.records:
        if record.status not in {"open", "running"}:
            continue
        metadata = record.completion_metadata()
        attempt_id = metadata.get("attempt_id", "")
        if (not attempt_id or attempt_id in seen
                or not metadata.get("parent_sid")
                or not metadata.get("parent_completion_delivery")
                or not (metadata.get("owner_route_id") or metadata.get("route_id"))):
            continue
        if len(record.fields) > 3:
            metadata["_stall_worktree"] = record.fields[3]
        seen.add(attempt_id)
        result.append((record.status, metadata))
    return result


def open_route_count(view, session_id, *, excluding=()):
    """How many routes ``session_id`` holds in one registry generation: the dispatch-depth-1 owner
    attempts whose last row is open and whose current holder it is (`job_holders`), counted by route.
    `excluding` leaves out the routes opened in the turn being observed.

    ``None`` for no view, an unknown session, an unreadable lineage, or a generation its reader calls
    incomplete or empty: what could not be read is never shown as none. It counts the registry's open
    owner rows, so a route may still count for a moment after it closes, until its row does.
    """
    if view is None or not session_id or view.completeness_reason or not view.record_count:
        return None
    from dispatch_seat_handover import job_holders
    owners = {}
    for record in view.records:
        if record.status in {"open", "running"}:
            metadata = record.completion_metadata()
            last = view.handover_attempt(metadata.get("attempt_id", ""))  # the attempt's last row decides
            if (last and last[0] in {"open", "running"} and metadata.get("dispatch_depth") == "1"
                    and metadata.get("worker_type") == "owner"):
                rid = metadata.get("owner_route_id") or metadata.get("route_id")
                if rid not in excluding:
                    owners[record] = rid
    holders = job_holders(list(owners), view.resolved_path)
    if any(holder.state == "unreadable" for holder in holders):
        return None
    return len({route for route, holder in zip(owners.values(), holders)
                if route and holder.session_id == session_id})


def running_route_ids(jobs, candidates, session_id=None):
    """Which of the ``candidates`` route ids have a worker that works or waits on its own work now.

    With ``session_id`` (one id or a collection of them), only routes those sessions hold now
    count (`effective_parent`): another session's running route is not their hand-off.

    Read-only, from the same observer the stall notice uses: an open attempt of the route
    whose observation reads ``active``, or ``waiting`` on something other than a person
    (a parked owner on its child or resource run). A stalled, unverifiable or finished
    route is not running, so its unreceived result stays open work.
    """
    wanted = {str(item) for item in candidates or ()}
    if not wanted:
        return set()
    parents = (None if session_id is None else
               {session_id} if isinstance(session_id, str) else set(session_id))
    from dispatch_contract import process_table_scan_scope
    from dispatch_seat_handover import effective_parent
    from peer_read_context import PeerReadContext
    running, untaken, context = set(), set(), PeerReadContext()
    try:
        jobs = Path(jobs).resolve(strict=True)
        with process_table_scan_scope():
            rows = list(_open_attempt_rows(jobs))
            held = {metadata.get("attempt_id"): metadata for _status, metadata in rows}
            for status, metadata in rows:
                route = metadata.get("owner_route_id") or metadata.get("route_id")
                if route not in wanted:
                    continue
                # A stage's row has no session of its own: it runs for whoever holds its owner.
                answers = held.get(metadata.get("parent_attempt_id"), metadata)
                if parents is not None and effective_parent(answers, jobs, read_context=context) not in parents:
                    continue
                observation = update_attempt_stall_observation(
                    jobs, metadata.get("attempt_id", ""), persist=False, row=(status, metadata))
                if not observation:
                    continue
                state, reason = observation.get("state"), observation.get("reason")
                if state == "stalled" and reason == "settlement-unresolved":
                    untaken.add(route)   # its owner still waits, but on a result nobody took in time
                elif state == "active" or state == "waiting" and reason != "raised-human-gate":
                    running.add(route)
    except (OSError, ValueError, SupervisionError):
        pass
    return running - untaken


def has_unowned_stall_observation(jobs):
    """Read-only runner wake predicate for unresolved open attempt observations."""
    try:
        return bool(stall_observer_signature(jobs))
    except (OSError, ValueError, RuntimeError):
        return True


def stall_observer_signature(jobs):
    """Return exact unresolved observation identities without writing state."""
    from dispatch_contract import process_table_scan_scope
    values = []
    rows = _open_attempt_rows(jobs)
    if not rows:
        # The obligation runner asks on every pass; the scope walks all of /proc on
        # entry, so a registry with no open attempt must not reach it.
        return ()
    with process_table_scan_scope():
        for status, metadata in rows:
            attempt_id = metadata.get("attempt_id", "")
            observation = update_attempt_stall_observation(
                jobs, attempt_id, persist=False, row=(status, metadata))
            if observation and observation.get("state") in {"stalled", "unknown"}:
                values.append((attempt_id, observation.get("state"),
                               observation.get("episode_id", "")))
    return tuple(sorted(values))


def update_open_attempt_stall_observations(jobs):
    """Advance the existing bounded observer pass and retain exact stall notices."""
    from dispatch_contract import process_table_scan_scope
    jobs = Path(jobs).resolve(strict=True)
    records = []
    rows = _open_attempt_rows(jobs)
    if not rows:
        return records  # as in `stall_observer_signature`: no /proc walk without a row
    with process_table_scan_scope():
        for status, metadata in rows:
            attempt_id = metadata.get("attempt_id", "")
            observation = update_attempt_stall_observation(
                jobs, attempt_id, persist=True, row=(status, metadata))
            if not observation or observation.get("state") not in {"stalled", "unknown"}:
                continue
            try:
                records.extend(materialize(jobs, {attempt_id}, reason="attempt-stalled"))
            except (OSError, ValueError, RuntimeError, SupervisionError):
                # The row and advisory observation stay open for the next normal pass.
                continue
    return records


def _attach_stall_delivery(jobs, attempt_id, record):
    """Bind the read-only Fleet projection to the exact retained delivery."""
    from dispatch_contract import dispatch_state_root
    receipt = record.get("receipt") if isinstance(record, dict) else None
    recipient = receipt.get("recipient_thread_id") if isinstance(receipt, dict) else None
    monitored = receipt.get("monitored_attempt_ids") if isinstance(receipt, dict) else None
    delivery_id = record.get("delivery_id") if isinstance(record, dict) else None
    digest = record.get("receipt_digest") if isinstance(record, dict) else None
    recipient_digest = record.get("recipient_digest") if isinstance(record, dict) else None
    if (not isinstance(receipt, dict)
            or not isinstance(monitored, list) or attempt_id not in monitored
            or not receipt.get("owner_attempt_id") or not recipient
            or delivery_id != receipt.get("pending_delivery_id")
            or digest != receipt_digest(receipt)
            or recipient_digest != pending_delivery.recipient_digest(recipient)):
        return
    name = attempt_id.replace("/", "_")
    path = dispatch_state_root(jobs) / "watchdog" / f"{name}.json"
    lock_path = path.with_suffix(".lock")
    fd = _observation_lock(lock_path)
    try:
        state = _observation_read(path)
        observation = state.get("stall_observation")
        if (not isinstance(observation, dict)
                or observation.get("attempt_id") != attempt_id):
            return
        observation.update({
            "delivery_id": delivery_id,
            "notice_digest": digest,
            "delivery_owner_attempt_id": receipt["owner_attempt_id"],
            "delivery_recipient_thread_id": recipient,
            "delivery_recipient_digest": recipient_digest,
            "delivery_recipient_kind": record.get("recipient_kind"),
            "obligation_revision": receipt.get("obligation_revision"),
        })
        state["stall_observation"] = observation
        _observation_write(path, state)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def join_process_error(returncode: int, receipt: object, parent_attempt_id: str) -> str:
    """Preserve the join protocol's typed failure, never arbitrary child output."""
    reason = "unverified-error-receipt"
    if (isinstance(receipt, dict) and receipt.get("schema_version") == 2
            and receipt.get("state") == "contract-error"
            and receipt.get("parent_attempt_id") == parent_attempt_id
            and receipt.get("children") == []):
        candidate = receipt.get("reason")
        if isinstance(candidate, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,127}", candidate):
            reason = candidate
    return f"join-process-contract-failed:exit={returncode}:reason={reason}"


def _rows(jobs: Path, attempts: Iterable[str] | None = None, *,
          require_unique: bool = False) -> dict:
    view = registry_view(Path(jobs))
    if require_unique and view.has_duplicate_attempts:
        # The registry-wide duplicate refusal of an unfiltered read, kept for
        # callers that now look up only the attempts they own.
        raise SupervisionError("supervision-attempt-ambiguous")
    rows = {}
    if attempts is None:
        selected = ((record, record.completion_metadata()) for record in view.records)
    else:
        pending = list(dict.fromkeys(attempts))
        seen = set()
        selected_rows = []
        while pending:
            aid = pending.pop()
            if aid in seen:
                continue
            seen.add(aid)
            candidates = view.completion_attempt_records(aid)
            if len(candidates) > 1:
                raise SupervisionError("supervision-attempt-ambiguous")
            if not candidates:
                continue
            record = candidates[0]
            meta = record.completion_metadata()
            selected_rows.append((record, meta))
            parent = meta.get("parent_attempt_id")
            if parent not in (None, "", "-"):
                pending.append(parent)
        selected = iter(selected_rows)
    for record, meta in selected:
        aid = meta.get("attempt_id")
        if aid:
            if len(record.fields) > 3:
                meta["_stall_worktree"] = record.fields[3]
            if aid in rows:
                raise SupervisionError("supervision-attempt-ambiguous")
            rows[aid] = (record.status, meta)
    return rows


def _owned_rows(jobs: Path, attempt_id: str) -> dict:
    """Rows of one owner and its direct children, without parsing the registry."""
    view = registry_view(Path(jobs))
    ids = {attempt_id} | {meta.get("attempt_id") for meta in
                          (record.completion_metadata() for record in view.completion_children(attempt_id))
                          if meta.get("attempt_id")}
    return _rows(jobs, ids, require_unique=True)


def _root(rows: dict, attempt: str) -> str:
    seen = set()
    while attempt in rows and attempt not in seen:
        seen.add(attempt)
        meta = rows[attempt][1]
        parent = meta.get("parent_attempt_id")
        if parent in (None, "", "-"):
            return attempt
        attempt = parent
    raise SupervisionError("supervision-lineage-unresolved")


def _awaiting_answers(jobs: Path, aid: str) -> list[str]:
    """The kept answers of a BLOCKED owner whose continuation has not launched yet."""
    from dispatch_owner_input import blocked_owner_answers
    from dispatch_replacement import _replacement_in_flight, registry_rows
    answers = blocked_owner_answers(jobs, aid)
    if not answers:
        return []
    rows = registry_rows(jobs)
    if aid in rows and _replacement_in_flight(jobs, rows, rows[aid][1]):
        return []
    return [item["id"] for item in answers]


def _attempt_stall_superseded(jobs: Path, aid: str, metadata: dict) -> bool:
    """A claimed replacement or linked retry owns the route's live attempt now."""
    from dispatch_replacement import (
        _plain_retry_successor, _replacement_in_flight, _replacement_row_of, registry_rows,
    )
    try:
        rows = registry_rows(jobs)
    except (OSError, UnicodeError, ValueError):
        return True
    if aid not in rows:
        return True
    if _replacement_in_flight(jobs, rows, metadata) or _plain_retry_successor(rows, aid):
        return True
    if _replacement_row_of(rows, aid):
        return True
    marker_path = metadata.get("completion_marker", "")
    route_file = metadata.get("owner_route_file") or metadata.get("route_file") or ""
    if marker_path and route_file:
        marker_file, route_path = Path(marker_path), Path(route_file)
        if (not marker_file.is_absolute() or not route_path.is_absolute()
                or marker_file.is_symlink() or route_path.is_symlink()):
            return False
        try:
            route = json.loads(route_path.read_text(encoding="utf-8"))
            node_id = metadata.get("route_node") or "_owner"
            node = next(item for item in route.get("nodes", []) if item.get("id") == node_id)
            marker = json.loads(marker_file.read_text(encoding="utf-8"))
            from dispatch_contract import completion_marker_is_current
            if (marker.get("attempt_id") == aid
                    and completion_marker_is_current(route, node, marker_file, marker, jobs=jobs)):
                return True
        except (OSError, UnicodeError, ValueError, TypeError, StopIteration):
            pass
    return False


def _settlement_decision(status: str, meta: dict):
    from dispatch_contract import observed_attempt_liveness
    from codex_dispatch_terminal import terminal_envelope_observed
    proof = observed_attempt_liveness(status, meta,
        terminal_envelope=terminal_envelope_observed(meta.get("log_file")),
        terminal_receipt_gate=True)
    decision = decide_attempt(status, meta, process_state=proof.process_state,
                              process_reason=proof.process_reason)
    return proof, decision


def _normal_end_proved(meta: dict, proof) -> bool:
    """The attempt's own log already proves a normal end, only its recording lags.

    The settled proof is quiescent (no live process of the attempt remains) and
    the exact log classifies pass. Anything unreadable is not evidence: the
    caller keeps the notice exactly as before."""
    if getattr(proof, "process_state", None) != "quiescent":
        return False
    try:
        from dispatch_supervisor_terminal import classify_supervisor_log
        return classify_supervisor_log(meta.get("log_file"), meta.get("harness") or "unknown").failure_class == "pass"
    except Exception:  # noqa: BLE001 -- unproven is unproven
        return False


def _pending(rows: dict, attempts: list[str], jobs: Path, reason=None, *, notice_context=None) -> bool:
    import route_parent_close
    attempts = [aid for aid in attempts if aid not in rows or not route_parent_close.row_requested(rows[aid][1], jobs)]
    if not attempts:
        return False
    if reason == "owner-input-undelivered":
        from dispatch_owner_input import unresolved
        return any(unresolved(jobs, aid) for aid in attempts)
    if reason == ANSWER_AWAITING_PARENT:
        return any(_awaiting_answers(jobs, aid) for aid in attempts)
    if reason == "attempt-stalled":
        for aid in attempts:
            metadata = (rows.get(aid) or (None, {}))[1]
            if _attempt_stall_superseded(jobs, aid, metadata):
                continue
            status = _stall_observation_for_notice(jobs, aid, rows.get(aid))
            if status and status.get("state") in {"stalled", "unknown"}:
                return True
        return False
    if reason == UNIT_CAPACITY_PAUSE:
        from dispatch_replacement import unit_capacity_pause
        return any(unit_capacity_pause(jobs, aid) for aid in attempts)
    if reason == "no-progress":
        from dispatch_replacement import parent_resume_obligation
        for aid in attempts:
            meta = (rows.get(aid) or (None, {}))[1]
            route_id = meta.get("owner_route_id") or meta.get("route_id")
            if parent_resume_obligation(jobs, aid, route_id=route_id) is not None:
                return True
        return False
    for aid in attempts:
        if aid not in rows:
            raise SupervisionError("supervision-attempt-missing")
        status, meta = rows[aid]
        # Route settlement can retire its completion wait while process cleanup
        # remains an independent obligation. Never let route close hide a live,
        # unknown, or conflicting execution.
        from dispatch_notice_state import route_obligation_closed
        route_closed = reason == "supervisor-exited" and route_obligation_closed(meta, jobs)
        _proof, decision = _settlement_decision(status, meta)
        if (reason in CONFIRMED_WAIT_REASONS and decision.action in {"wait", "recover"}
                and _execution_confirmed(jobs, aid, status, meta, decision=decision)):
            continue  # 대기(확인된 실행): the existing controller keeps observing; nobody is asked.
        if decision.action in {"wait", "recover", "reconcile", "inspect-conflict"}:
            return True
        if reason == "supervisor-exited" and _normal_end_proved(meta, _proof):
            # The attempt ended normally and only its completion recording lags
            # (the verdict reaches the row after the log and the drain already
            # prove the end): the completion notice, not this warning, is next.
            continue
        # A supervisor-exited notice may be only a lagging route-settlement
        # signal. Once that exact route is closed, do not keep it alive solely
        # because the workflow ledger is still flushing; closure-blocked remains
        # a distinct reason and does not take this branch.
        if meta.get("workflow_completion") == "runtime-v1":
            from dispatch_completion_join import completion_delivery_finished
            if not route_closed and not completion_delivery_finished(jobs, meta):
                if notice_context is not None:
                    notice_context.owner_completion(jobs, status, meta)
                    completion = {"job_registry": str(jobs), "recipient_thread_id": meta.get("parent_sid"),
                                  "monitored_attempt_ids": attempts}
                    if _recorded_completion_result(completion, require_ack=False,
                            notice_context=notice_context) is None:
                        return True
                else:
                    from dispatch_terminal_commit import owner_completion_pending
                    if owner_completion_pending(jobs, status, meta):
                        return True
    return False


def _stall_observation_for_notice(jobs, aid, row):
    """One read-only stall observation of ``aid`` for the two questions a notice asks about it.

    ``notice_is_current`` asks twice (its obligation revision, then whether it is still pending). Inside
    one Fleet collection pass the first observation is that pass's observation and the second reads
    it (the observation depends on the clock and on the attempt's processes, so the next pass
    observes again). Outside a pass (a carrier, a hook) every call observes afresh.

    Contract: one collection pass is one snapshot. Inside it this attempt has one value; a change
    that lands after the first observation (an outcome cancelled, a run ended) shows in the next
    pass, not in the same one. That is safe only because a pass is passive display: the collectors
    read and never write, and every path that acts on a notice (carrier, hook, delivery, settlement,
    question) runs outside any pass, on its own thread or process, and observes afresh. The pass
    scope is thread-local; do not open one around an acting path, and do not add the attempt's
    execution state to this key (the observation reads too many inputs to name them exactly)."""
    # Fleet is imported as ``fleet`` or as ``tools.fleet``; the pass that is open is in whichever
    # copy of the module its collectors use, so look for an open one instead of importing a new copy.
    pass_scope = next((module for module in (sys.modules.get("fleet.pass_scope"),
                                             sys.modules.get("tools.fleet.pass_scope"))
                       if module is not None and module.active()), None)
    if pass_scope is None:
        return update_attempt_stall_observation(jobs, aid, persist=False, row=row)
    return pass_scope.cached(("stall-observation", str(jobs), aid, id(row)),
                             lambda: update_attempt_stall_observation(jobs, aid, persist=False, row=row))


def _obligation_revision(rows: dict, attempts: list[str], reason: str, jobs=None) -> str:
    if reason == "owner-input-undelivered":
        from dispatch_owner_input import unresolved_revision
        return hashlib.sha256(json.dumps([(aid, unresolved_revision(jobs, aid))
                                          for aid in attempts]).encode()).hexdigest()
    if reason == ANSWER_AWAITING_PARENT:
        return hashlib.sha256(json.dumps([(aid, _awaiting_answers(jobs, aid))
                                          for aid in attempts]).encode()).hexdigest()
    if reason == "attempt-stalled":
        values = []
        for aid in attempts:
            observation = _stall_observation_for_notice(jobs, aid, rows.get(aid))
            if observation is None:
                values.append((aid, "missing", "", ""))
            else:
                state = observation.get("state", "unknown")
                values.append((aid, state, observation.get("episode_id", ""),
                               "" if state in {"stalled", "unknown"}
                               else observation.get("progress_fingerprint", "")))
        return hashlib.sha256(json.dumps(values, sort_keys=True,
            separators=(",", ":")).encode()).hexdigest()
    if reason != "terminal-evidence-conflict":
        return ""
    value = [(aid, terminal_conflict_digest(rows[aid][1])) for aid in attempts]
    return hashlib.sha256(json.dumps(value).encode()).hexdigest()


def materialize(jobs: Path, attempts: set[str], *, reason: str,
                observer_error: str = "") -> list[dict]:
    """Idempotent handback per exact root/batch/reason, with no row mutation.

    `observer_error` is the last observation failure that ended the wait; it
    rides only on the notice written when the wait stops, never per round.
    """
    if reason not in REASONS:
        raise SupervisionError("supervision-reason-invalid")
    jobs = jobs.resolve()
    rows = _rows(jobs, attempts)
    if reason in CLOSURE_REASONS:
        # Closure judged again after the completion was delivered is not news.
        from dispatch_completion_join import completion_delivery_finished
        attempts = {aid for aid in attempts
                    if aid not in rows or not completion_delivery_finished(jobs, rows[aid][1])}
    groups: dict[str, list[str]] = {}
    for aid in sorted(attempts):
        groups.setdefault(_root(rows, aid), []).append(aid)
    results = []
    for owner, monitored in groups.items():
        meta = rows[owner][1]
        recipient = meta.get("parent_sid", "")
        kind = meta.get("parent_completion_delivery", "")
        if not recipient or kind not in pending_delivery.RECIPIENT_KINDS:
            raise SupervisionError("supervision-parent-carrier-unbound")
        receipt = {
            "schema_version": 1, "kind": KIND, "state": "attention",
            "owner_attempt_id": owner, "monitored_attempt_ids": monitored,
            "recipient_thread_id": recipient,
            "sealed_batch_id": meta.get("managed_sealed_batch_id", ""),
            "job_registry": str(jobs), "reason": reason,
            "obligation_revision": _obligation_revision(rows, monitored, reason, jobs),
            "responsible": "supervision-controller", "required_action": "inspect-recovery",
        }
        if observer_error:
            receipt["observer_error"] = " ".join(str(observer_error).split())[:500]
        key = hashlib.sha256(json.dumps(receipt, sort_keys=True).encode()).hexdigest()
        delivery = "delivery-" + key
        receipt["pending_delivery_id"] = delivery
        record = pending_delivery.create(jobs.parent, delivery_id=delivery,
            recipient_kind=kind, recipient_key=recipient,
            # The work obligation outlives gateway connections. The courier
            # proves the current recipient generation when claiming it.
            session_generation="", session_generation_supported="0",
            attempt_ids=[owner], parent_attempt_id=owner,
            route_id=meta.get("owner_route_id") or meta.get("route_id") or "route-free",
            route_node=meta.get("route_node") or "supervision",
            receipt=receipt, receipt_digest=receipt_digest(receipt),
            row_revisions={owner: "supervision:" + key})
        if reason == "attempt-stalled":
            for monitored_attempt in receipt["monitored_attempt_ids"]:
                _attach_stall_delivery(jobs, monitored_attempt, record)
        if reason in {"attempt-stalled", UNIT_CAPACITY_PAUSE}:
            try:
                from peer_obligations import retain_registered_notice
                retain_registered_notice(jobs, record)
            except (OSError, ValueError, RuntimeError):
                # The canonical pending record remains discoverable on the next
                # normal observation pass if retention is temporarily unavailable.
                pass
        results.append(record)
    return results


def retain_parent_continuation(jobs: Path, owner_attempt_id: str, reason: str) -> bool:
    """Publish the same parent-start notice from the close and recovery paths."""
    try:
        records = materialize(Path(jobs), {owner_attempt_id}, reason=reason)
    except (OSError, ValueError, pending_delivery.PendingDeliveryError):
        return False
    try:
        from peer_obligations import retain_registered_notice
        for record in records:
            retain_registered_notice(jobs, record)
    except (OSError, ValueError, RuntimeError):
        # The normal carrier can still read the durable pending record.
        pass
    return bool(records)


def handover_identity_refusal(jobs: Path, owner_attempt_id: str, start_receipt: dict) -> dict:
    """Durably hand an identity-only replacement refusal to its route parent."""
    if start_receipt.get("reason") != "replacement-parent-identity-unproven":
        return {}
    from dispatch_owner_input import retained
    reason = ANSWER_AWAITING_PARENT if retained(jobs, owner_attempt_id) else "no-progress"
    if retain_parent_continuation(jobs, owner_attempt_id, reason):
        return {"parent_notified": True,
                "next_step": ("The route parent has a durable notice to continue this exact replacement. "
                              "Its runtime will recheck the existing route start and parent authority when "
                              "the notice is consumed; this receipt does not claim that a worker launched.")}
    return {"parent_notified": False,
            "next_step": ("The route parent remains the only session allowed to start this replacement, but "
                          "no durable parent notice was recorded. Continue with the existing route start from "
                          "that parent; no launch-settlement wait is required.")}


def validate(receipt: dict, *, expected_thread: str | None = None,
             expected_epoch: int | None = None) -> dict:
    keys = {"schema_version", "kind", "state", "owner_attempt_id", "monitored_attempt_ids",
            "recipient_thread_id", "sealed_batch_id", "job_registry",
            "reason", "responsible", "required_action", "pending_delivery_id", "obligation_revision"}
    # `observer_error` is present only on a notice that ends a wait whose last
    # rounds failed to observe; older records carry neither key nor detail.
    if (not isinstance(receipt, dict) or not keys <= set(receipt) <= keys | {"observer_error"}
            or receipt.get("kind") != KIND or receipt.get("schema_version") != 1
            or receipt.get("state") != "attention" or receipt.get("reason") not in REASONS
            or receipt.get("required_action") != "inspect-recovery"
            or receipt.get("responsible") != "supervision-controller"):
        raise SupervisionError("supervision-shape-invalid")
    text_keys = keys - {"schema_version", "monitored_attempt_ids"}
    if "observer_error" in receipt:
        text_keys = text_keys | {"observer_error"}
    if (any(not isinstance(receipt[key], str) for key in text_keys)
            or not Path(receipt["job_registry"]).is_absolute()
            or any(ord(char) < 32 for key in text_keys for char in receipt[key])):
        raise SupervisionError("supervision-field-invalid")
    attempts = receipt["monitored_attempt_ids"]
    if (not isinstance(attempts, list) or not attempts
            or any(not isinstance(a, str) or not re.fullmatch(r"att-[A-Za-z0-9._-]+", a)
                   for a in [*attempts, receipt["owner_attempt_id"]])
            or attempts != sorted(set(attempts))):
        raise SupervisionError("supervision-attempts-invalid")
    if expected_thread is not None and receipt["recipient_thread_id"] != expected_thread:
        raise SupervisionError("supervision-thread-mismatch")
    # Unlike an approval gate, recovery is attempt-scoped, not tied to a
    # particular connection. The common transport fences its live epoch.
    return dict(receipt)


def validate_digest(receipt: dict, supplied: str) -> None:
    if receipt_digest(receipt) != supplied:
        raise SupervisionError("supervision-digest-mismatch")


def validate_receipt(receipt: dict, *, jobs: Path, expected_thread_id: str,
                     expected_epoch: int, expected_attempts: set[str],
                     expected_sealed_batch_id: str, validate_live: bool = True) -> dict:
    receipt = validate(receipt, expected_thread=expected_thread_id, expected_epoch=expected_epoch)
    if (not jobs.is_absolute() or jobs.is_symlink() or str(jobs) != receipt["job_registry"]
            or receipt["owner_attempt_id"] not in expected_attempts
            or receipt["sealed_batch_id"] != expected_sealed_batch_id):
        raise SupervisionError("supervision-binding-mismatch")
    rows = _rows(jobs, set(receipt["monitored_attempt_ids"]) | {receipt["owner_attempt_id"]})
    owner = receipt["owner_attempt_id"]
    if owner not in rows:
        raise SupervisionError("supervision-owner-missing")
    meta = rows[owner][1]
    if (meta.get("parent_sid") != expected_thread_id
            or meta.get("managed_sealed_batch_id", "") != expected_sealed_batch_id
            or any(_root(rows, aid) != owner for aid in receipt["monitored_attempt_ids"])):
        raise SupervisionError("supervision-lineage-mismatch")
    # A recovered batch must not receive an obsolete intervention request.
    if _obligation_revision(rows, receipt["monitored_attempt_ids"], receipt["reason"], Path(receipt["job_registry"])) != receipt["obligation_revision"]:
        raise SupervisionError("supervision-resolved")
    if validate_live and (not _pending(rows, receipt["monitored_attempt_ids"], jobs, receipt["reason"])
                          or _cleanup_only_result(receipt) is not None):
        raise SupervisionError("supervision-resolved")
    record = pending_delivery.read(jobs.parent, expected_thread_id, receipt["pending_delivery_id"])
    if record is None or record.get("receipt") != receipt:
        raise SupervisionError("supervision-authority-missing")
    return receipt


def validate_pending_record(record: dict, **kwargs) -> dict:
    receipt = validate_receipt(record.get("receipt"), **kwargs)
    if (record.get("delivery_id") != receipt["pending_delivery_id"]
            or record.get("attempt_ids") != [receipt["owner_attempt_id"]]
            or record.get("parent_attempt_id") != receipt["owner_attempt_id"]
            or record.get("recipient_digest") != pending_delivery.recipient_digest(receipt["recipient_thread_id"])
            or record.get("receipt_digest") != receipt_digest(receipt)):
        raise SupervisionError("supervision-pending-mismatch")
    return dict(record)


def gateway_delivery_id(receipt: dict) -> str:
    return "sn-dlv-" + receipt_digest(validate(receipt)).removeprefix("sha256:")


def notice_is_current(record: dict, *, notice_context=None) -> bool:
    """Shared pre-delivery check for native prompt and async carriers."""
    receipt = validate(record.get("receipt"))
    from dispatch_notice_state import NoticeReadContext
    notice_context = notice_context or NoticeReadContext()
    if record.get("receipt_digest") != receipt_digest(receipt):
        raise SupervisionError("supervision-digest-mismatch")
    rows = _rows(Path(receipt["job_registry"]),
                 set(receipt["monitored_attempt_ids"]) | {receipt["owner_attempt_id"]})
    owner = receipt["owner_attempt_id"]
    if (owner not in rows or rows[owner][1].get("parent_sid") != receipt["recipient_thread_id"]
            or any(_root(rows, aid) != owner for aid in receipt["monitored_attempt_ids"])):
        raise SupervisionError("supervision-lineage-mismatch")
    if _obligation_revision(rows, receipt["monitored_attempt_ids"], receipt["reason"], Path(receipt["job_registry"])) != receipt["obligation_revision"]:
        return False
    if _cleanup_only_result(receipt) is not None:
        return False  # Retire the model wake; the cleanup controller still owns its observation.
    # Send-time precedence (d8): one completion, one path. An attention whose
    # every monitored attempt already has its exact completion record (open or
    # acked) retires without a send; that completion record is the replacement.
    # A single unresolved attempt keeps the attention current. Completion
    # records themselves never consult this path, so they are never suppressed.
    if _recorded_completion_result(receipt, require_ack=False,
                                   notice_context=notice_context) is not None:
        return False
    return _pending(rows, receipt["monitored_attempt_ids"], Path(receipt["job_registry"]),
                    receipt["reason"], notice_context=notice_context)


def _residue_text(receipt: dict) -> str:
    """Name survivors a finished worker left running; display only, empty when none."""
    try:
        from dispatch_contract import residue_live_pids
        rows = _rows(Path(receipt["job_registry"]),
                     set(receipt["monitored_attempt_ids"]) | {receipt["owner_attempt_id"]})
    except (OSError, ValueError, SupervisionError):
        return ""
    parts = []
    for aid in receipt["monitored_attempt_ids"]:
        pids = residue_live_pids(rows[aid][1]) if aid in rows else ()
        if pids:
            parts.append(f"{aid} finished, but the worker left process pid "
                         f"{', '.join(map(str, pids[:4]))} running")
    if not parts:
        return ""
    return (" " + "; ".join(parts) + ". The row closes by itself once that process exits; "
            "stop it if it is no longer needed. Nothing is signalled automatically.")


# The fixed opening of a needs-attention notice; a reader can tell Hearting's own text by it.
NEEDS_ATTENTION_HEAD = "Hearting supervision needs attention. This is not workflow completion. "
# Words only one kind of its text has: what the text's first line tells it by (`delivery_first_line`).
CLEANUP_ONLY_WORDS = "This notice retains cleanup observation only"
SETTLING_HEAD = ("Hearting supervision: the worker ended normally, but a process it started is still running "
                 "-- not a blockage, and not finished either. ")
_GOES_ON = ("This session's runtime scheduled the route's start", "The same route will try to continue",
            "The route parent has an armed start for the remaining replacement work.")


def goes_on_words() -> tuple[str, ...]:
    return _GOES_ON + notice_text.forms("notice.continuing_unchanged_failure",
        "The owner ended FAIL without changing source. The route is continuing once.")


def _printed(name: str) -> str:
    from parent_next_directive import entrypoint
    return entrypoint(Path(__file__).resolve().parents[1], f"utilities/{name}")


def _resume_text(receipt: dict) -> str:
    """The route's start command for the notice's owner, or "" when its route cannot be read."""
    try:
        from dispatch_replacement import _route
        from parent_next_directive import resume_command
        rows = _rows(Path(receipt["job_registry"]), {receipt["owner_attempt_id"]})
        path, _route_doc = _route(Path(receipt["job_registry"]), receipt["owner_attempt_id"],
                                  rows[receipt["owner_attempt_id"]][1])
        return resume_command(path, receipt["job_registry"], agent_home=Path(__file__).resolve().parents[1])
    except Exception:  # noqa: BLE001 -- the notice still names the owner
        return ""


def _acknowledged_completion_result(receipt: dict) -> dict | None:
    """Return the exact all-child receipt when its current recipient ACKed it."""
    return _recorded_completion_result(receipt, require_ack=True)


def _recorded_completion_result(receipt: dict, *, require_ack: bool, notice_context=None) -> dict | None:
    """Cover all monitored attempts using existing exact receipt projections."""
    try:
        import dispatch_pending_delivery as pending
        from dispatch_completion_join import (current_attempt_row, recover_acknowledged_batch_outcome,
                                               current_batch_receipt_projection)
        from dispatch_seat_handover import effective_parent
        jobs = Path(receipt["job_registry"])
        monitored = set(receipt["monitored_attempt_ids"])
        covered = {}
        # Fleet already owns one fresh read-only lineage observation per scan.
        # Carriers outside that scope keep their original per-recipient reads.
        read_context = passive_read_context()
        recipient_options = {'read_context': read_context} if read_context is not None else {}
        for attempt in sorted(monitored):
            row = current_attempt_row(jobs, attempt)
            if row is None:
                return None
            meta = row.metadata
            target = effective_parent(meta, jobs, **recipient_options)
            if (meta.get("parent_sid") != receipt["recipient_thread_id"]
                    or not meta.get("delivery_id") or not target):
                return None
            record = pending.read(jobs.resolve(strict=True).parent,
                                  meta["parent_sid"], meta["delivery_id"])
            body = (record or {}).get("receipt")
            if not isinstance(body, dict):
                continue
            # Per-child terminal receipts keep scope in the pending identity,
            # leaving parent_attempt_id empty in the immutable body. The shared
            # projection verifies that identity before projecting legacy scope.
            parent_attempt = body.get("parent_attempt_id") or record.get("parent_attempt_id", "")
            attempt_ids = {child.get("attempt_id") for child in body.get("children", [])
                           if isinstance(child, dict)}
            if not attempt_ids:
                continue
            # A receipt can include siblings outside the notice's monitored
            # subset. Their effective recipients remain fresh too, even when
            # the unchanged receipt bytes below are reused.
            if notice_context is not None:
                for aid in sorted(attempt_ids):
                    member = current_attempt_row(jobs, aid)
                    if member is None or effective_parent(member.metadata, jobs, **recipient_options) != target:
                        return None
            def project(observer):
                observer("file", jobs)
                # Include every batch member, not only this notice's subset.
                from dispatch_notice_state import bound_route
                for aid in sorted(attempt_ids):
                    member = current_attempt_row(jobs, aid)
                    if member is None:
                        return None
                    member_meta = member.metadata
                    if member_meta.get("parent_sid") and member_meta.get("delivery_id"):
                        observer("file", pending.record_path(jobs.resolve(strict=True).parent,
                            member_meta["parent_sid"], member_meta["delivery_id"]))
                    bound_route(member_meta, jobs, observer=observer)
                projection = recover_acknowledged_batch_outcome if require_ack else current_batch_receipt_projection
                return projection(jobs, attempt_ids, recipient_sid=target,
                    parent_attempt_id=parent_attempt,
                    parent_completion_delivery=meta.get("parent_completion_delivery", ""))
            # Effective recipient and current record are always read above.
            # Only the stored receipt projection is reused, never that authority.
            if notice_context is not None:
                recovered = notice_context.read(("completion", str(jobs.resolve()),
                    tuple(sorted(attempt_ids)), target, parent_attempt,
                    meta.get("parent_completion_delivery"), require_ack), project)
            else:
                projection = recover_acknowledged_batch_outcome if require_ack else current_batch_receipt_projection
                recovered = projection(jobs, attempt_ids, recipient_sid=target,
                    parent_attempt_id=parent_attempt,
                    parent_completion_delivery=meta.get("parent_completion_delivery", ""))
            if recovered is None:
                continue
            children = recovered.get("children")
            if (isinstance(children, list) and children
                    and all(isinstance(child, dict) and child.get("status") == "done"
                            and child.get("readiness") == "ready"
                            and child.get("required_action") == "advance-completed"
                            for child in children)):
                covered.update({child["attempt_id"]: child for child in children})
        return {"children": list(covered.values())} if monitored and monitored <= covered.keys() else None
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        return None


def _exact_notice_diagnosis(receipt: dict, notice_context=None) -> dict:
    """The exact owner row's recorded completion diagnosis, or an empty map."""
    try:
        from dispatch_completion_join import exact_attempt_row
        from dispatch_notice_state import NoticeReadContext
        row = exact_attempt_row(Path(receipt["job_registry"]), receipt["owner_attempt_id"])
        diagnosis = (notice_context or NoticeReadContext()).owner_completion(
            Path(receipt["job_registry"]), row.status, row.metadata)
    except Exception:  # noqa: BLE001 -- closure remains controller-owned if the exact row is unavailable
        return {}
    return diagnosis if isinstance(diagnosis, dict) else {}


NEW_CLOSURE_WORDING = "The next completion join judges closure again; the same files give the same result."

# A held refusal carries the durable evidence digest it was judged on. Only
# that shape, at the route-closed checkpoint, describes what the next settle
# would see again; an old record without evidence is retried.
_HELD_REFUSAL_EVIDENCE = re.compile(r"sha256:[0-9a-f]{64}")


def _held_finalize_diagnosis(diagnosis: dict) -> bool:
    """Whether this owner diagnosis still holds a deterministic finalize refusal."""
    if not isinstance(diagnosis, dict) or diagnosis.get("checkpoint") != "route-closed":
        return False
    refusal = diagnosis.get("last_refusal")
    if not isinstance(refusal, dict):
        return False
    evidence = refusal.get("evidence")
    if not isinstance(evidence, str) or not _HELD_REFUSAL_EVIDENCE.fullmatch(evidence):
        return False
    from route_authority import deterministic_finalize_refusal
    return deterministic_finalize_refusal(refusal.get("reason"), refusal.get("detail"))


def _held_finalize_refusal(receipt: dict, notice_context=None) -> bool:
    """Whether this closure-blocked notice describes a held deterministic finalize refusal."""
    blocked = [child.get("reason") for child in receipt.get("children") or []
               if isinstance(child, dict) and str(child.get("reason") or "").startswith("closure-blocked:")]
    if blocked:
        # A batch may mix a held child with a gate-blocked one; only an
        # all-held batch keeps the held wording, so the gate child's own
        # recovery advice is not replaced.
        return all(reason == "closure-blocked:producer-finalize-refused" for reason in blocked)
    return _held_finalize_diagnosis(_exact_notice_diagnosis(receipt, notice_context))


def _completion_refusal_notice(receipt: dict, *, notice_context=None) -> str:
    """Render late-bound refusal details from this receipt's exact owner row."""
    try:
        utility = _printed("dispatch_terminal_commit.py")
    except Exception:  # noqa: BLE001 -- a read-only path fallback keeps the pending notice useful
        utility = ""
    clean = lambda value: re.sub(r"[\x00-\x1f\x7f]", "", str(value))[:2048]
    command = shlex.join((["python3", str(utility)] if utility else
                          ["hearting", "run", "dispatch_terminal_commit"]) + ["inspect",
                          "--jobs", clean(receipt["job_registry"]),
                          "--attempt", clean(receipt["owner_attempt_id"])])
    diagnosis = _exact_notice_diagnosis(receipt, notice_context)
    refusal = diagnosis.get("last_refusal")
    if not isinstance(refusal, dict):
        checkpoint = diagnosis.get("checkpoint")
        detail = f" The last recorded checkpoint is {checkpoint}." if isinstance(checkpoint, str) else ""
        return ("No recorded refusal is available." + detail
                + " "+NEW_CLOSURE_WORDING+" Read-only diagnosis: " + command)
    reason = refusal.get("reason")
    raw_detail = refusal.get("detail", "")
    nested_output_invalid = reason == "producer-finalize-failed" and isinstance(raw_detail, str) \
        and raw_detail.startswith("output-invalid:")
    held = _held_finalize_diagnosis(diagnosis)
    if held and not nested_output_invalid:
        # A deterministic route-lineage refusal recorded with durable evidence
        # at the route-closed checkpoint is recorded evidence, not in-flight
        # work: the same settle would produce the same answer.
        return ("This refusal is not retried automatically on the same evidence; a later join or "
                "finish judges it again only after the route lineage or the installed runtime changes. "
                "Read-only diagnosis: " + command)
    if reason != "output-invalid" and not nested_output_invalid:
        safe_reason = reason if isinstance(reason, str) and re.fullmatch(r"[a-z0-9-]{1,80}", reason) else "closure-refused"
        return (f"The last recorded closure refusal is {safe_reason}. The existing controller retries when possible; "
                "read-only diagnosis: " + command)
    # Producer validation records a semicolon-separated list of code:locator
    # values. Keep only that known shape and strip control characters.
    details = []
    if isinstance(raw_detail, str):
        for item in raw_detail.split(";"):
            match = (re.match(r"[a-z0-9-]{1,80}:[^;\x00-\x1f\x7f]{1,500}", item)
                     or re.fullmatch(r"and [0-9]{1,9} more", item))
            if match:
                details.append(match.group(0))
    safe_detail = "; ".join(details) if details else "invalid payload locator"
    path = refusal.get("record_path")
    safe_path = clean(path) if isinstance(path, str) else "record path unavailable"
    remediation = refusal.get("remediation")
    safe_remediation = (remediation if isinstance(remediation, str) and "\n" not in remediation and "\r" not in remediation
                        else "Correct the locator, mark its exact payload directory for self-exclusion, or move it outside the cycle.")
    cause = "producer-finalize-failed (output-invalid)" if nested_output_invalid else "output-invalid"
    retry = ("It is not judged again while those files stay as they are; once one is renamed, moved or "
             "its directory is marked, the next completion join judges closure again."
             if held else NEW_CLOSURE_WORDING)
    return (f"The last recorded closure refusal is {cause}: {safe_detail}. Record: {safe_path}. "
            f"{safe_remediation} {retry} Read-only diagnosis: {command}")


def _cleanup_only_result(receipt: dict) -> dict | None:
    if receipt["reason"] in {"process-unverifiable", "join-deadline", "join-observer-failed",
                              "supervisor-exited", "watch-deadline", "receiver-unavailable"}:
        return _acknowledged_completion_result(receipt)
    return None


def _cleanup_only_text(receipt: dict, completed: dict) -> str:
    attempts = ", ".join(receipt["monitored_attempt_ids"])
    text = (f"The exact settled completion for {attempts} was already received by the current parent. "
            f"{CLEANUP_ONLY_WORDS}; the process cleanup is still live or unknown "
            "under the existing controller. Do not restart the goal, repeat completed follow-through, "
            "or ask the user whether to wait or cancel. This notice grants no process signal, registry "
            "rewrite, retry, or cancellation. Preserve any new failure, conflict, unfinished work, or "
            "direct user question. The parent result remains the exact received result.")
    try:
        import dispatch_pending_delivery as pending
        from dispatch_completion_join import current_attempt_row
        completion_times = []
        for child in completed.get("children", []):
            if not isinstance(child, dict) or not isinstance(child.get("attempt_id"), str):
                continue
            row = current_attempt_row(Path(receipt["job_registry"]), child["attempt_id"])
            if row is None or not row.metadata.get("parent_sid") or not row.metadata.get("delivery_id"):
                continue
            record = pending.read(Path(receipt["job_registry"]).resolve(strict=True).parent,
                                  row.metadata["parent_sid"], row.metadata["delivery_id"])
            timing = (record or {}).get("timestamp_provenance") or {}
            first_send = timing.get("first_send_at_utc") or "unknown"
            received = timing.get("receive_at_utc") or "unknown"
            first_source = timing.get("first_send_source") or "unknown"
            receive_source = timing.get("receive_source") or "unknown"
            completion_times.append(f"{child['attempt_id']} first observed send={first_send} ({first_source}), "
                                    f"exact receipt={received} ({receive_source})")
        if completion_times:
            text += " Original completion delivery timing (UTC wall clock): " + "; ".join(completion_times) + "."

        rows = _rows(Path(receipt["job_registry"]), set(receipt["monitored_attempt_ids"]))
        from dispatch_contract import residue_live_pids
        residues = []
        for attempt in receipt["monitored_attempt_ids"]:
            row = rows.get(attempt)
            pids = residue_live_pids(row[1]) if row else ()
            if pids:
                residues.append(f"{attempt} residue pid(s) {', '.join(map(str, pids[:4]))}")
        if residues:
            text += " Observed cleanup residue: " + "; ".join(residues) + "."
    except (OSError, ValueError, SupervisionError):
        pass
    return text


# Set on a delivered record (not its receipt) when its carrier started the continuation.
CONTINUED_KEY = "parent_continuation"


def continue_for_parent(record: dict, *, session_id: str, recipient_kind: str,
                        environ=None, arm=None) -> dict | None:
    """Let the route parent resume an answer or exact resultless replacement notice.

    Only the route's parent launches it (`route_authority.require_replacement_parent`). The carrier
    that kept its claim for `session_id` runs under that session's own identity and arms the route's
    existing `start` path. Exact replacement records use their source edge; ordinary answers keep
    their existing answer-resume behavior."""
    receipt = record.get("receipt") if isinstance(record, dict) else None
    if (not session_id or not isinstance(receipt, dict) or receipt.get("kind") != KIND
            or receipt.get("reason") not in {ANSWER_AWAITING_PARENT, "no-progress", UNIT_CAPACITY_PAUSE}):
        return None
    try:
        from dispatch_replacement import _route, launch_input, source_reservation
        from session_identity import session_env
        harness = recipient_kind.split("-", 1)[0]
        jobs = Path(receipt["job_registry"])
        owner = receipt["owner_attempt_id"]
        metadata = _rows(jobs, {owner})[owner][1]
        route_file, route = _route(jobs, owner, metadata)
        env = {**(os.environ if environ is None else environ),
               session_env()[harness][0]: session_id, "AGENT_DISPATCH_CALLER_HARNESS": harness}
        if harness == "codex" and receipt["reason"] == UNIT_CAPACITY_PAUSE:
            # The carrier may inherit the interrupted worker's runtime. The unit
            # selector must see the parent runtime sealed by the original launch.
            parent = launch_input(jobs, owner, metadata)["resolved"]
            env["AGENT_DISPATCH_CURRENT_TRANSPORT"] = parent.get("parent_transport") or "unknown"
            env["AGENT_DISPATCH_CURRENT_SANDBOX"] = parent.get("parent_sandbox") or "unknown"
        if arm is None:
            from capacity_auto_resume import arm
        result = {"reason": receipt["reason"], "route_id": route.get("route_id")}
        if receipt["reason"] in {"no-progress", UNIT_CAPACITY_PAUSE} or source_reservation(jobs, owner):
            result["source_attempt_id"] = owner
        return arm(result, route_file, jobs, environ=env)
    except Exception:  # noqa: BLE001 -- the notice still carries the start command
        return None


# Settlement verdicts left after a committed PASS: the process tree is still draining
# (`wait`) or the completion controller has not delivered yet. Reconcile and conflict
# verdicts are not settlement; an unverifiable verdict is settlement only for the exact
# cleanup proofs a normally ended worker is still completing (SETTLING_PROCESS_REASONS).
SETTLING_ACTIONS = frozenset({"wait", "advance", "complete"})
# After the final result is committed (`done`), these unverifiable reasons mean only that
# the exact post-exit cleanup proof is not complete yet -- the judgment itself is unchanged
# and still fail-closed; it decides only the timing and wording of a notice.
SETTLING_PROCESS_REASONS = frozenset({"post-exit-receipt-incomplete", "attempt-descendant-unverifiable"})
SETTLING_PROOF = "settle"


def _settling_action(status: str, meta: dict, blockers: list | None = None, *,
                     any_result: bool = False) -> str | None:
    """The settlement action of one attempt that ended with a committed PASS, else None.

    ``any_result`` also takes the worker's own readable FAIL or BLOCKED: it ended as normally."""
    from dispatch_attempt_policy import readable_result, terminal_conflict_pending, verdict_pass
    if (status != "done" or terminal_conflict_pending(meta)
            or not (verdict_pass(meta) or any_result and readable_result(meta))):
        return None
    proof, decision = _settlement_decision(status, meta)
    if decision.action in SETTLING_ACTIONS:
        return decision.action
    if decision.action == "recover" and proof.process_reason in SETTLING_PROCESS_REASONS:
        if blockers is not None and getattr(proof, "blocker", ""):
            blockers.append(proof.blocker)   # display only: the unreadable process this verdict kept
        return SETTLING_PROOF
    return None


def settlement_only(jobs: Path, attempts) -> bool:
    """True when every attempt still owed something handed over its own result and only
    Hearting's own settlement remains: its processes draining, the cleanup proof, the
    completion record or its delivery.

    An attempt that owes nothing is not asked: a review answered by a later round, or a test
    a retry passed, says nothing about how the owner ended. An open row, a death without a
    result, a conflict or anything unreadable is not settlement-only."""
    try:
        rows = _rows(Path(jobs), set(attempts))
        owed = [aid for aid in attempts if _pending(rows, [aid], Path(jobs), "supervisor-exited")]
        return bool(owed) and all(
            _settling_action(*rows[aid], any_result=True) is not None for aid in owed)
    except Exception:  # noqa: BLE001 -- unknown evidence is noticed at once, as before
        return False


def settling_after_pass(receipt: dict, blockers: list | None = None) -> list[tuple[str, str]]:
    """(attempt, settlement action) of a `supervisor-exited` notice when every attempt ended
    with a committed PASS, only its settlement remains and a process it started is still
    running; [] whenever anything else is true or unreadable.

    The supervisor's exit then is the ordinary end of a finished worker whose process is still
    draining. Display only -- the record, its delivery and the controller's duty are unchanged."""
    if receipt.get("reason") != "supervisor-exited":
        return []
    settled, found = [], []
    try:
        attempts = list(receipt["monitored_attempt_ids"])
        rows = _rows(Path(receipt["job_registry"]), set(attempts) | {receipt["owner_attempt_id"]})
        for aid in attempts:
            action = _settling_action(*rows[aid], found)
            if action is None:
                return []
            settled.append((aid, action))
    except Exception:  # noqa: BLE001 -- unknown evidence keeps the ordinary attention text
        return []
    if blockers is not None:   # only a notice whose every attempt is settling names them, once each
        blockers.extend(dict.fromkeys(found))
    # The orphan watcher records a batch whose only remainder is settlement after it has
    # waited SETTLING_NOTICE_SECONDS past the owner's end; one that never finishes within
    # that ceiling -- including a live descendant whose environment cannot be read -- is
    # the ordinary attention notice, not settlement. A running process keeps its own text.
    return settled if any(action == "wait" for _aid, action in settled) else []


def _live_pids(receipt: dict, attempts: list[str]) -> list[int]:
    """Tagged processes still running for these attempts; display only, [] when unreadable."""
    try:
        from dispatch_contract_process import attempt_tagged_descendants
        rows = _rows(Path(receipt["job_registry"]), set(attempts))
        return [int(member[0]) for aid in attempts
                for member in attempt_tagged_descendants(rows[aid][1]).members][:4]
    except Exception:  # noqa: BLE001 -- the notice still names the attempts
        return []


def _settling_text(receipt: dict, settled: list[tuple[str, str]]) -> str:
    attempts = [aid for aid, _action in settled]
    utility = _printed("dispatch-registry.py")
    commands = " ; ".join(f"python3 {shlex.quote(str(utility))} reconcile --jobs "
                          f"{shlex.quote(receipt['job_registry'])} --attempt {shlex.quote(aid)}"
                          for aid in attempts)
    running = [aid for aid, action in settled if action == "wait"]
    # A tagged descendant may be a Hearting helper or work the worker started (training,
    # a server); nothing here tells them apart, so the notice does not call it settlement.
    residue = _residue_text(receipt)   # a sealed residue already names its pids
    pids = [] if residue else _live_pids(receipt, running)
    named = f" (pid {', '.join(map(str, pids))})" if pids else ""
    return (SETTLING_HEAD
            + f"reason=supervisor-exited owner={receipt['owner_attempt_id']}. "
            f"{', '.join(attempts)} finished with PASS; {', '.join(running)} still has a running "
            f"process{named}. It may be Hearting's own cleanup or work the worker started. Do not report "
            "the work as finished while it runs; if it is the user's work, tell the user it is still "
            "running. Hearting signals nothing; the row closes by itself once that process exits and the "
            "route's completion notice follows from the existing completion controller. Read-only diagnosis: "
            + commands + residue)


def _handed_over_text(metadata: dict, observation: dict | None) -> str:
    """What an unverified attempt's own log already settles: the verdict it handed over, and its
    artifact with the time it was last written. "" while the log ends without a valid result, or
    unless the census alone is what could not be read: a process it left may still run."""
    observation = observation or {}
    if (observation.get("execution_state") != "unknown"
            or str(observation.get("execution_reason") or "attempt-").startswith("attempt-")
            or any(str(item[2]).startswith("unclassified:")
                   for item in observation.get("execution_identities") or () if len(item) > 2)):
        return ""
    try:
        from codex_dispatch_terminal import inspect_terminal_attempt
        terminal = inspect_terminal_attempt(
            metadata.get("log_file"), worktree=metadata.get("_stall_worktree"),
            artifact_root_metadata=metadata.get("artifact_root"), worker_type=metadata.get("worker_type"),
            artifact_binding=metadata, include_failure_detail=True)
        if terminal.get("state") != "valid":
            return ""
        verdict = terminal.get("assessment_verdict") or terminal["verdict"]
        text = (f"the worker already handed over its result (verdict {verdict}); only the check that its "
                "processes ended remains")
        encoded = str(terminal.get("artifact_path_b64") or "")
        if encoded:
            path = Path(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode("utf-8"))
            written = time.strftime("%Y-%m-%d %H:%M", time.localtime(path.stat().st_mtime))
            instead = " instead of starting the work again" if verdict == "PASS" else ""
            text += f". Read that result{instead}: {path} (last written {written})"
        if verdict == "BLOCKED" and terminal.get("blocker_detail_excerpt"):
            text += (f". Blocker reported: {terminal['blocker_detail_excerpt']} "
                     f"(the last lines of {metadata['log_file']})")
        return text
    except Exception:  # noqa: BLE001 -- an unreadable result keeps the ordinary unverified text
        return ""


def render_text(receipt: dict, *, continued: dict | None = None, notice_context=None,
                lang: str | None = None) -> str:
    receipt = validate(receipt)
    completed = _cleanup_only_result(receipt)
    if completed is not None:
        return _cleanup_only_text(receipt, completed)
    if receipt["reason"] == "attempt-stalled":
        rows = _rows(Path(receipt["job_registry"]),
                     set(receipt["monitored_attempt_ids"]) | {receipt["owner_attempt_id"]})
        messages = []
        route_commands = []
        for aid in receipt["monitored_attempt_ids"]:
            status, metadata = rows.get(aid, ("unknown", {}))
            observation = update_attempt_stall_observation(
                Path(receipt["job_registry"]), aid, persist=False,
                row=(status, metadata) if metadata else None)
            route_id = metadata.get("owner_route_id") or metadata.get("route_id") or "unknown-route"
            route_node = metadata.get("route_node") or ("_owner" if metadata.get("worker_type") == "owner" else "unknown-node")
            route_attention = observation.get("route_attention") if observation else None
            if isinstance(route_attention, dict):
                reason = route_attention.get("reason") or "needs-attention"
                action = route_attention.get("required_action") or "inspect-recovery"
                command = route_attention.get("command") or ""
                gate = route_attention.get("gate")
                detail = f"; gate={gate}" if gate else ""
                if command:
                    route_commands.append((route_attention.get("command_kind") or "recovery", command))
                if reason == "work-parent-recovery-required":
                    authority = " This is a current-parent authority handoff, not human approval."
                elif reason.startswith("human-gate-"):
                    authority = " This gate state is distinct from parent authority and an active human wait."
                else:
                    authority = ""
                messages.append(f"{route_id}/{route_node} attempt {aid}: route needs attention; "
                                f"reason={reason}; required_action={action}{detail}.{authority}")
                continue
            if not observation or observation.get("state") == "unknown":
                messages.append(f"{route_id}/{route_node} attempt {aid}: "
                                + (_handed_over_text(metadata, observation)
                                   or "execution or progress is unverified; do not infer that it ended"))
            elif observation.get("reason") == "execution-absent":
                messages.append(f"{route_id}/{route_node} attempt {aid}: no exact runtime/command process "
                                "is present; a carrier may still be alive")
            elif observation.get("reason") == "settlement-unresolved":
                messages.append(f"{route_id}/{route_node} attempt {aid}: the exact runtime result is present, "
                                "but route settlement or its completion marker remains pending")
            else:
                try:
                    quiet = max(0, int(observation.get("quiet_windows", 0)))
                except (TypeError, ValueError, OverflowError):
                    quiet = 0
                last = observation.get("last_progress_at")
                try:
                    age = max(0, int(time.time() - float(last))) if last is not None else None
                except (TypeError, ValueError, OverflowError):
                    age = None
                duration = f"; last comparable progress {age}s ago" if age is not None else ""
                messages.append(f"{route_id}/{route_node} attempt {aid}: no comparable progress for "
                                f"{quiet} watchdog windows{duration}{_running_tool_text(metadata)}")
        if route_commands:
            kind, command = route_commands[0]
            next_command = f"Existing next-command for the current parent ({kind}): {command}. "
            next_command += "The route's existing authority and gate checks still apply."
        else:
            aid = receipt["monitored_attempt_ids"][0]
            command = shlex.join(["python3", _printed("dispatch-registry.py"),
                                  "reconcile", "--jobs", receipt["job_registry"],
                                  "--attempt", aid])
            next_command = "Read-only next command: " + command + "."
        return ("Needs attention: " + "; ".join(messages) + ". This notice did not start, retry, "
                "signal, approve, release a gate, or close the attempt. " + next_command)
    if receipt["reason"] == ANSWER_AWAITING_PARENT:
        if continued:
            return ("Another session answered owner " + receipt["owner_attempt_id"] + ", which ended BLOCKED; "
                    "the answer is kept. This session's runtime scheduled the route's start under the parent's "
                    "identity; the existing launch checks still decide whether a new owner starts. The result "
                    "will arrive through the existing notice path. This is a handoff, not completion; do not "
                    "ask for the answer again.")
        command = _resume_text(receipt)
        return ("Another session answered owner " + receipt["owner_attempt_id"] + ", which ended BLOCKED; "
                "the answer is kept. Only this route's parent session launches its continuation, so "
                "continue the work with the route's start command: the new owner receives the answer "
                "first. Do not ask for the answer again." + (" " + command if command else ""))
    if receipt["reason"] == UNIT_CAPACITY_PAUSE:
        command = _resume_text(receipt)
        if continued:
            return (f"The unit worker stopped at a usage limit. The same route will try to continue "
                    f"at {continued['resume_at']} or when the usage gate clears. Its result comes back here. "
                    f"You can also read the result with {command or 'start --route <route-id>'}.")
        return ("The unit worker stopped at a usage limit. The existing route can continue when capacity returns."
                + (" " + command if command else ""))
    if receipt["reason"] == "no-progress":
        from dispatch_replacement import unchanged_failure_continuation
        if unchanged_failure_continuation(Path(receipt["job_registry"]), source_attempt_id=receipt["owner_attempt_id"]):
            if continued:
                return notice_text.text("notice.continuing_unchanged_failure",
                    "The owner ended FAIL without changing source. The route is continuing once.", lang)
            return notice_text.text("notice.unchanged_failure_waiting_for_parent",
                "The owner ended FAIL without changing source. Its route is waiting for the parent to continue it.",
                lang) + (" " + command if (command := _resume_text(receipt)) else "")
        if continued:
            return ("The route parent has an armed start for the remaining replacement work. Its runtime "
                    "will recheck the exact process, claim, and parent authority before launching; this is "
                    "handoff evidence, not worker completion. The result will arrive through the existing "
                    "notice path.")
        command = _resume_text(receipt)
        return ("A resultless replacement still needs its route parent to continue it. No parent start "
                "was observed; the exact process, claim, and launch checks remain in force. "
                + ("Use the route start command: " + command if command else "Inspect the exact route and owner."))
    if receipt["reason"] == "owner-input-undelivered":
        command = shlex.join(["python3", _printed("capability-route.py"),
                              "correct", "--jobs", receipt["job_registry"],
                              "--attempt-id", receipt["owner_attempt_id"]])
        return ("A user correction was not delivered, or its delivery is unknown. "
                "The execution result is unchanged. Read the exact input receipts, tell the user "
                "what remains unconfirmed, and do not resend an unknown input automatically. " + command)
    if receipt["reason"] == "workflow-completion-pending":
        return ("The owner result remains PASS, but workflow/route/report closure is pending. "
                "The completion controller owns closure; this is not a running model. "
                "The notice authorizes no new execution. " + _completion_refusal_notice(receipt, notice_context=notice_context))
    if receipt["reason"] == "closure-blocked":
        utility = _printed("dispatch_terminal_commit.py")
        command = (f"python3 {shlex.quote(str(utility))} inspect --jobs {shlex.quote(receipt['job_registry'])} "
                   f"--attempt {shlex.quote(receipt['owner_attempt_id'])}")
        if _held_finalize_refusal(receipt, notice_context):
            refusal = _exact_notice_diagnosis(receipt, notice_context).get("last_refusal") or {}
            if str(refusal.get("detail") or "").startswith("output-invalid:"):
                # Held on the files it names: the files and their fix are the recovery path.
                return ("The owner result remains PASS, but its own workflow/route closure holds a deterministic "
                        "producer finalize refusal. "
                        + _completion_refusal_notice(receipt, notice_context=notice_context))
            # The held cause is a recorded route-lineage refusal: re-dispatching
            # the same node or repairing a marker is not its recovery path.
            return ("The owner result remains PASS, but its own workflow/route closure holds a deterministic "
                    "producer finalize refusal: it is not retried automatically on the same evidence; a later "
                    "join or finish judges it again only after the route lineage or the installed runtime "
                    "changes. Read-only diagnosis: " + command)
        return ("The owner result remains PASS, but its own workflow/route closure can never complete from "
                "this exact attempt -- a proven permanent reason (a later attempt already claimed this route "
                "node, or the route's completion marker no longer matches its recorded evidence), not an "
                "ordinary in-flight wait. Retrying this attempt's closure will not help. Explain this to the "
                "user and inspect the exact gate reason before deciding a recovery path (a fresh dispatch of "
                "the same route node, or manual repair of the marker/evidence). Read-only diagnosis: " + command)
    if receipt["reason"] == "parent-session-ended":
        return ("The exact Codex parent session ended. The recorded child attempts continue unchanged, "
                "and their completion and delivery obligations remain in the durable batch record. "
                "The existing controller resumes them automatically when that parent or a confirmed "
                "same-seat successor is active; nothing was cancelled or retried.")
    if receipt["reason"] in {"watch-deadline", "receiver-unavailable"}:
        utility = _printed("dispatch_terminal_commit.py")
        command = (f"python3 {shlex.quote(str(utility))} finish --jobs {shlex.quote(receipt['job_registry'])} "
                   f"--attempt {shlex.quote(receipt['owner_attempt_id'])}")
        detail = ("The completion watch reached its own deadline (about a day) without the batch settling"
                  if receipt["reason"] == "watch-deadline" else
                  "The completion watch could not reach its delivery gateway, and every monitored attempt "
                  "is already terminal")
        return (f"{detail}, so it recorded this notice and stopped instead of running forever. The owner "
                "result and workflow/route closure state are unchanged -- nothing was retried or discarded. "
                "The same observation duty stays retained: the existing controller, orphan recovery, or session "
                "sweep resumes it automatically without a manual retry command; this notice alone does not. "
                "Existing transaction recovery: " + command)
    blockers = []
    settling = settling_after_pass(receipt, blockers)
    if settling:
        return _settling_text(receipt, settling)
    utility = _printed("dispatch-registry.py")
    operation = "resolve-terminal-conflict" if receipt["reason"] == "terminal-evidence-conflict" else "reconcile"
    commands = [f"python3 {shlex.quote(str(utility))} {operation} --jobs "
                f"{shlex.quote(receipt['job_registry'])} --attempt {shlex.quote(aid)}"
                for aid in receipt["monitored_attempt_ids"]]
    disposition = (
        "Compare the committed result with the conflicting evidence and explain the discrepancy. "
        "The read-only command previews the exact conflict. If the preview prints an apply_command and the "
        "committed result holds, run it with your review report: it keeps that result and releases consumption. "
        "If it prints none, the recorded PASS does not stand and a new review of that node decides. "
        "A new conflict requires a fresh review. "
        if receipt["reason"] == "terminal-evidence-conflict" else
        "Keep unresolved observation with the existing recovery controller. An inspection notice alone "
        "does not require a user decision. Ask about cancellation only when actual unfinished work "
        "requires that decision under its existing authority; "
    )
    return (notice_text.text("notice.header.supervision_attention", NEEDS_ATTENTION_HEAD, lang)
            + f"reason={receipt['reason']} owner={receipt['owner_attempt_id']}. "
            + (f"The wait is on a process whose environment cannot be read: {', '.join(blockers)} (possibly another task's process; look only, do not signal it). " if blockers else "")
            + "The controller retains waiting/recovery responsibility. Explain the blockage to the user "
            "and inspect these exact attempts. Do not infer death, erase rows, or retry from this notice. "
            + disposition +
            "an accepted notification does not close the work. Read-only diagnosis: " + " ; ".join(commands)
            + _residue_text(receipt))


def context(receipt: dict, delivery_id: str, lang: str | None = None) -> dict:
    return {"threadId": receipt["recipient_thread_id"], "input": [],
            "clientUserMessageId": delivery_id,
            "additionalContext": {"hearting-supervision": {
                "kind": "application", "value": render_text(receipt, lang=lang)}}}


def _project_replacement_lineage(edges: list[dict], roots: set[str]) -> list[dict]:
    """Collapse observed exact edges to one bounded original-to-final row."""
    outgoing = {}
    for edge in edges:
        original = edge.get("original_attempt_id")
        target = edge.get("replacement_attempt_id")
        if not isinstance(original, str) or not isinstance(target, str):
            raise SupervisionError("replacement-lineage-invalid")
        previous = outgoing.get(original)
        if previous is not None and previous.get("replacement_attempt_id") != target:
            raise SupervisionError("replacement-lineage-conflict")
        outgoing[original] = edge
    projected = []
    for root in sorted(roots):
        first = outgoing.get(root)
        if first is None:
            continue
        target = first["replacement_attempt_id"]
        seen = {root}
        while target in outgoing:
            if target in seen:
                raise SupervisionError("replacement-lineage-cycle")
            seen.add(target)
            target = outgoing[target]["replacement_attempt_id"]
        projected.append({**first, "replacement_attempt_id": target})
    return projected


def _batch_waiting_on_confirmed_execution(jobs: Path, attempts: set[str]) -> bool:
    """A join timeout while every unsettled member is confirmed executing needs no notice."""
    try:
        rows = _rows(Path(jobs).resolve(), attempts)
        return not _pending(rows, sorted(attempts), Path(jobs).resolve(), "join-deadline")
    except (OSError, ValueError, SupervisionError):
        return False


def wait_for_batch(*, join: Callable[[set[str]], dict], attempts: set[str],
                   jobs: Path, parent_attempt_id: str = "", emit: Callable[[dict], None] | None = None,
                   on_timeout: Callable[[set[str]], None] | None = None,
                   deadline: float | None = None,
                   stop_check: Callable[[], str] | None = None,
                   replacement_checkpoint: Callable | None = None,
                   on_observer_error: Callable[[BaseException], None] | None = None) -> dict:
    """One shared wait loop. Join deadlines are checkpoints, never death votes.

    Execution boundaries retain their finite budgets. The parent receives one
    durable notice for this exact batch while this controller retains the wait.
    A failed queue write is retried at the next bounded checkpoint, not discarded.

    `deadline` and `stop_check` are both optional and, left `None`, leave this
    loop's behavior exactly as before (every existing caller). A caller that
    itself owns an unfinishable-watch budget -- one process that must not run
    forever -- supplies one or both: `deadline` (a `time.monotonic()` value;
    once reached after a join timeout, this records one `watch-deadline`
    notice and returns `{"state": "watch-expired", ...}` instead of looping
    again) and/or `stop_check` (called once per join timeout; a non-empty
    REASONS token it returns halts the same way, under that reason). Neither
    ever fires mid-join -- only at the same checkpoint an ordinary
    `join-deadline` notice already used.

    A round whose join or replacement checkpoint raised is still judged by
    `stop_check` and the deadline, so an endless observation failure ends the
    wait with one notice carrying the last observer error instead of looping
    silently forever. An observer error the wait itself will retry never
    writes a parent notice on its own round.
    `on_observer_error`, also optional and `None` for every other caller, is
    called on such a round before that judgement: it receives the exception,
    may end the wait by raising `StopWaiting`, and anything else it raises
    leaves the round an ordinary observer-error round.
    """
    ordinal = 0
    last_observer_error = ""
    lineage_edges = []
    lineage = []
    roots = set(attempts)
    attention = []
    held = set()
    while True:
        observer_error, deferred, failure, network_wait = "", None, None, False
        waiting_for_parent = False
        try:
            receipt = join(set(attempts))
            if replacement_checkpoint is not None:
                effective, edges, attention = replacement_checkpoint(set(attempts))
                lineage_edges.extend(edge for edge in edges if edge not in lineage_edges)
                lineage = _project_replacement_lineage(lineage_edges, roots)
                if set(effective) != set(attempts):
                    attempts = set(effective)
                    continue
                # A replacement held for the network keeps this wait only while its window lasts;
                # then the failure itself is handed over, as when no replacement could start.
                from dispatch_replacement import network_held, unchanged_failure_continuation
                held = network_held(attention, held)
                network_wait = bool(held) and deadline is not None and time.monotonic() < deadline
                # This checkpoint may have seen the source just before its
                # successor's fence opened. Follow the successor next round.
                waiting_for_parent = (receipt.get("state") == "ready" and any(
                    unchanged_failure_continuation(jobs, source_attempt_id=aid) for aid in attempts))
                if waiting_for_parent:
                    from dispatch_completion_join import CompletionDeferred
                    raise CompletionDeferred("parent-continuation-pending")
            if receipt.get("state") != "timeout" and not network_wait:
                if lineage:
                    receipt = {**receipt, "replacement_lineage": sorted(lineage, key=lambda edge: edge["original_attempt_id"])}
                if attention:
                    receipt = {**receipt, "replacement_attention": attention}
                return receipt
        except StopWaiting:
            raise
        except Exception as exc:
            from dispatch_completion_join import CompletionDeferred
            if isinstance(exc, CompletionDeferred):
                deferred = exc
            else:
                # Observation failure retains the exact batch and diagnostic.
                observer_error, failure = str(exc), exc
        ordinal += 1
        if failure is not None and on_observer_error is not None:
            try:
                on_observer_error(failure)
            except StopWaiting:
                raise
            except Exception:  # noqa: BLE001 -- the round stays an ordinary error round
                pass
        # A clean round clears the remembered error: a later halt must not
        # blame an old transient failure as the reason the wait ended.
        last_observer_error = observer_error
        halt_reason = ""
        if stop_check is not None:
            try:
                halt_reason = stop_check() or ""
            except StopWaiting:
                raise
            except Exception as exc:
                observer_error = str(exc)
                last_observer_error = observer_error
        if not halt_reason and not network_wait and deadline is not None and time.monotonic() >= deadline:
            halt_reason = "watch-deadline"
        if halt_reason:
            try:
                records = materialize(jobs, attempts, reason=halt_reason,
                                      observer_error=last_observer_error)
            except (OSError, ValueError, pending_delivery.PendingDeliveryError):
                records = []
            result = {"state": "watch-expired", "reason": halt_reason, "delivery_records": records}
            if lineage:
                result["replacement_lineage"] = sorted(lineage, key=lambda edge: edge["original_attempt_id"])
                result["children"] = [{"attempt_id": aid} for aid in sorted(attempts)]
            if attention:
                result["replacement_attention"] = attention
            return result
        notice_error = ""
        try:
            # A retryable observer failure writes no parent notice here: this
            # same loop retries it, and the one notice goes out only when the
            # wait stops (above), carrying the last error as its detail.
            if (not observer_error and not network_wait and not waiting_for_parent
                    and not _batch_waiting_on_confirmed_execution(jobs, attempts)):
                materialize(jobs, attempts, reason="join-deadline")
        except (OSError, ValueError, pending_delivery.PendingDeliveryError) as exc:
            notice_error = str(exc)
        if on_timeout:
            try:
                on_timeout(set(attempts))
            except Exception as exc:
                observer_error = str(exc)
        if emit:
            emit({"type": "dispatch.supervisor.reparked", "parent_attempt_id": parent_attempt_id,
                  "attempt_count": len(attempts), "repark_ordinal": ordinal,
                  "responsible": "supervision-controller", "notice_error": notice_error,
                  "observer_error": observer_error,
                  **({"reason": str(deferred), "retry_when": getattr(deferred, "retry_when", "")} if deferred else {})})
        # A failed observer receives bounded backoff; execution budgets remain
        # the execution boundary's responsibility, never this observer's vote.
        pause = 30.0 if observer_error or deferred or network_wait else 0.05
        if deadline is not None:
            pause = min(pause, max(0.0, deadline - time.monotonic()))
        time.sleep(pause)


class WaitExpired(StopWaiting):
    """Every unsettled child of a supervised owner stayed quiescent for the wait's quiet budget."""


def _quiet_children(jobs: Path, owner: str) -> list[str]:
    """The owner's unsettled children if each is proven quiescent and none rests in a wait meant to last."""
    import dispatch_replacement as DR
    from route_authority import _replacement_kind
    rows, held = _owned_rows(jobs, owner), []
    for aid, (status, meta) in sorted(rows.items()):
        is_open = status in {"open", "running"}
        if aid == owner or is_open and meta.get("launch_started") != "1" and meta.get("session_chain_id"):
            continue  # a serial sub-session registered ahead starts from this same wait
        if is_open and meta.get("launch_started") != "1":
            return []  # a start waiting for its slot, admission or usage limit
        if not is_open and not any(aid in (m.get("replacement_original_attempt_id"), m.get("automatic_retry_of"))
                                   for _s, m in rows.values()) and (
                _replacement_kind(status, meta, jobs=jobs) in DR.PAUSE_KINDS | {DR.FRAME_CAPACITY, "parked"}
                or DR.owner_parked_gate(jobs, aid) is not None):
            return []  # a usage-limit, answer or gate pause that a timer or a person resumes
        if not is_open and not _pending({aid: rows[aid]}, [aid], jobs):
            continue
        if _settlement_decision(status, meta)[0].process_state != "quiescent":
            return []
        held.append(aid)
    return held


def quiet_owner_stop(jobs: Path, owner_attempt_id: str, seconds: float, *,
                     holds: Callable[[], bool] | None = None,
                     clock: Callable[[], float] = time.monotonic) -> Callable[..., str]:
    """One managed wait's quiet budget, used as both `stop_check` and `on_observer_error`.

    The clock runs only while the owner's unsettled children (open rows, or closed
    rows `_pending` still holds) are all proven quiescent, none rests in a wait meant
    to last, and `holds()` reports no undelivered resource. Anything live,
    unverifiable, unreadable or paused restarts it, and so does a change in which
    children are unsettled. After `seconds` of that it raises `WaitExpired`; the
    supervisor leaves through its existing BLOCKED end, writing no notice here and
    signalling nothing. Build one per wait: a model turn is not quiet time.
    """
    since, last = None, []

    def check(_failure: BaseException | None = None) -> str:
        nonlocal since, last
        try:
            held = [] if holds is not None and holds() else _quiet_children(Path(jobs), owner_attempt_id)
        except Exception:  # noqa: BLE001 -- what could not be read is never quiet
            held = []
        now = clock()
        since, last = (since if held and held == last else now if held else None), held
        if held and now - since >= seconds:
            raise WaitExpired("watch-deadline:" + ",".join(held))
        return ""
    return check


def wait_for_child_settlement(*, jobs: Path, attempts: set[str],
                              parent_attempt_id: str,
                              join: Callable[[set[str]], dict],
                              reconcile: Callable[[set[str]], object],
                              emit: Callable[[dict], None],
                              stop: Callable[..., str] | None = None) -> None:
    """Retain an unresolved child after notification without another model turn.

    Exact recovery and the shared attempt policy decide when work is settled.
    A ready join receipt alone does not prove cleanup or registry closure.
    The ordinary wait controller retains the obligation and parent handback.
    """
    def observe(monitored: set[str]) -> dict:
        if not _pending(_rows(jobs, monitored), sorted(monitored), jobs):
            return {"state": "settled"}
        reconcile(monitored)
        if not _pending(_rows(jobs, monitored), sorted(monitored), jobs):
            return {"state": "settled"}
        receipt = join(monitored)
        reconcile(monitored)
        if not _pending(_rows(jobs, monitored), sorted(monitored), jobs):
            return {"state": "settled"}
        if receipt.get("state") != "timeout":
            # A terminal-but-unclosed observation may return immediately.
            # Retry evidence collection at a bounded cadence, without tokens.
            time.sleep(1.0)
        return {"state": "timeout"}

    def held_by_conflict() -> str:
        """End the wait only when every remaining child is a settled, unreviewed conflict.

        Open, live, or recoverable work keeps the wait; a closed and quiescent
        child that only a person's review can change would otherwise hold this
        supervisor, and its watchers, forever.
        """
        from dispatch_contract import PARENT_EXTINCTION_TERMINAL_STATUSES
        rows = _rows(jobs, attempts)
        held = False
        for aid in sorted(attempts):
            if aid not in rows:
                return ""
            if not _pending({aid: rows[aid]}, [aid], jobs):
                continue
            status, meta = rows[aid]
            proof, decision = _settlement_decision(status, meta)
            if (decision.action != "inspect-conflict"
                    or status not in PARENT_EXTINCTION_TERMINAL_STATUSES
                    or proof.process_state != "quiescent"):
                return ""
            held = True
        return "terminal-evidence-conflict" if held else ""

    wait_for_batch(join=observe, attempts=attempts, jobs=jobs,
                   parent_attempt_id=parent_attempt_id, emit=emit,
                   stop_check=lambda: held_by_conflict() or (stop() if stop else ""),
                   on_observer_error=stop)
