"""Durable observation ownership for registered completion sidecars."""

from __future__ import annotations

import errno
import fcntl
import contextlib
import contextvars
import hashlib
import json
import os
from collections import deque
from pathlib import Path
import re
import stat
import struct
import subprocess
import sys
import tempfile
import time
try:  # ends a detached child with the test that started it; no-op outside tests
    from detached_lifetime import bind as end_with_test
except ImportError:  # a partial tree without it (e.g. a fixture release): no record
    def end_with_test(child):
        return child

from process_row import argv as process_argv, descriptor_path, holds_exclusive_lock

_ID_RE = re.compile(r"batch-[0-9a-f]{32}\Z")
_MAX_BYTES = 128 * 1024
_PENDING = {"observing", "delivery-pending", "unknown"}
_EXPIRED = "expired"
_EXPIRY_REASON = "expired-no-codex-execution"
_EXECUTION_ENDED_STATUSES = frozenset({"done", "killed", "cancelled"})
_SETTLED_DEPENDENCY_CHECKS_PER_PASS = 64
_UNSETTLED_OWNERS_LIMIT = 4096
_OWNER_RETRY_FIRST_SECONDS = 60.0  # the unknown-obligation retry cap in peer-steward
_OWNER_RETRY_MAX_SECONDS = 600.0
_DEPENDENCY_WATCH_MASK = 0x00000002 | 0x00000004 | 0x00000008 | 0x00000040 | 0x00000080 \
                         | 0x00000100 | 0x00000200 | 0x00000400 | 0x00000800
_INOTIFY_EVENT_HEADER = struct.Struct("iIII")
_IN_Q_OVERFLOW = 0x00004000
_IN_IGNORED = 0x00008000
_IN_WATCH_INVALID = 0x00008C00
_LOCAL_WATCH_FILESYSTEMS = frozenset({
    "btrfs", "ext2", "ext3", "ext4", "f2fs", "overlay", "tmpfs", "xfs", "zfs",
})


class BatchObligationError(ValueError):
    pass


def _backoff_seconds(attempts):
    """60, 120, 240, 480, then 600 seconds (the shared retry cap)."""
    return min(_OWNER_RETRY_MAX_SECONDS,
               _OWNER_RETRY_FIRST_SECONDS * 2 ** min(attempts, 4))


def _owner_retry_delay(state, attempts):
    """Seconds an unchanged unsettled owner waits before its next observation."""
    if state == "unknown":
        return _backoff_seconds(attempts)
    return _OWNER_RETRY_MAX_SECONDS


# Runner-process memory only: record path -> (progress fingerprint, next_at, attempts).
# A restart forgets it, so the first pass after an install relaunches as before.
_OBSERVER_RETRY: dict[str, tuple] = {}
_OBSERVER_CLOCK = time.monotonic
_OBSERVER_VOLATILE_FIELDS = frozenset({"updated_at", "observer"})


def _observer_progress(jobs_path: Path, record: dict):
    """Fingerprint of what an observer could have advanced; None when unknowable.

    ``updated_at`` and ``observer`` are rewritten by every spawn and every
    same-value finish, so they never count as progress. The registry rows of the
    record's attempts do count: a new status row can unblock the delivery.
    """
    try:
        from dispatch_registry_cache import registry_view
        identity = record.get("identity") or {}
        attempts = record.get("effective_attempts") or identity.get("attempt_ids") or []
        view = registry_view(Path(jobs_path))
        rows = []
        for attempt in attempts:
            latest = view.handover_attempt(attempt)
            rows.append((attempt, None) if latest is None
                        else (attempt, latest[0], _digest_value(latest[1])))
        body = {key: value for key, value in record.items()
                if key not in _OBSERVER_VOLATILE_FIELDS}
        return (_digest_value(body), tuple(rows))
    except Exception:
        return None


def _observer_backoff_decision(key: str, progress):
    """(launch_now, attempts) for a record with no live observer.

    The same fingerprint as the one remembered at the last launch means that
    observer ended without moving anything: wait ``_backoff_seconds`` first.
    """
    if progress is None:
        _OBSERVER_RETRY.pop(key, None)
        return True, 0
    prior = _OBSERVER_RETRY.get(key)
    if prior is None or prior[0] != progress:
        return True, 0
    _fingerprint, next_at, attempts = prior
    now = _OBSERVER_CLOCK()
    if next_at is None:
        next_at = now + _backoff_seconds(attempts)
        _OBSERVER_RETRY[key] = (progress, next_at, attempts)
    if now < next_at:
        return False, attempts
    return True, attempts + 1


def _observer_backoff_launched(key: str, progress, attempts: int):
    if progress is None:
        return
    _OBSERVER_RETRY.pop(key, None)  # re-insert last so the oldest key trims first
    _OBSERVER_RETRY[key] = (progress, None, attempts)
    while len(_OBSERVER_RETRY) > _UNSETTLED_OWNERS_LIMIT:
        _OBSERVER_RETRY.pop(next(iter(_OBSERVER_RETRY)))


# Process memory only: record path -> next time the expiry judgment may run again.
_EXPIRY_PROBE: dict[str, float] = {}


def _root(jobs: str | Path) -> Path:
    path = Path(jobs).expanduser()
    if not path.is_absolute() or path.is_symlink() or not path.is_file():
        raise BatchObligationError("batch-obligation-jobs-invalid")
    canonical = path.resolve(strict=True)
    root = canonical.parent / "supervisor-state" / "obligations"
    if root.exists() and root.is_symlink():
        raise BatchObligationError("batch-obligation-root-symlink")
    return root


def _record_path(jobs: str | Path, duty_id: str) -> Path:
    if not isinstance(duty_id, str) or not _ID_RE.fullmatch(duty_id):
        raise BatchObligationError("batch-obligation-id-invalid")
    return _root(jobs) / (duty_id + ".json")


def _read(path: Path) -> dict | None:
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as handle:
        data = handle.read(_MAX_BYTES + 1)
    if len(data) > _MAX_BYTES:
        raise BatchObligationError("batch-obligation-record-oversized")
    try:
        record = json.loads(data.decode("utf-8"))
    except (UnicodeError, ValueError) as exc:
        raise BatchObligationError("batch-obligation-record-invalid") from exc
    if (not isinstance(record, dict) or record.get("schema_version") != 1
            or not isinstance(record.get("identity"), dict)
            or not isinstance(record.get("arguments"), dict)):
        raise BatchObligationError("batch-obligation-record-invalid")
    return record


def _write(path: Path, record: dict) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.parent.is_symlink() or path.is_symlink():
        raise BatchObligationError("batch-obligation-path-symlink")
    fd, temporary = tempfile.mkstemp(prefix=".batch-obligation-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(json.dumps(record, sort_keys=True, separators=(",", ":"),
                                    ensure_ascii=False).encode("utf-8") + b"\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def _plain_arguments(args) -> dict:
    output = {}
    for key, value in vars(args).items():
        if key in {"resume_obligation", "ensure_obligations", "obligation_lock_fd", "service_current"}:
            continue
        output[key] = str(value) if isinstance(value, Path) else value
    return output


