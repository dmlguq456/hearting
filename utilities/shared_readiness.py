#!/usr/bin/env python3
"""Small, process-shared readiness projections owned by the existing runner."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import time


SCHEMA_VERSION = 1
DUTY_KIND = "readiness-observation"
MAX_AGE_SECONDS = 15.0
RUNNER_WAKE_NAME = "readiness-wake.fifo"
MAX_SMALL_JSON_BYTES = 65536
_CHILD_FIELDS = ("attempt_id", "slug", "status", "readiness", "reason",
                 "required_action")
_DIR_FLAGS = (os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
              | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))


def attempt_identity(jobs, attempt_id, *, parent="", slug="", consumer_pid,
                     consumer_start, request_token=""):
    """Bind one read request to an exact selection and its live consumer."""
    path = Path(jobs).expanduser().resolve(strict=False)
    return {
        "jobs": str(path),
        "selection": {"attempt_id": str(attempt_id), "parent": str(parent), "slug": str(slug)},
        "consumer": {"pid": int(consumer_pid), "pid_start": str(consumer_start)},
        "request_token": str(request_token),
    }


def duty_id(identity):
    encoded = json.dumps(identity, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return "readiness-" + hashlib.sha256(encoded).hexdigest()


def _read_json(path, *, max_bytes=MAX_SMALL_JSON_BYTES):
    try:
        if path.is_symlink() or not path.is_file():
            return None
        with path.open("rb") as stream:
            raw = stream.read(max_bytes + 1)
        if len(raw) > max_bytes:
            return None
        value = json.loads(raw.decode("utf-8"))
        return value if isinstance(value, dict) else None
    except (OSError, ValueError, UnicodeError):
        return None


def _atomic_json(path, value):
    """Write one small file of the ``readiness-v1`` folder."""
    root_fd = _open_state_children(path.parents[1].resolve(strict=False), (path.parent.name,))
    temporary = None
    fd = None
    try:
        raw = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
        try:
            existing = os.stat(path.name, dir_fd=root_fd, follow_symlinks=False)
        except FileNotFoundError:
            existing = None
        if existing is not None and stat.S_ISLNK(existing.st_mode):
            raise OSError("readiness-projection-path-symlink")
        temporary = ".readiness-%s.tmp" % os.urandom(8).hex()
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                     | getattr(os, "O_NOFOLLOW", 0), 0o600, dir_fd=root_fd)
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        fd = None
        os.replace(temporary, path.name, src_dir_fd=root_fd, dst_dir_fd=root_fd)
        os.fsync(root_fd)
    except BaseException:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
        raise
    finally:
        if temporary is not None:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temporary, dir_fd=root_fd)
        os.close(root_fd)


def _open_state_children(state_root, children):
    """Create only known child directories under an existing state-root inode."""
    state_root = Path(state_root).resolve(strict=False)
    expected = os.stat(state_root, follow_symlinks=False)
    if not stat.S_ISDIR(expected.st_mode):
        raise OSError("readiness-state-root-unavailable")
    expected_identity = (expected.st_dev, expected.st_ino)
    fd = os.open(state_root, _DIR_FLAGS)
    try:
        if (os.fstat(fd).st_dev, os.fstat(fd).st_ino) != expected_identity:
            raise OSError("readiness-state-root-replaced")
        for child in children:
            try:
                next_fd = os.open(child, _DIR_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                try:
                    os.mkdir(child, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                next_fd = os.open(child, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        current = os.stat(state_root, follow_symlinks=False)
        if (current.st_dev, current.st_ino) != expected_identity:
            raise OSError("readiness-state-root-replaced")
        result = fd
        fd = -1
        return result
    finally:
        if fd >= 0:
            os.close(fd)


def publish_runner_incarnation(root, pid, pid_start, incarnation):
    path = Path(root) / "readiness-v1" / "runner.json"
    _atomic_json(path, {"pid": int(pid), "pid_start": str(pid_start),
                        "incarnation": str(incarnation)})


def _runner_incarnation_current(root, producer):
    marker = _read_json(Path(root) / "readiness-v1" / "runner.json")
    return bool(marker and marker.get("pid") == producer.get("pid")
                and marker.get("pid_start") == producer.get("pid_start")
                and marker.get("incarnation") == producer.get("incarnation"))


def _runner_wake_path(root, *, create=False):
    directory = Path(root)
    try:
        info = os.stat(directory, follow_symlinks=False)
    except OSError as exc:
        raise OSError("readiness-runner-root-unavailable") from exc
    if not stat.S_ISDIR(info.st_mode):
        raise OSError("readiness-runner-root-invalid")
    root_fd = os.open(directory, _DIR_FLAGS)
    path = directory / RUNNER_WAKE_NAME
    try:
        try:
            os.stat(RUNNER_WAKE_NAME, dir_fd=root_fd, follow_symlinks=False)
        except FileNotFoundError:
            if not create:
                raise
            try:
                os.mkfifo(RUNNER_WAKE_NAME, 0o600, dir_fd=root_fd)
            except FileExistsError:
                pass
        info = os.stat(RUNNER_WAKE_NAME, dir_fd=root_fd, follow_symlinks=False)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISFIFO(info.st_mode):
            raise OSError("readiness-runner-wake-invalid")
        return path
    finally:
        os.close(root_fd)


def open_runner_wake(root):
    """Open the existing runner's nonblocking event input under its state root."""
    path = _runner_wake_path(root, create=True)
    return os.open(path, os.O_RDWR | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
                   | getattr(os, "O_NOFOLLOW", 0))