def create(args) -> tuple[str, dict]:
    jobs = Path(args.jobs).expanduser().resolve(strict=True)
    attempts = sorted(set(args.attempt_id))
    identity = {
        "jobs": str(jobs),
        "sealed_batch_id": args.sealed_batch_id,
        "parent_attempt_id": args.parent_attempt_id or "",
        "parent_session_id": args.parent_session_id or "",
        "attempt_ids": attempts,
        "delivery_parent_id": (args.parent_session_id or args.parent_attempt_id or ""),
    }
    raw = json.dumps(identity, sort_keys=True, separators=(",", ":")).encode("utf-8")
    duty_id = "batch-" + hashlib.sha256(raw).hexdigest()[:32]
    path = _record_path(jobs, duty_id)
    root = path.parent
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    create_lock = root / (duty_id + ".create.lock")
    fd = os.open(create_lock, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        current = _read(path)
        if current is not None:
            if current.get("identity") != identity:
                raise BatchObligationError("batch-obligation-identity-conflict")
            return duty_id, current
        now = time.time()
        record = {
            "schema_version": 1,
            "id": duty_id,
            "identity": identity,
            "arguments": _plain_arguments(args),
            "state": "observing",
            "reason": "accepted",
            "accepted_at": now,
            "updated_at": now,
            "effective_attempts": attempts,
            "replacement_lineage": [],
            "outcome": None,
            "delivery": "pending",
            "observer": None,
        }
        _write(path, record)
        return duty_id, record
    finally:
        os.close(fd)


def read(jobs: str | Path, duty_id: str) -> dict | None:
    return _read(_record_path(jobs, duty_id))


def update(jobs: str | Path, duty_id: str, **changes) -> dict:
    path = _record_path(jobs, duty_id)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = path.with_suffix(".update.lock")
    if lock_path.is_symlink():
        raise BatchObligationError("batch-obligation-update-lock-symlink")
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        record = _read(path)
        if record is None:
            raise BatchObligationError("batch-obligation-missing")
        if changes.get("outcome") not in (None, record.get("outcome")) and record.get("outcome") is not None:
            raise BatchObligationError("batch-obligation-outcome-conflict")
        record.update(changes)
        record["updated_at"] = time.time()
        _write(path, record)
        return record
    finally:
        os.close(fd)


def acquire(jobs: str | Path, duty_id: str, inherited_fd: int | None = None) -> int | None:
    root = _root(jobs)
    lock_path = root / (duty_id + ".lease")
    if inherited_fd is not None:
        try:
            return inherited_fd if _fd_holds_lease(inherited_fd, lock_path) else None
        except (OSError, ValueError, TypeError):
            return None
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if lock_path.is_symlink():
        raise BatchObligationError("batch-obligation-lease-symlink")
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not _fd_holds_lease(fd, lock_path):
            release(fd)
            return None
        return fd
    except BlockingIOError:
        os.close(fd)
        return None


def _fd_holds_lease(fd: int, lock_path: str | Path) -> bool:
    """Prove this descriptor names the current lease inode and carries its flock."""
    path = Path(lock_path)
    try:
        if path.is_symlink():
            return False
        expected = path.resolve(strict=True)
        target = Path(os.path.realpath(descriptor_path(fd) or ""))
        descriptor = os.fstat(fd)
        current = os.stat(expected, follow_symlinks=False)
        if (target != expected or not stat.S_ISREG(descriptor.st_mode)
                or (descriptor.st_dev, descriptor.st_ino)
                != (current.st_dev, current.st_ino)):
            return False
        if sys.platform == "darwin":
            return holds_exclusive_lock(fd)
        device = f"{os.major(current.st_dev):02x}:{os.minor(current.st_dev):02x}"
        inode = str(current.st_ino)
        fdinfo = Path(f"/proc/self/fdinfo/{fd}").read_text(encoding="ascii")
        return any(
            len(fields := line.split()) >= 7
            and fields[0] == "lock:"
            and fields[2] == "FLOCK"
            and fields[3] == "ADVISORY"
            and fields[4] == "WRITE"
            and fields[6] == f"{device}:{inode}"
            for line in fdinfo.splitlines()
        )
    except (OSError, ValueError, TypeError):
        return False


def observer_owns_current(jobs: str | Path, duty_id: str, fd: int | None) -> bool:
    """Check the live lease and exact durable PID/start owner for this process."""
    if fd is None:
        return False
    lock_path = _root(jobs) / (duty_id + ".lease")
    if not _fd_holds_lease(fd, lock_path):
        return False
    try:
        record = read(jobs, duty_id)
        observer = record.get("observer") if record else None
        start = _pid_start(os.getpid())
        return (isinstance(observer, dict)
                and observer.get("pid") == os.getpid()
                and isinstance(start, str) and start.isdecimal()
                and observer.get("pid_start") == start)
    except (OSError, ValueError, TypeError, BatchObligationError):
        return False


def update_for_observer(jobs: str | Path, duty_id: str, fd: int,
                        *, claim: bool = False,
                        expected_observer: dict | None = None, **changes) -> dict | None:
    """Update one duty only while this process still owns its exact lease row."""
    path = _record_path(jobs, duty_id)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    update_lock = path.with_suffix(".update.lock")
    if update_lock.is_symlink():
        raise BatchObligationError("batch-obligation-update-lock-symlink")
    lock_fd = os.open(update_lock, os.O_RDWR | os.O_CREAT
                      | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        if not _fd_holds_lease(fd, _root(jobs) / (duty_id + ".lease")):
            return None
        record = _read(path)
        if record is None or record.get("state") not in _PENDING:
            return None
        owner = {"pid": os.getpid(), "pid_start": _pid_start(os.getpid())}
        if not owner["pid_start"].isdecimal():
            return None
        if not claim and record.get("observer") != owner:
            return None
        if (claim and expected_observer is not None
                and record.get("observer") not in (expected_observer, owner)):
            return None
        record.update(changes)
        if claim:
            record["observer"] = owner
        record["updated_at"] = time.time()
        _write(path, record)
        return record
    finally:
        os.close(lock_fd)


def release(fd: int | None, expected_path: str | Path | None = None) -> None:
    if fd is None:
        return
    if expected_path is not None and not _fd_references_path(fd, expected_path):
        return
    try:
        if expected_path is None or _fd_holds_lease(fd, expected_path):
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _fd_references_path(fd: int, expected_path: str | Path) -> bool:
    try:
        path = Path(expected_path)
        if path.is_symlink():
            return False
        expected = path.resolve(strict=True)
        target = Path(os.path.realpath(descriptor_path(fd) or ""))
        descriptor = os.fstat(fd)
        current = os.stat(expected, follow_symlinks=False)
        return (target == expected and stat.S_ISREG(descriptor.st_mode)
                and (descriptor.st_dev, descriptor.st_ino)
                == (current.st_dev, current.st_ino))
    except (OSError, ValueError, TypeError):
        return False


def _jobs_paths(jobs: str | Path | None, *, strict: bool = True) -> list[Path]:
    if jobs:
        path = Path(jobs).expanduser()
        return [path.resolve(strict=True) if strict else Path(os.path.abspath(path))]
    from dispatch_contract import dispatch_state_roots, resolve_agent_home
    return [Path(root) / "jobs.log" for root in dispatch_state_roots(resolve_agent_home())]


def _observer_root(jobs: str | Path) -> Path | None:
    """Find an obligation root without requiring its compatibility registry.

    Writers continue to use ``_root`` and its strict existing-registry check.
    Read-only observers can still see durable records after jobs.log disappears;
    a missing registry and missing sidecar tree are known-empty, while unsafe or
    unreadable paths remain unknown to callers.
    """
    path = Path(jobs).expanduser()
    if not path.is_absolute():
        raise BatchObligationError("batch-obligation-jobs-invalid")
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        try:
            parent = path.parent.resolve(strict=True)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise BatchObligationError("batch-obligation-jobs-unavailable") from exc
        root = parent / "supervisor-state" / "obligations"
    except OSError as exc:
        raise BatchObligationError("batch-obligation-jobs-unavailable") from exc
    else:
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise BatchObligationError("batch-obligation-jobs-invalid")
        try:
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            os.close(fd)
            parent = path.resolve(strict=True).parent
        except OSError as exc:
            raise BatchObligationError("batch-obligation-jobs-unavailable") from exc
        root = parent / "supervisor-state" / "obligations"

    for directory in (root.parent, root):
        try:
            info = os.lstat(directory)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise BatchObligationError("batch-obligation-root-unavailable") from exc
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise BatchObligationError("batch-obligation-root-invalid")
    return root


def _read_only_records(jobs: str | Path) -> tuple[tuple[Path, dict | None, Exception | None], ...]:
    """Enumerate records with one shared absent-versus-unknown read policy."""
    root = _observer_root(jobs)
    if root is None:
        return ()
    try:
        with os.scandir(root) as entries:
            paths = sorted(root / entry.name for entry in entries
                           if entry.name.startswith("batch-") and entry.name.endswith(".json"))
    except OSError as exc:
        raise BatchObligationError("batch-obligation-root-unavailable") from exc
    records = []
    for path in paths:
        try:
            records.append((path, _read(path), None))
        except (OSError, ValueError, BatchObligationError) as exc:
            records.append((path, None, exc))
    return tuple(records)


def courier_open(jobs: str | Path, attempt: str) -> bool:
    """Whether a Codex courier still owes this attempt's completion; a stopped one is started again for it."""
    return any(record and record.get("state") in _PENDING and attempt in (record.get("effective_attempts") or ())
               for _path, record, _error in _read_only_records(jobs))


def waiting_for(jobs: str | Path, attempt: str, reason: str) -> bool:
    """Whether a pending duty of this attempt records `reason` and its observer is seen alive from here."""
    return any(record and record.get("state") in _PENDING and record.get("reason") == reason
               and attempt in (record.get("effective_attempts") or ())
               and (seen := record.get("observer") or {}).get("pid")
               and _proc_lifetime(seen["pid"]) == ("live", seen.get("pid_start"))
               for _path, record, _error in _read_only_records(jobs))


def _proc_lifetime(pid):
    """Return (state, start) without treating unreadable /proc as process death."""
    if sys.platform == "darwin":
        from dispatch_contract import process_observation
        try:
            visibility, start, state = process_observation(int(pid))
        except (ValueError, TypeError):
            return "unknown", None
        if visibility == "missing" or state == "Z":
            return "gone", None
        return ("live", start) if visibility == "present" else ("unknown", None)
    try:
        raw = Path(f"/proc/{int(pid)}/stat").read_text(encoding="ascii")
    except FileNotFoundError:
        return "gone", None
    except (OSError, ValueError, TypeError):
        return "unknown", None
    try:
        fields = raw[raw.rfind(")") + 2:].split()
        if fields[0] in {"Z", "X"}:
            return "gone", None
        return "live", fields[19]
    except (IndexError, ValueError):
        return "unknown", None


def parent_successor(jobs: str | Path, parent: str, attempts, *, current_session=None) -> str:
    """Return the same-seat successor that can actually receive these attempts, else "".

    Every attempt must have the same current job holder. Carrier availability is
    observed by the existing delivery controller; it does not change ownership.
    Unreadable lineage keeps that controller waiting.
    """
    import dispatch_seat_handover as handover
    from dispatch_registry_cache import registry_view
    view = registry_view(Path(jobs))
    from peer_read_context import PeerReadContext
    context = PeerReadContext()
    answers = set()
    missing = False
    for attempt in attempts:
        row = view.handover_attempt(attempt)
        if row is None:
            missing = True
            continue
        observed = handover.resolve_recipient("job-holder", metadata=row[1], jobs=jobs, read_context=context)
        if observed.state == "unreadable":
            raise handover.RegistryUnreadable(observed.reason)
        successor = observed.session_id
        if not successor or successor == parent:
            missing = True
            continue
        answers.add(successor)
    if not missing and len(answers) == 1:
        successor = next(iter(answers))
        if current_session is None or successor == current_session:
            return successor
    return ""


def _parent_duty_has_recipient(record: dict, jobs: Path) -> bool:
    """Keep a stopped duty dormant until its exact parent or bound successor returns."""
    identity = record.get("identity") or {}
    parent = identity.get("parent_session_id") or ""
    if not parent:
        return True
    binding = record.get("parent_lifetime")
    if not isinstance(binding, dict):
        binding = (record.get("arguments") or {}).get("parent_lifetime")
    if isinstance(binding, dict):
        try:
            from dispatch_contract import process_namespace_identity
            namespace = binding.get("pid_namespace")
            if not namespace or process_namespace_identity() != namespace:
                return True
            pid = int(binding.get("pid"))
            start = str(binding.get("pid_start") or "")
        except (ImportError, OSError, TypeError, ValueError):
            return True
        state, observed_start = _proc_lifetime(pid)
        if state == "unknown":
            return True
        if state == "live" and observed_start == start:
            try:
                from pane_ownership import _native_session
                current = _native_session(pid, "codex")
            except Exception:
                return True
            if not current:
                return True
            if current == parent:
                return True

    # A replacement TUI may carry the original native thread under a new PID,
    # and a duty that never recorded a TUI binding is judged the same way.
    try:
        from pane_ownership import codex_tui_processes_for_session
        bindings = codex_tui_processes_for_session(parent)
    except Exception:
        return True
    if bindings:
        return True

    # The original parent may have handed these exact attempts to a seat that
    # can receive them; keep the observer available for that durable recipient.
    try:
        attempts = record.get("effective_attempts") or identity.get("attempt_ids") or []
        return bool(parent_successor(jobs, parent, attempts))
    except Exception:
        return True


_OBSERVER_CONTROL_OPTIONS = {"--obligation-lock-fd", "--service-current"}


def _observer_argument_variants(pid, record: dict) -> tuple:
    """Return a first-generation argv that is provably this record's own duty.

    First-generation observers carry the batch identity on argv instead of a
    ``--resume-obligation`` id. The argv only qualifies when the identity it
    spells is exactly this record's identity, so another batch of the same
    parent never matches.
    """
    try:
        if sys.platform == "darwin":
            argv = [word.decode() for word in process_argv(int(pid)) or ()]
        else:
            argv = Path(f"/proc/{int(pid)}/cmdline").read_bytes().decode().rstrip("\0").split("\0")
        if len(argv) < 3 or Path(argv[1]).name != "codex-managed-completion.py":
            return ()
        options: dict[str, list[str]] = {}
        duty_arguments = []
        index = 2
        while index < len(argv):
            option = argv[index]
            if not option.startswith("--"):
                return ()
            value = None
            if index + 1 < len(argv) and not argv[index + 1].startswith("--"):
                value = argv[index + 1]
            options.setdefault(option, []).append(value)
            if option not in _OBSERVER_CONTROL_OPTIONS:
                duty_arguments.append(option)
                if value is not None:
                    duty_arguments.append(value)
            index += 1 if value is None else 2
        if "--resume-obligation" in options:
            return ()

        def single(name):
            values = options.get(name, [])
            return values[0] if len(values) == 1 and values[0] is not None else ""

        identity = {
            "jobs": str(Path(single("--jobs")).expanduser().resolve(strict=True)),
            "sealed_batch_id": single("--sealed-batch-id"),
            "parent_attempt_id": single("--parent-attempt-id"),
            "parent_session_id": single("--parent-session-id"),
            "attempt_ids": sorted({value for value in options.get("--attempt-id", [])
                                   if value is not None}),
        }
        identity["delivery_parent_id"] = (
            identity["parent_session_id"] or identity["parent_attempt_id"])
        if single("--jobs") and identity == (record.get("identity") or {}):
            return (tuple(duty_arguments),)
    except (OSError, UnicodeError, ValueError, TypeError):
        pass
    return ()


def _spawn_observer(jobs: Path, duty_id: str, fd: int, launch, *, expected_observer=None):
    """Publish the PID before a resumed child can claim its inherited lease.

    The child uses this same update lock. Holding it across fork/exec and the
    small record write closes the spawn/publication race with no extra wire
    arguments. Closing a parent's descriptor copy never unlocks the child's
    shared open file description.
    """
    path = _record_path(jobs, duty_id)
    lock_path = path.with_suffix(".update.lock")
    if lock_path.is_symlink():
        raise BatchObligationError("batch-obligation-update-lock-symlink")
    lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        lease_path = _root(jobs) / (duty_id + ".lease")
        if not _fd_holds_lease(fd, lease_path):
            return None
        record = _read(path)
        if not record or record.get("state") not in _PENDING:
            return None
        if expected_observer is not None and record.get("observer") != expected_observer:
            return None
        script, child_env, binding = launch
        command = [sys.executable, str(script), "--jobs", str(jobs), "--resume-obligation", duty_id,
                   "--obligation-lock-fd", str(fd)]
        if binding:
            command.extend(("--service-current", binding))
        from dispatch_contract import governance_environment

        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, close_fds=True, pass_fds=(fd,), start_new_session=True,
            cwd=str(jobs.parent), env=governance_environment(child_env))
        end_with_test(process)
        if not _fd_holds_lease(fd, lease_path):
            return None
        record["observer"] = {"pid": process.pid, "pid_start": _pid_start(process.pid)}
        record["updated_at"] = time.time()
        _write(path, record)
        return process
    finally:
        os.close(lock_fd)


def _retention_seconds():
    """The obligation retention peers already use; None when it cannot be read."""
    try:
        import peer_obligations
        return peer_obligations._OBLIGATION_RETENTION_NS / 1e9
    except Exception:
        return None


def _expiry_candidate(record: dict, now: float) -> bool:
    """Cheap first test: pending, past the retention, and a parent session to tell."""
    if record.get("state") not in _PENDING:
        return False
    accepted = record.get("accepted_at")
    if isinstance(accepted, bool) or not isinstance(accepted, (int, float)):
        return False
    retention = _retention_seconds()
    if retention is None or not now - accepted > retention:
        return False
    parent = (record.get("identity") or {}).get("parent_session_id")
    return isinstance(parent, str) and bool(parent)


_REPLACEMENT_LINK_KEYS = ("automatic_retry_of", "replacement_original_attempt_id",
                          "prior_attempt_id")


def _replacement_successors(jobs: Path, attempts) -> set[str]:
    """Every registry attempt that continues one of ``attempts``, transitively.

    A launched replacement or retry carries ``automatic_retry_of`` /
    ``replacement_original_attempt_id`` / ``prior_attempt_id``; the batch record
    may still name only the original. A replacement claimed but not yet in the
    registry (``automatic-replacements/by-source``) may be launching: that, or any
    read failure, raises so the caller treats the execution as not confirmed.
    """
    from dispatch_registry_cache import registry_view
    links, known = {}, set()
    for entry in registry_view(Path(jobs)).records:
        meta = entry.completion_metadata()
        aid = meta.get("attempt_id")
        if not aid:
            continue
        known.add(aid)
        for key in _REPLACEMENT_LINK_KEYS:
            source = meta.get(key)
            if source not in (None, "", "-"):
                links.setdefault(source, set()).add(aid)
    found, pending = set(), list(attempts)
    while pending:
        aid = pending.pop()
        for successor in links.get(aid, ()):
            if successor not in found and successor not in attempts:
                found.add(successor)
                pending.append(successor)
    root = Path(jobs).parent / "automatic-replacements"
    for aid in {*attempts, *found}:
        index = root / "by-source" / f"{aid}.json"
        try:
            raw = index.read_text(encoding="utf-8")
        except FileNotFoundError:
            continue
        family = json.loads(raw).get("family_id")
        claim = json.loads((root / "claims" / f"{family}.json").read_text(encoding="utf-8"))
        successor = claim.get("replacement_attempt_id")
        if not isinstance(successor, str) or successor not in known:
            raise BatchObligationError("batch-replacement-claimed-not-registered")
        if successor not in attempts and successor not in found:
            found.add(successor)
    return found


def _codex_execution_absent(jobs: str | Path, record: dict) -> bool:
    """True only when every attempt of the batch is proven ended and process-quiescent.

    This is the registry row plus exact process evidence that the completion
    join and ``dispatch_supervision._pending`` already use. A read that fails,
    times out, finds no tool, finds no row, or cannot tell is "not confirmed",
    never "absent".
    """
    try:
        import dispatch_supervision
        identity = record.get("identity") or {}
        attempts = sorted({*(record.get("effective_attempts") or []),
                           *(identity.get("attempt_ids") or [])})
        if not attempts or not all(isinstance(aid, str) and aid for aid in attempts):
            return False
        # The replacements and retries that continue these attempts count too: the
        # completion join follows them, so a live successor keeps the batch open.
        attempts = sorted({*attempts, *_replacement_successors(Path(jobs), set(attempts))})
        rows = dispatch_supervision._rows(Path(jobs), attempts)
        for aid in attempts:
            row = rows.get(aid)
            if row is None:
                return False
            status, meta = row
            if status not in _EXECUTION_ENDED_STATUSES:
                return False
            proof, _decision = dispatch_supervision._settlement_decision(status, meta)
            if getattr(proof, "state", None) != "terminal":
                return False
        return True
    except Exception:
        return False


def _notify_expired(jobs: str | Path, record: dict) -> str | None:
    """Tell the parent session through the existing notice path; None = not told."""
    try:
        import session_notice
        identity = record.get("identity") or {}
        duty_id = record["id"]
        attempts = ", ".join(sorted({*(record.get("effective_attempts") or []),
                                     *(identity.get("attempt_ids") or [])}))
        settled = ("its result was already settled"
                   if record.get("outcome") is not None else "no result was settled")
        text = (f"Completion watch {duty_id} (attempts: {attempts}) was closed as expired: "
                f"older than 14 days and no Codex-side execution remains; {settled}. "
                "The record is kept; nothing was cancelled, retried or deleted.")
        notice = session_notice.notify(
            "codex", identity["parent_session_id"], key=f"batch-expired:{duty_id}",
            subject="Expired completion watch", text=text, jobs=Path(jobs))
        if not isinstance(notice, dict):
            return None
        delivery_id = notice.get("delivery_id")
        return delivery_id if isinstance(delivery_id, str) and delivery_id else None
    except Exception:
        return None


def _write_expired(jobs: str | Path, duty_id: str, fd: int, observer, notice_id: str) -> bool:
    """Close one pending duty as expired while this process holds its exact lease.

    Only additive fields are written; ``identity``, ``arguments``, ``outcome``
    and the attempt lineage stay, and ``expired_from`` keeps what a revival
    needs to put the previous state back.
    """
    path = _record_path(jobs, duty_id)
    update_lock = path.with_suffix(".update.lock")
    if update_lock.is_symlink():
        raise BatchObligationError("batch-obligation-update-lock-symlink")
    lock_fd = os.open(update_lock, os.O_RDWR | os.O_CREAT
                      | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        if not _fd_holds_lease(fd, _root(jobs) / (duty_id + ".lease")):
            return False
        record = _read(path)
        if record is None or record.get("state") not in _PENDING:
            return False
        if observer is not None and record.get("observer") != observer:
            return False
        now = time.time()
        record["expired_from"] = {"state": record.get("state"),
                                  "reason": record.get("reason"),
                                  "delivery": record.get("delivery")}
        record["state"] = _EXPIRED
        record["reason"] = _EXPIRY_REASON
        record["expired_at"] = now
        record["expiry_notice"] = notice_id
        record["updated_at"] = now
        _write(path, record)
        return True
    finally:
        os.close(lock_fd)


def expire_if_due(jobs: str | Path, duty_id: str, fd: int | None = None, *,
                  observer: dict | None = None, now: float | None = None) -> bool:
    """Close a pending duty that is past retention with no Codex-side execution left.

    One judgment for the runner and for a long-lived observer. It closes only on a
    positive proof; anything unconfirmed leaves the duty pending. The parent is told
    first, through the existing session notice, and the record is kept.
    """
    owned = False
    try:
        path = _record_path(jobs, duty_id)
        key = str(path)
        clock = _OBSERVER_CLOCK()
        next_at = _EXPIRY_PROBE.get(key)
        if next_at is not None and clock < next_at:
            return False
        record = _read(path)
        wall = time.time() if now is None else now
        if not record or not _expiry_candidate(record, wall):
            return False
        _EXPIRY_PROBE.pop(key, None)  # re-insert last so the oldest key trims first
        _EXPIRY_PROBE[key] = clock + _OWNER_RETRY_MAX_SECONDS
        while len(_EXPIRY_PROBE) > _UNSETTLED_OWNERS_LIMIT:
            _EXPIRY_PROBE.pop(next(iter(_EXPIRY_PROBE)))
        if fd is None:
            fd = acquire(jobs, duty_id)
            if fd is None:
                return False
            owned = True
        if not _codex_execution_absent(jobs, record):
            return False
        notice_id = _notify_expired(jobs, record)
        if notice_id is None:
            return False
        return _write_expired(jobs, duty_id, fd, observer, notice_id)
    except Exception:
        return False
    finally:
        if owned and fd is not None:
            release(fd)


def ensure_observers(jobs: str | Path | None = None, *, service_current=None,
                     observer_snapshot=None, settlement_context=None,
                     between_steps=None) -> int:
    """Resume unfinished exact batches through the existing completion sidecar.

    ``between_steps`` runs between the slices of the owner settlement, after the stall
    observation and before each batch, where this pass holds no lock and no read scope:
    the runner hands over a notice accepted meanwhile there."""
    launched = 0
    import peer_obligations
    script, child_env, binding = peer_obligations.service_script(
        "utilities/codex-managed-completion.py", service_current)
    jobs_paths = _jobs_paths(jobs)
    settlement_signatures = []
    # Discovery returns the canonical writer first, followed by compatibility
    # roots that are read-only under dispatch_state_roots(). Owner settlement
    # mutates the registry, so only the explicitly selected path (or the
    # canonical discovered path at index 0) may reach that writer. Sidecar
    # discovery below still visits every root independently.
    for jobs_path in jobs_paths[:1]:
        try:
            settlement_signatures.extend(
                _resume_owner_settlements(jobs_path, context=settlement_context,
                                          between_slices=between_steps))
        except (OSError, UnicodeError):
            # Keep this root's sidecar scan and later independent roots reachable.
            settlement_signatures.append((str(jobs_path), "owner-settlement-unavailable"))
            continue
    if between_steps is not None:
        between_steps()
    # Open attempts without a batch sidecar still use this existing bounded
    # lifecycle pass for observation and exact parent notice retention. It runs after
    # the settlement, so an execution just closed as dead gets its completion notice
    # alone and not a stall notice as well.
    if jobs_paths:
        try:
            import dispatch_supervision
            dispatch_supervision.update_open_attempt_stall_observations(jobs_paths[0])
        except (OSError, ValueError, RuntimeError):
            pass
        if between_steps is not None:
            between_steps()
    if observer_snapshot is not None and settlement_signatures:
        observer_snapshot["signature"] = tuple(sorted(
            (*observer_snapshot.get("signature", ()), *settlement_signatures)))
    for jobs_path in jobs_paths:
        try:
            root = _root(jobs_path)
            snapshot_paths = None
            jobs_real = jobs_path.resolve(strict=False)
            if observer_snapshot is not None:
                snapshot_paths = observer_snapshot.get("paths_by_jobs", {}).get(str(jobs_real))
            records = (sorted(root.glob("batch-*.json")) if snapshot_paths is None
                       else list(snapshot_paths)) if root.is_dir() else []
            # The records of one jobs path share a parent: resolve it once, not per record.
            root_real = root.resolve(strict=True) if records else None
        except (OSError, BatchObligationError):
            continue
        parent_checked = {}
        for path in records:
            if between_steps is not None:
                between_steps()
            try:
                parent = parent_checked.get(path.parent)
                if parent is None:
                    parent = parent_checked[path.parent] = path.parent.resolve(strict=True)
                if parent != root_real:
                    continue
                # A per-pass snapshot selects candidates only. Re-read the
                # exact durable row before acquiring or replacing its owner.
                record = _read(path)
                if not record or record.get("state") not in _PENDING:
                    _OBSERVER_RETRY.pop(str(path), None)
                    continue
                if expire_if_due(jobs_path, record["id"]):
                    _OBSERVER_RETRY.pop(str(path), None)
                    continue
                if (record.get("state") == "unknown"
                        and record.get("reason") == "parent-session-ended"
                        and not _parent_duty_has_recipient(record, jobs_path)):
                    continue
                duty_id = record["id"]
                fd = acquire(jobs_path, duty_id)
                fresh_lease = fd is not None
                if fd is None:
                    observer = record.get("observer") or {}
                    if (not isinstance(observer, dict) or not binding
                            or not observer.get("pid")):
                        continue
                    if "pid_start" in observer:
                        observer_start = observer["pid_start"]
                        if (not isinstance(observer_start, str)
                                or not observer_start.isdecimal()):
                            continue
                    else:
                        observer_start = None
                    replaced = peer_obligations.replace_managed_observer(
                        observer["pid"], observer_start,
                        root / (duty_id + ".lease"),
                        "utilities/codex-managed-completion.py",
                        ("--jobs", str(jobs_path), "--resume-obligation", duty_id),
                        binding, lock_fd_option="--obligation-lock-fd",
                        exact_arguments=True,
                        argument_variants=_observer_argument_variants(observer["pid"], record),
                        replace_checkout=True,
                    )
                    if replaced != "replaced":
                        continue
                    fd = acquire(jobs_path, duty_id)
                    if fd is None:
                        continue
                try:
                    if fresh_lease:
                        retry_key = str(path)
                        progress = _observer_progress(jobs_path, record)
                        due, retry_attempts = _observer_backoff_decision(retry_key, progress)
                        if not due:
                            continue
                    if _spawn_observer(jobs_path, duty_id, fd, (script, child_env, binding)) is not None:
                        launched += 1
                        if fresh_lease:
                            _observer_backoff_launched(retry_key, progress, retry_attempts)
                finally:
                    # This also safely releases a failed pre-spawn acquisition;
                    # after a spawn it preserves the child's inherited flock.
                    os.close(fd)
            except (OSError, ValueError, subprocess.SubprocessError, BatchObligationError):
                continue
    return launched


def handoff_observer(jobs: str | Path, duty_id: str, fd: int, *, service_current=None) -> bool:
    """Pass a pending duty to one successor while this process still holds its lease."""
    if not observer_owns_current(jobs, duty_id, fd):
        return False
    parent = {"pid": os.getpid(), "pid_start": _pid_start(os.getpid())}
    if not parent["pid_start"].isdecimal():
        return False
    try:
        import peer_obligations
        script, child_env, binding = peer_obligations.service_script(
            "utilities/codex-managed-completion.py", service_current)
        jobs_path = Path(jobs).resolve(strict=True)
        return _spawn_observer(jobs_path, duty_id, fd, (script, child_env, binding),
                               expected_observer=parent) is not None
    except (OSError, subprocess.SubprocessError, BatchObligationError):
        return False


def request_runner(jobs: str | Path) -> bool:
    """Return a pending duty to the existing obligation runner.

    The carrier uses the common detached recovery request; the runner's
    ``ensure_observers`` pass relaunches the duty under its bounded backoff
    (60 s doubling to 600 s while the record and its attempt rows stand still).
    A request made while that runner is alive changes nothing.
    """
    try:
        import peer_obligations
        return peer_obligations.request_dispatch_reconciliation(
            Path(jobs).resolve(strict=True).parent)
    except Exception:
        return False


def _registry_stamp(path: Path):
    try:
        info = path.stat()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _directory_stamp(path: Path):
    try:
        info = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISDIR(info.st_mode):
        return None
    return (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns)


def _digest_value(value) -> str:
    """Stable digest of a persisted proof's row identity (rows can be large)."""
    if isinstance(value, _DigestMatch):
        return value.digest
    return hashlib.sha256(json.dumps(value, separators=(",", ":")).encode("utf-8")).hexdigest()


class _DigestMatch:
    """A loaded proof's row identity: equal exactly to the value it digested."""

    __slots__ = ("digest",)

    def __init__(self, digest: str):
        self.digest = digest

    def __eq__(self, other):
        if isinstance(other, _DigestMatch):
            return other.digest == self.digest
        try:
            return _digest_value(other) == self.digest
        except (TypeError, ValueError):
            return False

    def __ne__(self, other):
        return not self.__eq__(other)

    __hash__ = None


_PASS_CLOCK = time.perf_counter  # bound at import: fixtures replace ``time`` itself


_UNOBSERVED = object()


# A runner pass proves at most this much historical owner completion before it
# returns to its delivery work; the next pass resumes after the last proven row.
# A runner that has just started (after every install) has nothing cached and
# would otherwise re-prove every finished owner on the shared artifact roots in
# one pass while accepted notices wait (2026-11-11: 882 s, 816,956 NAS reads).
RUNNER_OWNER_SCAN_BUDGET_S = 5.0
# It takes that budget in slices of about this long and hands over a notice
# accepted meanwhile between two of them, so an answer a person just gave does
# not wait for the whole budget. The slices are one pass: one selection, one walk.
RUNNER_OWNER_SCAN_SLICE_S = 1.0


def _prefix_digests(view):
    """``{byte_end: digest}`` of ``view``'s leading bytes at each row boundary."""
    return {byte_end: digest for byte_end, digest, _rows in view.prefix_proofs()}


def _rows_proven_by(view, digests):
    """The last row of ``view`` inside its latest boundary whose leading bytes
    have one of ``digests`` (from ``_prefix_digests`` of an earlier view), or
    -1 when no boundary matches: only those rows are the bytes it described."""
    for byte_end, digest, rows in reversed(view.prefix_proofs()):
        if digests.get(byte_end) == digest:
            return rows - 1
    return -1


class OwnerSettlementReadContext:
    """Reuse exact settled-owner observations while rechecking their dependencies."""

    def __init__(self):
        self._owner_scan_budget_s = None
        # jobs key -> (view path identity, resolved path, last proven order,
        #             {byte_end: digest} of the view it was proven in)
        self._owner_scan_resume = {}
        # jobs key -> {attempt id: digest of the registry inputs an unfinished
        # scan proved that owner over}; dropped when the scan finishes.
        self._owner_scan_proved = {}
        self._seen = {}
        self._settled = {}
        self._active_owners = {}
        self._route_owners = {}
        self._cursors = {}
        # Insertion-ordered: the oldest invalidation or deferral is proved first.
        self._invalidated_owners = {}
        self._pass_file_generations = {}
        self._dependency_queues = {}
        self._dependency_queued = set()
        self._dependency_watch_fd = None
        self._dependency_watch_add = None
        self._dependency_watch_remove = None
        self._dependency_watch_dirs = {}
        self._dependency_watch_paths = {}
        self._dependency_watch_keys = {}
        self._dependency_watch_fs_support = {}
        self._dependency_dirty_paths = set()
        self._dependency_watcher_fallback = False
        # Unfinished (not-applicable, pending, unknown) owner observations by
        # key: (state, (status, raw), related fingerprint, paths, generations
        # after the settlement attempt, lease held, retry time, attempts).
        self._unsettled = {}
        self._unsettled_noted = {}
        self._deferred = set()
        self._clock = time.monotonic
        # One owner pass resolves a jobs path once; None outside a pass.
        self._pass_keys = None
        # Optional runner-private file holding settled-owner proofs across
        # restarts (`load_settled_proofs` / `save_settled_proofs`).
        self._settled_version = 0
        self._saved_version = None
        self._metrics = {"historical_checks": 0, "settled_cache_hits": 0,
                         "dependency_checks": 0, "dependency_invalidations": 0,
                         "deferred_owner_checks": 0, "unsettled_retries": 0,
                         # Diagnostics persisted with the settled proofs: owner proofs
                         # run, of them the pending/unknown ones not reused because a
                         # process they read was not stopped, and owner passes.
                         "owner_proofs": 0, "owner_unquiet_uncached": 0, "owner_passes": 0}
        self._metrics_since_ns = time.time_ns()

    def begin_owner_pass(self):
        self._metrics["owner_passes"] += 1
        self._pass_keys = {}

    def end_owner_pass(self):
        self._pass_keys = None

    def _jobs_key(self, jobs):
        """``str(Path(jobs).resolve(strict=False))``, computed once per open owner pass.

        The value never differs from a fresh resolve; only a jobs path whose symlinked
        parent is retargeted mid-pass would see the pass's earlier answer, the same
        window the pass's pinned registry view already has. Outside a pass it resolves
        every time, so stored (restart) keys and in-pass keys are the same string."""
        memo = self._pass_keys
        if memo is None:
            return str(Path(jobs).resolve(strict=False))
        raw = os.fspath(jobs)
        key = memo.get(raw)
        if key is None:
            key = memo[raw] = str(Path(jobs).resolve(strict=False))
        return key

    @staticmethod
    def _fingerprint_rows(rows):
        return tuple((row.order, row.status, row.raw) for row in rows)

    @staticmethod
    def _current_generations(paths, cache=None, absent=()):
        """Generations of ``paths``; a path in ``absent`` that does not exist is ``(key, None)``.

        ``absent`` names the dependencies recorded as not existing (see
        ``_observed_dependencies``): their creation is the change to notice, so their
        absence is a generation of its own. Any other missing path still raises."""
        generations = []
        for path in paths:
            key = os.fspath(path)
            if not os.path.isabs(key):
                key = os.path.abspath(os.path.expanduser(key))
            if cache is not None and key in cache:
                generation = cache[key]
            else:
                # stat follows symlinks and captures replacement or rewrites;
                # resolving every dependency first adds two path walks per
                # check without changing the observed file generation.
                try:
                    info = os.stat(key)
                except (FileNotFoundError, NotADirectoryError):
                    if key not in absent:
                        raise
                    generation = (key, None)
                else:
                    generation = (key, (info.st_dev, info.st_ino, info.st_size,
                                        info.st_mtime_ns, info.st_ctime_ns))
                if cache is not None:
                    cache[key] = generation
            generations.append(generation)
        return tuple(generations)

    def _generations_of(self, paths, cache=None, absent=()):
        """``_current_generations``, naming ``absent`` dependencies only when there are any."""
        if absent:
            return self._current_generations(paths, cache, absent)
        return self._current_generations(paths, cache)

    @staticmethod
    def _absent_keys(paths):
        """Absolute keys of the dependencies ``paths`` records as not existing."""
        return frozenset(os.path.abspath(os.path.expanduser(os.fspath(path)))
                         for path in getattr(paths, "absent", ()))

    @staticmethod
    def _recorded_absent(generations):
        return frozenset(key for key, generation in generations if generation is None)

    def _dependencies_current(self, entry, cache=None):
        _row, _related, paths, generations, _aliases = entry
        try:
            current = self._generations_of(
                paths, cache, self._recorded_absent(generations))
        except OSError:
            return False
        self._metrics["dependency_checks"] += len(paths)
        return current == generations

    def begin_dependency_pass(self):
        self._pass_file_generations.clear()

    def _ensure_dependency_watcher(self):
        if self._dependency_watcher_fallback:
            return False
        if self._dependency_watch_fd is not None:
            return self._dependency_watch_fd >= 0
        try:
            import ctypes
            libc = ctypes.CDLL(None, use_errno=True)
            init = libc.inotify_init1
            init.argtypes = (ctypes.c_int,)
            init.restype = ctypes.c_int
            add = libc.inotify_add_watch
            add.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32)
            add.restype = ctypes.c_int
            remove = libc.inotify_rm_watch
            remove.argtypes = (ctypes.c_int, ctypes.c_int)
            remove.restype = ctypes.c_int
            fd = init(os.O_NONBLOCK | os.O_CLOEXEC)
            if fd < 0:
                raise OSError(ctypes.get_errno(), "inotify-init-failed")
            self._dependency_watch_fd = fd
            self._dependency_watch_add = add
            self._dependency_watch_remove = remove
            self._dependency_watch_libc = libc
            return True
        except (AttributeError, OSError, TypeError, ValueError):
            self._dependency_watch_fd = -1
            self._dependency_watcher_fallback = True
            return False

    def _clear_dependency_watch_state(self):
        self._dependency_watch_dirs.clear()
        self._dependency_watch_paths.clear()
        self._dependency_watch_keys.clear()
        self._dependency_watch_fs_support.clear()
        self._dependency_dirty_paths.clear()

    def _close_dependency_watch_descriptor(self, closed_value):
        fd = self._dependency_watch_fd
        self._dependency_watch_fd = closed_value
        self._dependency_watch_add = None
        self._dependency_watch_remove = None
        self._dependency_watch_libc = None
        if isinstance(fd, int) and fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass

    def _switch_dependency_watcher_to_fallback(self):
        self._dependency_watcher_fallback = True
        self._close_dependency_watch_descriptor(-1)
        self._clear_dependency_watch_state()

    def close(self):
        """Retire this runner-owned read context and release its watcher."""
        self._switch_dependency_watcher_to_fallback()

    def _dependency_watch_supported(self, directory):
        supported = self._dependency_watch_fs_support.get(directory)
        if supported is not None:
            return supported
        try:
            path = os.path.realpath(directory)
            best_mount = ""
            filesystem = None
            for line in Path("/proc/self/mountinfo").read_text(
                    encoding="utf-8").splitlines():
                fields = line.split()
                separator = fields.index("-")
                mount = (fields[4].replace(r"\040", " ").replace(r"\011", "\t")
                         .replace(r"\012", "\n").replace(r"\134", "\\"))
                if ((path == mount or path.startswith(mount.rstrip(os.sep) + os.sep))
                        and len(mount) >= len(best_mount)):
                    best_mount = mount
                    filesystem = fields[separator + 1]
            supported = filesystem in _LOCAL_WATCH_FILESYSTEMS
        except (OSError, ValueError, IndexError):
            supported = False
        self._dependency_watch_fs_support[directory] = supported
        return supported

    def _register_dependency_watch(self, key, paths):
        if not self._ensure_dependency_watcher():
            return
        watched = set()
        for path in paths:
            targets = (path, os.path.realpath(path))
            for target in targets:
                directory, name = os.path.split(target)
                # An absent dependency (its directory missing too) is watched at the
                # nearest existing ancestor, for the creation of the next component.
                while directory and not os.path.isdir(directory):
                    directory, name = os.path.split(directory)
                directory = directory or "."
                if not self._dependency_watch_supported(directory):
                    self._switch_dependency_watcher_to_fallback()
                    return
                wd = self._dependency_watch_dirs.get(directory)
                if wd is None:
                    wd = self._dependency_watch_add(
                        self._dependency_watch_fd, os.fsencode(directory),
                        _DEPENDENCY_WATCH_MASK)
                    if wd < 0:
                        self._switch_dependency_watcher_to_fallback()
                        return
                    self._dependency_watch_dirs[directory] = wd
                pair = (wd, name)
                self._dependency_watch_paths.setdefault(pair, set()).add(key)
                watched.add(pair)
        self._dependency_watch_keys[key] = tuple(watched)

    def _forget_dependency_watch(self, key):
        for pair in self._dependency_watch_keys.pop(key, ()):
            owners = self._dependency_watch_paths.get(pair)
            if owners is not None:
                owners.discard(key)
                if not owners:
                    self._dependency_watch_paths.pop(pair, None)
                    self._dependency_dirty_paths.discard(pair)
                    wd, _name = pair
                    if not any(watched_wd == wd
                               for watched_wd, _watched_name in self._dependency_watch_paths):
                        self._remove_dependency_directory_watch(wd)

    def _remove_dependency_directory_watch(self, wd):
        fd = self._dependency_watch_fd
        remove = self._dependency_watch_remove
        if fd is None or fd < 0 or remove is None:
            self._switch_dependency_watcher_to_fallback()
            return
        if remove(fd, wd) < 0 and self._dependency_watch_libc is not None:
            import ctypes
            if ctypes.get_errno() != errno.EINVAL:
                self._switch_dependency_watcher_to_fallback()
                return
        directories = [directory for directory, watched_wd
                       in self._dependency_watch_dirs.items() if watched_wd == wd]
        for directory in directories:
            self._dependency_watch_dirs.pop(directory, None)
            self._dependency_watch_fs_support.pop(directory, None)
        # inotify queues IN_IGNORED for an explicit removal. Drain it while the
        # retired watch descriptor cannot be confused with a later registration.
        self._poll_dependency_events()

    def _poll_dependency_events(self):
        fd = self._dependency_watch_fd
        if fd is None or fd < 0 or self._dependency_watcher_fallback:
            return
        event_header = _INOTIFY_EVENT_HEADER
        while True:
            try:
                events = os.read(fd, 65536)
            except BlockingIOError:
                break
            except OSError:
                self._switch_dependency_watcher_to_fallback()
                break
            if not events:
                break
            offset = 0
            while offset + event_header.size <= len(events):
                wd, mask, _cookie, name_length = event_header.unpack_from(events, offset)
                offset += event_header.size
                name = os.fsdecode(events[offset:offset + name_length].split(b"\0", 1)[0])
                offset += name_length
                if mask & _IN_IGNORED:
                    if wd not in self._dependency_watch_dirs.values():
                        continue
                    self._switch_dependency_watcher_to_fallback()
                    break
                if mask & _IN_Q_OVERFLOW:
                    self._switch_dependency_watcher_to_fallback()
                    break
                if mask & _IN_WATCH_INVALID:
                    self._switch_dependency_watcher_to_fallback()
                    break
                if not name:
                    continue
                pair = (wd, name)
                if pair in self._dependency_watch_paths:
                    self._dependency_dirty_paths.add(pair)
            if self._dependency_watcher_fallback:
                break

    def settled_owner_current(self, jobs: Path, status: str, raw: str, metadata: dict,
                              related_rows) -> bool:
        key = (self._jobs_key(jobs), metadata.get("attempt_id", ""))
        entry = self._settled.get(key)
        if entry is None:
            return False
        if (entry[0] != (status, raw)
                or entry[1] != self._fingerprint_rows(related_rows)):
            self.forget_owner(jobs, metadata.get("attempt_id", ""))
            return False
        if not self._dependencies_current(entry, self._pass_file_generations):
            self.forget_owner(jobs, metadata.get("attempt_id", ""))
            self._metrics["dependency_invalidations"] += 1
            return False
        self._metrics["settled_cache_hits"] += 1
        return True

    @staticmethod
    def _dependency_keys(dependencies):
        return tuple(dict.fromkeys(
            os.path.abspath(os.path.expanduser(os.fspath(path)))
            for path in dependencies))

    def observe_dependencies(self, dependencies):
        """Generations of a proof's dependencies taken before its settlement read.

        ``remember_settled_owner(observed=...)`` compares them with the
        generations after watch installation, so a write during the read itself
        invalidates the proof instead of being recorded as its basis.
        """
        if not dependencies:
            return None
        try:
            return self._generations_of(
                self._dependency_keys(dependencies), None, self._absent_keys(dependencies))
        except OSError:
            return None

    def remember_settled_owner(self, jobs: Path, status: str, raw: str,
                               metadata: dict, related_rows, dependencies,
                               observed=_UNOBSERVED) -> bool | None:
        key = (self._jobs_key(jobs), metadata.get("attempt_id", ""))
        paths = self._dependency_keys(dependencies)
        absent = self._absent_keys(dependencies)
        try:
            if observed is _UNOBSERVED:
                before_registration = self._generations_of(
                    paths, self._pass_file_generations, absent)
            elif observed is None:
                raise OSError("dependency generations were not observed before the read")
            else:
                before_registration = tuple(observed)
        except OSError:
            self.forget_owner(jobs, metadata.get("attempt_id", ""))
            return None
        aliases = tuple(sorted({metadata.get(field, "") for field in
            ("route_id", "route_hash", "owner_route_id", "owner_route_hash") if metadata.get(field)}))
        self.forget_owner(jobs, metadata.get("attempt_id", ""))
        self._register_dependency_watch(key, paths)
        try:
            # This snapshot must bypass the per-pass cache: it confirms the
            # generation observed before watch installation did not change in
            # the registration window.
            generations = self._generations_of(paths, None, absent)
        except OSError:
            self.forget_owner(jobs, metadata.get("attempt_id", ""))
            return None
        for path, generation in zip(paths, generations):
            self._pass_file_generations[path] = generation
        if generations != before_registration:
            self._metrics["dependency_invalidations"] += 1
            self.forget_owner(jobs, metadata.get("attempt_id", ""))
            return False
        self._adopt_settled(key, ((status, raw), self._fingerprint_rows(related_rows),
                                  paths, generations, aliases))
        self._settled_version += 1
        if len(self._settled) > 4096:
            oldest = next(iter(self._settled))
            self.forget_owner(Path(oldest[0]), oldest[1])
        return True

    def _adopt_settled(self, key, entry):
        """The one path a settled proof joins: dependency checks and route aliases.

        A proof taken in this process and one restored from a previous runner
        both pass through here, so either is reselected when its dependencies
        change, independent of later registry changes.
        """
        self._settled[key] = entry
        self._queue_settled_dependency_check(key)
        for alias in entry[4]:
            self._route_owners.setdefault((key[0], alias), set()).add(key[1])

    def _queue_settled_dependency_check(self, key):
        if key in self._dependency_queued:
            return
        self._dependency_queues.setdefault(key[0], deque()).append(key)
        self._dependency_queued.add(key)

    def _validate_settled_dependency_batch(self, jobs: Path) -> bool:
        """Rotate a fixed-size dependency check batch through settled owners."""
        self._poll_dependency_events()
        root = self._jobs_key(jobs)
        queue = self._dependency_queues.get(root)
        if not queue:
            return any(item_root == root for item_root, _attempt in self._invalidated_owners)
        if not self._dependency_watcher_fallback and not self._dependency_dirty_paths:
            queue.rotate(-min(_SETTLED_DEPENDENCY_CHECKS_PER_PASS, len(queue)))
            return bool(queue)
        self.begin_dependency_pass()
        examined = 0
        invalidated = False
        generations = self._pass_file_generations
        while queue and examined < _SETTLED_DEPENDENCY_CHECKS_PER_PASS:
            key = queue.popleft()
            self._dependency_queued.discard(key)
            examined += 1
            entry = self._settled.get(key)
            if entry is None:
                continue
            if not self._dependency_watcher_fallback:
                dirty = any(pair in self._dependency_dirty_paths
                            for pair in self._dependency_watch_keys.get(key, ()))
                if dirty:
                    self._metrics["dependency_invalidations"] += 1
                    self._invalidated_owners.setdefault(key)
                    self.forget_owner(jobs, key[1])
                    invalidated = True
                    continue
                self._queue_settled_dependency_check(key)
                continue
            paths, expected = entry[2], entry[3]
            current = []
            try:
                for path, expected_generation in zip(paths, expected):
                    generation = generations.get(path)
                    if generation is None:
                        generation = self._generations_of(
                            (path,), None, (path,) if expected_generation[1] is None else ())[0]
                        generations[path] = generation
                    current.append(generation)
                    if generation != expected_generation:
                        break
            except OSError:
                current = []
            self._metrics["dependency_checks"] += len(current)
            if tuple(current) != expected:
                self._metrics["dependency_invalidations"] += 1
                self._invalidated_owners.setdefault(key)
                self.forget_owner(jobs, key[1])
                invalidated = True
                continue
            self._queue_settled_dependency_check(key)
        return bool(queue) or invalidated

    _PROOF_SCHEMA = 2

    def load_settled_proofs(self, path) -> int:
        """Load settled-owner proofs a previous runner recorded.

        Each proof joins the same dependency watch and rotating check as a
        proof taken in this process and is still checked on use: the owner
        row, its related rows and every dependency's stat generation must be
        unchanged, otherwise it is dropped and re-proved.
        """
        try:
            with open(path, "rb") as handle:
                data = json.loads(handle.read(64 * 1024 * 1024))
        except (OSError, ValueError):
            return 0
        if not isinstance(data, dict) or data.get("schema") not in {1, self._PROOF_SCHEMA}:
            return 0
        full_rows = data.get("schema") == 1  # earlier files carried the rows themselves
        loaded = 0
        for item in data.get("owners") or ():
            try:
                root, attempt = item["key"]
                if full_rows:
                    row_match = _DigestMatch(_digest_value(tuple(item["row"])))
                    related = _DigestMatch(_digest_value(
                        tuple(tuple(row) for row in item["related"])))
                else:
                    row_match = _DigestMatch(str(item["row"]))
                    related = _DigestMatch(str(item["related"]))
                paths = tuple(str(value) for value in item["paths"])
                generations = tuple((str(key), None if generation is None
                                     else tuple(int(v) for v in generation))
                                    for key, generation in item["generations"])
                aliases = tuple(str(value) for value in item["aliases"])
            except (KeyError, TypeError, ValueError):
                continue
            key = (str(root), str(attempt))
            if key in self._settled or len(self._settled) >= 4096:
                continue
            # Watch before first use: the first pass after a restart compares
            # every restored generation with a fresh stat (no owner cursor is
            # restored), and a later change marks the watch or the rotating
            # stat check exactly as for a proof taken in this process.
            self._register_dependency_watch(key, paths)
            self._adopt_settled(key, (row_match, related, paths, generations, aliases))
            loaded += 1
        self._saved_version = self._settled_version
        return loaded

    proof_path = None
    _proof_saved_at = 0.0

    def checkpoint_settled_proofs(self, *, min_interval=120.0) -> None:
        """Persist proofs during a long first pass, so a restart keeps them."""
        if self.proof_path is None:
            return
        now = _PASS_CLOCK()
        if now - self._proof_saved_at < min_interval:
            return
        self._proof_saved_at = now
        self.save_settled_proofs(self.proof_path)

    def save_settled_proofs(self, path) -> bool:
        """Write this context's settled-owner proofs when they changed."""
        if self._saved_version == self._settled_version:
            return False
        owners = [{"key": list(key), "row": _digest_value(entry[0]),
                   "related": _digest_value(entry[1]),
                   "paths": list(entry[2]),
                   "generations": [[name, None if generation is None else list(generation)]
                                   for name, generation in entry[3]],
                   "aliases": list(entry[4])}
                  for key, entry in self._settled.items()]
        metrics = {key: self._metrics[key] for key in (
            "owner_passes", "owner_proofs", "owner_unquiet_uncached",
            "historical_checks", "unsettled_retries", "settled_cache_hits")}
        metrics.update(since_ns=self._metrics_since_ns, saved_ns=time.time_ns())
        payload = json.dumps({"schema": self._PROOF_SCHEMA, "owners": owners,
                              "metrics": metrics},
                             separators=(",", ":")).encode("utf-8")
        target = os.fspath(path)
        temporary = f"{target}.{os.getpid()}.tmp"
        try:
            os.makedirs(os.path.dirname(target), mode=0o700, exist_ok=True)
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC
                         | getattr(os, "O_NOFOLLOW", 0), 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, target)
        except OSError:
            with contextlib.suppress(OSError):
                os.unlink(temporary)
            return False
        self._saved_version = self._settled_version
        return True

    def forget_owner(self, jobs: Path, attempt_id: str):
        key = (self._jobs_key(jobs), attempt_id)
        entry = self._settled.pop(key, None)
        if entry is not None:
            self._settled_version += 1
        self._forget_dependency_watch(key)
        if entry is not None:
            if key in self._dependency_queued:
                queue = self._dependency_queues.get(key[0])
                if queue is not None:
                    try:
                        queue.remove(key)
                    except ValueError:
                        pass
                self._dependency_queued.discard(key)
            for alias in entry[4]:
                owners = self._route_owners.get((key[0], alias))
                if owners is not None:
                    owners.discard(attempt_id)
                    if not owners:
                        self._route_owners.pop((key[0], alias), None)

    def unsettled_current(self, jobs: Path, status: str, raw: str, metadata: dict,
                          related_rows, lease_is_held):
        """The remembered unfinished state while every observed input is unchanged.

        Returns None once the owner row, its related rows, its dependency
        generations or its supervisor lease changed, or its retry time came.
        """
        key = (self._jobs_key(jobs), metadata.get("attempt_id", ""))
        entry = self._unsettled.get(key)
        if entry is None:
            return None
        state, row, related, paths, generations, lease_held, retry_at, _attempts = entry
        if (self._clock() >= retry_at or row != (status, raw)
                or related != self._fingerprint_rows(related_rows)):
            self._deferred.discard(key)
            return None
        if state != "not-applicable":
            try:
                if bool(lease_is_held(jobs, metadata)) != lease_held:
                    self._deferred.discard(key)
                    self._unsettled.pop(key, None)
                    return None
            except Exception:
                self._deferred.discard(key)
                self._unsettled.pop(key, None)
                return None
            if paths is not None:
                try:
                    # A different consumer may have written since the last
                    # dependency pass. Never validate a retry through that
                    # pass's cached stat values.
                    current = self._generations_of(
                        paths, None, self._recorded_absent(generations))
                except OSError:
                    self._deferred.discard(key)
                    self._unsettled.pop(key, None)
                    return None
                self._metrics["dependency_checks"] += len(paths)
                if current != generations:
                    self._deferred.discard(key)
                    return None
        self._deferred.add(key)
        self._metrics["deferred_owner_checks"] += 1
        return state

    def note_unsettled_owner(self, jobs: Path, state: str, status: str, raw: str,
                             metadata: dict, related_rows, paths, *, fresh=False):
        """Hold this pass's classification until its settlement attempt ended."""
        key = (self._jobs_key(jobs), metadata.get("attempt_id", ""))
        before = ()
        if paths is not None:
            try:
                before = self._generations_of(
                    paths, None if fresh else self._pass_file_generations,
                    self._absent_keys(paths))
            except OSError:
                before = None
        self._unsettled_noted[key] = (state, (status, raw),
                                      self._fingerprint_rows(related_rows), paths, before)

    def commit_unsettled_owner(self, jobs: Path, attempt_id: str, *, state=None,
                               lease_held: bool):
        """Remember the held classification with generations read after the attempt.

        The attempt's own writes are part of what is remembered, so only a later
        change by someone else wakes the owner before its retry time. Retries
        that started from the generations the previous retry left behind count
        toward the backoff; any other change starts it over.
        """
        self._commit_noted((self._jobs_key(jobs), attempt_id), state, lease_held)

    def _commit_noted(self, key, state, lease_held):
        noted = self._unsettled_noted.pop(key, None)
        if noted is None:
            return
        noted_state, row, related, paths, before = noted
        state = state or noted_state
        generations = ()
        if paths is not None:
            try:
                generations = self._generations_of(
                    paths, None, self._absent_keys(paths))
            except OSError:
                self._unsettled.pop(key, None)
                return
        previous = self._unsettled.get(key)
        attempts = 0
        if previous is not None:
            self._metrics["unsettled_retries"] += 1
            if (previous[1] == row and previous[2] == related and previous[3] == paths
                    and previous[4] == before and previous[5] == lease_held):
                attempts = previous[7] + 1
        self._unsettled[key] = (state, row, related, paths, generations, lease_held,
                                self._clock() + _owner_retry_delay(state, attempts), attempts)
        if len(self._unsettled) > _UNSETTLED_OWNERS_LIMIT:
            self._unsettled.pop(next(iter(self._unsettled)), None)

    def forget_unsettled_owner(self, jobs: Path, attempt_id: str):
        key = (self._jobs_key(jobs), attempt_id)
        self._unsettled.pop(key, None)
        self._unsettled_noted.pop(key, None)
        self._deferred.discard(key)

    def is_deferred(self, jobs: Path, attempt_id: str) -> bool:
        return (self._jobs_key(jobs), attempt_id) in self._deferred

    def due_unsettled_owner_ids(self, jobs: Path):
        root = self._jobs_key(jobs)
        now = self._clock()
        return tuple(attempt for (item_root, attempt), entry in self._unsettled.items()
                     if item_root == root and entry[6] <= now)

    def _end_unsettled_pass(self, jobs: Path):
        """Settle this pass's holds: not-applicable is final, unfinished ones lapse."""
        root = self._jobs_key(jobs)
        for key in [key for key in self._unsettled_noted if key[0] == root]:
            if self._unsettled_noted[key][0] == "not-applicable":
                self._commit_noted(key, None, False)
            else:
                self._unsettled_noted.pop(key, None)
        self._deferred.difference_update([key for key in self._deferred if key[0] == root])

    def remember_active_owner(self, jobs: Path, record):
        key = (self._jobs_key(jobs), record.completion_metadata().get("attempt_id", ""))
        self._active_owners[key] = record

    def forget_active_owner(self, jobs: Path, attempt_id: str):
        self._active_owners.pop((self._jobs_key(jobs), attempt_id), None)

    def active_owner_ids(self, jobs: Path):
        key = self._jobs_key(jobs)
        return tuple(attempt for (root, attempt) in self._active_owners if root == key)

    def affected_settled_owner_ids(self, jobs: Path, records):
        root = self._jobs_key(jobs)
        affected = set()
        for record in records:
            metadata = record.completion_metadata()
            parent = metadata.get("parent_attempt_id")
            if parent and ((root, parent) in self._settled
                           or (root, parent) in self._unsettled):
                affected.add(parent)
            for field in ("route_id", "route_hash", "owner_route_id", "owner_route_hash"):
                alias = metadata.get(field)
                if alias:
                    affected.update(self._route_owners.get((root, alias), ()))
            attempt = metadata.get("attempt_id")
            if attempt and ((root, attempt) in self._settled
                            or (root, attempt) in self._unsettled):
                affected.add(attempt)
        return tuple(affected)

    def has_settled_owner(self, jobs: Path, attempt_id: str) -> bool:
        return (self._jobs_key(jobs), attempt_id) in self._settled

    def reselect_owner(self, jobs: Path, attempt_id: str):
        """Keep an owner with an invalid proof due on the next candidate selection."""
        self._invalidated_owners.setdefault((self._jobs_key(jobs), attempt_id))

    def take_invalidated_owner_ids(self, jobs: Path):
        root = self._jobs_key(jobs)
        affected = tuple(attempt for item_root, attempt in self._invalidated_owners
                         if item_root == root)
        for attempt in affected:
            self._invalidated_owners.pop((root, attempt), None)
        return affected

    def owner_candidate_floor(self, jobs: Path, view):
        """The last row the remembered cursor already proved, or -1 for a full scan.

        Only bytes the cursor generation itself had may be skipped: the floor is
        the last row boundary where this view's leading-byte digest equals one
        of the cursor generation's. The inode is not asked: a replacement can
        get an older generation's inode number back, a rewrite in place keeps
        it, and a cursor stays behind while a scan is unfinished. A changed row
        moves the floor to a boundary before it; an append keeps the whole floor.
        """
        key = self._jobs_key(jobs)
        prior = self._cursors.get(key)
        if prior is None or (view.path_identity, view.resolved_path) != prior[:2]:
            return -1
        _identity, _resolved, proven_order, proofs = prior
        return min(proven_order, _rows_proven_by(view, proofs))

    def remember_owner_cursor(self, jobs: Path, view):
        key = self._jobs_key(jobs)
        self._cursors[key] = (view.path_identity, view.resolved_path, view.last_complete_order,
                              _prefix_digests(view))

    def limit_owner_scan(self, seconds):
        """Bound each pass's historical owner proof; the next pass resumes."""
        self._owner_scan_budget_s = seconds

    def owner_scan_budget(self):
        if self._owner_scan_budget_s is None:
            return None
        return max(0.0, float(self._owner_scan_budget_s))

    def owner_scan_resume_order(self, jobs: Path, view):
        """The last owner row an unfinished historical scan reached, or None.

        The rows after it are the ones the scan has not reached yet. Only the
        rows up to ``owner_scan_proven_rows`` are known to be the bytes it
        proved; ``owner_scan_proved`` tells an owner between the two apart.
        """
        prior = self._owner_scan_resume.get(self._jobs_key(jobs))
        if prior is None or prior[:2] != (view.path_identity, view.resolved_path):
            return None
        return prior[2]

    def owner_scan_proven_rows(self, jobs: Path, view):
        """The last row of ``view`` whose leading bytes the unfinished scan saw, or -1.

        Like the candidate floor, the resume order holds only over the leading
        bytes this view shares with the view it was reached in: a row that
        changed or moved before it (a registration that has since finished, a
        row an archive pulled forward) can be due again.
        """
        prior = self._owner_scan_resume.get(self._jobs_key(jobs))
        if prior is None or prior[:2] != (view.path_identity, view.resolved_path):
            return -1
        return _rows_proven_by(view, prior[3])

    def _owner_scan_inputs(self, status, raw, related_rows):
        return _digest_value(((status, raw), self._fingerprint_rows(related_rows)))

    def note_owner_scan_proof(self, jobs: Path, status: str, raw: str, metadata: dict,
                              related_rows):
        """Record the registry inputs this unfinished scan proved an owner over."""
        self._owner_scan_proved.setdefault(self._jobs_key(jobs), {})[
            metadata.get("attempt_id", "")] = self._owner_scan_inputs(status, raw, related_rows)

    def owner_scan_proved(self, jobs: Path, status: str, raw: str, metadata: dict,
                          related_rows) -> bool:
        """Whether this unfinished scan already proved the owner over these inputs."""
        proved = self._owner_scan_proved.get(self._jobs_key(jobs), {})
        token = proved.get(metadata.get("attempt_id", ""))
        return token is not None and token == self._owner_scan_inputs(status, raw, related_rows)

    def continue_owner_scan(self, jobs: Path, view, order):
        self._owner_scan_resume[self._jobs_key(jobs)] = (
            view.path_identity, view.resolved_path, order, _prefix_digests(view))

    def finish_owner_scan(self, jobs: Path):
        self._owner_scan_resume.pop(self._jobs_key(jobs), None)
        self._owner_scan_proved.pop(self._jobs_key(jobs), None)

    def owner_scan_unfinished(self, jobs: Path | None = None):
        """Rows proved so far by unfinished scans; empty once every scan finished."""
        if jobs is not None:
            return self._jobs_key(jobs) in self._owner_scan_resume
        return tuple(sorted((key, value[2]) for key, value in self._owner_scan_resume.items()))

    def metrics(self):
        return dict(self._metrics)

    def record_historical_check(self):
        self._metrics["historical_checks"] += 1

    def record_owner_proof(self, *, unquiet_uncached: bool = False):
        self._metrics["owner_proofs"] += 1
        if unquiet_uncached:
            self._metrics["owner_unquiet_uncached"] += 1

    def needs_scan(self, jobs: Path, lease_is_held) -> bool:
        key = self._jobs_key(jobs)
        prior = self._seen.get(key)
        stamp = _registry_stamp(jobs)
        scan = prior is None or stamp is None or stamp != prior[0]
        active_owner = any(root == key for root, _attempt in self._active_owners)
        # Unsettled owners must be reclassified so a changed owner row,
        # related row, lease, or dependency can release the retry before its
        # timer. The candidate path compares dependency generations with fresh
        # stat calls; the old per-pass `_deferred` set is not durable enough to
        # drive this scan.
        unsettled_owner = any(root == key and entry[0] != "not-applicable"
                              for (root, _attempt), entry in self._unsettled.items())
        if not unsettled_owner:
            unsettled_owner = bool(self.due_unsettled_owner_ids(jobs))
        if active_owner or unsettled_owner:
            scan = True
        # A full candidate scan below rechecks each candidate's lease itself;
        # only the unchanged fast path needs this cached lease probe.
        if prior is not None and not scan:
            for metadata in prior[1]:
                try:
                    if not lease_is_held(jobs, metadata):
                        scan = True
                except Exception:
                    scan = True
        # Advance the bounded rotating batch on every pass. Registry changes
        # and active owners also need full candidate selection, but neither can
        # defer dependency invalidation indefinitely.
        dependency_changed = self._validate_settled_dependency_batch(jobs)
        return scan or dependency_changed

    def cached_signatures(self, jobs: Path):
        prior = self._seen.get(self._jobs_key(jobs))
        return () if prior is None else prior[2]

    def remember(self, jobs: Path, before_stamp, live_leases, retry_required=False,
                 signatures=()):
        key = self._jobs_key(jobs)
        self._end_unsettled_pass(jobs)
        after_stamp = _registry_stamp(jobs)
        if retry_required or before_stamp is None or after_stamp != before_stamp:
            self._seen.pop(key, None)
            return
        self._seen[key] = (after_stamp, tuple(live_leases), tuple(signatures))


class _ObservedPaths(tuple):
    """Dependency paths from ``_observed_dependencies``; ``absent`` are the ones recorded as not existing."""

    absent = frozenset()


class _SettlementPaths(_ObservedPaths):
    """The settled-cache dependency tuple, plus what only an unfinished owner watches.

    ``lifecycle`` is every file or directory the owner-route lifecycle resolution read
    (attachment record, advance candidates, route files) and ``route_id`` the route it
    ended on. A plain tuple (a test double, a caller that does not know them) has neither."""

    lifecycle = ()
    route_id = ""


def _owner_settlement_dependency_paths(jobs: Path, status: str, metadata: dict):
    """Return the exact cheap file generations that guard a settled cache entry."""
    try:
        import dispatch_contract
        import dispatch_terminal_commit as terminal
        lifecycle = []
        request = terminal._historical_request(
            jobs, status, metadata,
            observer=lambda _kind, path: lifecycle.append(Path(path)))
        if request is None:
            return None
        route = json.loads(Path(request.route_file).read_text(encoding="utf-8"))
        route_id = route["route_id"]
        attempt_id = metadata["attempt_id"]
        slot = terminal.terminal_slot(request.artifact_root, route_id, attempt_id)
        route_module = terminal._route_module()
        binding_path = terminal.producer_binding_path(
            request.artifact_root, route_id, attempt_id)
        precise = set()
        paths = [Path(request.route_file), terminal._commit_state_path(request),
                 route_module.outcome_path(Path(request.route_file)),
                 dispatch_contract.terminal_claim_path(jobs, route_id, attempt_id),
                 binding_path, terminal.campaign_goal_path(request),
                 slot / "owner-envelope.json", slot / "owner-envelope.txt"]
        for node in route.get("nodes", []):
            if node.get("terminal") is not True:
                continue
            marker_path = route_module.completion_dir(
                route_id, jobs=request.jobs) / (str(node.get("id")) + ".json")
            paths.append(marker_path)
            precise.add(marker_path)
            try:
                marker = json.loads(marker_path.read_text(encoding="utf-8"))
                evidence_path = (marker.get("evidence") or {}).get("path")
                if isinstance(evidence_path, str) and evidence_path:
                    evidence = Path(evidence_path)
                    paths.append(evidence if evidence.is_absolute()
                                 else request.artifact_root / evidence)
            except (OSError, ValueError, TypeError):
                pass
        try:
            envelope = json.loads((slot / "owner-envelope.json").read_text(encoding="utf-8"))
            primary = envelope.get("primary_path")
            if isinstance(primary, str) and primary:
                paths.append(Path(primary))
        except (OSError, ValueError, TypeError):
            pass

        if binding_path.is_file():
            binding = json.loads(binding_path.read_text(encoding="utf-8"))
            cycle_id = (binding.get("binding") or {}).get("cycle_id")
            if isinstance(cycle_id, str) and cycle_id:
                import artifact_producer as producer
                cycle = producer.read_cycle_record(request.artifact_root, cycle_id)
                if cycle is None:
                    return None
                paths.extend((producer.cycle_record_path(request.artifact_root, cycle_id),
                              producer._record_cycle_manifest_path(request.artifact_root, cycle),
                              producer.artifact_admission._index_path(request.artifact_root),
                              request.artifact_root / producer.artifact_admission.ADMISSION_REL
                                  / "root-identity.json"))
                if route_id:
                    canonical_route = producer.route_lineage.canonical_route_path(
                        request.artifact_root, route_id)
                    paths.extend((canonical_route,
                                  producer.artifact_lifecycle.canonical_outcome_path(
                                      request.artifact_root, route_id)))
                    producer_route = json.loads(canonical_route.read_text(encoding="utf-8"))
                    producer_markers = [route_module.completion_dir(route_id) /
                                        (str(node["id"]) + ".json")
                                        for node in producer_route.get("nodes", [])
                                        if node.get("terminal") is True]
                    paths.extend(producer_markers)
                    precise.update(producer_markers)
                snapshots = producer.artifact_lifecycle.manifest_snapshot_dir(
                    request.artifact_root, cycle_id)
                paths.append(snapshots)
                if snapshots.is_dir():
                    paths.extend(path for path in snapshots.iterdir()
                                 if producer.artifact_manifest_copies.revision_of(path))
        resolved = _observed_dependencies(paths, precise=precise)
        observed = _SettlementPaths(resolved)
        observed.absent = resolved.absent
        # The refusal records of a route-closed checkpoint are read by the verdict too; an
        # unfinished owner notices a new one (the settled cache never sees them).
        observed.lifecycle = (*lifecycle, slot / "attempts")
        observed.route_id = route_id
        return observed if observed else None
    except (OSError, UnicodeError, ValueError, KeyError, TypeError, RuntimeError):
        return None