def wake_runner(root):
    """Wake a live existing runner after publishing a new duty, a read demand or a watch result.

    Only the runner makes the pipe: without one there is nobody to wake, and a
    producer leaves nothing behind and never waits."""
    try:
        path = _runner_wake_path(root)
        fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
                     | getattr(os, "O_NOFOLLOW", 0))
    except (OSError, TypeError, ValueError):
        return False
    try:
        return os.write(fd, b"\0") == 1
    except OSError:
        return False
    finally:
        os.close(fd)


def consumer_is_current(identity):
    consumer = identity.get("consumer") if isinstance(identity, dict) else None
    if not isinstance(consumer, dict):
        return False
    try:
        pid = int(consumer.get("pid"))
        expected = str(consumer.get("pid_start") or "")
        if pid <= 0 or not expected:
            return False
        from dispatch_contract import process_start_ticks
        return str(process_start_ticks(pid) or "") == expected
    except (ImportError, OSError, TypeError, ValueError):
        return False


def make_projection(identity, result, *, producer_pid, producer_start, incarnation,
                    generation=None, now=None):
    """Keep only the small result needed by a caller; never persist full rows."""
    state = str(result.get("state", "unknown")) if isinstance(result, dict) else "unknown"
    reason = result.get("reason", "") if isinstance(result, dict) else "invalid-classification"
    children = result.get("children", ()) if isinstance(result, dict) else ()
    projected_children = []
    if isinstance(children, (list, tuple)):
        for child in children[:16]:
            if isinstance(child, dict):
                projected_children.append({key: child[key] for key in _CHILD_FIELDS
                                           if key in child and isinstance(child[key], (str, int, bool))})
    value = {
        "schema_version": SCHEMA_VERSION,
        "identity": identity,
        "producer": {"pid": int(producer_pid), "pid_start": str(producer_start),
                     "incarnation": str(incarnation)},
        "observed_at": time.time() if now is None else float(now),
        "generation": generation,
        "result": {"state": state, "reason": reason if isinstance(reason, str) else "",
                   "children": projected_children},
    }
    if len(json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")) > 65536:
        value["result"] = {"state": "unknown", "reason": "readiness-projection-too-large",
                           "children": []}
    return value


def projection_is_current(value, identity, *, now=None, max_age=MAX_AGE_SECONDS):
    """Reject stale or unverifiable producer results as unknown, never ready."""
    if not isinstance(value, dict) or value.get("schema_version") != SCHEMA_VERSION:
        return False
    if value.get("identity") != identity or not consumer_is_current(identity):
        return False
    producer = value.get("producer")
    if not isinstance(producer, dict):
        return False
    jobs_root = Path(identity.get("jobs", "")).parent
    obligations = jobs_root / "peer-steward" / "obligations"
    if not _runner_incarnation_current(obligations, producer):
        return False
    try:
        pid = int(producer.get("pid"))
        expected = str(producer.get("pid_start") or "")
        if pid <= 0 or not expected or not producer.get("incarnation"):
            return False
        from dispatch_contract import process_start_ticks
        if str(process_start_ticks(pid) or "") != expected:
            return False
        stamp = float(value.get("observed_at"))
    except (ImportError, OSError, TypeError, ValueError):
        return False
    current = time.time() if now is None else float(now)
    age = current - stamp
    if age < -60 or age > max_age:
        return False
    result = value.get("result")
    return isinstance(result, dict) and result.get("state") in {
        "ready", "pending", "terminal", "contract-error", "unknown"
    }


def current_result(duty, identity, *, now=None, max_age=MAX_AGE_SECONDS):
    """Return a validated tiny result or ``None`` when the runner must reobserve."""
    if not isinstance(duty, dict):
        return None
    intent = duty.get("intent")
    if not isinstance(intent, dict) or intent.get("kind") != DUTY_KIND:
        return None
    if duty.get("id") != duty_id(identity) or intent.get("identity") != identity:
        return None
    observation = duty.get("observation")
    value = observation.get("shared_readiness") if isinstance(observation, dict) else None
    if not projection_is_current(value, identity, now=now, max_age=max_age):
        return None
    return value["result"]