def _observed_dependencies(paths, *, precise=frozenset()):
    """Missing optional files depend on their nearest existing parent, so
    their later creation invalidates the observation without a tree scan.

    A ``precise`` dependency whose parent directory is also missing would land on a
    directory shared with every other route (``dispatch/completion``, which changes
    whenever any route starts): that stat generation then drops this proof along with
    every other one that waits on an absent marker (2026-12-13: 958 of 1,319 saved
    proofs, so one new route restarted the whole owner scan and it never finished).
    It is kept as the absent path itself instead (``absent``), whose appearance is
    the only change that matters."""
    observed = []
    seen = set()
    absent = set()
    precise = {os.path.abspath(os.path.expanduser(os.fspath(path))) for path in precise}
    for dependency in paths:
        candidate = Path(dependency).expanduser()
        missing = 0
        while not candidate.exists() and candidate != candidate.parent:
            candidate = candidate.parent
            missing += 1
        if missing > 1 and os.path.abspath(os.path.expanduser(os.fspath(dependency))) in precise:
            candidate = Path(dependency).expanduser()
            absent.add(str(candidate.absolute()))
        key = str(candidate.absolute())
        if key not in seen:
            seen.add(key)
            observed.append(candidate)
    result = _ObservedPaths(observed)
    result.absent = frozenset(absent)
    return result


def _owner_unsettled_dependency_paths(jobs: Path, status: str, metadata: dict, *,
                                      settlement_paths=_UNOBSERVED):
    """Settlement dependencies plus what only an unfinished owner watches.

    That is the parent-close journals (the launch route's and the bound route's) and the
    files the owner-route lifecycle resolution read (attachment record, advance
    candidates). They stay out of the settled cache, where an active route's appends would
    force a complete re-proof; an unfinished owner only needs to notice them.
    ``settlement_paths`` is the list the same proof already took before its read.
    """
    paths = (_owner_settlement_dependency_paths(jobs, status, metadata)
             if settlement_paths is _UNOBSERVED else settlement_paths)
    if paths is None:
        return None
    registry_name = Path(jobs).name
    watched = tuple(path for path in getattr(paths, "lifecycle", ())
                    if path.name != registry_name)
    precise = getattr(paths, "absent", ())
    try:
        from workflow_state import ledger_root_for
        launch_route = (metadata.get("parent_close_route_id") or metadata.get("owner_route_id")
                        or metadata.get("route_id"))
        ledger = ledger_root_for(jobs)[0]
        journals = tuple(ledger / route_id / "journal.jsonl" for route_id in dict.fromkeys(
            (launch_route, getattr(paths, "route_id", "") or launch_route)))
    except Exception:
        return _observed_dependencies((*paths, *watched), precise=precise)
    return _observed_dependencies((*paths, *watched, *journals), precise=precise)


def _pending_owner_settlements(jobs: Path, *, context=None):
    """Return the owner rows, and the open depth-1 legs, whose terminal path still owes work.

    The last item of each is whether the execution is still held: an owner by its supervisor
    lease, a leg by a process not proven gone.
    """
    return tuple(entry for pending in _owner_settlement_slices(jobs, context=context)
                 for entry in pending)


def _owner_settlement_slices(jobs: Path, *, context=None, slice_s=None):
    """Yield the entries of ``_pending_owner_settlements`` as one pass finds them.

    The pass selects its candidates once and walks them once, so each is looked at exactly
    once however many slices of about ``slice_s`` seconds that takes (one without it). What
    the caller does between two of them is not the pass's proof budget. The read scopes of
    the pass stay open meanwhile, so a sliced pass runs in ``_in_own_context``.
    """
    try:
        from dispatch_registry_cache import registry_read_scope, registry_view
        view = registry_view(jobs, append_only=True)
        view.require_complete_text()
        if context is None:
            candidates = view.settlement_owner_candidates()
        else:
            floor = context.owner_candidate_floor(jobs, view)
            selected = {}
            for record in (view.settlement_owner_candidates()
                           if floor < 0 else view.settlement_owner_candidates_since(floor)):
                attempt_id = record.completion_metadata().get("attempt_id")
                if attempt_id:
                    selected[attempt_id] = record
            # Partial floor assumes no writer edits or drops a related row so it stops naming its owner.
            changed_rows = view.records_since(floor) if floor >= 0 else ()
            impacted = set(context.affected_settled_owner_ids(jobs, changed_rows))
            reselected = context.take_invalidated_owner_ids(jobs)
            impacted.update(reselected)
            impacted.update(context.active_owner_ids(jobs))
            impacted.update(context.due_unsettled_owner_ids(jobs))
            for attempt_id in impacted:
                current = view.settlement_owner_candidate(attempt_id)
                if current is None:
                    context.forget_owner(jobs, attempt_id)
                    context.forget_active_owner(jobs, attempt_id)
                    context.forget_unsettled_owner(jobs, attempt_id)
                else:
                    previous = selected.get(attempt_id)
                    if previous is None or current.order > previous.order:
                        selected[attempt_id] = current
            candidates = tuple(selected.values())
    except FileNotFoundError:
        return
    resume_after, resume_proven = None, -1
    if context is None:
        reselected = ()
    else:
        context.begin_dependency_pass()
        resume_after = context.owner_scan_resume_order(jobs, view)
        resume_proven = context.owner_scan_proven_rows(jobs, view)
        candidates = tuple(sorted(candidates, key=lambda record: record.order))
    from dispatch_contract import process_table_scan_scope
    walk = _OwnerProofWalk(candidates, resume_after, reselected,
                           budget=None if context is None else context.owner_scan_budget())
    # One read-only classification section observes the generation that
    # selected its candidates; settlement writes run outside of it.
    try:
        # Classification only observes history: one /proc walk serves every
        # candidate of this pass instead of one walk per owner proof.
        with registry_read_scope(pinned=view), process_table_scan_scope():
            if slice_s is not None:
                yield ()  # choosing the candidates and reading /proc took a slice's time
            while True:
                pending = _classify_owner_candidates(
                    jobs, view, walk, context, resume_after=resume_after,
                    resume_proven=resume_proven, slice_s=slice_s)
                if walk.finished:
                    break
                yield pending
    except BaseException:
        # Owners due again stay due: the resume order no longer holds them.
        for attempt_id in reselected:
            context.reselect_owner(jobs, attempt_id)
        raise
    if context is not None:
        proven_through = walk.proven_through()
        if proven_through is None:
            context.finish_owner_scan(jobs)
            context.remember_owner_cursor(jobs, view)
        else:
            # Unproven finished owners stay owed: the next pass resumes after
            # the last proven row and keeps the old candidate floor.
            context.continue_owner_scan(jobs, view, proven_through)
    yield pending


def _in_own_context(steps):
    """Iterate the generator ``steps`` in a context of its own.

    The read scopes it holds open from one step to the next are context variables, so
    nothing the caller runs between two steps reads through them."""
    own = contextvars.copy_context()
    try:
        while True:
            try:
                step = own.run(next, steps)
            except StopIteration:
                return
            yield step
    finally:
        own.run(steps.close)


def _unsettled_verdict_is_reusable(state, paths, unquiet) -> bool:
    """Whether an unfinished owner's verdict may wait on its input signature alone.

    * A proof that read any process-liveness answer other than "stopped" (alive, not
      verifiable, or no answer at all) is never held: the process can stop with no file or
      row change, so only a fresh proof tells. A stopped process never lives again, so a
      proof that saw only stopped processes is monotonic in that input and can be held.
    * With no input list there is no signature. A ``pending`` verdict is then proved again
      every pass. An ``unknown`` one (the proof itself ended on a failed read) keeps the
      existing ``60 * 2**n <= 600 s`` retry wait: that is the interval between retries of a
      failed proof, not a reuse of a verdict.
    """
    if unquiet:
        return False
    if paths is None:
        return state == "unknown"
    return True


def _classify_owner_candidates(jobs: Path, view, walk, context, *, resume_after=None,
                               resume_proven=-1, slice_s=None):
    """The entries that owe work among the candidates ``walk`` gives for one slice."""
    from dispatch_contract import (
        SUPERVISOR_LEASE_KIND, parse_registry_metadata, quiescence_record_scope,
        supervisor_lease_is_held, unwatched_end_proven,
    )
    from dispatch_completion_join import completion_retry_over
    from dispatch_registry_cache import open_parent_leg
    from dispatch_terminal_commit import owner_completion_state

    import peer_obligations

    pending = []
    clock = time.monotonic if context is None else context._clock
    # The resume order only marks rows an earlier pass already proved; an owner
    # whose proof became invalid since then is due again whatever its order.
    reselected = walk.due_again
    for candidate in walk.slice(clock, slice_s):
        # Each historical proof reads and drops large inputs; return the freed
        # heap while the long candidate walk continues (rate limited).
        peer_obligations.release_freed_memory()
        if context is not None:
            context.checkpoint_settled_proofs()
        order, raw, fields = candidate.order, candidate.raw, candidate.fields
        if fields[1] not in {"open", "running", "done"}:
            if context is not None and candidate.completion_metadata().get("attempt_id"):
                context.forget_unsettled_owner(
                    jobs, candidate.completion_metadata()["attempt_id"])
            continue
        meta = candidate.completion_metadata()
        if meta.get("attempt_id") and open_parent_leg(fields[1], meta):
            # A leg holds no supervisor lease: it is held until its end is proven and
            # nobody else is left to close it.
            if context is not None:
                context.remember_active_owner(jobs, candidate)
            try:
                held = not unwatched_end_proven(meta)
            except (OSError, ValueError, RuntimeError):
                held = True
            pending.append((order, fields[1], raw, meta, held))
            continue
        if (meta.get("worker_type") != "owner" or meta.get("launch_started") != "1"
                or meta.get("supervisor_lease") != SUPERVISOR_LEASE_KIND
                or not meta.get("supervisor_lease_file") or not meta.get("log_file")
                or not meta.get("attempt_id")):
            if context is not None and meta.get("attempt_id"):
                context.forget_active_owner(jobs, meta["attempt_id"])
                context.forget_owner(jobs, meta["attempt_id"])
                context.forget_unsettled_owner(jobs, meta["attempt_id"])
            continue
        attempt_id = meta["attempt_id"]
        if fields[1] in {"open", "running"} and context is not None:
            context.forget_unsettled_owner(jobs, attempt_id)
            context.remember_active_owner(jobs, candidate)
        if fields[1] == "done":
            if meta.get("workflow_completion") != "runtime-v1":
                if context is not None:
                    context.forget_active_owner(jobs, attempt_id)
                    context.forget_owner(jobs, attempt_id)
                    context.forget_unsettled_owner(jobs, attempt_id)
                continue
            related_rows = view.completion_related(
                meta.get("attempt_id", ""),
                meta.get("owner_route_id") or meta.get("route_id", ""),
                meta.get("owner_route_hash") or meta.get("route_hash", ""))
            had_proof = context is not None and context.has_settled_owner(jobs, attempt_id)
            if (context is not None and context.settled_owner_current(
                    jobs, fields[1], raw, meta, related_rows)):
                context.forget_active_owner(jobs, attempt_id)
                context.forget_unsettled_owner(jobs, attempt_id)
                continue
            if had_proof:
                reselected.add(attempt_id)
                if walk.divert(candidate):
                    # Found invalid before the suffix's turn: proved after it.
                    continue
            deferred = (None if context is None else context.unsettled_current(
                jobs, fields[1], raw, meta, related_rows, supervisor_lease_is_held))
            if deferred == "not-applicable":
                context.forget_active_owner(jobs, attempt_id)
                continue
            if (deferred is None and resume_after is not None and order <= resume_after
                    and attempt_id not in reselected):
                if order <= resume_proven or context.owner_scan_proved(
                        jobs, fields[1], raw, meta, related_rows):
                    # An earlier pass of this unfinished scan already proved
                    # it, over these same bytes.
                    continue
                # Changed or moved behind the resume order since: due again, on
                # the reselection path, so the rows the scan has not reached
                # keep their turn and the resume order does not move back.
                reselected.add(attempt_id)
            if deferred is not None:
                # Unchanged inputs before the retry time: keep the unfinished
                # owner visible without observing it again.
                context.remember_active_owner(jobs, candidate)
            elif (walk.deadline is not None and walk.proved
                    and clock() >= walk.deadline):
                # This pass spent its proof budget; prove the rest next pass.
                if attempt_id in reselected:
                    # Kept on the reselection path, it holds no resume gap.
                    context.reselect_owner(jobs, attempt_id)
                walk.defer(order, reselected=attempt_id in reselected)
                continue
            else:
                walk.proving()
                if walk.deadline is not None:
                    context.note_owner_scan_proof(jobs, fields[1], raw, meta, related_rows)
                try:
                    observed = dependencies = None
                    if context is not None:
                        context.record_historical_check()
                        # The proof's basis belongs to the read it guards:
                        # dependency generations are taken before that read.
                        dependencies = _owner_settlement_dependency_paths(
                            jobs, fields[1], meta)
                        observed = context.observe_dependencies(dependencies)
                    # Every process-liveness answer this proof read is recorded: the
                    # verdict may only be held while none of them was "not stopped".
                    with quiescence_record_scope() as quiescence:
                        state = owner_completion_state(jobs, fields[1], meta).state
                    if (state in {"pending", "unknown"}
                            and completion_retry_over(jobs, fields, meta)):
                        state = "blocked"  # kept unfinished, and no longer retried
                    if context is not None and state not in {"pending", "unknown"}:
                        context.record_owner_proof()
                    if state == "not-applicable":
                        if context is not None:
                            context.note_unsettled_owner(
                                jobs, state, fields[1], raw, meta, related_rows, None)
                            context.forget_active_owner(jobs, attempt_id)
                        continue
                    if state not in {"pending", "unknown"}:
                        if context is not None:
                            context.forget_unsettled_owner(jobs, attempt_id)
                            if dependencies:
                                remembered = context.remember_settled_owner(
                                    jobs, fields[1], raw, meta, related_rows, dependencies,
                                    observed=observed)
                                if remembered is not True:
                                    # An invalidated or unavailable snapshot cannot
                                    # prove settlement; keep the row on its normal
                                    # settlement path instead of caching it.
                                    context.forget_active_owner(jobs, attempt_id)
                                else:
                                    context.forget_active_owner(jobs, attempt_id)
                                    continue
                            else:
                                context.forget_active_owner(jobs, attempt_id)
                                continue
                        else:
                            continue
                    if context is not None:
                        context.forget_owner(jobs, meta["attempt_id"])
                        context.remember_active_owner(jobs, candidate)
                        if state in {"pending", "unknown"}:
                            unsettled_paths = _owner_unsettled_dependency_paths(
                                jobs, fields[1], meta, settlement_paths=dependencies)
                            reusable = _unsettled_verdict_is_reusable(
                                state, unsettled_paths, quiescence.unquiet)
                            context.record_owner_proof(
                                unquiet_uncached=quiescence.unquiet and not reusable)
                            if reusable:
                                context.note_unsettled_owner(
                                    jobs, state, fields[1], raw, meta, related_rows,
                                    unsettled_paths)
                            else:
                                # Held by nothing the next pass could not see change:
                                # prove it again then, and attempt its settlement then.
                                context.forget_unsettled_owner(jobs, attempt_id)
                                if walk.deadline is not None:
                                    # The cold scan's resume order must not skip it as
                                    # "already proved this scan": keep it due again.
                                    context.reselect_owner(jobs, attempt_id)
                except Exception:
                    # An unavailable observation remains a retryable obligation.
                    if context is not None:
                        context.forget_owner(jobs, attempt_id)
                        context.remember_active_owner(jobs, candidate)
                        context.note_unsettled_owner(
                            jobs, "unknown", fields[1], raw, meta, related_rows, None)
        try:
            lease_held = supervisor_lease_is_held(jobs, meta)
        except (OSError, ValueError):
            lease_held = True
        pending.append((order, fields[1], raw, meta, lease_held))
    return tuple(pending)


class _OwnerProofWalk:
    """The order one budgeted pass proves owners in.

    The rows after the resume order (owners not yet proved by this scan) take
    the pass's first proof, so they advance on every pass however many earlier
    proofs become invalid. Owners due again (proof invalidated, deferred by an
    earlier budget, or a row behind the resume order that changed or moved
    since this scan proved it) follow, oldest first, so a repeatedly
    invalidated owner neither takes every pass's proof nor stays hidden behind
    the resume order; the remaining rows keep registry order. An owner waiting
    on that reselection path holds no resume gap, so the resume order does not
    move back for it. A pass without a budget proves every owner, so its order
    is the registry order.

    The walk keeps its place, its budget and what it proved from one slice of
    the pass to the next, so the slices together are that one pass.
    """

    def __init__(self, candidates, resume_after, reselected, *, budget=None):
        self._candidates = candidates
        self._resume_after = resume_after
        self._reselected = tuple(reselected)
        self._budget = budget
        self._suffix_turn_taken = budget is None
        self._diverted = []
        self._deferred = False
        self._first_gap = None
        self._rows = self._in_order()
        self.due_again = set(reselected)
        self.proved = False
        self.deadline = None
        self.finished = False

    def slice(self, clock, seconds=None):
        """The next candidates until ``seconds`` have passed: at least one, all without it.

        Only this time is taken from the pass's budget (``deadline`` is its end)."""
        started = clock()
        if self._budget is not None:
            self.deadline = started + self._budget
        for candidate in self._rows:
            yield candidate
            if seconds is not None and clock() - started >= seconds:
                if self._budget is not None:
                    self._budget -= clock() - started
                return
        self.finished = True

    def _in_order(self):
        if self._budget is None:
            yield from self._candidates
            return
        due = set(self._reselected)
        by_attempt = {}
        for candidate in self._candidates:
            attempt_id = candidate.completion_metadata().get("attempt_id")
            if attempt_id in due:
                by_attempt[attempt_id] = candidate
        visited = set()
        for candidate in self._candidates:
            if self._suffix_turn_taken:
                break
            if self._resume_after is not None and candidate.order <= self._resume_after:
                continue
            if candidate.completion_metadata().get("attempt_id") in due:
                continue
            visited.add(id(candidate))
            yield candidate
        self._suffix_turn_taken = True
        again = set()
        for candidate in [by_attempt[attempt_id] for attempt_id in self._reselected
                          if attempt_id in by_attempt] + self._diverted:
            if id(candidate) in again:
                continue
            again.add(id(candidate))
            visited.add(id(candidate))
            yield candidate
        for candidate in self._candidates:
            if id(candidate) not in visited:
                yield candidate

    def divert(self, candidate) -> bool:
        """Hold an owner found invalid during the suffix's turn until after it."""
        if self._suffix_turn_taken:
            return False
        self._diverted.append(candidate)
        return True

    def proving(self):
        self._suffix_turn_taken = True
        self.proved = True

    def defer(self, order, *, reselected=False):
        """Leave an owner for a later pass; one kept reselected holds no gap."""
        self._deferred = True
        if reselected:
            return
        if self._resume_after is None or order > self._resume_after:
            if self._first_gap is None or order < self._first_gap:
                self._first_gap = order

    def proven_through(self):
        """The resume order: every due row up to it was proved or stays reselected."""
        if not self._deferred:
            return None
        floor = -1 if self._resume_after is None else self._resume_after
        if self._first_gap is None:
            # Only reselected owners wait: every other row was reached.
            return max([floor, *(candidate.order for candidate in self._candidates)])
        return max(floor, self._first_gap - 1)


def _resume_owner_settlements(jobs: Path, *, context=None, between_slices=None):
    """One owner pass: its path reads (jobs key, record ancestors) are taken once.

    ``between_slices`` runs after each slice of proofs and before each settlement: the
    pass holds no lock there, and nothing it runs reads through the pass's scopes."""
    try:
        from owner_route_binding import record_walk_scope
    except Exception:
        # The scope is only a read memo. A release that cannot import the route
        # modules (an install without its tools) runs the pass unscoped, as before;
        # the lazy route resolution that needs them reports its own failure.
        record_walk_scope = contextlib.nullcontext
    steps = _resume_owner_settlements_pass(
        jobs, context=context,
        slice_s=None if between_slices is None else RUNNER_OWNER_SCAN_SLICE_S)

    def advance():
        """The pass's signatures once it ended; None where it stopped between two steps."""
        with record_walk_scope():
            while True:
                try:
                    next(steps)
                except StopIteration as ended:
                    return ended.value
                if between_slices is not None:
                    return None

    if context is not None:
        context.begin_owner_pass()
    try:
        while (signatures := advance()) is None:
            between_slices()
        return signatures
    finally:
        steps.close()
        if context is not None:
            context.end_owner_pass()


def _resume_owner_settlements_pass(jobs: Path, *, context=None, slice_s=None):
    """The open registry row retains a failed supervisor settlement itself.

    Resume through the same writer on ordinary reconnection, including older
    owners with no batch sidecar record. Storage failure keeps it open for
    the next existing callback; this never launches model work.

    A generator: it yields where another duty may run in between, and returns the
    pass's signatures.
    """
    from dispatch_contract import supervisor_lease_is_held
    from dispatch_completion_join import (
        ChildRow, materialize_after_terminal_close, settle_finished_attempt,
        settle_unwatched_attempt,
    )
    lease_is_held = supervisor_lease_is_held
    if context is not None and not context.needs_scan(jobs, lease_is_held):
        return context.cached_signatures(jobs)
    before_stamp = _registry_stamp(jobs)
    live_leases = []
    retry_required = False
    signatures = []
    slices = _in_own_context(_owner_settlement_slices(jobs, context=context, slice_s=slice_s))
    try:
        for pending in slices:
            for order, status, raw, meta, lease_held in pending:
                attempt_id = meta.get("attempt_id", "")
                deferred = context is not None and context.is_deferred(jobs, attempt_id)
                if lease_held:
                    live_leases.append(meta)
                    if status == "done":
                        signatures.append((str(jobs), "owner-settlement",
                                           meta.get("attempt_id", ""), status,
                                           meta.get("workflow_completion", ""),
                                           meta.get("note", "")))
                        if context is not None and not deferred:
                            context.commit_unsettled_owner(jobs, attempt_id, lease_held=True)
                    continue
                if deferred:
                    # Unchanged inputs before the retry time: keep the unfinished
                    # settlement visible without repeating the same attempt.
                    signatures.append((str(jobs), "owner-settlement",
                                       meta.get("attempt_id", ""), status,
                                       meta.get("workflow_completion", ""),
                                       meta.get("note", "")))
                    continue
                yield
                try:
                    settlement_stamp = _registry_stamp(jobs)
                    if status == "done":
                        materialize_after_terminal_close(jobs, meta["attempt_id"])
                        from dispatch_terminal_commit import owner_completion_state
                        try:
                            after = owner_completion_state(jobs, status, meta).state
                        except Exception:
                            after = "unknown"
                        if after in {"pending", "unknown"}:
                            retry_required = True
                            signatures.append((str(jobs), "owner-settlement",
                                               meta.get("attempt_id", ""), status,
                                               meta.get("workflow_completion", ""),
                                               meta.get("note", "")))
                            if context is not None:
                                context.commit_unsettled_owner(
                                    jobs, attempt_id, state=after, lease_held=False)
                        elif context is not None:
                            context.forget_unsettled_owner(jobs, attempt_id)
                    else:
                        settle = (settle_finished_attempt if meta.get("worker_type") == "owner"
                                  else settle_unwatched_attempt)
                        result = settle(
                            jobs, ChildRow(order, status, raw.split("\t")[4],
                                           meta["attempt_id"], raw, meta))
                        if not isinstance(result, dict) or not result.get("closed"):
                            signatures.append((str(jobs), "owner-settlement",
                                               meta.get("attempt_id", ""), status,
                                               meta.get("workflow_completion", ""),
                                               meta.get("note", "")))
                    if _registry_stamp(jobs) == settlement_stamp:
                        retry_required = True
                except (OSError, UnicodeError, ValueError, RuntimeError):
                    retry_required = True
                    signatures.append((str(jobs), "owner-settlement",
                                       meta.get("attempt_id", ""), status,
                                       meta.get("workflow_completion", ""),
                                       meta.get("note", "")))
                    continue
            yield
    except (OSError, UnicodeError):
        if context is not None:
            context.remember(jobs, before_stamp, (), retry_required=True)
        return ((str(jobs), "owner-settlement-unavailable"),)
    finally:
        slices.close()
    if context is not None and context.owner_scan_unfinished(jobs):
        retry_required = True
    if context is not None:
        context.remember(jobs, before_stamp, live_leases, retry_required, signatures)
    return tuple(signatures)


def has_unowned_work(jobs: str | Path | None = None) -> bool:
    """Read-only check for batch or owner settlement work without a live owner."""
    for index, jobs_path in enumerate(_jobs_paths(jobs, strict=False)):
        if index == 0:
            try:
                import dispatch_supervision
                if dispatch_supervision.has_unowned_stall_observation(jobs_path):
                    return True
            except (OSError, ValueError, RuntimeError):
                return True
        try:
            owner_settlements = _pending_owner_settlements(jobs_path)
        except (OSError, UnicodeError):
            return True
        if any(not lease_held for _order, _status, _raw, _meta, lease_held in owner_settlements):
            return True

        try:
            records = _read_only_records(jobs_path)
        except (OSError, UnicodeError, BatchObligationError):
            return True
        for _path, record, error in records:
            if error is not None:
                return True
            if not record or record.get("state") not in _PENDING:
                continue
            observer = record.get("observer") or {}
            pid = observer.get("pid")
            start = observer.get("pid_start")
            if (not isinstance(pid, int) or not isinstance(start, str) or not start
                    or _pid_start(pid) != start):
                return True
    return False


def pending_observer_snapshot(jobs: str | Path | None = None, *,
                              include_owner_settlements: bool = False):
    """Read one pass of pending records for reconciliation and idle signature.

    This is read-only liveness input. It carries no delivery or execution
    authority and deliberately excludes sealed arguments and route identity.
    ``paths_by_jobs`` only selects candidates; ``ensure_observers`` rereads each
    selected record before acquiring its lease or replacing an observer.
    """
    signature = []
    paths_by_jobs = {}
    roots_by_jobs = {}
    root_stamps = {}
    cacheable = True
    for index, jobs_path in enumerate(_jobs_paths(jobs, strict=False)):
        key = str(jobs_path.resolve(strict=False))
        root_path = jobs_path.resolve(strict=False).parent / "supervisor-state" / "obligations"
        roots_by_jobs[key] = root_path
        before_stamp = _directory_stamp(root_path)
        unavailable = False
        owner_settlements = ()
        if include_owner_settlements:
            try:
                owner_settlements = _pending_owner_settlements(jobs_path)
            except (OSError, UnicodeError):
                signature.append((str(jobs_path), "unavailable"))
                unavailable = True
                cacheable = False
        try:
            records = _read_only_records(jobs_path)
        except (OSError, UnicodeError, BatchObligationError):
            if not unavailable:
                signature.append((str(jobs_path), "unavailable"))
            paths_by_jobs[key] = None
            root_stamps[key] = _directory_stamp(root_path)
            cacheable = False
            continue
        after_stamp = _directory_stamp(root_path)
        root_stamps[key] = after_stamp
        if before_stamp is None or before_stamp != after_stamp:
            cacheable = False
        for _order, status, _raw, meta, lease_held in owner_settlements:
            if not lease_held:
                signature.append((str(jobs_path), "owner-settlement",
                                  meta.get("attempt_id", ""), status,
                                  meta.get("workflow_completion", ""),
                                  meta.get("note", "")))
        pending_paths = []
        for path, record, error in records:
            if error is not None:
                signature.append((str(jobs_path), path.name, "unreadable"))
                pending_paths.append(path)
                cacheable = False
                continue
            if not record or record.get("state") not in _PENDING:
                continue
            pending_paths.append(path)
            # No observer identity here: each pass relaunches an unowned duty
            # anyway, and a relaunch (a new PID, alive or already gone) is
            # not new work that may reset the runner's bounded backoff.
            signature.append((
                str(jobs_path), record.get("id", path.stem), record.get("state"),
                record.get("delivery"),
            ))
        paths_by_jobs[key] = tuple(pending_paths)
        if index == 0:
            try:
                import dispatch_supervision
                stall_rows = dispatch_supervision.stall_observer_signature(jobs_path)
            except (OSError, ValueError, RuntimeError):
                stall_rows = (("attempt-stall-observation-unavailable",),)
                cacheable = False
            signature.extend((str(jobs_path), "attempt-stall", *item)
                             for item in stall_rows)
    return {
        "signature": tuple(sorted(signature)), "paths_by_jobs": paths_by_jobs,
        "roots_by_jobs": roots_by_jobs, "root_stamps": root_stamps,
        "cacheable": cacheable,
    }


def pending_observer_signature(jobs: str | Path | None = None) -> tuple[tuple, ...]:
    """Describe pending completion duties without granting mutation authority."""
    return pending_observer_snapshot(jobs, include_owner_settlements=True)["signature"]


def _pid_start(pid: int) -> str:
    try:
        from dispatch_contract import process_start_ticks
        return str(process_start_ticks(pid) or "")
    except Exception:
        return ""
