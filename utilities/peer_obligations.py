#!/usr/bin/env python3
"""Durable task-scoped peer follow-through and shared pane readiness inputs."""

from __future__ import annotations

import contextlib
from contextlib import contextmanager
import copy
from datetime import datetime
import fcntl
from functools import cache
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import signal
import stat
import subprocess
import sys
import tempfile
import time
from typing import Iterable

try:  # ends a detached child with the test that started it; no-op outside tests
    from detached_lifetime import bind as end_with_test
except ImportError:  # a partial tree without it (e.g. a fixture release): no record
    def end_with_test(child):
        return child
from dispatch_attempt_policy import (
    PaneObservation,
    RegisteredWorkObservation,
    RetireWorkBlocker,
    completion_readiness,
    decide_attempt,
    terminal_conflict_pending,
)

SCHEMA_VERSION = 1
RUNNER_LOCK_NAME = "runner-current.lock"
# The producer that spawns `__ensure-obligations` observed this state root; the
# detached writer must not recreate it if it disappeared before the child ran.
STATE_ROOT_IDENTITY_ENV = "AGENT_PEER_STATE_ROOT_IDENTITY"
_RUNNER_CONTROL_SCHEMA = 1
_SAFE_ID = re.compile(r"[A-Za-z0-9._-]{1,160}\Z")
_MAX_RECORD_BYTES = 128 * 1024
_PENDING_STATES = frozenset({"pending", "unknown", "delivery-pending", "cleanup-pending"})
_DUTY_KINDS = frozenset({"watch", "message", "retire", "registered-batch", "session-notice", "run-notice",
                         "readiness-observation", "steward-check"})
_RUNNERS: list[subprocess.Popen] = []
_DISTRIBUTION_MODULES = {}
_MESSAGE_RECEIVER_PROVENANCE = "validated-peer-ref-receiver-v1"
_LEGACY_PENDING_RECEIPT_PROVENANCE = "validated-legacy-pending-receipt-v1"
_OBLIGATION_RETENTION_NS = 14 * 86400 * 1_000_000_000
_READINESS_RETENTION_NS = 86400 * 1_000_000_000
# How long a duty nobody is left to take stays open, from its acceptance; then the runner
# closes it as not delivered. One of these reasons on a closed duty says this rule closed it.
_UNDELIVERABLE_NS = 30 * 86400 * 1_000_000_000
UNDELIVERABLE_REASONS = frozenset({
    "recipient-never-found",           # a message whose address never became a session
    "recipient-ended-with-successor",  # a message to an ended session that its successor did not take
    "successor-session-ended",         # a completion whose job's last confirmed holder ended too
    "recipient-conversation-gone",     # a message to a session no process holds and no file keeps
})
_RETENTION_DUE_NS = 300 * 1_000_000_000
# Stat-only re-checks a rebuild makes before it calls the record set settled.
_REBUILD_SETTLE_ROUNDS = 3
_DIRECTORY_FLAGS = (os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
                    | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
_ACTIVE_INDEX_FLOCK = fcntl.flock


def _message_watch_ids(refs):
    if not isinstance(refs, list) or any(not isinstance(ref, str) for ref in refs):
        return None
    return [ref[len("peer-watch:"):]
            for ref in refs if ref.startswith("peer-watch:")]


def _message_intent_matches_transfer(record, message):
    if not isinstance(message, dict):
        return False
    intent = record.get("intent") or {}
    observation = record.get("observation") or {}
    ref = intent.get("ref") or observation.get("transfer_ref") or observation.get("ref")
    if ref != message.get("ref"):
        return False
    original_ref = intent.get("delay_notice_for")
    if original_ref and not intent.get("ref"):
        body = intent.get("body")
        return (isinstance(original_ref, str)
                and re.fullmatch(r"[0-9a-f]{32}", original_ref) is not None
                and record.get("id") == "delay-" + original_ref
                and isinstance(body, str) and bool(body)
                and intent.get("body_digest") == hashlib.sha256(body.encode("utf-8")).hexdigest()
                and message.get("source_sha256") == hashlib.sha256(
                    body.rstrip("\n").encode("utf-8")).hexdigest()
                and message.get("refs") == ["delay-notice:" + original_ref, original_ref])
    return (intent.get("body_digest") == message.get("body_sha256")
            and intent.get("refs", []) == message.get("refs", [])
            and intent.get("producer_binding") == message.get("producer_binding"))


def _message_cancelled_for_recipient_end(record, message, recipient):
    """Match an ended-session cancellation to the same directly addressed session."""
    if (recipient is None or recipient.get("harness") not in {"claude", "opencode"}
            or not recipient.get("session_id") or record.get("state") != "cancelled"
            or record.get("delivery") != "failed" or record["intent"].get("handoff_acceptance")):
        return False
    observation = record.get("observation")
    if not isinstance(observation, dict):
        return False
    evidence = observation.get("terminal_evidence")
    original = record["intent"].get("to") or {}
    target = message.get("to") or {}
    return (observation.get("reason") == "recipient-session-ended"
            and not observation.get("receiver_receipt")
            and isinstance(evidence, dict) and evidence.get("kind") == "recipient-session-ended"
            and all(original.get(key) == target.get(key) == evidence.get(key) == recipient.get(key)
                    for key in ("harness", "session_id")))


def _with_current_message_watch_binding(message, binding, action, failure):
    refs = message.get("refs", []) if isinstance(message, dict) else None
    watch_ids = _message_watch_ids(refs)
    if watch_ids is None:
        return failure
    watches = binding.get("watches") if isinstance(binding, dict) else None
    if not watch_ids:
        return failure if isinstance(watches, list) and watches else action()
    if (not isinstance(watches, list)
            or [watch.get("watch_id") for watch in watches if isinstance(watch, dict)] != watch_ids):
        return failure
    try:
        import dispatch_seat_handover as handover
        guard = handover.watch_delivery_binding_lock(binding)
    except (ImportError, OSError, ValueError, RuntimeError):
        return failure
    with guard as current:
        if not current:
            return failure
        return action()


class ObligationError(ValueError):
    pass


def undeliverable_due(since) -> bool:
    """Whether what was made at ``since`` (``time.time()``) may close once nobody is left to take it."""
    return (type(since) in (int, float)
            and time.time_ns() - since * 1e9 >= _UNDELIVERABLE_NS)


def _code_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _distribution_module(root: Path):
    path = root / "tools" / "install" / "distribution.py"
    key = str(path.resolve(strict=True))
    module = _DISTRIBUTION_MODULES.get(key)
    if module is None:
        spec = importlib.util.spec_from_file_location("_peer_runner_distribution", key)
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _DISTRIBUTION_MODULES[key] = module
    return module


def _release_root(root: Path, releases: Path) -> Path | None:
    try:
        resolved = root.resolve(strict=True)
        releases = releases.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return None
    if root.is_symlink() or resolved.parent != releases or not resolved.is_dir():
        return None
    required = (
        "RELEASE_VERSION",
        "harness-manifest.json",
        "core/CORE.md",
        "utilities/peer_obligations.py",
        "utilities/peer-steward.py",
    )
    return resolved if all((resolved / relative).is_file() for relative in required) else None


def _service_layout(root: Path):
    """Resolve the exact installer current pointer for a managed release root."""
    try:
        root = root.resolve(strict=True)
        distribution = _distribution_module(root)
        if distribution is None:
            return None
        data_root = Path(distribution.data_root()).expanduser()
        pointer = Path(distribution.current_path()).expanduser()
        if not data_root.is_absolute() or not pointer.is_absolute():
            return None
        data_root = Path(os.path.abspath(os.fspath(data_root)))
        pointer = Path(os.path.abspath(os.fspath(pointer)))
        releases = data_root / "releases"
        if pointer != data_root / "current" or releases.is_symlink():
            return None
        releases_real = releases.resolve(strict=True)
        if root.parent != releases_real or _release_root(root, releases_real) is None:
            return None
        return root, data_root, releases_real, pointer
    except (OSError, RuntimeError, ValueError, AttributeError):
        return None


def _service_environment_matches(root: Path, environ=None) -> bool:
    environ = os.environ if environ is None else environ
    layout = None
    for name in ("AGENT_HOME", "CLAUDE_HOME"):
        raw = environ.get(name)
        if not raw:
            continue
        try:
            if Path(raw).expanduser().resolve(strict=True) == root:
                continue
            # The installer's own `current` pointer names this install whichever
            # release it points at now. Resolving it after an install names the
            # new release, which made a helper started under it refuse to follow.
            if layout is None:
                layout = _service_layout(root) or ()
            if not layout or Path(os.path.abspath(os.path.expanduser(raw))) != layout[3]:
                return False
        except (OSError, RuntimeError, ValueError):
            return False
    return True


def validate_service_binding(service_current: str | Path | None, *, root=None) -> str | None:
    """Keep only this code root's lexical managed-current binding; never infer it."""
    if not service_current:
        return None
    try:
        code_root = Path(root).resolve(strict=True) if root is not None else _code_root()
        layout = _service_layout(code_root)
        if layout is None or not _service_environment_matches(code_root):
            return None
        raw = Path(service_current).expanduser()
        if not raw.is_absolute() or Path(os.path.abspath(os.fspath(raw))) != layout[3]:
            return None
        return str(layout[3])
    except (OSError, RuntimeError, ValueError, TypeError):
        return None


def managed_service_binding(source_root: str | Path | None) -> str | None:
    """Issue an internal lifecycle binding only for this packaged managed root."""
    if source_root is None:
        return None
    try:
        source = Path(source_root).expanduser().resolve(strict=True)
        if source != _code_root() or not _service_environment_matches(source):
            return None
        layout = _service_layout(source)
        return str(layout[3]) if layout is not None else None
    except (OSError, RuntimeError, ValueError, TypeError):
        return None


def installed_release(root=None) -> Path | None:
    """The managed release the installer's `current` pointer names for root's install.

    Read-only: the answer does not depend on this process's environment, so a
    caller started from an older release can still ask which release is installed.
    """
    try:
        code_root = Path(root).resolve(strict=True) if root is not None else _code_root()
        layout = _service_layout(code_root)
        if layout is None or not layout[3].is_symlink():
            return None
        return _release_root(layout[3].resolve(strict=True), layout[2])
    except (OSError, RuntimeError, ValueError, TypeError):
        return None


def active_service_root(service_current: str | Path | None, *, root=None) -> Path | None:
    """Resolve a validated binding's active release without comparing versions."""
    try:
        code_root = Path(root).resolve(strict=True) if root is not None else _code_root()
        if validate_service_binding(service_current, root=code_root) is None:
            return None
        return installed_release(code_root)
    except (OSError, RuntimeError, ValueError, TypeError):
        return None


def release_successor_binding(root=None) -> str | None:
    """The lifecycle binding to hand over with, when a newer install replaced this process's release.

    None for checkouts, other installs, a mismatched environment, an unresolved
    pointer, and for a process already running the installed release.
    """
    try:
        code_root = Path(root).resolve(strict=True) if root is not None else _code_root()
        binding = managed_service_binding(code_root)
        if binding is None:
            return None
        active = active_service_root(binding, root=code_root)
        return binding if active is not None and active != code_root else None
    except (OSError, RuntimeError, ValueError, TypeError):
        return None


def _service_exec_environment(source_root: Path, target_root: Path, environ=None) -> dict:
    child_env = dict(os.environ if environ is None else environ)
    source_root = source_root.resolve(strict=True)
    target_root = target_root.resolve(strict=True)
    layout = _service_layout(source_root)
    releases_root = layout[2] if layout is not None else None
    child_env["AGENT_HOME"] = str(target_root)
    if child_env.get("CLAUDE_HOME"):
        try:
            if Path(child_env["CLAUDE_HOME"]).expanduser().resolve(strict=True) == source_root:
                child_env["CLAUDE_HOME"] = str(target_root)
        except (OSError, RuntimeError, ValueError):
            pass
    pythonpath = child_env.get("PYTHONPATH")
    if pythonpath is not None:
        rewritten = []
        for entry in pythonpath.split(os.pathsep):
            if not entry:
                rewritten.append(entry)
                continue
            try:
                resolved = Path(entry).expanduser().resolve(strict=False)
            except (OSError, RuntimeError, ValueError):
                rewritten.append(entry)
                continue
            try:
                relative = resolved.relative_to(source_root)
            except ValueError:
                if releases_root is None:
                    rewritten.append(entry)
                    continue
                try:
                    relative_release = resolved.relative_to(releases_root)
                    if not relative_release.parts:
                        raise ValueError("not a release code path")
                    relative = Path(*relative_release.parts[1:]) if len(relative_release.parts) > 1 else Path()
                except (OSError, RuntimeError, ValueError):
                    rewritten.append(entry)
                else:
                    rewritten.append(str(target_root / relative))
            else:
                rewritten.append(str(target_root / relative))
        child_env["PYTHONPATH"] = os.pathsep.join(rewritten)
    return child_env


def _worker_built_home(path) -> bool:
    """Whether ``path`` is a home the worker home builder made (it leaves its manifest)."""
    try:
        return (Path(path).expanduser() / "worker-home.json").is_file()
    except (OSError, RuntimeError, ValueError, TypeError):
        return False


def _same_directory(left, right) -> bool:
    try:
        return (Path(left).expanduser().resolve(strict=False)
                == Path(right).expanduser().resolve(strict=False))
    except (OSError, RuntimeError, ValueError, TypeError):
        return False


_WORKER_IDENTITY_VARIABLES = (
    "AGENT_SESSION_ROLE", "AGENT_DISPATCH_CHILD", "AGENT_DISPATCH_DEPTH",
    "CLAUDE_CODE_SESSION_ID", "CLAUDE_PID", "CLAUDE_SECURESTORAGE_CONFIG_DIR",
    "AGENT_CODEX_MANAGED_CONTROL_SOCKET")


def _original_home(path, pinned=None):
    """The user's own home behind a worker-built ``path``, or None when unknown.

    Each worker home's manifest records the home it replaced
    (``model_config_home``; Codex homes also ``codex_config_home``), so a home
    built under another worker's home still leads back to the user's. A home
    built before the manifest carried it falls back to the pinned value the
    worker was started with.
    """
    current = path
    for _hop in range(8):
        if not _worker_built_home(current):
            # A pinned home that no longer exists is no home: the default applies.
            return str(current) if Path(current).expanduser().is_dir() else None
        try:
            manifest = json.loads((Path(current).expanduser() / "worker-home.json")
                                  .read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            manifest = None
        step = None
        if isinstance(manifest, dict):
            step = manifest.get("model_config_home") or manifest.get("codex_config_home")
        if not isinstance(step, str) or not step:
            return (pinned if pinned and not _worker_built_home(pinned)
                    and Path(pinned).expanduser().is_dir() else None)
        current = step
    return None


def _user_service_environment(environ):
    """The shared runner's environment: the user's own harness homes, whoever started it.

    The runner is one service of this user, so it reads the same native records
    no matter which session's hook starts it. A registered worker masks its own
    harness home (Claude ``CLAUDE_CONFIG_DIR``, Codex ``CODEX_HOME``) with a
    private home, marks it with ``HEARTING_WORKER_HOME`` and pins the home it
    replaced in ``HEARTING_MODEL_CONFIG_HOME``. A runner inheriting that mask
    would look for the user's sessions in the worker's private home and find
    none. Here every worker-built value goes back to the user's home it
    replaced (followed through nested workers and mixed harnesses by each home's
    manifest), or to the native default when that is the default; a home the
    user chose is kept. The worker markers and the identity variables that make
    the runner look like a worker (role, dispatch, the harness session ids and
    the managed control socket) stay with the worker; any other environment is
    returned unchanged (``None`` keeps meaning "inherit this process's
    environment").
    """
    source = os.environ if environ is None else environ
    worker_home = source.get("HEARTING_WORKER_HOME")
    if not worker_home:
        return environ
    child_env = dict(source)
    child_env.pop("HEARTING_WORKER_HOME", None)
    pinned = child_env.pop("HEARTING_MODEL_CONFIG_HOME", None)
    for key in _WORKER_IDENTITY_VARIABLES:
        child_env.pop(key, None)
    for key in tuple(child_env):
        if key.startswith("OPENCODE_DISPATCH"):
            child_env.pop(key)
    home = Path(child_env.get("HOME") or Path.home()).expanduser()
    for name, default in (("CLAUDE_CONFIG_DIR", home / ".claude"),
                          ("CODEX_HOME", home / ".codex")):
        value = child_env.get(name)
        own_mask = bool(value) and _same_directory(value, worker_home)
        if not value or not (own_mask or _worker_built_home(value)):
            continue
        restored = _original_home(value, pinned if own_mask else None)
        if restored and not _same_directory(restored, default):
            child_env[name] = restored
        else:
            child_env.pop(name, None)
    return child_env


def service_script(relative_script: str | Path, service_current: str | Path | None = None,
                   *, root=None, environ=None):
    """Resolve a service script only through an explicitly validated binding.

    Fixed callers receive a script beneath their current code root. Lifecycle
    callers may pass the verified managed-current binding to select the active
    release and rebuild its service environment.
    """
    code_root = Path(root).resolve(strict=True) if root is not None else _code_root().resolve(strict=True)
    relative = Path(relative_script)
    if relative.is_absolute():
        relative = relative.resolve(strict=True).relative_to(code_root)
    if not relative.parts or ".." in relative.parts:
        raise ValueError("service-script-path-invalid")
    binding = validate_service_binding(service_current, root=code_root)
    target_root = active_service_root(binding, root=code_root) if binding else None
    target_root = target_root or code_root
    script = target_root / relative
    if not script.is_file():
        raise FileNotFoundError(script)
    environment = (_service_exec_environment(code_root, target_root, environ=environ)
                   if binding and target_root != code_root else None)
    return script, environment, binding


def _proc_start_identity(pid: int):
    if sys.platform == "darwin":
        import process_row
        try:
            found = process_row.observed(int(pid))[1]
        except (ValueError, TypeError):
            return None
        return None if found is None or found["state"] == "Z" else found["start"]
    try:
        raw = Path(f"/proc/{int(pid)}/stat").read_text(encoding="ascii")
        fields = raw[raw.rfind(")") + 2:].split()
        if not fields or fields[0] in {"Z", "X"}:
            return None
        return fields[19]
    except (OSError, ValueError, TypeError, IndexError):
        return None


def _process_holds_flock(pid: int, lock_path: Path, fd_number: str) -> bool:
    """Require the exact duty lock to be attached to this process's open fd."""
    try:
        info = lock_path.stat()
        device = f"{os.major(info.st_dev):02x}:{os.minor(info.st_dev):02x}"
        inode = str(info.st_ino)
        fdinfo = Path(f"/proc/{pid}/fdinfo/{fd_number}").read_text(encoding="ascii")
        for line in fdinfo.splitlines():
            fields = line.split()
            if (len(fields) >= 7 and fields[0] == "lock:" and fields[2] == "FLOCK"
                    and fields[6] == device + ":" + inode):
                return True
    except (OSError, ValueError, TypeError):
        return False
    return False


def _find_held_lock_fd(pid: int, lock_path: Path) -> str | None:
    """Return the only fd of ``pid`` that holds ``lock_path``'s flock, else None."""
    try:
        info = lock_path.stat()
        held = []
        for entry in os.listdir(f"/proc/{pid}/fd"):
            if not entry.isdecimal():
                continue
            try:
                observed = os.stat(f"/proc/{pid}/fd/{entry}")
            except OSError:
                continue
            if ((observed.st_dev, observed.st_ino) == (info.st_dev, info.st_ino)
                    and _process_holds_flock(pid, lock_path, entry)):
                held.append(entry)
    except (OSError, ValueError, TypeError):
        return None
    return held[0] if len(held) == 1 else None


def replace_managed_observer(pid: int, pid_start: str | None, lock_path: str | Path,
                             relative_script: str | Path, required_arguments: Iterable[str],
                             service_current: str | Path, *, lock_fd_option: str,
                             root=None, timeout: float = 2.0,
                             exact_arguments: bool = False,
                             argument_variants: Iterable[Iterable[str]] = (),
                             service_current_option: str = "--service-current",
                             replace_checkout: bool = False, process_check=None):
    """Stop one exact old observer after proving its same-install duty lock.

    Returns ``current`` for an already-current observer, ``replaced`` after
    that exact process exits, and ``False`` when any part of the proof is
    unavailable. No duty data is changed here. A caller may set
    ``replace_checkout`` to also replace an observer that runs from a
    development checkout (never reported current); otherwise such a process
    is left alone.
    """
    if pid_start is not None and (
            not isinstance(pid_start, str) or not pid_start.isdecimal()):
        return False
    if (isinstance(pid, bool) or not isinstance(pid, (int, str))
            or (isinstance(pid, str) and not pid.isdecimal())):
        return False
    try:
        code_root = Path(root).resolve(strict=True) if root is not None else _code_root().resolve(strict=True)
        from dispatch_contract import pidfd_open
        if not callable(getattr(signal, "pidfd_send_signal", None)):
            return False
        pid = int(pid)
        if pid <= 1:
            return False
        expected_start = pid_start
        lock = Path(lock_path).resolve(strict=True)
        relative = Path(relative_script)
        expected_args = list(map(str, required_arguments))
        expected_variants = [expected_args]
        if exact_arguments:
            expected_variants.extend(list(map(str, variant)) for variant in argument_variants)
        pidfd = pidfd_open(pid)
        try:
            def inspect():
                nonlocal expected_start
                # Resolve the managed target for every inspection. Activation
                # may change the current release between the initial check and
                # the pidfd signal boundary.
                binding = validate_service_binding(service_current, root=code_root)
                target_root = active_service_root(binding, root=code_root) if binding else None
                if target_root is None:
                    return None
                observed_start = _proc_start_identity(pid)
                if not observed_start:
                    return None
                if expected_start is None:
                    # PID-only historical rows may bind only to the process
                    # behind this newly opened pidfd. Subsequent inspections
                    # must retain that exact birth identity.
                    expected_start = observed_start
                elif observed_start != expected_start:
                    return None
                namespace = os.stat(f"/proc/{pid}/ns/pid").st_ino
                if namespace != os.stat("/proc/self/ns/pid").st_ino:
                    return None
                proc = Path("/proc") / str(pid)
                if proc.stat().st_uid != os.getuid():
                    return None
                argv = proc.joinpath("cmdline").read_bytes().decode().rstrip("\0").split("\0")
                if len(argv) < 3:
                    return None
                script = Path(argv[1]).resolve(strict=True)
                source_root = script.parent.parent
                target_layout = _service_layout(code_root)
                if script != source_root / relative or target_layout is None:
                    return None
                dev_checkout = False
                if _release_root(source_root, target_layout[2]) is None:
                    # A development checkout is never a managed release; it is
                    # only ever replaced (legacy), never accepted as current.
                    # Another install's release stays foreign.
                    if (not replace_checkout
                            or source_root.parent == target_layout[2]
                            or (source_root / "RELEASE_VERSION").exists()
                            or not all((source_root / marker).is_file() for marker in (
                                "utilities/peer_obligations.py", "core/CORE.md"))):
                        return None
                    dev_checkout = True
                    source_layout = target_layout
                else:
                    source_layout = _service_layout(source_root)
                if (source_layout is None
                        or source_layout[1] != target_layout[1]
                        or source_layout[2] != target_layout[2]
                        or source_layout[3] != target_layout[3]):
                    return None
                lock_fd_number = None
                if exact_arguments:
                    duty_arguments = []
                    control_values = {}
                    control_options = {lock_fd_option, service_current_option}
                    index = 2
                    while index < len(argv):
                        option = argv[index]
                        if option in control_options:
                            if option in control_values or index + 1 >= len(argv):
                                return None
                            value = argv[index + 1]
                            if not value or value.startswith("--"):
                                return None
                            control_values[option] = value
                            index += 2
                            continue
                        duty_arguments.append(option)
                        index += 1
                    if duty_arguments not in expected_variants:
                        return None
                    lock_fd_number = control_values.get(lock_fd_option)
                    if lock_fd_number is None:
                        # Early observers open their own lease and never
                        # advertised its descriptor; find the single fd that
                        # holds this exact duty lock.
                        lock_fd_number = _find_held_lock_fd(pid, lock)
                    if lock_fd_number is None or not lock_fd_number.isdecimal():
                        return None
                    observed_binding = control_values.get(service_current_option)
                    if observed_binding is not None and (
                            validate_service_binding(observed_binding, root=code_root) != binding):
                        return None
                elif not any(argv[i:i + len(expected_args)] == expected_args
                             for i in range(2, len(argv) - len(expected_args) + 1)):
                    return None
                try:
                    env = {}
                    for item in proc.joinpath("environ").read_bytes().split(b"\0"):
                        if b"=" in item:
                            key, value = item.split(b"=", 1)
                            env[key.decode()] = value.decode(errors="replace")
                    # The launcher can inherit a different release path from
                    # the script's source root. Accept that provenance only
                    # when it resolves to this same managed installation.
                    for name in ("AGENT_HOME", "CLAUDE_HOME"):
                        if name not in env:
                            continue
                        raw = env.get(name)
                        if not raw:
                            return None
                        env_root = Path(raw).expanduser().resolve(strict=True)
                        if dev_checkout and env_root == source_root:
                            continue
                        env_layout = _service_layout(env_root)
                        if env_layout is None or env_layout[1:] != source_layout[1:]:
                            return None
                    # A checkout run (often under a fixture HOME) is bound to
                    # this install only by the exact duty lease it holds,
                    # which is proven below; its own data root is not.
                    if dev_checkout:
                        observed_data_root = None
                    elif "HARNESS_DATA_ROOT" in env:
                        raw = env["HARNESS_DATA_ROOT"]
                        if not raw:
                            return None
                        observed_data_root = Path(raw).expanduser()
                    elif "XDG_DATA_HOME" in env:
                        raw = env["XDG_DATA_HOME"]
                        if not raw:
                            return None
                        observed_data_root = Path(raw).expanduser() / "hearting"
                    else:
                        home = env.get("HOME")
                        if not home:
                            return None
                        observed_data_root = (
                            Path(home).expanduser() / ".local" / "share" / "hearting")
                    if observed_data_root is not None and (
                            not observed_data_root.is_absolute()
                            or Path(os.path.abspath(os.fspath(observed_data_root)))
                            != source_layout[1]):
                        return None
                except (OSError, RuntimeError, ValueError):
                    return None
                try:
                    if lock_fd_number is None:
                        fd_index = argv.index(lock_fd_option)
                        lock_fd_number = argv[fd_index + 1]
                    held_path = Path(os.path.realpath(proc / "fd" / lock_fd_number))
                except (ValueError, IndexError, OSError):
                    return None
                if held_path != lock or not _process_holds_flock(pid, lock, lock_fd_number):
                    return None
                if process_check is not None and not process_check(pid):
                    return None
                if source_root == target_root and not dev_checkout:
                    return ("current", None)
                return ("legacy", None)

            status = inspect()
            if status is None:
                return False
            if status[0] == "current":
                return "current"
            # Recheck all evidence immediately before signaling the pidfd-bound
            # process. A stale PID or changed duty lock cannot authorize this.
            status = inspect()
            if status is None:
                return False
            if status[0] == "current":
                return "current"
            signal.pidfd_send_signal(pidfd, signal.SIGTERM)
            deadline = time.monotonic() + max(0.0, timeout)
            while time.monotonic() < deadline:
                if _proc_start_identity(pid) != expected_start:
                    return "replaced"
                time.sleep(0.02)
            return False
        finally:
            os.close(pidfd)
    except (OSError, RuntimeError, ValueError, TypeError, IndexError):
        return False


def _exec_in_release(source_root: Path, target_root: Path, argv, *, keep_fds=(),
                     before_exec=None) -> bool:
    """Replace this process with ``argv`` on another release of the same install.

    PID, start time, session and the listed descriptors stay; the environment
    is rebuilt for the target release, and a working directory inside the old
    release moves to the same place in the new one so nothing keeps naming the
    old tree. Preparation and the exec itself fail the same way: whatever was
    changed is restored and the caller keeps running its own code.

    ``before_exec`` runs once, after the target environment is prepared and
    before the descriptors and working directory are handed over. Nothing it
    retires is retired for a handoff that failed earlier; when the exec then
    fails the caller restores what the callback retired.
    """
    restore = []
    previous_cwd = None
    try:
        child_env = _service_exec_environment(source_root, target_root)
        if before_exec is not None:
            before_exec()
        for fd in keep_fds:
            restore.append((fd, os.get_inheritable(fd)))
            os.set_inheritable(fd, True)
        try:
            relative_cwd = Path(os.getcwd()).resolve(strict=True).relative_to(source_root)
        except (OSError, ValueError):
            relative_cwd = None
        if relative_cwd is not None:
            previous_cwd = os.getcwd()
            moved_cwd = target_root / relative_cwd
            os.chdir(moved_cwd if moved_cwd.is_dir() else target_root)
        os.execve(sys.executable, [str(item) for item in argv], child_env)
    except OSError:
        for fd, inheritable in restore:
            with contextlib.suppress(OSError):
                os.set_inheritable(fd, inheritable)
        if previous_cwd is not None:
            with contextlib.suppress(OSError):
                os.chdir(previous_cwd)
        return False
    return True


def _rebase_release_argument(value: str, source_root: Path, target_root: Path) -> str:
    """Name the target release when an argument names the old code root itself.

    Only the root moves. A path beneath it can be state that stays where it is
    (a release-local `.dispatch/jobs.log`, a resume record), so it is passed on
    unchanged.
    """
    if value.startswith(os.sep) and os.path.abspath(value) == str(source_root):
        return str(target_root)
    return value


def follow_installed_release(script: str | Path, arguments: Iterable[str], *, root=None) -> bool:
    """Re-run this long-lived helper from the installed release, in place.

    A detached helper keeps the code of the release that started it. Its own
    loop calls this only where nothing is half done. When the installer's
    ``current`` pointer names another release of this same managed install,
    the process becomes the same script of that release with the same
    arguments (one naming the old code root names the new one; state paths,
    even beneath the old tree, stay). These arguments are therefore a contract
    between releases: a later release accepts what an earlier one passed. The PID,
    start time, session and standard streams stay, so every record that names
    this helper stays true and the new code observes its inputs again.

    The decision and the exec happen under the installer's shared lock, so a
    release whose install is still in flight, and may yet be rolled back, is
    never entered. Checkouts, other installs, a mismatched environment, and a
    release without this script keep their code. Returns False whenever this
    process keeps running; the caller simply continues.
    """
    try:
        from parent_next_directive import release_moved
        code_root = (Path(root).resolve(strict=True) if root is not None
                     else _code_root().resolve(strict=True))
        if not release_moved(code_root):
            return False
        relative = Path(script).resolve(strict=True).relative_to(code_root)
        distribution = _distribution_module(code_root)
        if distribution is None:
            return False
        # Nothing here waits: a lock path that is not the installer's regular
        # lock file (a FIFO would block a plain open) or a held lock means the
        # install cannot be judged now, so this helper keeps its own code.
        lock_fd = os.open(Path(distribution.state_root()) / "distribution.lock",
                          os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
                          | getattr(os, "O_CLOEXEC", 0))
        try:
            if not stat.S_ISREG(os.fstat(lock_fd).st_mode):
                return False
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            binding = release_successor_binding(code_root)
            target_root = active_service_root(binding, root=code_root) if binding else None
            if target_root is None or target_root == code_root:
                return False
            target = target_root / relative
            if target.is_symlink() or not target.is_file():
                return False
            argv = [sys.executable, str(target),
                    *(_rebase_release_argument(str(value), code_root, target_root)
                      for value in arguments)]
            return _exec_in_release(code_root, target_root, argv)
        finally:
            os.close(lock_fd)
    except (ImportError, OSError, RuntimeError, ValueError, TypeError, AttributeError):
        return False


def exec_service_runner(lock_fd: int, state_root: str | Path, service_current: str | Path,
                        *, herdr_session: str | None = None, before_exec=None) -> bool:
    """Replace this process with the same-install runner while retaining its flock.

    ``before_exec`` runs only after a replacement target is selected and the
    target's environment is prepared, just before the descriptors and working
    directory are handed over and the exec itself; when that then fails the
    caller restores what it retired. A pass that finds no replacement never
    calls it.
    """
    try:
        source_root = _code_root().resolve(strict=True)
        binding = validate_service_binding(service_current, root=source_root)
        if binding is None:
            return False
        target_root = active_service_root(binding, root=source_root)
        if target_root is None or target_root == source_root:
            return False
        runner = target_root / "utilities" / "peer-steward.py"
        argv = [sys.executable, str(runner)]
        if herdr_session:
            argv.extend(("--herdr-session", herdr_session))
        argv.extend(("__obligation-runner", "--lock-fd", str(lock_fd),
                     "--state-root", str(Path(state_root).resolve(strict=True)),
                     "--service-current", binding))
    except OSError:
        return False
    # Selection, strict root resolution and environment preparation are all
    # pre-exec work. Any OSError there is the same unsuccessful handoff as an
    # execve error: this process keeps its lock and retries on its next pass.
    return _exec_in_release(source_root, target_root, argv, keep_fds=(lock_fd,),
                            before_exec=before_exec)


def _runner_control_payload(service_current: str | Path, *, root=None) -> bytes | None:
    """Serialize only provenance freshly verified for this installed code root."""
    try:
        code_root = Path(root).resolve(strict=True) if root is not None else _code_root().resolve(strict=True)
        binding = validate_service_binding(service_current, root=code_root)
        layout = _service_layout(code_root)
        if binding is None or layout is None or binding != str(layout[3]):
            return None
        return json.dumps({"schema": _RUNNER_CONTROL_SCHEMA,
                           "install_data_root": str(layout[1]),
                           "service_current": binding},
                          sort_keys=True, separators=(",", ":")).encode("utf-8")
    except (OSError, RuntimeError, ValueError, TypeError):
        return None


def _remembered_service_binding(lock_fd: int, *, root=None) -> str | None:
    """Read a lock payload only while holding its lock; malformed data is fixed."""
    try:
        code_root = Path(root).resolve(strict=True) if root is not None else _code_root().resolve(strict=True)
        raw = os.pread(lock_fd, 4097, 0)
        if not raw or len(raw) > 4096:
            return None
        value = json.loads(raw.decode("utf-8"))
        if (not isinstance(value, dict) or set(value) !=
                {"schema", "install_data_root", "service_current"}
                or type(value.get("schema")) is not int
                or value["schema"] != _RUNNER_CONTROL_SCHEMA
                or not isinstance(value.get("install_data_root"), str)
                or not isinstance(value.get("service_current"), str)):
            return None
        layout = _service_layout(code_root)
        binding = validate_service_binding(value["service_current"], root=code_root)
        if (layout is None or binding is None
                or value["install_data_root"] != str(layout[1])
                or binding != str(layout[3])):
            return None
        return binding
    except (OSError, RuntimeError, ValueError, TypeError, UnicodeError):
        return None


def _write_runner_control(lock_fd: int, payload: bytes) -> None:
    """Update the existing locked inode; never replace the runner lock file."""
    os.ftruncate(lock_fd, 0)
    view = memoryview(payload)
    offset = 0
    while offset < len(view):
        offset += os.pwrite(lock_fd, view[offset:], offset)
    os.fsync(lock_fd)


def peer_state_root() -> Path:
    # Lazy import keeps the shared store independent of peer-message's CLI load. The module is
    # loaded once: a store built per waiting message loaded it again each time (48 ms, 12-24).
    return Path(_delivery_peer_module().peer_state_root()).resolve()


def state_root_identity(path: str | Path) -> tuple[int, int] | None:
    """``(device, inode)`` of an existing directory, or ``None`` when absent."""
    try:
        info = os.stat(Path(path).expanduser(), follow_symlinks=False)
    except OSError:
        return None
    return (info.st_dev, info.st_ino) if stat.S_ISDIR(info.st_mode) else None


def state_root_identity_from_environ(environ=None) -> tuple[int, int] | None:
    """Read the identity a producer observed, tolerating absent/foreign values."""
    value = (os.environ if environ is None else environ).get(STATE_ROOT_IDENTITY_ENV)
    if not isinstance(value, str):
        return None
    try:
        device, inode = value.split(":", 1)
        return (int(device), int(inode))
    except (TypeError, ValueError):
        return None


def obligations_root(root: str | Path | None = None) -> Path:
    base = Path(root).expanduser().resolve() if root is not None else peer_state_root()
    if base.is_symlink():
        raise ObligationError("peer-state-root-symlink")
    directory = base / "peer-steward" / "obligations"
    if directory.exists() and directory.is_symlink():
        raise ObligationError("peer-obligations-root-symlink")
    return directory


def closed_as_undeliverable(duty) -> bool:
    """Whether the runner closed this duty because nobody was left to take what it carries.

    A message's duty then stays open (``cleanup-pending``) until its sender has been told."""
    observation = (duty or {}).get("observation")
    reason = observation.get("reason") if isinstance(observation, dict) else None
    return isinstance(reason, str) and reason in UNDELIVERABLE_REASONS


def closed_undeliverable(ref: str, state_root: str | Path) -> dict | None:
    """The duty of a message closed as undeliverable, else None. One read; a damaged record closed nothing."""
    try:
        duty = _read_record(obligations_root(state_root) / (_safe_id("message-" + ref) + ".json"))
    except (OSError, ValueError):
        return None
    return duty if closed_as_undeliverable(duty) else None


RUNNER_DUTY_DIRECTORY = "runner-duties"


def runner_duty_state_path(root: str | Path, name: str) -> Path:
    """One runner maintenance cursor/due record under the peer state root."""
    return (Path(root).expanduser() / "peer-steward" / RUNNER_DUTY_DIRECTORY
            / (_safe_id(name) + ".json"))


def read_runner_duty_state(root: str | Path, name: str) -> dict:
    """The recorded cursor/due state, or ``{}`` when absent or unreadable."""
    try:
        raw = runner_duty_state_path(root, name).read_text(encoding="utf-8")
        value = json.loads(raw)
    except (OSError, ValueError, UnicodeError, ObligationError):
        return {}
    return value if isinstance(value, dict) else {}


def write_runner_duty_state(root: str | Path, name: str, payload: dict, *,
                            expected_root_identity=None) -> None:
    """Atomically record one runner duty's cursor/due state."""
    if not isinstance(payload, dict):
        raise ObligationError("runner-duty-state-invalid")
    path = runner_duty_state_path(root, name)
    # A duty record may never resurrect a state root that its runner lost; the
    # caller's next lock check owns stopping. A recorded identity also refuses
    # a root that was removed and recreated at the same path.
    if not Path(root).expanduser().is_dir() or not path.parent.parent.is_dir():
        raise ObligationError("runner-duty-state-root-missing")
    if expected_root_identity is not None:
        actual = state_root_identity(root)
        try:
            expected = (int(expected_root_identity[0]), int(expected_root_identity[1]))
        except (TypeError, ValueError, IndexError):
            raise ObligationError("runner-duty-state-identity-invalid") from None
        if actual != expected:
            raise ObligationError("runner-duty-state-root-replaced")
    path.parent.mkdir(mode=0o700, exist_ok=True)
    data = (json.dumps(payload, ensure_ascii=False, sort_keys=True,
                       separators=(",", ":")) + "\n").encode("utf-8")
    temporary = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                 | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise


def runner_duty_due(state: dict, due_seconds: float, *, now: float | None = None) -> bool:
    """Whether a duty has not run within ``due_seconds`` (missing state is due)."""
    last = state.get("last_pass_ns") if isinstance(state, dict) else None
    if not isinstance(last, int) or isinstance(last, bool) or last <= 0:
        return True
    try:
        due_ns = max(0.0, float(due_seconds)) * 1_000_000_000
    except (TypeError, ValueError):
        due_ns = 0.0
    now_ns = int((time.time() if now is None else float(now)) * 1_000_000_000)
    return now_ns - last >= due_ns


def request_obligation_recovery(*, lifecycle_root: str | Path | None = None) -> bool:
    """Start the common recovery entry detached with its caller environment.

    The caller records the state root it observed. A child that starts after
    that root disappeared therefore stops instead of creating it again (the
    fixture-lifetime rule); a fresh install with no root yet passes no identity
    and keeps the explicit lifecycle creation path.
    """
    root = Path(lifecycle_root).expanduser().resolve(strict=False) if lifecycle_root is not None else _code_root()
    script = root / "utilities" / "peer-steward.py"
    command = [sys.executable, str(script), "__ensure-obligations"]
    if lifecycle_root is not None:
        command.extend(["--lifecycle-root", str(root)])
    child_env = os.environ.copy()
    try:
        identity = state_root_identity(peer_state_root())
    except (ObligationError, OSError):
        identity = None
    if identity is None:
        child_env.pop(STATE_ROOT_IDENTITY_ENV, None)
    else:
        child_env[STATE_ROOT_IDENTITY_ENV] = f"{identity[0]}:{identity[1]}"
    try:
        end_with_test(subprocess.Popen(
            command,
            cwd=str(root),
            env=child_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            start_new_session=True,
        ))
        return True
    except (OSError, subprocess.SubprocessError):
        return False


_UNCACHED = object()


_MEMORY_RELEASED_AT = [0.0]
_LIBC_TRIM = []


def release_freed_memory(*, min_interval=5.0):
    """Hand heap pages freed by large one-pass reads back to the system.

    A runner pass reads whole spec trees and ledgers and drops them; glibc keeps
    the freed heap mapped, so the long-lived runner otherwise stays at its peak
    size. Rate limited; a no-op where ``malloc_trim`` is unavailable.
    """
    now = time.monotonic()
    if now - _MEMORY_RELEASED_AT[0] < min_interval:
        return
    _MEMORY_RELEASED_AT[0] = now
    if not _LIBC_TRIM:
        try:
            import ctypes
            _LIBC_TRIM.append(ctypes.CDLL("libc.so.6").malloc_trim)
        except (OSError, AttributeError, ImportError):
            _LIBC_TRIM.append(None)
    if _LIBC_TRIM[0] is not None:
        with contextlib.suppress(Exception):
            _LIBC_TRIM[0](0)


def _safe_id(value: str) -> str:
    if not isinstance(value, str) or not _SAFE_ID.fullmatch(value):
        raise ObligationError("peer-obligation-id-invalid")
    return value


def _proc_start_for_store(pid: int):
    return _proc_start_identity(pid)


def _pending_name_writer_gone(name: str) -> bool:
    """True when ``.pending-<pid>-<start>-<hex>`` names a writer that has ended.

    Same assumption as the content check in ``_active_names``: a pid whose
    start time no longer matches is gone. An ``unknown`` start or any other
    name shape is not judged, so the marker keeps counting as live.
    """
    parts = name[len(".pending-"):].split("-")
    if len(parts) != 3 or not parts[0].isdecimal() or not parts[1].isdecimal():
        return False
    return _proc_start_for_store(int(parts[0])) != parts[1]


def _read_record(path: Path) -> dict | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    try:
        with os.fdopen(fd, "rb") as handle:
            raw = handle.read(_MAX_RECORD_BYTES + 1)
        if len(raw) > _MAX_RECORD_BYTES:
            raise ObligationError("peer-obligation-record-oversized")
        value = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeError, ValueError, TypeError) as exc:
        if isinstance(exc, ObligationError):
            raise
        raise ObligationError("peer-obligation-record-invalid") from exc
    if (not isinstance(value, dict) or value.get("schema_version") != SCHEMA_VERSION
            or not isinstance(value.get("id"), str) or not isinstance(value.get("intent"), dict)):
        raise ObligationError("peer-obligation-record-invalid")
    return value


def _write_atomic(path: Path, value: dict, *, dir_fd: int | None = None) -> None:
    previous = _read_record(path)
    terminal = value.get("state") in {"complete", "cancelled"}
    if terminal:
        if previous and previous.get("state") in {"complete", "cancelled"}:
            value.setdefault("terminal_at", previous.get("terminal_at")
                             or previous.get("updated_at"))
        else:
            value.setdefault("terminal_at", time.time())
    else:
        value.pop("terminal_at", None)
    if dir_fd is None:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if path.parent.is_symlink() or path.is_symlink():
            raise ObligationError("peer-obligation-path-symlink")
        fd, temporary_name = tempfile.mkstemp(prefix=".obligation-", dir=path.parent)
        temporary = Path(temporary_name)
    else:
        if path.parent.name != "obligations":
            raise ObligationError("peer-obligation-path-invalid")
        temporary_name = ".obligation-%s.tmp" % secrets.token_hex(8)
        fd = os.open(temporary_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                     | getattr(os, "O_NOFOLLOW", 0), 0o600, dir_fd=dir_fd)
        temporary = None
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":")).encode("utf-8") + b"\n")
            handle.flush()
            os.fsync(handle.fileno())
        if dir_fd is None:
            os.replace(temporary, path)
            directory_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        else:
            os.replace(temporary_name, path.name,
                       src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            os.fsync(dir_fd)
    finally:
        if dir_fd is None:
            temporary.unlink(missing_ok=True)
        else:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temporary_name, dir_fd=dir_fd)


def _registered_delivery_matches(record, delivery_id, attempt, metadata, carrier):
    digest = metadata.get("delivery_receipt_digest")
    revision = metadata.get("delivery_row_revision")
    return (record.get("delivery_id") == delivery_id
            and record.get("recipient_kind") == carrier
            and attempt in record.get("attempt_ids", [])
            and (not digest or record.get("receipt_digest") == digest)
            and (not revision or (record.get("row_revisions") or {}).get(attempt) == revision))


def _registered_terminal_state(root, storage, delivery_id, attempt_id, metadata,
                               carrier):
    """Return the state of an exactly bound terminal delivery source, if present."""
    import dispatch_pending_delivery as pending
    root, storage = Path(root), str(storage or "")
    if not storage or not isinstance(delivery_id, str) or not delivery_id:
        return None
    expected_kind = metadata.get("delivery_recipient_kind")
    if expected_kind and expected_kind != carrier:
        return None
    try:
        exact = pending.read(root, storage, delivery_id)
        if exact is not None:
            if (exact.get("state") not in pending.TERMINAL_STATES
                    or not _registered_delivery_matches(
                        exact, delivery_id, attempt_id, metadata, carrier)):
                return None
            pending.received_ack_identity(exact, storage, delivery_id)
            return exact["state"]
        tombstone = pending.tombstone_path(
            pending.record_path(root, storage, delivery_id))
        value = json.loads(tombstone.read_text(encoding="utf-8"))
        expected_parent = metadata.get("parent_attempt_id")
        if (not isinstance(value, dict) or value.get("schema") != pending.PRUNE_TOMBSTONE_SCHEMA
                or value.get("delivery_id") != delivery_id
                or value.get("recipient_digest") != pending.recipient_digest(storage)
                or not isinstance(value.get("attempt_ids"), list)
                or attempt_id not in value["attempt_ids"]
                or (expected_parent and value.get("parent_attempt_id") != expected_parent)
                or value.get("terminal_state") not in {"acked", "rejected", "expired"}):
            return None
        return value["terminal_state"]
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        return None


def _registered_terminal_source(root, storage, delivery_id, attempt_id, metadata,
                                carrier):
    """Prove an exact terminal delivery before dedup creates a replacement duty."""
    return _registered_terminal_state(
        root, storage, delivery_id, attempt_id, metadata, carrier) is not None


def retain_registered_completion(jobs, attempt_id, session_id, carrier=None, *, holder=None,
                                 delivery_record=None, receiving_turn=None,
                                 request_context=None):
    """Retain an exact completion and, when supplied, its native receiving turn."""
    from dispatch_completion_join import JoinContractError, current_attempt_row
    from dispatch_seat_handover import effective_parent
    from harness_capabilities import HARNESSES, parent_completion
    try:
        row = current_attempt_row(Path(jobs), attempt_id)
    except JoinContractError:
        return
    carrier = carrier or (row.metadata.get("parent_completion_delivery") if row is not None else None)
    harness = next((h for h in HARNESSES if parent_completion(h)["carrier"] == carrier), None)
    recipient_sid = (effective_parent(row.metadata, Path(jobs)) if row is not None else "")
    if (not harness or row is None or row.status not in {"open", "running", "done"}
            or row.metadata.get("parent_completion_delivery") != carrier
            or not recipient_sid):
        return False
    if row.status == "done":
        if row.metadata.get("delivery_intent") != "1":
            return True
        if _registered_terminal_source(Path(jobs).resolve(strict=True).parent,
                row.metadata.get("parent_sid"), row.metadata.get("delivery_id"),
                attempt_id, row.metadata, carrier):
            return True
    receiving_observation = None
    if delivery_record is not None:
        import dispatch_pending_delivery as pending
        from dispatch_completion_join import pending_record_identity
        turn_keys = {"thread_id", "turn_id", "status"}
        if (not isinstance(receiving_turn, dict) or set(receiving_turn) != turn_keys
                or receiving_turn.get("thread_id") != recipient_sid
                or not isinstance(receiving_turn.get("turn_id"), str)
                or not receiving_turn["turn_id"]
                or receiving_turn.get("status") not in {
                    "inProgress", "in_progress", "running", "interrupted", "completed", "complete"
                }):
            return False
        storage = delivery_record.get("_storage_key") or row.metadata.get("parent_sid")
        delivery_id = row.metadata.get("delivery_id", "")
        if (storage != row.metadata.get("parent_sid") or not delivery_id
                or delivery_record.get("delivery_id") != delivery_id
                or delivery_record.get("recipient_kind") != carrier
                or attempt_id not in (delivery_record.get("attempt_ids") or [])):
            return False
        try:
            root = Path(jobs).resolve(strict=True).parent
            exact = pending.read(root, storage, delivery_id)
            if (exact is None or exact.get("state") not in pending.OPEN_STATES
                    or exact.get("recipient_kind") != carrier
                    or exact.get("attempt_ids") != delivery_record.get("attempt_ids")
                    or exact.get("receipt_digest") != row.metadata.get("delivery_receipt_digest")
                    or exact.get("row_revisions", {}).get(attempt_id)
                        != row.metadata.get("delivery_row_revision")):
                return False
            route_id, route_node, parent_attempt_id = pending_record_identity(row.metadata, Path(jobs))
            exact_identity = pending.received_ack_identity(exact, storage, delivery_id)
            if (exact_identity.get("route_id") != route_id
                    or exact_identity.get("route_node") != route_node
                    or exact_identity.get("parent_attempt_id") != parent_attempt_id
                or effective_parent(row.metadata, Path(jobs)) != recipient_sid):
                return False
        except (OSError, ValueError, KeyError, TypeError, RuntimeError):
            return False
        receiving_observation = {
            **receiving_turn, "delivery_id": delivery_id,
            "receipt_digest": row.metadata.get("delivery_receipt_digest"),
            "row_revision": row.metadata.get("delivery_row_revision"),
            "storage_recipient": storage, "route_id": route_id,
            "route_node": route_node, "parent_attempt_id": parent_attempt_id,
            "recipient_sid": recipient_sid,
        }
    identity = {"jobs": str(Path(jobs).resolve()), "attempt_id": attempt_id,
                "session_id": recipient_sid, "harness": harness,
                "server": os.environ.get("AGENT_HERDR_SESSION") or "default"}
    store = ObligationStore(Path(jobs).parent)
    duty = store.create(stable_duty_id("registered-batch", identity),
                        "registered-batch", identity, {"carrier": carrier})
    if duty.get("state") not in {"complete", "cancelled"}:
        if receiving_observation is not None:
            duty = store.retain_native_receiving_turn(
                duty["id"], receiving_observation,
                request_context=request_context, holder=holder)
            if duty is None:
                return False
        elif holder:
            observation = {**(duty.get("observation") or {}), "holder": list(holder)}
            store.update(duty["id"], observation=observation)
        ensure_normal_runner(Path(jobs).parent)
    return True


def retain_session_notice(jobs, harness, storage_sid, record, *, read_context=None):
    """Retain one route-free notice under its immutable storage identity.

    ``read_context`` is the caller's retention context: one current lineage
    observation shared by the retentions of one runner pass, never its
    discovery view.
    """
    from dispatch_seat_handover import record_recipient_binding
    from harness_capabilities import parent_completion
    import dispatch_pending_delivery as pending
    import session_notice

    try:
        jobs = Path(jobs)
        if (not jobs.is_absolute() or jobs.is_symlink()
                or (jobs.exists() and not jobs.is_file())):
            return False
        root = jobs.parent.resolve(strict=True)
        receipt = session_notice.validate_pending_record(record)
        carrier = parent_completion(harness).get("carrier")
        if (not storage_sid or not carrier or record.get("recipient_kind") != carrier
                or not isinstance(record.get("delivery_id"), str)
                or not isinstance(record.get("receipt_digest"), str)
                or record.get("recipient_digest") != pending.recipient_digest(storage_sid)):
            return False
        stored = pending.read(root, storage_sid, record["delivery_id"])
        if (not stored or stored.get("state") not in pending.OPEN_STATES
                or pending.received_ack_identity(stored, storage_sid, record["delivery_id"])
                   != pending.received_ack_identity(record, storage_sid, record["delivery_id"])):
            return False
        # Resolve once to reject a malformed or ambiguous storage lineage. The
        # recipient remains mutable and is deliberately absent from the duty id.
        if any(isinstance(value, str) and value.startswith(session_notice.LINEAGE_PREFIX)
               for value in stored.get("lineage", [])):
            return session_notice.retain_pending(jobs, {**stored, "_storage_key": storage_sid})
        if record_recipient_binding(stored, storage_sid, harness=harness, jobs=jobs,
                                    read_context=read_context) is None:
            return False
        identity = {"state_root": str(root), "storage_sid": storage_sid,
                    "harness": harness, "delivery_id": record["delivery_id"],
                    "receipt_digest": record["receipt_digest"]}
        store = ObligationStore(root)
        duty = store.create(stable_duty_id("session-notice", identity), "session-notice",
                            identity, {"carrier": carrier})
        if duty.get("state") not in {"complete", "cancelled"}:
            ensure_normal_runner(root)
        return True
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        # The pending notice is the durable source of truth; duty failure must
        # never turn a successful notice write into a lost completion.
        return False


def retain_registered_notice(jobs, record):
    """Give a new parent handover to the existing runner, apart from old completion."""
    from dispatch_completion_join import current_attempt_row
    from dispatch_seat_handover import effective_parent
    from harness_capabilities import HARNESSES, parent_completion
    import dispatch_supervision as supervision
    jobs = Path(jobs).resolve(strict=True)
    receipt = record.get("receipt") or {}
    if (receipt.get("kind") != supervision.KIND
            or receipt.get("reason") not in {
                supervision.ANSWER_AWAITING_PARENT, "no-progress", "attempt-stalled", supervision.UNIT_CAPACITY_PAUSE,
            }):
        return False
    row = current_attempt_row(jobs, receipt.get("owner_attempt_id", ""))
    if row is None:
        return False
    carrier = row.metadata.get("parent_completion_delivery")
    harness = next((h for h in HARNESSES if parent_completion(h)["carrier"] == carrier), None)
    storage = row.metadata.get("parent_sid", "")
    if not harness or not storage or record.get("recipient_kind") != carrier:
        return False
    supervision.validate_pending_record(record, jobs=jobs, expected_thread_id=storage,
        expected_epoch=1, expected_attempts={row.attempt_id},
        expected_sealed_batch_id=row.metadata.get("managed_sealed_batch_id", ""))
    if _registered_terminal_source(
            jobs.parent, storage, record["delivery_id"], row.attempt_id,
            {"delivery_receipt_digest": record.get("receipt_digest")}, carrier):
        return True
    identity = {"jobs": str(jobs), "attempt_id": row.attempt_id,
                "session_id": effective_parent(row.metadata, jobs), "harness": harness,
                "server": os.environ.get("AGENT_HERDR_SESSION") or "default"}
    store = ObligationStore(jobs.parent)
    duty = store.create(stable_duty_id("registered-batch", identity, record["delivery_id"]),
        "registered-batch", identity, {"carrier": carrier,
            "notice_delivery_id": record["delivery_id"], "notice_digest": record["receipt_digest"]})
    if duty.get("state") not in {"complete", "cancelled"}:
        ensure_normal_runner(jobs.parent)
    return True


def _delivery_peer_module():
    name, path = "_peer_obligations_session_notice", Path(__file__).with_name("peer-message.py")
    module = sys.modules.get(name)
    if getattr(module, "__file__", None) != str(path):
        spec = importlib.util.spec_from_file_location(name, path)
        if spec is None or spec.loader is None:
            raise ObligationError("peer-state-root-unavailable")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        sys.modules[name] = module  # Only once whole: another thread never reads a half-loaded one.
    return module


def _exact_delivery_receipt(message, roots=None):
    """Reuse the receiver's existing immutable-transfer/native-history proof."""
    try:
        return _delivery_peer_module()._validated_pending_receiver_proof(message, roots=roots) is not None
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        return False


def _delivery_record_for_body(message, record, storage, *, original_body=None):
    """Carry only an identity bound by the verified original wire body."""
    import dispatch_pending_delivery as pending
    from dispatch_recipient_receipt import IDENTITY_KEY, identity_binding, OPENCODE_MARKER_LINE_RE
    try:
        body = original_body if original_body is not None else message.get("text")
        if message.get("body_ref") and original_body is None:
            body = _delivery_peer_module().read_peer_payload(message["ref"])["body"]
        source = body.rstrip("\n") if isinstance(body, str) and message.get("body_ref") else body
        digest = message.get("source_sha256") if message.get("body_ref") else message.get("body_sha256")
        if (not isinstance(source, str)
                or hashlib.sha256(source.encode("utf-8")).hexdigest() != digest):
            return None
        identity = pending.received_ack_identity(record, storage, record["delivery_id"])
        if (record["delivery_id"], identity_binding(identity)) not in set(
                OPENCODE_MARKER_LINE_RE.findall(body)):
            return None
        return {**record, IDENTITY_KEY: identity}
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        return None


def retain_ordinary_notice(jobs, record):
    """Retain a route-free session notice without inventing a dispatch attempt."""
    import session_notice
    jobs = Path(jobs).expanduser().resolve(strict=False)
    if Path(record.get("_root", jobs.parent)).resolve(strict=False) != jobs.parent:
        return False
    return session_notice.retain_pending(jobs, record)


def _copy_unanswered(message, record, storage) -> bool:
    """Whether the receiving model has not replied to this received copy yet: its turn is starting, or died on an API
    error. The receiver's hook proves only that the copy was put in. The record then stays as it is; the next look, by
    any carrier, closes it once a reply follows. A person's answer, a Codex turn (its own duty follows that), a copy
    the conversation holds in a form its receipt cannot be read from, and a conversation that cannot be read settle on
    the receipt, as nothing could tell their next carrier that they are there."""
    from dispatch_recipient_receipt import conversation_evidence, identity_binding, IDENTITY_KEY
    recipient = message.get("to") or {}
    if (recipient.get("harness") not in {"claude", "opencode"} or message.get("body_ref")
            or {"answer_binding", "resource_run_id"}.intersection(record.get("receipt") or {})):
        return False
    try:
        evidence = conversation_evidence(recipient["harness"], recipient["session_id"], record, storage)
        binding = (record["delivery_id"], identity_binding(record[IDENTITY_KEY]))
        if evidence is None or binding in evidence["bindings"]:
            return False
        if binding in evidence["unanswered"] or recipient["harness"] != "claude":
            return binding in evidence["unanswered"]
        # Claude Code writes the prompt after its hooks, so a copy received a moment ago is not in the transcript yet.
        from datetime import datetime
        replied_at = evidence["replied_at"]
        return not replied_at or datetime.fromisoformat(
            replied_at.replace("Z", "+00:00")).timestamp() < float(message["received_at"])
    except (ImportError, OSError, ValueError, KeyError, TypeError, RuntimeError):
        return False


def _ordinary_notice_target(identity, carrier, *, read_context=None):
    from harness_capabilities import parent_completion
    from dispatch_seat_handover import _notice_recipient_binding
    import session_notice
    try:
        lineage = identity.get("lineage")
        if not isinstance(lineage, dict):
            return None
        harness = identity.get("recipient_harness", lineage.get("harness"))
        storage = identity.get("storage_recipient", lineage.get("session_id"))
        jobs = Path(identity.get("jobs", ""))
        if (not jobs.is_absolute() or jobs.is_symlink() or not storage
                or identity.get("recipient_session_id", lineage.get("session_id")) != storage
                or parent_completion(harness).get("carrier") != carrier):
            return None
        if not isinstance(identity.get("lineage"), dict):
            return None
        lineage = session_notice._lineage(identity["lineage"], harness, storage)
        pair = _notice_recipient_binding(lineage, jobs, harness, read_context=read_context)
        return (*pair, storage) if pair is not None else None
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        return None


def _ordinary_notice_delivery(message, roots=None, *, received_only=False,
                              require_current_recipient=True, original_body=None,
                              read_context=None):
    binding = message.get("producer_binding") or {}
    if (binding.get("schema") != "retained-runtime-notice-v1"
            or message.get("state") not in {"pending", "queued", "unverified", "received"}
            or (received_only and (message.get("state") != "received"
                or message.get("receipt") not in {"exact-peer-ref", "exact-native-history"}
                or not _exact_delivery_receipt(message, roots)))):
        return
    required = {"schema", "duty_id", "jobs", "carrier", "delivery_id",
                "receipt_digest", "recipient", "route_id", "route_node"}
    if set(binding) != required:
        return
    if not isinstance(message.get("ref"), str) or not re.fullmatch(r"[0-9a-f]{32}", message["ref"]):
        return
    sender = message.get("from") or {}
    if sender.get("harness") != "runtime" or sender.get("name") != "Hearting runtime":
        return
    jobs = Path(binding.get("jobs", ""))
    if not jobs.is_absolute() or jobs.is_symlink() or not isinstance(binding.get("recipient"), dict):
        return
    try:
        jobs = jobs.resolve(strict=False)
        root = jobs.parent.resolve(strict=True)
        if roots is not None and root not in {Path(value).resolve() for value in roots}:
            return
        store = ObligationStore(root, allow_state_root_creation=False)
        duty = store.get(binding["duty_id"])
        intent = (duty or {}).get("intent") or {}
        identity = intent.get("identity") or {}
        if (intent.get("kind") != "run-notice" or identity.get("jobs") != str(jobs.resolve())
                or intent.get("carrier") != binding["carrier"]
                or intent.get("delivery_id") != binding["delivery_id"]
                or intent.get("receipt_digest") != binding["receipt_digest"]
                or intent.get("route_id") != binding["route_id"]
                or intent.get("route_node") != binding["route_node"]
                or binding["route_node"] != "notice"
                or not {duty["id"], binding["delivery_id"]}.issubset(set(message.get("refs") or []))):
            return
        recipient = message.get("to") or {}
        target = binding.get("recipient")
        if (not isinstance(target, dict) or target.get("harness") != recipient.get("harness")
                or target.get("session_id") != recipient.get("session_id")):
            return
        observation = duty.get("observation") or {}
        saved = (observation.get("transfer_bindings") or {}).get(message.get("ref"))
        if saved != binding:
            return
        if (require_current_recipient and _ordinary_notice_target(
                identity, intent["carrier"], read_context=read_context) !=
                (target.get("harness"), target.get("session_id"), identity.get("storage_recipient"))):
            return
        storage = identity.get("storage_recipient")
        delivery_id = binding["delivery_id"]
        import dispatch_pending_delivery as pending_delivery
        record = pending_delivery.read(root, storage, delivery_id)
        if (record is None or record.get("recipient_kind") != binding["carrier"]
                or record.get("receipt_digest") != binding["receipt_digest"]
                or record.get("route_id") != binding["route_id"]
                or record.get("route_node") != "notice"):
            return
        import session_notice
        session_notice.validate_pending_record(record)
        recorded_jobs, lineage = session_notice.pending_lineage(
            record, identity.get("recipient_harness"), storage, jobs)
        if recorded_jobs != jobs or lineage != identity.get("lineage"):
            return
        record = _delivery_record_for_body(message, record, storage, original_body=original_body)
        if record is None:
            return
        ack_identity = pending_delivery.received_ack_identity(record, storage, delivery_id)
        if ack_identity.get("route_id") != binding["route_id"]:
            return
        yield store, duty, record, root, storage, delivery_id, ack_identity
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        return


def ordinary_notice_delivery_settled(message, *, roots=None):
    """An exact consumed native receipt settles only its immutable notice."""
    return any(record.get("state") in {"acked", "rejected", "expired"}
               for _store, _duty, record, _root, _storage, _delivery, _identity
               in _ordinary_notice_delivery(message, roots, received_only=True,
                                            require_current_recipient=False))


def ordinary_notice_transfer_is_current(message, *, read_context=None):
    """Whether this immutable transfer still targets the recorded live lineage."""
    return any(True for _ in _ordinary_notice_delivery(
        message, require_current_recipient=True, read_context=read_context))


def acknowledge_ordinary_notice_delivery(message, *, roots=None):
    """ACK the exact receipt; return matched when an ACK write needs retry."""
    if message.get("state") != "received":
        return False
    import dispatch_pending_delivery as pending_delivery
    matched = False
    for store, duty, record, root, storage, delivery_id, identity in _ordinary_notice_delivery(
            message, roots, received_only=True, require_current_recipient=False):
        matched = True
        settled = record
        if record.get("state") in pending_delivery.OPEN_STATES:
            if _copy_unanswered(message, record, storage):
                continue
            try:
                settled = pending_delivery.ack_received(
                    root, storage, delivery_id, expected_identity=identity,
                    acked_by="peer-received:" + message["ref"])
            except (OSError, ValueError, RuntimeError, TypeError, KeyError):
                continue
        if settled.get("state") == "acked" and duty.get("state") not in {"complete", "cancelled"}:
            try:
                store.update(duty["id"], state="complete", delivery="acknowledged",
                             cleanup="complete", observation={**(duty.get("observation") or {}),
                                                                "receipt_ref": message["ref"]},
                             expected_phases={(duty.get("observation") or {}).get("phase", "waiting")})
            except (OSError, ValueError, RuntimeError):
                pass
    return matched


def _registered_delivery_bindings(message, roots=None, *, received_only=False,
                                  require_current_recipient=True, read_context=None,
                                  original_body=None):
    if (received_only and (message.get("state") != "received"
            or message.get("receipt") not in {"exact-peer-ref", "exact-native-history"}
            or not _exact_delivery_receipt(message, roots))):
        return
    if message.get("state") not in {"pending", "queued", "unverified", "received"}:
        return
    many = message.get("dispatch_notices")
    if many is not None:
        if (not isinstance(many, list) or not 1 < len(many) <= 24
                or message.get("dispatch_notice") is not None
                or any(not isinstance(item, dict) for item in many)
                or len({item.get("delivery_id") for item in many}) != len(many)):
            return
        for binding in many:
            member = {key: value for key, value in message.items()
                      if key not in {"dispatch_notice", "dispatch_notices"}}
            member["_dispatch_notice_batch"] = many
            yield from _registered_delivery_bindings(
                {**member, "dispatch_notice": binding}, roots,
                received_only=received_only,
                require_current_recipient=require_current_recipient,
                read_context=read_context, original_body=original_body)
        return
    binding = message.get("dispatch_notice") or {}
    expected_binding = {"duty_id", "jobs", "attempt_id", "carrier", "recipient_sid",
                        "storage_recipient", "delivery_id", "claim_owner"}
    if (not isinstance(binding, dict) or set(binding) not in (
                expected_binding, expected_binding | {"receipt_digest"})
            or binding.get("duty_id") not in (message.get("refs") or [])
            or "_dispatch_notice_batch" in message and (
                binding.get("attempt_id") not in (message.get("refs") or [])
                or binding.get("delivery_id") not in (message.get("refs") or []))
            or not isinstance(message.get("ref"), str)
            or not re.fullmatch(r"[0-9a-f]{32}", message["ref"])):
        return
    from dispatch_completion_join import current_attempt_row
    import dispatch_pending_delivery as pending
    recipient = message.get("to") or {}
    jobs = Path(binding["jobs"])
    if not jobs.is_absolute() or jobs.is_symlink() or not jobs.is_file():
        return
    try:
        root = jobs.resolve(strict=True).parent
    except (OSError, RuntimeError, ValueError):
        return
    if roots is not None and root not in {Path(r).resolve() for r in roots}:
        return
    store = ObligationStore(root, allow_state_root_creation=False)
    duty = store.get(binding["duty_id"])
    intent = (duty or {}).get("intent") or {}
    identity = intent.get("identity") or {}
    if (intent.get("kind") != "registered-batch" or identity.get("jobs") != str(jobs)
            or identity.get("attempt_id") != binding.get("attempt_id")
            or binding.get("recipient_sid") != recipient.get("session_id")
            or intent.get("carrier") != binding.get("carrier")
            or (intent.get("notice_delivery_id")
                and intent["notice_delivery_id"] != binding.get("delivery_id"))
            or binding.get("claim_owner") not in {
                "retained-rewake:" + item.get("duty_id", "")
                for item in message.get("_dispatch_notice_batch", [binding])
                if isinstance(item, dict)}):
        return
    try:
        storage, delivery_id = binding["storage_recipient"], binding["delivery_id"]
        record = pending.read(root, storage, delivery_id)
        if not record:
            return  # Retired: the whole registry is not opened to say so.
        row = (current_attempt_row(jobs, binding["attempt_id"]) if read_context is None else
               current_attempt_row(jobs, binding["attempt_id"], read_context=read_context))
        if (row is None or record.get("delivery_id") != delivery_id
                or row.attempt_id not in record.get("attempt_ids", [])
                or record.get("recipient_kind") != binding.get("carrier")
                or record.get("recipient_digest") != pending.recipient_digest(storage)
                or row.metadata.get("parent_sid") != storage
                or row.metadata.get("parent_completion_delivery") != binding.get("carrier")):
            return
        if (binding.get("receipt_digest") is not None
                and binding.get("receipt_digest") != record.get("receipt_digest")):
            return
        producer = message.get("producer_binding")
        sender = message.get("from") or {}
        if sender.get("harness") == "runtime":
            expected = {
                "schema": "registered-runtime-completion-v1",
                "duty_id": duty["id"], "jobs": str(jobs),
                "attempt_id": row.attempt_id, "carrier": binding["carrier"],
                "delivery_id": delivery_id, "receipt_digest": record.get("receipt_digest"),
                "recipient": {"harness": recipient.get("harness"),
                              "session_id": recipient.get("session_id")},
                "route_id": str(row.metadata.get("route_id") or ""),
                "route_node": str(row.metadata.get("route_node") or ""),
            }
            producer_matches = producer == expected
            producer_notices = (producer or {}).get("dispatch_notices") if isinstance(producer, dict) else None
            if producer_notices is not None:
                producer_matches = (
                    isinstance(producer_notices, list)
                    and producer.get("schema") == expected["schema"]
                    and producer.get("jobs") == str(jobs)
                    and producer.get("recipient") == expected["recipient"]
                    and any(item == {"duty_id": duty["id"], "attempt_id": row.attempt_id,
                                    "delivery_id": delivery_id,
                                    "storage_recipient": storage,
                                    "receipt_digest": record.get("receipt_digest"),
                                    "claim_owner": binding["claim_owner"]}
                            for item in producer_notices))
            if (not producer_matches or sender.get("session_id") not in (None, "")
                    or sender.get("name") != "Hearting runtime"
                    or not {duty["id"], row.attempt_id, delivery_id}.issubset(
                        set(message.get("refs") or []))):
                return
        elif producer is not None:
            return
        if intent.get("notice_delivery_id") and record.get("receipt_digest") != intent.get("notice_digest"):
            return
        if require_current_recipient:
            from dispatch_seat_handover import completion_recipient
            from dispatch_session_sweep import is_completion_record
            parent, parent_harness = completion_recipient(
                row.metadata, jobs, status=row.status if is_completion_record(record) else "", read_context=read_context)
            expected_harness = parent_harness or identity.get("harness", "")
            if (parent != binding["recipient_sid"]
                    or expected_harness != recipient.get("harness")):
                return
        if (row.metadata.get("delivery_intent") == "1"
                and row.metadata.get("delivery_id") == delivery_id and (
                not row.metadata.get("delivery_receipt_digest")
                or record.get("receipt_digest") != row.metadata.get("delivery_receipt_digest")
                or not row.metadata.get("delivery_row_revision")
                or (record.get("row_revisions") or {}).get(row.attempt_id)
                    != row.metadata.get("delivery_row_revision"))):
            return
        bound_record = _delivery_record_for_body(message, record, storage, original_body=original_body)
        if bound_record is None:
            # Old consumed peer envelopes discarded their body and predate the
            # marker protocol. Verify their already-written ACK against the
            # frozen registry identity; this branch never admits a send or ACK write.
            from dispatch_completion_join import pending_record_identity
            if (not received_only or require_current_recipient or record.get("state") != "acked"
                    or record.get("acked_by") != "peer-received:" + message["ref"]
                    or message.get("receipt") != "exact-peer-ref"
                    or message.get("text") is not None or message.get("body_ref") is not None
                    or producer is not None or row.metadata.get("delivery_intent") != "1"
                    or row.metadata.get("delivery_id") != delivery_id
                    or record.get("attempt_ids") != [row.attempt_id]
                    or (record.get("route_id"), record.get("route_node"), record.get("parent_attempt_id"))
                       != pending_record_identity(row.metadata, jobs)):
                return
            from dispatch_recipient_receipt import IDENTITY_KEY
            bound_record = {**record, IDENTITY_KEY: pending.received_ack_identity(record, storage, delivery_id)}
        record = bound_record
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        return
    yield store, duty, row, record, root, storage, delivery_id


def _notice_duty_source(duty, root):
    """Project current and legacy notice duties without changing their identities."""
    intent = (duty or {}).get("intent") or {}
    identity = intent.get("identity") or {}
    if intent.get("kind") == "run-notice":
        jobs = Path(identity.get("jobs", ""))
        if not jobs.is_absolute() or jobs.is_symlink() or jobs.parent.resolve() != Path(root).resolve():
            return None
        return (identity.get("recipient_harness"), identity.get("storage_recipient"),
                intent.get("delivery_id"), jobs)
    if intent.get("kind") == "session-notice" and identity.get("state_root") == str(Path(root).resolve()):
        return (identity.get("harness"), identity.get("storage_sid"),
                identity.get("delivery_id"), Path(root) / "jobs.log")
    return None


def _notice_duty_matches(duty, record, root, storage, delivery_id, jobs):
    import session_notice
    intent = (duty or {}).get("intent") or {}
    identity = intent.get("identity") or {}
    try:
        source = _notice_duty_source(duty, root)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        return False
    if (source is None or source[1:3] != (storage, delivery_id)
            or record.get("recipient_kind") != intent.get("carrier")):
        return False
    if intent.get("kind") == "run-notice":
        try:
            recorded_jobs, lineage = session_notice.pending_lineage(record, source[0], storage, jobs)
        except (OSError, ValueError, KeyError, TypeError, RuntimeError):
            return False
        return (recorded_jobs == source[3]
                and lineage == identity.get("lineage")
                and identity.get("recipient_session_id") == storage
                and record.get("receipt_digest") == intent.get("receipt_digest")
                and record.get("route_id") == intent.get("route_id")
                and record.get("route_node") == intent.get("route_node") == "notice")
    return identity == {"state_root": str(Path(root).resolve()), "storage_sid": storage,
                        "harness": source[0], "delivery_id": delivery_id,
                        "receipt_digest": record.get("receipt_digest")}


def _session_notice_delivery_bindings(message, roots=None, *, received_only=False,
                                    original_body=None):
    if (message.get("producer_binding") or {}).get("schema") == "retained-runtime-notice-v1":
        for store, duty, record, root, storage, delivery_id, _identity in _ordinary_notice_delivery(
                message, roots, received_only=received_only,
                require_current_recipient=False, original_body=original_body):
            yield store, duty, record, root, storage, delivery_id
        return
    if (received_only and (message.get("state") != "received"
            or message.get("receipt") not in {"exact-peer-ref", "exact-native-history"}
            or not _exact_delivery_receipt(message, roots))):
        return
    binding = message.get("producer_binding") or {}
    sender = message.get("from") or {}
    recipient = message.get("to") or {}
    module = _delivery_peer_module()
    if not module._valid_session_notice_producer_binding(
            binding, sender, recipient, message.get("refs")):
        return
    jobs = Path(binding["jobs"])
    if (not jobs.is_absolute() or jobs.is_symlink()
            or (jobs.exists() and not jobs.is_file())):
        return
    try:
        root = jobs.parent.resolve(strict=True)
        if roots is not None and root not in {Path(path).resolve() for path in roots}:
            return
        store = ObligationStore(root)
        for item in binding["records"]:
            try:
                duty = store.get(item["duty_id"])
            except (OSError, ValueError, KeyError, TypeError, RuntimeError):
                continue
            intent = (duty or {}).get("intent") or {}
            identity = intent.get("identity") or {}
            storage, delivery_id = item["storage_sid"], item["delivery_id"]
            import dispatch_pending_delivery as pending
            try:
                record = pending.read(root, storage, delivery_id)
            except (OSError, ValueError, KeyError, TypeError, RuntimeError):
                continue
            if (not record or not _notice_duty_matches(duty, record, root, storage, delivery_id, jobs)
                    or record.get("receipt_digest") != item["receipt_digest"]
                    or record.get("recipient_digest") != pending.recipient_digest(storage)
                    or record.get("delivery_id") != delivery_id):
                continue
            if (intent.get("kind") == "run-notice" and message.get("ref")
                    and ((duty.get("observation") or {}).get("transfer_bindings") or {}).get(
                        message["ref"]) != binding):
                continue
            try:
                import session_notice
                session_notice.validate_pending_record(record)
            except (ImportError, ValueError, TypeError, KeyError):
                continue
            record = _delivery_record_for_body(message, record, storage, original_body=original_body)
            if record is None:
                continue
            if "answer_binding" in record["receipt"]:
                try:
                    import human_wait_state as waits
                    answer = record["receipt"]["answer_binding"]
                    if not waits.answer_reached_holder(answer, recipient):
                        continue
                    # Even a copied notice key/marker is not a human answer.
                    expected = session_notice.consumer_text(record["receipt"])
                    body = original_body if original_body is not None else message.get("text")
                    if message.get("body_ref") and original_body is None:
                        body = module.read_peer_payload(message["ref"])["body"]
                    if not isinstance(body, str) or expected not in body:
                        continue
                    waits.message_answer_body(answer)
                except (OSError, ValueError, TypeError, KeyError):
                    continue
            yield store, duty, record, root, storage, delivery_id
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        return


def message_question_bindings(message):
    """Verified non-content provenance for a private answer payload, never a key heuristic."""
    return [dict(record["receipt"]["answer_binding"])
            for _store, _duty, record, _root, _storage, _delivery
            in _session_notice_delivery_bindings(message)
            if "answer_binding" in record["receipt"]]


def message_answer_submission_current(message):
    """Recheck wrapped answers after waiting, outside peer metadata locks."""
    bindings = message_question_bindings(message)
    if not bindings:
        return True
    import human_wait_state
    return all(human_wait_state.message_answer_submission_current(binding) for binding in bindings)


def _current_session_notice_bindings(message):
    """Current authority for a new write; historical receipts use the immutable reader."""
    import dispatch_pending_delivery as pending
    from dispatch_seat_handover import record_recipient_binding
    binding = message.get("producer_binding") or {}
    recipient = message.get("to") or {}
    matches = list(_session_notice_delivery_bindings(message))
    count = 1 if binding.get("schema") == "retained-runtime-notice-v1" else len(binding.get("records") or ())
    import session_notice
    if (not matches or len(matches) != count
            or any(record.get("state") not in pending.OPEN_STATES
                   or not session_notice.notice_is_current(record)
                   or record_recipient_binding(record, storage, harness=recipient.get("harness"))
                      != (recipient.get("harness"), recipient.get("session_id"))
                   for _store, _duty, record, _root, storage, _delivery in matches)):
        return []
    return matches


def session_notice_delivery_current(message):
    """Recheck a prepared notice immediately before its existing transport's first write."""
    matches = _current_session_notice_bindings(message)
    return bool(matches) and _retained_submission_current(message, [
        (record, root, storage, "retained-rewake:" + duty["id"], None)
        for _store, duty, record, root, storage, _delivery_id in matches])


def registered_submission_current(message, *, original_body=None):
    """Authorize every retained output member after all binding/native reads."""
    if (message.get("producer_binding") or {}).get("schema") in {
            "session-notice-runtime-v1", "retained-runtime-notice-v1"}:
        return session_notice_delivery_current(message)
    declared = message.get("dispatch_notices")
    if declared is None:
        declared = [message["dispatch_notice"]] if message.get("dispatch_notice") else []
    if not declared:
        # Runtime producers must acquire their exact dispatch bindings before
        # the first write. Ordinary peer transfers have no registered duty.
        return (message.get("producer_binding") or {}).get("schema") != "registered-runtime-completion-v1"
    matches = list(_registered_delivery_bindings(message, original_body=original_body))
    if len(matches) != len(declared):
        return False
    owners = {item["delivery_id"]: item["claim_owner"] for item in declared}
    return _retained_submission_current(message, [
        (record, root, storage, owners[delivery_id], Path(duty["intent"]["identity"]["jobs"]))
        for _store, duty, _row, record, root, storage, delivery_id in matches])


def _retained_submission_current(message, members):
    """Use the same original-identity, renewal and final claim boundary for both producers."""
    import dispatch_pending_delivery as pending
    from dispatch_recipient_receipt import claimed_send_current, IDENTITY_KEY
    from dispatch_seat_handover import record_recipient_binding
    recipient = message.get("to") or {}
    # A deferred immutable peer transfer has never entered native I/O. Older
    # retained producers stamped its underlying record sent-ambiguous already
    # at preparation. Only this still-pending exact transfer may finish that
    # first write; queued/unverified transfers keep their no-resend path.
    hook_context_recovery = (message.get("state") == "queued"
        and message.get("receipt") == "hook-context-emitted"
        and recipient.get("harness") == "claude"
        and (message.get("producer_binding") or {}).get("schema") not in {
            "session-notice-runtime-v1", "retained-runtime-notice-v1"})
    if message.get("state") != "pending" and not hook_context_recovery:
        return False
    for record, root, storage, owner, jobs in members:
        delivery_id = record["delivery_id"]
        if (record_recipient_binding(record, storage, harness=recipient.get("harness"), jobs=jobs)
                != (recipient.get("harness"), recipient.get("session_id"))
                or record.get("claim_owner") != owner):
            return False
        if (record.get("state") in {"claimed", "sent-ambiguous"}
                and type(record.get("claim_deadline_ns")) is int
                and not pending.claim_is_live(record)):
            try:
                pending.renew_unsubmitted_claim(root, storage, delivery_id,
                    claim_owner=owner, target_session=recipient["session_id"],
                    expected_identity=record[IDENTITY_KEY],
                    lease_seconds=30)
            except (OSError, ValueError, RuntimeError):
                return False
    if not all(claimed_send_current(root, storage, record, owner,
        recipient.get("harness"), recipient.get("session_id"), jobs=jobs,
        claim_states=("claimed", "sent-ambiguous"))
        for record, root, storage, owner, jobs in members):
        return False
    # Native queue before_add/before_steer and guarded PTY writes already use
    # this boundary. Receipt settlement is separate from permission to start
    # the first write of a still-pending resume transfer.
    import session_resume
    try:
        return all(not session_resume.is_resume(record)
                   or session_resume.current(record, for_submission=True)
                   for record, _root, _storage, _owner, _jobs in members)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        return False


def session_notice_submission_current(message):
    """A new transfer additionally requires the existing courier's current claim."""
    from dispatch_recipient_receipt import claimed_send_current
    matches = _current_session_notice_bindings(message)
    recipient = message.get("to") or {}
    return bool(matches) and all(claimed_send_current(root, storage, record,
               "retained-rewake:" + duty["id"], recipient.get("harness"), recipient.get("session_id"))
               for _store, duty, record, root, storage, _delivery in matches)


def _session_notice_delivery_terminal(message, roots=None):
    """A carrier row of a retained session notice whose every exact dispatch record is
    already terminal (ACKed by the hook's own receipt, rejected or expired) has nothing
    left to deliver. Only exact, verified records count; an unreadable or mismatched
    binding leaves the row as it is."""
    members = (message.get("producer_binding") or {}).get("records")
    if not isinstance(members, list) or not members:
        return False
    matches = list(_session_notice_delivery_bindings(message, roots))
    return len(matches) == len(members) and all(
        record.get("state") in {"acked", "rejected", "expired"}
        for _store, _duty, record, _root, _storage, _delivery in matches)


def registered_delivery_settled(message, *, roots=None, read_context=None):
    """Settle only when every exact binding in a retained delivery is terminal."""
    if ordinary_notice_delivery_settled(message, roots=roots):
        return True
    if (message.get("producer_binding") or {}).get("schema") == "session-notice-runtime-v1":
        return _session_notice_delivery_terminal(message, roots)
    bindings = list(_registered_delivery_bindings(
        message, roots, require_current_recipient=False, read_context=read_context))
    declared = message.get("dispatch_notices")
    if declared is not None and (not isinstance(declared, list) or len(bindings) != len(declared)):
        return False
    return bool(bindings) and all(
        record["state"] in {"acked", "rejected", "expired"} or _question_over(row, record, duty)
        for _store, duty, row, record, _root, _storage, _delivery_id in bindings)


def _question_over(row, record, duty):
    """Whether this is a human gate of a route that has closed: a message not yet taken with it is not sent any more.
    (An answer settles the record itself.) A route that cannot be read keeps it."""
    from dispatch_notice_state import route_obligation_closed
    from dispatch_session_sweep import is_human_gate_record
    try:
        return is_human_gate_record(record) and route_obligation_closed(
            row.metadata, Path(duty["intent"]["identity"]["jobs"]))
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        return False


def received_registered_ack(jobs, record, recipient_sid) -> bool:
    """Read an exact peer receipt without ACKing it or advancing any duty."""
    import dispatch_pending_delivery as pending
    actor = record.get("acked_by")
    if not isinstance(actor, str) or not actor.startswith("peer-received:"):
        return False
    ref = actor.removeprefix("peer-received:")
    if not re.fullmatch(r"[0-9a-f]{32}", ref):
        return False
    root = Path(jobs).resolve(strict=True).parent
    spec = importlib.util.spec_from_file_location("_registered_ack_reader", _code_root() / "utilities/peer-message.py")
    module = sys.modules.get(spec.name)
    if module is None:
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
    try:
        message = module._read_pending(ref, roots=[root], state_root=root)
        if not message or (message.get("to") or {}).get("session_id") != recipient_sid:
            return False
        for _store, _duty, _row, exact, _root, storage, delivery_id in _registered_delivery_bindings(
                message, roots=[root], received_only=True, require_current_recipient=False):
            if pending.received_ack_identity(exact, storage, delivery_id) == pending.received_ack_identity(
                    record, storage, delivery_id):
                return True
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        return False
    return False


def acknowledge_registered_delivery(message, *, roots=None):
    """Settle only a delivery proven by this exact recipient-side peer receipt and a model reply after it.

    Return true when the receipt is bound to the current delivery, even if the
    queue write needs a later retry or no reply follows it yet. Callers use that fact to
    avoid preparing a duplicate transfer while preserving the open delivery for recovery.
    """
    if message.get("state") != "received":
        return False
    if ((message.get("producer_binding") or {}).get("schema")
            == "retained-runtime-notice-v1"):
        return acknowledge_ordinary_notice_delivery(message, roots=roots)
    import dispatch_pending_delivery as pending
    matched = False
    for store, duty, row, record, root, storage, delivery_id in _registered_delivery_bindings(
            message, roots, received_only=True, require_current_recipient=False):
        matched = True
        settled = record
        if record["state"] in pending.OPEN_STATES:
            if _copy_unanswered(message, record, storage):
                continue
            try:
                from dispatch_recipient_receipt import IDENTITY_KEY
                identity = record[IDENTITY_KEY]
                settled = pending.ack_received(root, storage, delivery_id,
                    expected_identity=identity, acked_by="peer-received:" + message["ref"])
            except (OSError, ValueError, RuntimeError):
                continue
        if settled["state"] != "acked":
            continue
        terminal = (duty.get("intent", {}).get("notice_delivery_id") == delivery_id
                    or (row.status == "done" and row.metadata.get("delivery_id") == delivery_id))
        if duty.get("state") not in {"complete", "cancelled"}:
            try:
                store.update(duty["id"], state="complete" if terminal else "pending",
                             delivery="acknowledged", cleanup="complete" if terminal else "pending")
            except (OSError, ValueError, RuntimeError):
                pass
    return matched


def acknowledge_session_notice_delivery(message, *, roots=None):
    """ACK only the notice records bound to an exact consumed peer receipt."""
    if message.get("state") != "received":
        return False
    import dispatch_pending_delivery as pending
    matched = False
    for store, duty, record, root, storage, delivery_id in _session_notice_delivery_bindings(
            message, roots, received_only=True):
        matched = True
        if record.get("state") in pending.OPEN_STATES:
            if _copy_unanswered(message, record, storage):
                continue
            try:
                from dispatch_recipient_receipt import IDENTITY_KEY
                identity = record[IDENTITY_KEY]
                record = pending.ack_received(root, storage, delivery_id,
                    expected_identity=identity, acked_by="peer-received:" + message["ref"])
            except (OSError, ValueError, RuntimeError):
                continue
        if record.get("state") == "acked" and "answer_binding" in (record.get("receipt") or {}):
            try:
                import human_wait_state as waits
                waits.complete_message_answer(record["receipt"], message.get("to") or {})
            except (OSError, ValueError, TypeError, RuntimeError):
                # The exact receipt remains immutable. Normal runner/receiver
                # reobservation retries storage, never the native transmission.
                continue
        if record.get("state") == "acked" and duty.get("state") not in {"complete", "cancelled"}:
            try:
                store.update(duty["id"], state="complete", delivery="acknowledged",
                             cleanup="complete",
                             expected_phases={(duty.get("observation") or {}).get("phase", "waiting")})
            except (OSError, ValueError, RuntimeError):
                pass
    return matched


# A shell window's own hand-over receipts: an older row that predates ``handed_over_at`` was
# written to that window right after it was made, so its ``created`` stands for the hand-over.
_SHELL_HANDOVER_RECEIPTS = frozenset(("claude-pty-prompt-submitted", "session-shell-inflight"))


def handed_over_at(harness, message, observation):
    """When this transfer was handed to the recipient's native I/O (``time.time()``), else None.

    The row's own ``handed_over_at``; for an older row, its ``created`` only for a Claude or
    OpenCode shell receipt; for a transfer that cannot be read, the moment kept on its duty when
    it was first set aside. Unknown is None: nothing is set aside on a guess."""
    if message:
        stamped = message.get("handed_over_at")
        if type(stamped) in (int, float):
            return stamped
        if harness in {"claude", "opencode"} and message.get("receipt") in _SHELL_HANDOVER_RECEIPTS:
            return message.get("created")
        return None
    kept = (observation or {}).get("transfer_handed_over_at")
    return kept if type(kept) in (int, float) else None


# Nothing written in a conversation for this long while its window rests with an empty input box (or its session has
# ended): what was typed there before is in it, or was dropped.
ANSWER_SETTLE_S = 60.0
# A missed answer goes again by itself within this long of being given. An older one may allow what the person no
# longer means, so they give it again.
ANSWER_RESEND_S = 3600.0


def _handed_session(message, observation) -> dict:
    """The session this transfer was handed to: a later one of the seat, else the one it names."""
    return ((message or {}).get("handed_to") or (message or {}).get("to")
            or ((observation or {}).get("producer_binding") or {}).get("recipient") or {})


def _window_rests(harness, sid, lifetime=None) -> bool | None:
    """Whether this session's window is idle with an empty input box, or the session has ended; None when a live
    session has no window host to ask."""
    import session_shell
    binding, _reason = session_shell.exact_binding(harness, sid)
    if binding is not None:
        seen = session_shell.control(binding, "status")
        return bool(seen.get("ok") and seen.get("state") == "idle" and seen.get("empty"))
    if lifetime is None:
        from peer_steward_native import native_lifetime as lifetime
    return True if lifetime(harness, sid) == "ended" else None


def _answer_evidence(root, harness, sid, record, storage, *, since):
    """What the conversation this answer was handed to says of it (``conversation_evidence``), or None while that
    cannot be told. A closed Codex window's unread copy is taken out of its thread's queue as it is looked for: a
    question given back is then never answered there too, should that window open again."""
    from dispatch_recipient_receipt import SOURCE_BY_HARNESS, conversation_evidence, delivered_in
    if harness != "codex":
        return conversation_evidence(harness, sid, record, storage, since=since)
    try:
        import codex_queue_delivery as queue
        import human_wait_state as waits
        from codex_queue_dispatch import resolve_queue_socket
        bindings = delivered_in(
            queue.received_texts(resolve_queue_socket(), sid, record["delivery_id"]), record, storage)
        if not bindings and not waits._take_back_queued_answer(root, sid, record["delivery_id"]):
            return None
    except Exception:  # noqa: BLE001 -- a queue that cannot be reached tells nothing
        return None
    return {"harness": harness, "session_id": sid, "source": SOURCE_BY_HARNESS[harness],
            "bindings": bindings, "unanswered": []}


def settle_handed_answer(store, duty, record, storage, *, holder=None, resend=True, lifetime=None,
                         runner_gone=bool) -> str:
    """Settle a person's answer that was typed into a Claude window and whose receipt never came (12-28: the turn it
    began was cut off at once, and the person and the asking session both waited for good).

    The conversation it was handed to, read from the hand-over on, decides:

    - ``closed``: its receipt is there, so the question closes on it; or it never arrived and is the person's to give
      again (``session_notice.release_undelivered_answer``), as after a second miss, an hour, or without ``resend``.
    - ``again``: it never arrived and may go once more, now that the window rests. The caller sends it as any first
      delivery is sent.
    - ``waiting``: not told yet: the conversation cannot be read that far, the answer may still be taken, or its
      window is busy or holds text in its input box (perhaps this answer's). Nothing is sent and nothing ends.
    - ``""``: not for this look: another harness, a transfer not handed over yet, an answer already settled.

    An answer "never arrived" only once a later turn has gone by without it, or the conversation has been quiet for
    ``ANSWER_SETTLE_S`` with its window at rest. ``holder`` is the session the question belongs to now: its
    conversation must not hold the answer either.

    A window that took a closed window's question on (``session_notice.answer_taker``) and has ended too is looked at
    whatever its harness: an answer it never got, or that cannot be told of for an hour, is the person's to give again,
    and the question stands on the open windows' panels as before.

    ``runner_gone`` is asked right before each question to a window or a queue: once the runner this look is made
    for has ended, none is asked and the answer waits for the next one's look."""
    import dispatch_pending_delivery as pending
    import human_wait_state as waits
    from dispatch_recipient_receipt import identity_binding, settle_native_receipt, utc_stamp
    import session_notice
    root, delivery_id = store.state_root, record["delivery_id"]
    answer = record["receipt"]["answer_binding"]
    observation = duty.get("observation") or {}
    ref = observation.get("transfer_ref")
    if lifetime is None:
        from peer_steward_native import native_lifetime as lifetime
    closed = bool(holder and session_notice.answer_taker(record)) and lifetime(*holder) == "ended"
    if (not ref and not closed or record.get("state") not in pending.OPEN_STATES
            or record.get("state") == "claimed" and pending.claim_is_live(record)
            or not waits.answer_on_its_way(answer)):
        return ""
    peer = _delivery_peer_module()

    def transfer(one):
        return peer._read_pending(one, roots=[root], state_root=root)

    message = transfer(ref) if ref else None
    to = _handed_session(message, observation) or (dict(zip(("harness", "session_id"), holder)) if closed else {})
    if ref and to.get("harness") != "claude" and not closed or (message or {}).get("state") == "received":
        return ""
    identity = pending.received_ack_identity(record, storage, delivery_id)
    given = pending.made_at(record)
    late = given is None or time.time() - given > ANSWER_RESEND_S
    handed = [one for one in {ref, *(observation.get("transfer_bindings") or {})}
              if one and (transfer(one) or {}).get("state") != "pending"]

    def give_back(lock=contextlib.nullcontext()):
        try:
            with lock:
                if message and message.get("state") == "pending" and (transfer(ref) or {}).get("state") != "pending":
                    return "waiting"   # it was typed meanwhile
                ended = pending.reject_missed(root, storage, delivery_id, expected_identity=identity,
                                              reason=session_notice.NOT_RECEIVED)
        except (OSError, pending.PendingDeliveryError):
            return "waiting"
        if session_notice.release_undelivered_answer(ended) or not waits.answer_on_its_way(answer):
            store.update(duty["id"], state="complete", delivery="rejected", cleanup="complete",
                         observation={**observation, "reason": session_notice.NOT_RECEIVED})
        return "closed"   # a release that failed is tried again by the next pass, from the ended record

    if not ref:
        return give_back()   # nothing was made for that window yet
    if message and message.get("state") == "pending":
        # The one resend, turned away by the window at the last moment: an hour ends it before it is typed.
        if not closed and (not handed or not late):
            return ""
        given_back = give_back(peer.pending_lock(ref))
        if given_back == "closed" and store.get("message-" + ref):
            store.update("message-" + ref, state="complete", delivery="not-required", cleanup="complete",
                         observation={"ref": ref, "reason": session_notice.NOT_RECEIVED})
        return given_back
    harness = to["harness"]
    since = handed_over_at(harness, message, observation) or (given if closed else None)
    if since is None:
        return ""
    expected, found = (delivery_id, identity_binding(identity)), []
    sessions = [to["session_id"]] + ([holder[1]] if holder and holder[0] == harness else [])
    for sid in dict.fromkeys(sessions):
        if runner_gone():
            return "waiting"
        evidence = _answer_evidence(root, harness, sid, record, storage, since=since)
        found.append(evidence)
        if evidence and expected in {*evidence["bindings"], *evidence["unanswered"]}:
            # A person's answer settles on its receipt alone, as everywhere (`_copy_unanswered`).
            outcome = settle_native_receipt(root, storage, harness, sid, record, {**evidence, "bindings": [expected]},
                                            acked_by=f"native-receipt:{harness}:{sid}")
            return "closed" if outcome["settled"] and close_received_answer(
                store, duty, pending.read(root, storage, delivery_id)) else "waiting"
    if closed and (late or harness == "codex" and None not in found):
        return give_back()   # (a Codex copy was still unread in its queue, and is out of it now)
    typed = not message or message.get("receipt") in _SHELL_HANDOVER_RECEIPTS
    if None in found or not typed and resend and not late and not closed:
        return "waiting"   # (what a hook gave as context goes again by itself at that session's next hook boundary)
    if harness != "claude":
        return give_back() if time.time() - since >= ANSWER_SETTLE_S else "waiting"
    if runner_gone():
        return "waiting"
    seen, rests = found[0], _window_rests("claude", to["session_id"], lifetime)
    if not seen["passed_at"] > utc_stamp(since):
        written = datetime.fromisoformat(seen["last_at"].replace("Z", "+00:00")).timestamp() if seen["last_at"] else 0
        if time.time() - max(since, written) < ANSWER_SETTLE_S or not rests:
            return "waiting"
    if not resend:
        return give_back()   # the asking session closes the question from a turn of its own
    if rests is False:
        return "waiting"   # its text may stand in the input box still, and the person may send it
    if late or closed or len(handed) > 1:
        return give_back()
    return ("again" if not runner_gone() and _window_rests(*(holder or ("claude", to["session_id"])), lifetime)
            else "waiting")


def close_received_answer(store, duty, record) -> bool:
    """Close the question of an answer its recipient's own conversation showed received
    (``acked_by=native-receipt:<harness>:<session>``), as the recipient's exact peer receipt does."""
    source, _, session = str(record.get("acked_by") or "").partition(":")
    harness, _, sid = session.partition(":")
    if source != "native-receipt" or not sid:
        return False
    import human_wait_state as waits
    try:
        waits.complete_message_answer(record["receipt"], {"harness": harness, "session_id": sid})
    except (OSError, RuntimeError):
        return False   # the next pass repeats it from the acked record
    except (ValueError, TypeError):
        pass   # the question has moved on without this answer: nothing is left to close
    store.update(duty["id"], state="complete", delivery="acknowledged", cleanup="complete",
                 expected_phases={(duty.get("observation") or {}).get("phase", "waiting")})
    return True


def answer_duty(store, record):
    """The duty that carried this answer's delivery (its courier's claim names it), or None."""
    owner = str(record.get("claim_owner") or "")
    return store.get(owner.removeprefix("retained-rewake:")) if owner.startswith("retained-rewake:") else None


def reopen_set_aside_answer(store, record) -> None:
    """Give a person's answer that an earlier release set aside unsettled back to its duty: the ordinary pass that
    follows looks for it (``settle_handed_answer``). One handed to another harness stays ended: that look has no
    word on it, and the pass would only set it aside again."""
    import human_wait_state as waits
    if record.get("state") != "sent-ambiguous" or not waits.answer_on_its_way(record["receipt"]["answer_binding"]):
        return
    duty = answer_duty(store, record)
    if (not duty or duty.get("state") != "complete" or duty.get("delivery") != "handed-over"
            or undeliverable_due(duty.get("accepted_at"))):
        return
    observation = duty.get("observation") or {}
    message = _delivery_peer_module()._read_pending(observation.get("transfer_ref"), roots=[store.state_root],
                                                    state_root=store.state_root)
    if _handed_session(message, observation).get("harness") == "claude":
        store.update(duty["id"], state="pending", delivery="peer-courier", cleanup="pending")


class ObligationStore:
    """Atomic intent records; immutable intent is separate from mutable progress."""

    def __init__(self, root: str | Path | None = None, *,
                 allow_state_root_creation=True):
        self.state_root = (Path(root).expanduser() if root is not None
                           else peer_state_root()).resolve(strict=False)
        self._allow_state_root_creation = bool(allow_state_root_creation)
        self.root = self.state_root / "peer-steward" / "obligations"
        try:
            base = os.stat(self.state_root, follow_symlinks=False)
            self._state_root_identity = ((base.st_dev, base.st_ino)
                                         if stat.S_ISDIR(base.st_mode) else None)
        except OSError:
            self._state_root_identity = None
        self._list_cache: dict[str, tuple[tuple[int, int, int, int, int], dict | None]] = {}
        self._directory_snapshot = None
        self._directory_stamp = None
        # record file name -> (stat signature, is-active) from the last rebuild.
        self._rebuild_verdicts: dict[str, tuple[tuple, bool]] = {}
        # record file name -> (stat signature, eligible-at ns or None) from the
        # retention sweep; records only change by replace, so an equal signature
        # means the record need not be read again.
        self._retention_memo: dict[str, tuple[tuple, int | None]] = {}
        self._discovery_metrics = {"directory_scans": 0, "directory_entries": 0,
                                   "terminal_cache_hits": 0, "stat_calls": 0,
                                   "json_reads": 0, "json_parses": 0,
                                   "active_index_scans": 0, "active_index_entries": 0,
                                   "active_full_scans": 0,
                                   "active_rebuild_reads": 0,
                                   "active_rebuild_rechecks": 0}
        self._active_list_context = None
        self._ensure_recovery_directory_fd = None

    def _state_root_identity_is_current(self) -> bool:
        expected = self._state_root_identity
        if expected is None:
            return False
        try:
            info = os.stat(self.state_root, follow_symlinks=False)
        except OSError:
            return False
        return (stat.S_ISDIR(info.st_mode)
                and (info.st_dev, info.st_ino) == expected)

    def _initialize_state_root_for_producer(self, *, create_parents=True) -> bool:
        """Initialize a genuinely absent root only on an explicit create path."""
        if self._state_root_identity is not None:
            return self._state_root_identity_is_current()
        if not self._allow_state_root_creation:
            return False
        try:
            if create_parents:
                self.state_root.mkdir(mode=0o700, parents=True, exist_ok=True)
                info = os.stat(self.state_root, follow_symlinks=False)
                if not stat.S_ISDIR(info.st_mode):
                    return False
                self._state_root_identity = (info.st_dev, info.st_ino)
                return True

            # Lifecycle recovery may create the one state-root directory it
            # owns, but only beneath a parent that is already present. Anchor
            # both mkdir and the identity read to that parent descriptor.
            parent_fd = os.open(self.state_root.parent, _DIRECTORY_FLAGS)
            try:
                try:
                    os.mkdir(self.state_root.name, 0o700, dir_fd=parent_fd)
                except FileExistsError:
                    pass
                root_fd = os.open(self.state_root.name, _DIRECTORY_FLAGS,
                                  dir_fd=parent_fd)
                try:
                    root = os.fstat(root_fd)
                    entry = os.stat(self.state_root.name, dir_fd=parent_fd,
                                    follow_symlinks=False)
                    if (not stat.S_ISDIR(root.st_mode)
                            or not stat.S_ISDIR(entry.st_mode)
                            or (root.st_dev, root.st_ino) != (entry.st_dev, entry.st_ino)):
                        return False
                    self._state_root_identity = (root.st_dev, root.st_ino)
                    return True
                finally:
                    os.close(root_fd)
            finally:
                os.close(parent_fd)
        except OSError:
            return False

    def _directory_binding_is_current(self, directory_fd) -> bool:
        """Check that an opened obligations directory is still the named one."""
        current_fd = self._obligations_fd(create=False)
        if current_fd is None:
            return False
        try:
            expected = os.fstat(directory_fd)
            current = os.fstat(current_fd)
            return (stat.S_ISDIR(expected.st_mode) and stat.S_ISDIR(current.st_mode)
                    and (expected.st_dev, expected.st_ino) == (current.st_dev, current.st_ino))
        except OSError:
            return False
        finally:
            os.close(current_fd)

    def _file_binding_is_current(self, directory_fd, file_fd, name) -> bool:
        """Check an opened lock against its name under the current store root."""
        if not self._directory_binding_is_current(directory_fd):
            return False
        try:
            held = os.fstat(file_fd)
            entry = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        except OSError:
            return False
        return (stat.S_ISREG(held.st_mode) and stat.S_ISREG(entry.st_mode)
                and (held.st_dev, held.st_ino) == (entry.st_dev, entry.st_ino))

    def begin_read_pass(self) -> None:
        """Share one discovery snapshot among lists made during a runner pass."""
        self._active_list_context = {"records": None}

    def end_read_pass(self) -> None:
        """Drop the pass snapshot so the next list observes external changes."""
        self._active_list_context = None

    def _record_path(self, duty_id: str) -> Path:
        return self.root / (_safe_id(duty_id) + ".json")

    def _obligations_fd(self, *, create=False):
        """Open the obligations directory beneath the state-root inode we saw."""
        expected = self._state_root_identity
        if expected is None:
            return None
        try:
            base_fd = os.open(self.state_root, _DIRECTORY_FLAGS)
        except OSError:
            return None
        peer_fd = None
        try:
            base = os.fstat(base_fd)
            current = os.stat(self.state_root, follow_symlinks=False)
            if ((base.st_dev, base.st_ino) != expected
                    or (current.st_dev, current.st_ino) != expected
                    or not stat.S_ISDIR(current.st_mode)):
                return None
            try:
                peer_fd = os.open("peer-steward", _DIRECTORY_FLAGS, dir_fd=base_fd)
            except FileNotFoundError:
                if not create:
                    return None
                os.mkdir("peer-steward", 0o700, dir_fd=base_fd)
                peer_fd = os.open("peer-steward", _DIRECTORY_FLAGS, dir_fd=base_fd)
            try:
                result_fd = os.open("obligations", _DIRECTORY_FLAGS, dir_fd=peer_fd)
            except FileNotFoundError:
                if not create:
                    return None
                os.mkdir("obligations", 0o700, dir_fd=peer_fd)
                result_fd = os.open("obligations", _DIRECTORY_FLAGS, dir_fd=peer_fd)
            current = os.stat(self.state_root, follow_symlinks=False)
            if (current.st_dev, current.st_ino) != expected:
                os.close(result_fd)
                return None
            return result_fd
        except FileExistsError:
            # A concurrent creator won the mkdir; reopen through O_NOFOLLOW.
            # Keep the producer's create intent: the winner may have created
            # peer-steward while obligations is still absent.
            return self._obligations_fd(create=create)
        finally:
            if peer_fd is not None:
                os.close(peer_fd)
            os.close(base_fd)

    def ensure_directory(self) -> bool:
        """Create only store children below the already-existing state root."""
        fd = self._obligations_fd(create=True)
        if fd is None:
            return False
        os.close(fd)
        return True

    def _write_record(self, path: Path, record: dict) -> None:
        root_fd = self._obligations_fd(create=True)
        if root_fd is None:
            raise ObligationError("peer-state-root-unavailable")
        active_fd = None
        pending_name = None
        try:
            active_fd = self._active_directory_fd(root_fd, create=True)
            with self._active_index_lock(active_fd):
                pending_name = self._begin_active_mutation(
                    root_fd, active_fd, path.name[:-5])
            _write_atomic(path, record, dir_fd=root_fd)
            with self._active_index_lock(active_fd):
                self._finish_active_mutation(root_fd, active_fd, path.name[:-5],
                                             record, pending_name)
                pending_name = None
        finally:
            if pending_name is not None and active_fd is not None:
                with contextlib.suppress(OSError):
                    os.unlink(pending_name, dir_fd=active_fd)
            if active_fd is not None:
                os.close(active_fd)
            os.close(root_fd)

    @staticmethod
    def _root_generation(root_fd):
        info = os.fstat(root_fd)
        return (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns)

    def _active_directory_fd(self, root_fd, *, create=False):
        try:
            return os.open("active", _DIRECTORY_FLAGS, dir_fd=root_fd)
        except FileNotFoundError:
            if not create:
                return None
            try:
                os.mkdir("active", 0o700, dir_fd=root_fd)
            except FileExistsError:
                pass
            return os.open("active", _DIRECTORY_FLAGS, dir_fd=root_fd)

    @contextmanager
    def _active_index_lock(self, active_fd):
        lock_fd = os.open(".index.lock", os.O_RDWR | os.O_CREAT
                          | getattr(os, "O_NOFOLLOW", 0), 0o600, dir_fd=active_fd)
        try:
            _ACTIVE_INDEX_FLOCK(lock_fd, fcntl.LOCK_EX)
            yield
        finally:
            _ACTIVE_INDEX_FLOCK(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)

    @staticmethod
    def _active_record(record):
        if not isinstance(record, dict):
            return False
        if record.get("state") in _PENDING_STATES:
            return True
        intent = record.get("intent") or {}
        observation = record.get("observation") or {}
        return (record.get("state") == "complete"
                and intent.get("kind") == "retire"
                and record.get("result") in {"normal-exit", "target-already-gone"}
                and observation.get("terminal_followup") != "complete")

    def _write_active_marker(self, active_fd, duty_id):
        name = _safe_id(duty_id)
        temporary = ".mark-%s.tmp" % secrets.token_hex(8)
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                     | getattr(os, "O_NOFOLLOW", 0), 0o600, dir_fd=active_fd)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(name.encode("ascii") + b"\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, name, src_dir_fd=active_fd, dst_dir_fd=active_fd)
            os.fsync(active_fd)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temporary, dir_fd=active_fd)

    def _read_active_generation(self, active_fd):
        try:
            fd = os.open(".generation", os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
                         dir_fd=active_fd)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, "rb") as handle:
            raw = handle.read(256)
        try:
            value = json.loads(raw.decode("ascii"))
            generation = value.get("root") if isinstance(value, dict) else None
            if (not isinstance(generation, list) or len(generation) != 4
                    or any(not isinstance(item, int) for item in generation)):
                return None
            return tuple(generation)
        except (UnicodeError, ValueError, TypeError):
            return None

    @staticmethod
    def _active_exists(active_fd, name):
        try:
            os.stat(name, dir_fd=active_fd, follow_symlinks=False)
            return True
        except FileNotFoundError:
            return False

    def _write_active_generation(self, root_fd, active_fd):
        value = {"schema_version": 1, "root": list(self._root_generation(root_fd))}
        payload = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("ascii") + b"\n"
        temporary = ".generation-%s.tmp" % secrets.token_hex(8)
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                     | getattr(os, "O_NOFOLLOW", 0), 0o600, dir_fd=active_fd)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, ".generation", src_dir_fd=active_fd, dst_dir_fd=active_fd)
            os.fsync(active_fd)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temporary, dir_fd=active_fd)

    def _begin_active_mutation(self, root_fd, active_fd, duty_id):
        if (self._read_active_generation(active_fd) != self._root_generation(root_fd)
                or self._active_exists(active_fd, ".rebuild")):
            self._mark_active_rebuild(active_fd)
        name = _safe_id(duty_id)
        pid_start = _proc_start_for_store(os.getpid()) or ""
        pending = ".pending-%s-%s-%s" % (
            os.getpid(), pid_start or "unknown", secrets.token_hex(6))
        payload = json.dumps({"id": name, "pid": os.getpid(),
                              "pid_start": pid_start},
                             sort_keys=True, separators=(",", ":")).encode("ascii")
        fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                     | getattr(os, "O_NOFOLLOW", 0), 0o600, dir_fd=active_fd)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            # Keep the marker visible before the record changes. Readers that
            # see a live pending writer use the active names without trusting
            # generation.
            self._write_active_marker(active_fd, name)
            os.fsync(active_fd)
        except BaseException:
            # The caller never learns this marker's name, so a failure here
            # must not leave it behind as a writer that looks alive forever.
            with contextlib.suppress(FileNotFoundError):
                os.unlink(pending, dir_fd=active_fd)
            with contextlib.suppress(OSError):
                self._mark_active_rebuild(active_fd)
            raise
        return pending

    def _finish_active_mutation(self, root_fd, active_fd, duty_id, record, pending_name):
        name = _safe_id(duty_id)
        if self._active_record(record):
            self._write_active_marker(active_fd, name)
        else:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(name, dir_fd=active_fd)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(pending_name, dir_fd=active_fd)
        # If another writer is still in flight, leave its pending marker as the
        # conservative invalidation. Its final writer publishes the generation.
        with os.scandir(active_fd) as entries:
            pending = any(entry.name.startswith(".pending-") for entry in entries)
        rebuilding = self._active_exists(active_fd, ".rebuild")
        if not pending and not rebuilding:
            self._write_active_generation(root_fd, active_fd)
        else:
            self._mark_active_rebuild(active_fd)
        os.fsync(active_fd)

    @staticmethod
    def _mark_active_rebuild(active_fd):
        try:
            fd = os.open(".rebuild", os.O_WRONLY | os.O_CREAT | os.O_EXCL
                         | getattr(os, "O_NOFOLLOW", 0), 0o600, dir_fd=active_fd)
        except FileExistsError:
            return
        with os.fdopen(fd, "wb") as handle:
            handle.write(b"rebuild\n")
            handle.flush()
            os.fsync(handle.fileno())

    def _lock(self, duty_id: str, *, create=True):
        root_fd = self._obligations_fd(create=create)
        if root_fd is None:
            raise ObligationError("peer-state-root-unavailable")
        name = _safe_id(duty_id) + ".lock"
        root_before = self._root_generation(root_fd)
        active_fd = self._active_directory_fd(root_fd, create=False)
        try:
            try:
                os.stat(name, dir_fd=root_fd, follow_symlinks=False)
                lock_preexisted = True
            except FileNotFoundError:
                lock_preexisted = False
            fd = os.open(name, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
                         0o600, dir_fd=root_fd)
            fcntl.flock(fd, fcntl.LOCK_EX)
            if not lock_preexisted and active_fd is not None:
                with self._active_index_lock(active_fd):
                    _ids, pending = self._active_names(active_fd)
                    if (not pending and not self._active_exists(active_fd, ".rebuild")
                            and self._read_active_generation(active_fd) == root_before):
                        self._write_active_generation(root_fd, active_fd)
        except Exception:
            if "fd" in locals():
                os.close(fd)
            raise
        finally:
            if active_fd is not None:
                os.close(active_fd)
            os.close(root_fd)
        return fd

    def get(self, duty_id: str) -> dict | None:
        return _read_record(self._record_path(duty_id))

    def message_delivery_terminal(self, message: dict, states=("complete", "cancelled"),
                                  *, active_recipient=None) -> bool:
        """Read the exact message duty, which may have settled without a receipt.

        Compatibility bool: an unreadable duty record reads as not terminal.
        Callers that must tell an unreadable duty from a missing one use
        message_delivery_terminal_strict instead.
        """
        try:
            return self.message_delivery_terminal_strict(message, states, active_recipient=active_recipient)
        except (OSError, ValueError):
            return False

    def message_delivery_terminal_strict(self, message: dict, states=("complete", "cancelled"),
                                         *, active_recipient=None) -> bool:
        """Exact-duty terminal check that raises on an unreadable duty record.

        A genuinely missing duty (get returns None) is False (deliverable); only
        a read failure propagates, so callers can hold the row for a later retry
        instead of sending on an unknown duty state.

        A native hook can supply its own active recipient to let that same
        session consume a pending transfer cancelled solely because it ended.
        """
        duty_id = "message-" + message["ref"]
        record = self.get(duty_id)
        return (record is not None and record.get("id") == duty_id
                and record.get("state") in states
                and record["intent"].get("kind") == "message"
                and _message_intent_matches_transfer(record, message)
                and not (message.get("state") == "pending"
                         and _message_cancelled_for_recipient_end(record, message, active_recipient)))

    @staticmethod
    def _list_signature(path: Path):
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode):
            raise ObligationError("peer-obligation-record-invalid")
        if not stat.S_ISREG(info.st_mode):
            return None
        return (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size)

    def _read_list_record(self, path: Path):
        key = str(path)
        for _attempt in range(3):
            try:
                before = self._list_signature(path)
            except FileNotFoundError:
                self._list_cache.pop(key, None)
                return None
            self._discovery_metrics["stat_calls"] += 1
            if before is None:
                self._list_cache.pop(key, None)
                return None
            cached = self._list_cache.get(key)
            if cached is not None and cached[0] == before:
                return cached[1]

            self._list_cache.pop(key, None)
            self._discovery_metrics["json_reads"] += 1
            self._discovery_metrics["json_parses"] += 1
            record = _read_record(path)
            try:
                after = self._list_signature(path)
            except FileNotFoundError:
                self._list_cache.pop(key, None)
                return None
            self._discovery_metrics["stat_calls"] += 1
            if before == after:
                self._list_cache[key] = (after, copy.deepcopy(record))
                return record
        self._list_cache.pop(key, None)
        raise ObligationError("peer-obligation-list-unstable")

    def discovery_metrics(self) -> dict[str, int]:
        return dict(self._discovery_metrics)

    def reset_discovery_metrics(self) -> None:
        for key in self._discovery_metrics:
            self._discovery_metrics[key] = 0

    def _active_names(self, active_fd):
        ids = []
        live_pending = False
        stale_pending = False
        with os.scandir(active_fd) as entries:
            for entry in entries:
                name = entry.name
                if name.startswith(".pending-"):
                    try:
                        fd = os.open(name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
                                     dir_fd=active_fd)
                        with os.fdopen(fd, "rb") as handle:
                            value = json.loads(handle.read(4097).decode("ascii"))
                        pid = value.get("pid") if isinstance(value, dict) else None
                        expected = value.get("pid_start") if isinstance(value, dict) else None
                        current = (_proc_start_for_store(pid)
                                   if isinstance(pid, int) and not isinstance(pid, bool) else None)
                        if not expected or current == str(expected):
                            live_pending = True
                        else:
                            os.unlink(name, dir_fd=active_fd)
                            stale_pending = True
                    except (OSError, UnicodeError, ValueError, TypeError):
                        # An empty or torn marker (its writer died between
                        # create and write) still names its writer.
                        if _pending_name_writer_gone(name):
                            with contextlib.suppress(FileNotFoundError):
                                os.unlink(name, dir_fd=active_fd)
                            stale_pending = True
                        else:
                            live_pending = True
                    continue
                if name.startswith("."):
                    continue
                try:
                    ids.append(_safe_id(name))
                except ObligationError:
                    continue
        if stale_pending:
            self._mark_active_rebuild(active_fd)
        return tuple(ids), live_pending

    def _cached_list_record(self, key: str):
        """The cached record of one unchanged file, or ``_UNCACHED``.

        The active-index read stats every listed record on every pass; this is
        the same stat signature ``_read_list_record`` compares, taken on the
        record's path string so an unchanged file costs one ``lstat`` instead
        of a ``Path`` construction per record.
        """
        cached = self._list_cache.get(key)
        if cached is None:
            return _UNCACHED
        try:
            info = os.lstat(key)
        except OSError:
            return _UNCACHED
        if not stat.S_ISREG(info.st_mode):
            return _UNCACHED
        self._discovery_metrics["stat_calls"] += 1
        if cached[0] != (info.st_dev, info.st_ino, info.st_mtime_ns,
                         info.st_ctime_ns, info.st_size):
            return _UNCACHED
        return cached[1]

    def _read_active_records(self, root_fd, active_fd, *, live_pending=False):
        ids, live_pending = self._active_names(active_fd)
        self._discovery_metrics["active_index_scans"] += 1
        self._discovery_metrics["active_index_entries"] += len(ids)
        output = {}
        stale = []
        prefix = os.path.join(str(self.root), "")
        for duty_id in ids:
            key = prefix + duty_id + ".json"
            record = self._cached_list_record(key)
            if record is _UNCACHED:
                try:
                    record = self._read_list_record(Path(key))
                except ObligationError:
                    continue
            if record is None:
                continue
            if not self._active_record(record):
                stale.append(duty_id)
                if not live_pending:
                    continue
            output[key] = record
        if stale and not live_pending:
            # A stale marker means a writer crashed between record and index
            # updates. Rebuild under the index lock on the next pass.
            self._mark_active_rebuild(active_fd)
        return output

    @staticmethod
    def _rebuild_collect(root_fd):
        """Stat signature of every regular ``.json`` record, no content read."""
        signatures = {}
        with os.scandir(root_fd) as entries:
            for entry in entries:
                if not entry.name.endswith(".json"):
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if not stat.S_ISREG(info.st_mode):
                    continue
                signatures[entry.name] = (info.st_dev, info.st_ino, info.st_mtime_ns,
                                          info.st_ctime_ns, info.st_size)
        return signatures

    def _rebuild_load(self, root_fd, name, signature):
        """``(signature, record-or-None, active)`` for one record file.

        A record whose signature matches the last verdict is not read again:
        records only ever change by replace, so an equal signature means equal
        content. Only active records are kept in memory (``_list_cache``).
        """
        key = os.path.join(str(self.root), name)
        verdict = self._rebuild_verdicts.get(name)
        if verdict is not None and verdict[0] == signature:
            if not verdict[1]:
                return signature, None, False
            cached = self._list_cache.get(key)
            if cached is not None and cached[0] == signature and cached[1] is not None:
                return signature, cached[1], True
        self._discovery_metrics["active_rebuild_reads"] += 1
        try:
            record = _read_record(self.root / name)
        except ObligationError:
            record = None
        try:
            info = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
            after = (info.st_dev, info.st_ino, info.st_mtime_ns,
                     info.st_ctime_ns, info.st_size)
        except OSError:
            after = None
        active = record is not None and self._active_record(record)
        if after != signature:
            # Changed while being read: keep the content for this pass but never
            # trust it later; the settle re-check reads the file again.
            self._rebuild_verdicts.pop(name, None)
            self._list_cache.pop(key, None)
            return None, record, active
        self._rebuild_verdicts[name] = (signature, active)
        if active:
            self._list_cache[key] = (signature, copy.deepcopy(record))
        else:
            self._list_cache.pop(key, None)
        return signature, record, active

    @staticmethod
    def _rebuild_differs(state, signatures):
        """True when a name was added or replaced, or an active one vanished."""
        for name, signature in signatures.items():
            held = state.get(name)
            if held is None or held[0] != signature:
                return True
        return any(held[2] for name, held in state.items() if name not in signatures)

    def _rebuild_active_index(self, root_fd, active_fd):
        with self._active_index_lock(active_fd):
            _ids, pending = self._active_names(active_fd)
            if pending:
                return self._read_active_records(root_fd, active_fd, live_pending=True)
            self._discovery_metrics["active_full_scans"] += 1
            self._discovery_metrics["directory_scans"] += 1
            signatures = self._rebuild_collect(root_fd)
            self._discovery_metrics["directory_entries"] += len(signatures)
            state = {name: self._rebuild_load(root_fd, name, signature)
                     for name, signature in signatures.items()}
            for name in set(self._rebuild_verdicts) - set(signatures):
                self._rebuild_verdicts.pop(name, None)

            def active_records():
                return {str(self.root / name): held[1] for name, held in state.items()
                        if held[2]}

            settled = False
            for _round in range(_REBUILD_SETTLE_ROUNDS):
                self._discovery_metrics["active_rebuild_rechecks"] += 1
                signatures = self._rebuild_collect(root_fd)
                differs = self._rebuild_differs(state, signatures)
                for name in set(state) - set(signatures):
                    del state[name]
                    self._rebuild_verdicts.pop(name, None)
                for name, signature in signatures.items():
                    held = state.get(name)
                    if held is None or held[0] != signature:
                        state[name] = self._rebuild_load(root_fd, name, signature)
                if not differs:
                    settled = True
                    break
            if not settled:
                self._mark_active_rebuild(active_fd)
                return active_records()
            current_ids, pending = self._active_names(active_fd)
            if pending:
                self._mark_active_rebuild(active_fd)
                return self._read_active_records(root_fd, active_fd, live_pending=True)
            wanted = {name[:-5] for name, held in state.items() if held[2]}
            for duty_id in set(current_ids) - wanted:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(duty_id, dir_fd=active_fd)
            for duty_id in wanted - set(current_ids):
                self._write_active_marker(active_fd, duty_id)
            with contextlib.suppress(FileNotFoundError):
                os.unlink(".rebuild", dir_fd=active_fd)
            self._write_active_generation(root_fd, active_fd)
            # A file that appeared in the folder (a fresh ``.lock``) does not
            # change any record; only a changed record voids the generation.
            if self._rebuild_differs(state, self._rebuild_collect(root_fd)):
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(".generation", dir_fd=active_fd)
                self._mark_active_rebuild(active_fd)
            return active_records()

    def _read_active_without_index(self, root_fd):
        """Read active records without creating the index a reader never owns.

        A reader must not materialize ``obligations/active`` (or the state root
        above it) after a fixture removed the root while the process was still
        alive. Without an index the bounded record scan is authoritative; the
        next writer creates the index as part of its own mutation.
        """
        output = {}
        with os.scandir(root_fd) as entries:
            for entry in entries:
                if not entry.name.endswith(".json"):
                    continue
                try:
                    record = self._read_list_record(self.root / entry.name)
                except ObligationError:
                    continue
                if record is not None and self._active_record(record):
                    output[str(self.root / entry.name)] = record
        return output

    def _discover_active(self, root_fd, *, fast_active_only=False):
        active_fd = self._active_directory_fd(root_fd, create=False)
        if active_fd is None:
            return self._read_active_without_index(root_fd)
        try:
            _ids, pending = self._active_names(active_fd)
            if pending or fast_active_only:
                return self._read_active_records(root_fd, active_fd, live_pending=pending)
            generation = self._read_active_generation(active_fd)
            root_generation = self._root_generation(root_fd)
            if (generation != root_generation
                    or self._active_exists(active_fd, ".rebuild")):
                return self._rebuild_active_index(root_fd, active_fd)
            return self._read_active_records(root_fd, active_fd)
        finally:
            os.close(active_fd)

    def _discover(self, *, cached_terminal=True, force_terminal=False,
                  fast_active_only=False):
        root_fd = self._obligations_fd(create=False)
        if root_fd is None:
            self._list_cache.clear()
            self._directory_snapshot = None
            self._directory_stamp = None
            return {}
        try:
            if cached_terminal and not force_terminal:
                return self._discover_active(root_fd, fast_active_only=fast_active_only)
            before = os.fstat(root_fd)
            stamp = (before.st_dev, before.st_ino, before.st_mtime_ns, before.st_ctime_ns)
            rescan = self._directory_snapshot is None or stamp != self._directory_stamp
            if rescan:
                self._discovery_metrics["directory_scans"] += 1
                current = {}
                with os.scandir(root_fd) as entries:
                    for entry in entries:
                        if not entry.name.endswith(".json"):
                            continue
                        self._discovery_metrics["directory_entries"] += 1
                        inode = entry.inode()
                        prior = (self._directory_snapshot or {}).get(entry.name)
                        prior_record = prior[1] if prior and prior[0] == inode else None
                        is_terminal = bool(prior_record and prior_record.get("state")
                                           in {"complete", "cancelled"})
                        if (cached_terminal and not force_terminal and is_terminal):
                            record = prior_record
                            self._discovery_metrics["terminal_cache_hits"] += 1
                        else:
                            record = self._read_list_record(self.root / entry.name)
                        current[entry.name] = (inode, record)
                after = os.fstat(root_fd)
                after_stamp = (after.st_dev, after.st_ino, after.st_mtime_ns, after.st_ctime_ns)
                self._directory_snapshot = current
                self._directory_stamp = after_stamp if after_stamp == stamp else None
                present = {str(self.root / name) for name in current}
                for stale in set(self._list_cache).difference(present):
                    self._list_cache.pop(stale, None)
            else:
                current = dict(self._directory_snapshot)
                for name, (inode, record) in tuple(current.items()):
                    terminal = bool(record and record.get("state")
                                    in {"complete", "cancelled"})
                    if terminal and cached_terminal and not force_terminal:
                        self._discovery_metrics["terminal_cache_hits"] += 1
                    else:
                        current[name] = (inode, self._read_list_record(self.root / name))
                self._directory_snapshot = current
            return {str(self.root / name): record for name, (_inode, record) in current.items()}
        finally:
            os.close(root_fd)

    def _selected_records(self, states, kinds, cached_terminal, fast_active_only):
        """The stored records ``list`` selects, uncopied; read once per runner pass."""
        explicit_states = states is not None
        wanted = set(_PENDING_STATES if states is None else states)
        wanted_kinds = None if kinds is None else set(kinds)
        context = self._active_list_context
        if context is not None and context["records"] is not None:
            records = context["records"]
        else:
            records = self._discover(
                cached_terminal=(not explicit_states or cached_terminal
                                 or not bool(wanted & {"complete", "cancelled"})),
                force_terminal=(explicit_states and not cached_terminal
                                and bool(wanted & {"complete", "cancelled"})),
                fast_active_only=fast_active_only)
            if context is not None:
                context["records"] = records
        for record in records.values():
            followup = bool(
                states is None and record is not None
                and record.get("state") == "complete"
                and (record.get("intent") or {}).get("kind") == "retire"
                and record.get("result") in {"normal-exit", "target-already-gone"}
                and (record.get("observation") or {}).get("terminal_followup") != "complete")
            if (record is not None and (record.get("state") in wanted or followup)
                    and (wanted_kinds is None
                         or (record.get("intent") or {}).get("kind") in wanted_kinds)):
                yield record

    def list(self, *, states: Iterable[str] | None = None,
             kinds: Iterable[str] | None = None,
             cached_terminal: bool = False,
             fast_active_only: bool = False) -> list[dict]:
        return [copy.deepcopy(record) for record in self._selected_records(
            states, kinds, cached_terminal, fast_active_only)]

    def has_active(self, *, kinds: Iterable[str] | None = None) -> bool:
        """Whether ``list(kinds=kinds, fast_active_only=True)`` would be non-empty.

        The runner-start checks need only that answer; this reads the same records
        without copying them. Outside a runner pass it consults only the active markers.
        Inside one it shares the pass's snapshot, and when that is empty it takes the
        full read the pass's next ``list`` takes: a fast-only read never becomes the
        snapshot that a later full recovery read of the same pass would reuse."""
        fast_only = self._active_list_context is None
        return any(True for _record in self._selected_records(None, kinds, False, fast_only))

    @staticmethod
    def _terminal_time_ns(record):
        value = record.get("terminal_at")
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            value = record.get("updated_at")
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            return None
        return int(value * 1_000_000_000)

    def _registered_source_settled(self, record):
        """Require the exact registered delivery source before pruning history."""
        try:
            from dispatch_completion_join import current_attempt_row
            import dispatch_pending_delivery as pending

            intent = record.get("intent") or {}
            identity = intent.get("identity") or {}
            jobs = Path(identity["jobs"])
            attempt_id = identity["attempt_id"]
            row = current_attempt_row(jobs, attempt_id)
            if row is None or row.attempt_id != attempt_id:
                return False
            notice_id = intent.get("notice_delivery_id")
            if not notice_id and row.status == "done" and row.metadata.get(
                    "delivery_intent") != "1":
                return record.get("delivery") in {"not-required", "acknowledged"}
            delivery_id = notice_id or row.metadata.get("delivery_id")
            storage = row.metadata.get("parent_sid")
            if not isinstance(delivery_id, str) or not delivery_id or not storage:
                return False
            exact = pending.read(jobs.parent, storage, delivery_id)
            if not exact or exact.get("state") not in {"acked", "rejected", "expired"}:
                return False
            if notice_id:
                if exact.get("receipt_digest") != intent.get("notice_digest"):
                    return False
            elif (exact.get("receipt_digest") != row.metadata.get("delivery_receipt_digest")
                    or (exact.get("row_revisions") or {}).get(attempt_id)
                        != row.metadata.get("delivery_row_revision")):
                return False
            pending.received_ack_identity(exact, storage, delivery_id)
            return True
        except (OSError, ValueError, KeyError, TypeError, RuntimeError):
            return False

    def _terminal_source_settled(self, record, now_ns):
        state = record.get("state")
        if state not in {"complete", "cancelled"}:
            return False
        ended_ns = self._terminal_time_ns(record)
        if ended_ns is None:
            return False
        kind = (record.get("intent") or {}).get("kind")
        if kind == "readiness-observation":
            if now_ns - ended_ns < _READINESS_RETENTION_NS:
                return False
            try:
                import shared_readiness
                return not shared_readiness.consumer_is_current(
                    (record.get("intent") or {}).get("identity"))
            except (OSError, ValueError, TypeError):
                return False
        if now_ns - ended_ns < _OBLIGATION_RETENTION_NS:
            return False
        if kind == "registered-batch":
            return self._registered_source_settled(record)
        if kind == "run-notice":
            identity = (record.get("intent") or {}).get("identity") or {}
            delivery_id = (record.get("intent") or {}).get("delivery_id")
            storage = identity.get("storage_recipient")
            try:
                import dispatch_pending_delivery as pending
                exact = pending.read(self.state_root, storage, delivery_id)
                return bool(exact and exact.get("state") in {"acked", "rejected", "expired"})
            except (OSError, ValueError, TypeError, KeyError, RuntimeError):
                return False
        if kind == "message" and state == "complete":
            observation = record.get("observation") or {}
            receipt = observation.get("receiver_receipt") or {}
            # Keep the duty when its only evidence is a cancellation: a late
            # exact receipt may still need to attach to this stable ref.
            return (record.get("delivery") == "acknowledged"
                    and isinstance(receipt.get("ref"), str)
                    and receipt.get("ref") == ((record.get("intent") or {}).get("ref")
                                                 or observation.get("transfer_ref")))
        if kind == "retire":
            return ((record.get("observation") or {}).get("terminal_followup")
                    == "complete")
        return False

    def _retention_eligible_ns(self, name):
        """Time a record becomes old enough to prune, read without the duty lock.

        ``None`` means it cannot be pruned as it stands (not terminal, no
        terminal time, or unreadable). The authoritative decision stays under
        the lock in ``prune_terminal_obligations``; this only lets a young or
        unfinished record be skipped without a flock.
        """
        try:
            record = _read_record(self.root / name)
        except ObligationError:
            return None
        if not record or record.get("state") not in {"complete", "cancelled"}:
            return None
        ended_ns = self._terminal_time_ns(record)
        if ended_ns is None:
            return None
        kind = (record.get("intent") or {}).get("kind")
        retention = (_READINESS_RETENTION_NS if kind == "readiness-observation"
                     else _OBLIGATION_RETENTION_NS)
        return ended_ns + retention

    def prune_terminal_obligations(self, *, now=None, time_budget=0.1):
        """Prune terminal records within a time budget, resuming from a cursor.

        The pass ends at the time budget or the end of the name list. A budget
        stop leaves ``backlog`` set so the next call continues at once instead
        of waiting out the due interval; a finished sweep rests for it.
        """
        root_fd = self._obligations_fd(create=False)
        if root_fd is None:
            return {"status": "state-root-unavailable", "examined": 0, "removed": 0}
        try:
            now_ns = int((time.time() if now is None else float(now)) * 1_000_000_000)
            fresh = {"last_pass_ns": 0, "cursor": "", "backlog": False}
            try:
                cursor_fd = os.open("retention.cursor", os.O_RDONLY
                                    | getattr(os, "O_NOFOLLOW", 0), dir_fd=root_fd)
            except FileNotFoundError:
                state = dict(fresh)
            else:
                with os.fdopen(cursor_fd, "rb") as handle:
                    raw = handle.read(4097)
                try:
                    state = json.loads(raw.decode("utf-8"))
                except (UnicodeError, ValueError):
                    state = dict(fresh)
                if (not isinstance(state, dict)
                        or not isinstance(state.get("last_pass_ns"), int)
                        or not isinstance(state.get("cursor", ""), str)
                        or not isinstance(state.get("backlog", False), bool)):
                    state = dict(fresh)
            backlog = bool(state.get("backlog", False))
            if not backlog and now_ns - state["last_pass_ns"] < _RETENTION_DUE_NS:
                return {"status": "not-due", "examined": 0, "removed": 0,
                        "cursor": state.get("cursor", ""), "backlog": False}

            with os.scandir(root_fd) as entries:
                names = sorted(entry.name for entry in entries
                               if entry.name.endswith(".json"))
            pending_names = [name for name in names if name > state.get("cursor", "")]
            if not pending_names:
                pending_names = names
            for gone in set(self._retention_memo) - set(names):
                self._retention_memo.pop(gone, None)
            removed = 0
            examined = 0
            last_name = None
            finished = True
            deadline = time.monotonic() + max(0.0, float(time_budget))
            for name in pending_names:
                if time.monotonic() >= deadline:
                    finished = False
                    break
                duty_id = name[:-5]
                last_name = name
                try:
                    duty_id = _safe_id(duty_id)
                    before = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
                except (OSError, ObligationError):
                    examined += 1
                    continue
                examined += 1
                if not stat.S_ISREG(before.st_mode):
                    continue
                signature = (before.st_dev, before.st_ino, before.st_mtime_ns,
                             before.st_ctime_ns, before.st_size)
                memo = self._retention_memo.get(name)
                if memo is not None and memo[0] == signature:
                    eligible_ns = memo[1]
                else:
                    eligible_ns = self._retention_eligible_ns(name)
                    self._retention_memo[name] = (signature, eligible_ns)
                if eligible_ns is None or now_ns < eligible_ns:
                    continue
                lock_fd = None
                try:
                    lock_fd = self._lock(duty_id, create=False)
                    current = self.get(duty_id)
                    if not current or not self._terminal_source_settled(current, now_ns):
                        continue
                    current_stat = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
                    if ((current_stat.st_dev, current_stat.st_ino)
                            != (before.st_dev, before.st_ino)
                            or not stat.S_ISREG(current_stat.st_mode)):
                        continue
                    live_fd = self._obligations_fd(create=False)
                    if live_fd is None:
                        break
                    try:
                        live = os.fstat(live_fd)
                        original = os.fstat(root_fd)
                        if (live.st_dev, live.st_ino) != (original.st_dev, original.st_ino):
                            break
                        os.unlink(name, dir_fd=live_fd)
                        removed += 1
                    finally:
                        os.close(live_fd)
                    self._list_cache.pop(str(self.root / name), None)
                    self._rebuild_verdicts.pop(name, None)
                    self._retention_memo.pop(name, None)
                    if self._directory_snapshot is not None:
                        self._directory_snapshot.pop(name, None)
                except (OSError, ObligationError):
                    continue
                finally:
                    if lock_fd is not None:
                        os.close(lock_fd)

            cursor = last_name if (not finished and last_name) else (
                "" if finished else state.get("cursor", ""))
            backlog = not finished
            payload = json.dumps({"backlog": backlog, "cursor": cursor,
                                  "last_pass_ns": now_ns},
                                 sort_keys=True, separators=(",", ":")).encode() + b"\n"
            temporary = ".retention-%s.tmp" % secrets.token_hex(8)
            temp_fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                              | getattr(os, "O_NOFOLLOW", 0), 0o600, dir_fd=root_fd)
            try:
                with os.fdopen(temp_fd, "wb") as handle:
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, "retention.cursor",
                           src_dir_fd=root_fd, dst_dir_fd=root_fd)
                # One directory fsync for the whole pass: it makes this pass's
                # unlinks and the cursor durable together.
                os.fsync(root_fd)
            finally:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(temporary, dir_fd=root_fd)
            active_fd = self._active_directory_fd(root_fd, create=False)
            if active_fd is not None:
                try:
                    _ids, pending = self._active_names(active_fd)
                    if not pending and not self._active_exists(active_fd, ".rebuild"):
                        self._write_active_generation(root_fd, active_fd)
                finally:
                    os.close(active_fd)
            try:
                info = os.fstat(root_fd)
                self._directory_stamp = (info.st_dev, info.st_ino,
                                         info.st_mtime_ns, info.st_ctime_ns)
            except OSError:
                self._directory_stamp = None
            return {"status": "complete", "examined": examined,
                    "removed": removed, "cursor": cursor, "backlog": backlog}
        finally:
            os.close(root_fd)

    def _invalidate_list_record(self, duty_id: str) -> None:
        path = self._record_path(duty_id)
        key = str(path)
        self._list_cache.pop(key, None)
        context = self._active_list_context
        if context is None:
            return
        context["records"] = None

    def create(self, duty_id: str, kind: str, identity: dict, intent: dict) -> dict:
        duty_id = _safe_id(duty_id)
        if kind not in _DUTY_KINDS or not isinstance(identity, dict) or not isinstance(intent, dict):
            raise ObligationError("peer-obligation-intent-invalid")
        if not self._initialize_state_root_for_producer():
            raise ObligationError("peer-state-root-unavailable")
        path = self._record_path(duty_id)
        fd = self._lock(duty_id)
        try:
            current = _read_record(path)
            immutable = {"kind": kind, "identity": identity, **intent}
            if current is not None:
                if current.get("intent") != immutable:
                    raise ObligationError("peer-obligation-intent-conflict")
                return current
            record = {"schema_version": SCHEMA_VERSION, "id": duty_id,
                      "intent": immutable, "state": "pending", "revision": 1,
                      "accepted_at": time.time(), "updated_at": time.time(),
                      "observation": None, "result": None, "delivery": "pending",
                      "cleanup": "pending"}
            self._write_record(path, record)
        finally:
            os.close(fd)
            self._invalidate_list_record(duty_id)
        # The runner rests between passes; new work is what ends that rest.
        from shared_readiness import wake_runner
        wake_runner(self.root)
        return record

    def retain_native_receiving_turn(self, duty_id: str, binding: dict, *,
                                     request_context: str | None = None,
                                     holder: list | None = None) -> dict | None:
        """Atomically retain a Codex receive binding and its optional hook prompt."""
        path = self._record_path(duty_id)
        fd = self._lock(duty_id)
        try:
            record = _read_record(path)
            if record is None:
                raise ObligationError("peer-obligation-missing")
            if record.get("state") in {"complete", "cancelled"}:
                return record
            observation = dict(record.get("observation") or {})
            existing_binding = observation.get("native_receiving_turn")
            if existing_binding is not None and existing_binding != binding:
                return None
            observation["native_receiving_turn"] = binding
            if holder:
                observation["holder"] = list(holder)

            context_applied = False
            if request_context is not None:
                bound_context = {
                    "source": "codex-userprompt-submit",
                    "thread_id": binding["thread_id"],
                    "turn_id": binding["turn_id"],
                    "delivery_id": binding["delivery_id"],
                    "receipt_digest": binding["receipt_digest"],
                    "row_revision": binding["row_revision"],
                }
                if isinstance(request_context, str) and request_context:
                    candidate_context = {**bound_context, "status": "available",
                                         "text": request_context}
                else:
                    candidate_context = {**bound_context, "status": "unavailable",
                                         "reason": "hook-prompt-empty-or-invalid"}
                existing_context = observation.get("native_request_context")
                existing_valid = (isinstance(existing_context, dict)
                                  and existing_context.get("status") == "available"
                                  and isinstance(existing_context.get("text"), str))
                incoming_valid = candidate_context["status"] == "available"
                applied = existing_context is None or (incoming_valid and not existing_valid)
                if applied:
                    observation["native_request_context"] = candidate_context
                    context_applied = True
                elif incoming_valid and existing_valid and existing_context != candidate_context:
                    observation["native_request_context_conflict"] = True

                proposed = {**record, "observation": observation}
                serialized_size = len(json.dumps(
                    proposed, ensure_ascii=False, sort_keys=True,
                    separators=(",", ":")).encode("utf-8")) + 1
                # Reserve one maximum-size queue body plus observation metadata.
                if (serialized_size > _MAX_RECORD_BYTES - 20 * 1024
                        and applied and incoming_valid):
                    observation["native_request_context"] = {
                        **bound_context, "status": "unavailable",
                        "reason": "hook-prompt-exceeds-obligation-record-limit",
                    }

            proposed = {**record, "observation": observation}
            serialized_size = len(json.dumps(
                proposed, ensure_ascii=False, sort_keys=True,
                separators=(",", ":")).encode("utf-8")) + 1
            if serialized_size > _MAX_RECORD_BYTES:
                # Optional prompt context must never make an otherwise readable
                # duty exceed the existing record limit.
                observation.pop("native_request_context_conflict", None)
                if context_applied:
                    observation.pop("native_request_context", None)
                proposed["observation"] = observation
                serialized_size = len(json.dumps(
                    proposed, ensure_ascii=False, sort_keys=True,
                    separators=(",", ":")).encode("utf-8")) + 1
                if serialized_size > _MAX_RECORD_BYTES:
                    return None
            if observation != record.get("observation"):
                record["observation"] = observation
                record["revision"] = int(record.get("revision", 0)) + 1
                record["updated_at"] = time.time()
                self._write_record(path, record)
            return record
        finally:
            os.close(fd)
            self._invalidate_list_record(duty_id)

    def prepare_native_continuation(self, duty_id: str, *, continuation_id: str,
                                    source_turn_id: str, source: dict,
                                    message: str) -> tuple[dict, dict]:
        """Persist the first body for this continuation ID under the duty lock."""
        path = self._record_path(duty_id)
        fd = self._lock(duty_id)
        try:
            record = _read_record(path)
            if record is None:
                raise ObligationError("peer-obligation-missing")
            if record.get("state") in {"complete", "cancelled"}:
                raise ObligationError("native-continuation-duty-settled")
            observation = dict(record.get("observation") or {})
            prepared = observation.get("continuation_prepared")
            if (isinstance(prepared, dict) and prepared.get("id") == continuation_id
                    and isinstance(prepared.get("message"), str)):
                return record, prepared
            prepared = {"id": continuation_id, "source_turn_id": source_turn_id,
                        "message": message}
            observation.update({
                "continuation_id": continuation_id,
                "continuation_source_turn": source_turn_id,
                "continuation_source": source,
                "continuation_prepared": prepared,
                "reason": "native-continuation-prepared",
            })
            proposed = {**record, "observation": observation,
                        "state": "pending", "delivery": "pending"}
            size = len(json.dumps(proposed, ensure_ascii=False, sort_keys=True,
                                  separators=(",", ":")).encode("utf-8")) + 1
            if size > _MAX_RECORD_BYTES:
                raise ObligationError("native-continuation-preparation-exceeds-record-limit")
            record["observation"] = observation
            record["state"] = "pending"
            record["delivery"] = "pending"
            record["revision"] = int(record.get("revision", 0)) + 1
            record["updated_at"] = time.time()
            self._write_record(path, record)
            return record, prepared
        finally:
            os.close(fd)
            self._invalidate_list_record(duty_id)

    def update(self, duty_id: str, *, state: str | None = None,
               observation: dict | None = None, result: str | None = None,
               delivery: str | None = None, cleanup: str | None = None,
               observer_error: str | None = None,
               expected_phases: set[str] | None = None,
               skip_unchanged: bool = False) -> dict:
        if state is not None and state not in _PENDING_STATES | {"complete", "cancelled"}:
            raise ObligationError("peer-obligation-state-invalid")
        path = self._record_path(duty_id)
        fd = self._lock(duty_id)
        try:
            record = _read_record(path)
            if record is None:
                raise ObligationError("peer-obligation-missing")
            if expected_phases is not None and (
                    record.get("state") in {"complete", "cancelled"}
                    or (record.get("observation") or {}).get("phase", "waiting")
                    not in expected_phases):
                return record
            if observer_error is not None:
                # Error observation cannot undo a claimed side effect or reopen
                # a fulfilled duty. Merge the checkpoint under the same lock.
                if record.get("state") in {"complete", "cancelled"}:
                    return record
                # A plain observer failure marks the duty unknown. A supplied
                # availability observation leaves its current state intact.
                state = "unknown" if observation is None else state
                # Availability facts supplement the freshest checkpoint. They
                # must not replace a transfer/receipt (or its recipient) written
                # by another courier after this observer read the duty.
                observation = {**(observation or {}), **(record.get("observation") or {}),
                               "reason": observer_error}
            if observation is not None:
                current_observation = record.get("observation") or {}
                observation = dict(observation)
                for key in ("native_receiving_turn", "native_request_context",
                            "native_request_context_conflict"):
                    if key in current_observation:
                        observation[key] = current_observation[key]
                if "follows" in current_observation:
                    # The words already on their way to another server stay what they were.
                    observation.setdefault("follows", current_observation["follows"])
                if "retire_held_told" in current_observation:
                    # A later wait replaces the observation, not what was already reported.
                    observation.setdefault("retire_held_told",
                                           current_observation["retire_held_told"])
                current_prepared = current_observation.get("continuation_prepared")
                if isinstance(current_prepared, dict):
                    observation["continuation_prepared"] = current_prepared
                    for key in ("continuation_id", "continuation_source_turn",
                                "continuation_source"):
                        if key in current_observation:
                            observation[key] = current_observation[key]
            if result is not None and record.get("result") not in {None, result}:
                raise ObligationError("peer-obligation-result-conflict")
            changed = False
            if state is not None and record.get("state") != state:
                record["state"] = state
                changed = True
            if observation is not None and record.get("observation") != observation:
                record["observation"] = observation
                changed = True
            if result is not None and record.get("result") != result:
                record["result"] = result
                changed = True
            if delivery is not None and record.get("delivery") != delivery:
                record["delivery"] = delivery
                changed = True
            if cleanup is not None and record.get("cleanup") != cleanup:
                record["cleanup"] = cleanup
                changed = True
            if skip_unchanged and not changed:
                return record
            record["revision"] = int(record.get("revision", 0)) + 1
            record["updated_at"] = time.time()
            self._write_record(path, record)
            return record
        finally:
            os.close(fd)
            self._invalidate_list_record(duty_id)

    def update_message_checkpoint(self, duty_id: str, *, expected_revision: int,
                                  state: str | None = None,
                                  observation: dict | None = None,
                                  result: str | None = None,
                                  delivery: str | None = None,
                                  cleanup: str | None = None,
                                  skip_unchanged: bool = False) -> dict:
        """Apply one message observation only to the row this pass inspected."""
        if state is not None and state not in _PENDING_STATES | {"complete", "cancelled"}:
            raise ObligationError("peer-obligation-state-invalid")
        path = self._record_path(duty_id)
        fd = self._lock(duty_id)
        try:
            record = _read_record(path)
            if record is None:
                raise ObligationError("peer-obligation-missing")
            if (record.get("intent", {}).get("kind") != "message"
                    or record.get("state") in {"complete", "cancelled"}
                    or record.get("revision") != expected_revision):
                return record
            if result is not None and record.get("result") not in {None, result}:
                raise ObligationError("peer-obligation-result-conflict")
            if observation is not None:
                current = record.get("observation") or {}
                observation = dict(observation)
                for key in ("native_receiving_turn", "native_request_context",
                            "native_request_context_conflict", "continuation_prepared",
                            "continuation_id", "continuation_source_turn",
                            "continuation_source"):
                    if key in current:
                        observation[key] = current[key]
            changed = False
            for key, value in (("state", state), ("observation", observation),
                               ("result", result), ("delivery", delivery),
                               ("cleanup", cleanup)):
                if value is not None and record.get(key) != value:
                    record[key] = value
                    changed = True
            if skip_unchanged and not changed:
                return record
            record["revision"] = int(record.get("revision", 0)) + 1
            record["updated_at"] = time.time()
            self._write_record(path, record)
            return record
        finally:
            os.close(fd)
            self._invalidate_list_record(duty_id)

    def acknowledge_message_receipt(self, duty_id: str, message: dict,
                                    recipient: dict) -> bool:
        """Attach an exact receiver receipt, settling an ended session's recovered delivery."""
        if not isinstance(message, dict) or message.get("state") != "received":
            return False
        ref = message.get("ref")
        body_digest = message.get("body_sha256")
        if not isinstance(ref, str) or not isinstance(body_digest, str):
            return False
        proof = message.get("exact_receiver_receipt")
        binding = proof.get("recipient_binding") if isinstance(proof, dict) else None
        effective = proof.get("effective_recipient") if isinstance(proof, dict) else None
        if (not isinstance(proof, dict)
                or (proof.get("receipt_type"), proof.get("provenance")) not in {
                    ("exact-peer-ref", _MESSAGE_RECEIVER_PROVENANCE),
                    ("exact-peer-ref", _LEGACY_PENDING_RECEIPT_PROVENANCE),
                    ("exact-native-history", "validated-codex-native-history-v1"),
                    ("exact-native-history", "validated-opencode-native-history-v1")}
                or message.get("receipt") != proof.get("receipt_type")
                or proof.get("transfer_ref") != ref
                or proof.get("transfer_body_sha256") != body_digest
                or not isinstance(binding, dict)
                or not isinstance(effective, dict)
                or any(effective.get(key) != recipient.get(key)
                       for key in ("harness", "session_id"))
                or (binding.get("recipient") or {}) != effective):
            return False
        path = self._record_path(duty_id)
        if not path.exists():
            return False

        def mutate():
            fd = self._lock(duty_id)
            try:
                record = _read_record(path)
                if record is None:
                    return False
                intent = record.get("intent") or {}
                observation = record.get("observation") or {}
                expected_sender = intent.get("from") or {}
                saved_sender = message.get("from") or {}
                sender_keys = ("harness", "session_id", "name") if "name" in expected_sender \
                    else ("harness", "session_id")
                if (intent.get("kind") != "message" or intent.get("handoff_acceptance")
                        or not _message_intent_matches_transfer(record, message)
                        or (expected_sender and any(expected_sender.get(key) != saved_sender.get(key)
                                                    for key in sender_keys))
                        or intent.get("producer_binding") != message.get("producer_binding")):
                    return False
                if proof.get("receipt_type") == "exact-native-history":
                    native_id = proof.get("actual_message_id")
                    if (not isinstance(native_id, str) or not native_id
                            or message.get("actual_message_id") != native_id):
                        return False
                original = intent.get("to") or {}
                saved_target = message.get("to") or {}
                target_keys = ("harness", "session_id", "pane_id")
                if any(original.get(key) != saved_target.get(key) for key in target_keys):
                    return False
                watch_ids = _message_watch_ids(message.get("refs", []))
                if watch_ids is None:
                    return False
                # A letter another session took over from the one it names (a background session, or
                # the seat's next one): the receipt's binding names the id the row carries.
                from_id, named = binding.get("parked_from"), message.get("bound_to") or saved_target
                parked_follow = (isinstance(from_id, dict) and original.get("pane_id") is None
                                 and all(from_id.get(key) == named.get(key) for key in ("harness", "session_id")))
                # A sealed peer request follows the successor Hearting's lineage confirms;
                # the receipt's own binding (made by the exact receiver check) names it.
                followed = (isinstance(message.get("request"), dict)
                            and isinstance(original.get("session_id"), str)
                            and any(isinstance(item, str) and item.startswith("peer-request:")
                                    for item in message.get("refs", []))
                            and all((binding.get("recipient") or {}).get(key) == recipient.get(key)
                                    for key in ("harness", "session_id")))
                if not watch_ids and (followed or parked_follow):
                    pass
                elif not watch_ids:
                    if original.get("harness") != recipient.get("harness"):
                        return False
                    pane_bound = original.get("session_id") is None
                    if pane_bound:
                        if (not original.get("pane_id")
                                or recipient.get("pane_id") != original.get("pane_id")
                                or not isinstance(recipient.get("session_id"), str)
                                or not recipient.get("session_id")):
                            return False
                    elif original.get("session_id") != recipient.get("session_id"):
                        return False
                elif (not isinstance(binding.get("watches"), list)
                        or [watch.get("watch_id") for watch in binding["watches"]
                            if isinstance(watch, dict)] != watch_ids):
                    return False
                received = {
                    "ref": ref,
                    "body_digest": body_digest,
                    "recipient": {key: recipient.get(key) for key in target_keys},
                    "receipt": message.get("receipt"),
                    "provenance": proof.get("provenance"),
                    "recipient_binding": copy.deepcopy(binding),
                    "received_at": message.get("received_at"),
                }
                if proof.get("notice_body_sha256") is not None:
                    received["notice_body_sha256"] = proof["notice_body_sha256"]
                updated_observation = dict(observation)
                if updated_observation.get("receiver_receipt") == received \
                        and record.get("delivery") == "acknowledged":
                    return True
                recovered = _message_cancelled_for_recipient_end(record, message, recipient)
                updated_observation["receiver_receipt"] = received
                record["observation"] = updated_observation
                record["delivery"] = "acknowledged"
                if recovered or record.get("state") not in {"complete", "cancelled"}:
                    if record.get("result") not in {None, "received"}:
                        return False
                    record["state"] = "complete"
                    record["result"] = "received"
                    record["cleanup"] = "complete"
                record["revision"] = int(record.get("revision", 0)) + 1
                record["updated_at"] = time.time()
                self._write_record(path, record)
                return True
            finally:
                os.close(fd)
                self._invalidate_list_record(duty_id)

        return _with_current_message_watch_binding(message, binding, mutate, False)

    def settle_message_transport(self, duty_id: str, message: dict, binding: dict) -> bool:
        """Close transport only after the exact current watch holder durably ACKed."""
        if (not isinstance(message, dict) or message.get("state") != "received"
                or message.get("receipt") != "watch-receipt-displayed"):
            return False
        ref, body_digest = message.get("ref"), message.get("body_sha256")
        if not isinstance(ref, str) or not isinstance(body_digest, str):
            return False
        refs = message.get("refs")
        watch_ids = _message_watch_ids(refs)
        watches = binding.get("watches") if isinstance(binding, dict) else None
        recipient = binding.get("recipient") if isinstance(binding, dict) else None
        if (not watch_ids or not isinstance(watches, list) or not isinstance(recipient, dict)
                or [watch.get("watch_id") for watch in watches if isinstance(watch, dict)] != watch_ids):
            return False
        saved_binding = message.get("watch_receipt_binding")
        if saved_binding is not None and saved_binding != binding:
            return False
        path = self._record_path(duty_id)
        if not path.exists():
            return False

        def mutate():
            try:
                import dispatch_seat_handover as handover
                if not handover.watch_acknowledgements_valid(binding):
                    return False
            except (ImportError, OSError, ValueError, RuntimeError):
                return False
            fd = self._lock(duty_id)
            try:
                record = _read_record(path)
                if record is None:
                    return False
                intent = record.get("intent") or {}
                observation = record.get("observation") or {}
                if (intent.get("kind") != "message" or intent.get("handoff_acceptance")
                        or not _message_intent_matches_transfer(record, message)):
                    return False
                expected_sender, saved_sender = intent.get("from") or {}, message.get("from") or {}
                sender_keys = ("harness", "session_id", "name") if "name" in expected_sender \
                    else ("harness", "session_id")
                if expected_sender and any(expected_sender.get(key) != saved_sender.get(key)
                                           for key in sender_keys):
                    return False
                if intent.get("producer_binding") != message.get("producer_binding"):
                    return False
                original, saved_target = intent.get("to") or {}, message.get("to") or {}
                if any(original.get(key) != saved_target.get(key)
                       for key in ("harness", "session_id", "pane_id")):
                    return False
                if (not isinstance(recipient.get("harness"), str)
                        or not isinstance(recipient.get("session_id"), str)
                        or not recipient.get("session_id")):
                    return False
                if record.get("delivery") == "acknowledged":
                    return record.get("state") in {"complete", "cancelled"}
                receipt = {
                    "ref": ref,
                    "recipient": dict(recipient),
                    "receipt": "watch-receipt-displayed",
                    "recipient_binding": copy.deepcopy(binding),
                    "received_at": message.get("received_at"),
                }
                updated_observation = dict(observation)
                if (updated_observation.get("watch_transport_receipt") == receipt
                        and record.get("delivery") == "not-required"):
                    return True
                updated_observation["watch_transport_receipt"] = receipt
                record["observation"] = updated_observation
                record["delivery"] = "not-required"
                record["cleanup"] = "complete"
                if record.get("state") not in {"complete", "cancelled"}:
                    record["state"] = "complete"
                record["revision"] = int(record.get("revision", 0)) + 1
                record["updated_at"] = time.time()
                self._write_record(path, record)
                return True
            finally:
                os.close(fd)
                self._invalidate_list_record(duty_id)

        return _with_current_message_watch_binding(message, binding, mutate, False)

    def cancel_message_delivery(self, duty_id: str, *, expected_revision: int,
                                ref: str, body_digest: str, identity: dict,
                                message: dict, evidence: dict) -> dict | None:
        """Close only the exact still-current message delivery proven impossible."""
        path = self._record_path(duty_id)

        def mutate():
            fd = self._lock(duty_id)
            try:
                record = _read_record(path)
                if record is None:
                    return None
                intent = record.get("intent") or {}
                observation = record.get("observation") or {}
                if (record.get("state") in {"complete", "cancelled"}
                        or record.get("revision") != expected_revision
                        or intent.get("kind") != "message"
                        or intent.get("handoff_acceptance")
                        or ref != (message or {}).get("ref")
                        or body_digest != (message or {}).get("body_sha256")
                        or not _message_intent_matches_transfer(record, message)
                        or intent.get("identity") != identity):
                    return record
                if (observation.get("native_receiving_turn")
                        or observation.get("continuation_prepared")
                        or record.get("delivery") == "acknowledged"):
                    return record
                original = intent.get("to") or {}
                saved_target = (message or {}).get("to") or {}
                if any(original.get(key) != saved_target.get(key)
                       for key in ("harness", "session_id", "pane_id")):
                    return record
                if evidence.get("server") != (identity.get("server") or "default"):
                    return record
                kind = evidence.get("kind")
                if kind not in {"recipient-session-absent", "recipient-session-ended",
                                "first-input-process-dead", "request-withdrawn",
                                "recipient-never-found", "recipient-ended-with-successor",
                                "recipient-conversation-gone"}:
                    return record
                if kind in UNDELIVERABLE_REASONS and not undeliverable_due(record.get("accepted_at")):
                    return record
                endpoint = identity.get("server") or "default"
                recipient_binding = evidence.get("recipient_binding")
                effective = ((recipient_binding or {}).get("recipient")
                             if isinstance(recipient_binding, dict) else None)
                watch_ids = _message_watch_ids((message or {}).get("refs", []))
                if watch_ids is None:
                    return record
                if watch_ids:
                    if (not isinstance(recipient_binding, dict)
                            or [watch.get("watch_id") for watch in recipient_binding.get("watches", [])
                                if isinstance(watch, dict)] != watch_ids):
                        return record
                else:
                    effective = (message or {}).get("handed_to") or (message or {}).get("bound_to") or original
                if not isinstance(effective, dict):
                    return record
                if evidence.get("kind") == "recipient-session-absent":
                    if (evidence.get("census_complete") is not True
                            or evidence.get("session_absent") is not True
                            or evidence.get("census_endpoint") != endpoint
                            or evidence.get("session_id") != effective.get("session_id")
                            or evidence.get("harness") != effective.get("harness")):
                        return record
                elif kind == "recipient-never-found":
                    if effective.get("session_id") is not None:
                        return record
                elif kind == "recipient-conversation-gone":
                    from peer_steward_native import native_gone
                    if (evidence.get("harness") != effective.get("harness")
                            or evidence.get("session_id") != effective.get("session_id")
                            or not native_gone(effective.get("harness"), effective.get("session_id"))):
                        return record
                elif kind in {"recipient-session-ended", "recipient-ended-with-successor"}:
                    if (evidence.get("harness") != effective.get("harness")
                            or evidence.get("session_id") != effective.get("session_id")
                            or evidence.get("lifetime") != "ended"):
                        return record
                    try:
                        tools = str(Path(__file__).resolve().parents[1] / "tools")
                        if tools not in os.sys.path:
                            os.sys.path.insert(0, tools)
                        from fleet.collectors.steward import session_liveness
                        from peer_steward_native import letter_lifetime
                        recipient = effective.get("harness"), effective.get("session_id")
                        if letter_lifetime(message, *recipient, session_liveness(*recipient, agents=())) != "ended":
                            return record
                        import dispatch_seat_handover as handover
                        graph = handover.lineage_graph()
                        _successor, disposition = handover._chain_end(
                            graph, effective.get("harness"), effective.get("session_id"))
                        if disposition != ("self" if kind == "recipient-session-ended" else "successor"):
                            return record
                    except Exception:
                        return record
                elif evidence.get("kind") == "request-withdrawn":
                    # The sender superseded or cancelled this revision before it was
                    # delivered (peer-message re-read the request under the row lock).
                    # This ends the delivery attempt; it proves no receipt.
                    pass
                else:
                    proof = (message or {}).get("first_input_process")
                    if (evidence.get("process_disposition") != "dead"
                            or evidence.get("process") != proof):
                        return record
                    if (effective.get("session_id") is not None
                            and (evidence.get("census_complete") is not True
                                 or evidence.get("session_absent") is not True
                                 or evidence.get("census_endpoint") != endpoint
                                 or evidence.get("recipient_session_id") != effective.get("session_id"))):
                        return record
                updated_observation = dict(observation)
                updated_observation.update({
                    "ref": ref,
                    "reason": evidence["kind"],
                    "terminal_evidence": dict(evidence),
                })
                # Nobody hands an undeliverable message over from here on, but its sender has still
                # to be told: its duty ends after that, so that a later pass can take the telling up.
                owed = kind in UNDELIVERABLE_REASONS
                record["state"] = "cleanup-pending" if owed else "cancelled"
                record["delivery"] = "failed"
                record["cleanup"] = "pending" if owed else "complete"
                record["observation"] = updated_observation
                record["revision"] = int(record.get("revision", 0)) + 1
                record["updated_at"] = time.time()
                self._write_record(path, record)
                if effective.get("harness") == "claude":
                    from shared_readiness import wake_runner
                    wake_runner(self.root)
                return record
            finally:
                os.close(fd)
                self._invalidate_list_record(duty_id)

        binding = evidence.get("recipient_binding") if isinstance(evidence, dict) else None
        return _with_current_message_watch_binding(message, binding, mutate, None)

    def claim_phase(self, duty_id: str, expected: set[str], new_phase: str,
                    *, state: str = "pending", extra: dict | None = None) -> dict | None:
        """Publish one side-effect phase exactly once under the duty lock."""
        if state not in _PENDING_STATES | {"complete", "cancelled"}:
            raise ObligationError("peer-obligation-state-invalid")
        path = self._record_path(duty_id)
        fd = self._lock(duty_id)
        try:
            record = _read_record(path)
            if record is None:
                return None
            if record.get("state") in {"complete", "cancelled"}:
                return None
            observation = record.get("observation") or {}
            if observation.get("phase", "waiting") not in expected:
                return None
            observation = {**observation, **(extra or {}), "phase": new_phase}
            record["observation"] = observation
            record["state"] = state
            record["revision"] = int(record.get("revision", 0)) + 1
            record["updated_at"] = time.time()
            self._write_record(path, record)
            return record
        finally:
            os.close(fd)
            self._invalidate_list_record(duty_id)

    def forget_transfer(self, duty_id: str, ref: str) -> None:
        """Drop the sent message ``ref`` from the duty as it stands now, unless it names another by now."""
        path = self._record_path(duty_id)
        fd = self._lock(duty_id)
        try:
            record = _read_record(path)
            if record is None or (record.get("observation") or {}).get("transfer_ref") != ref:
                return
            del record["observation"]["transfer_ref"]
            record["revision"] = int(record.get("revision", 0)) + 1
            record["updated_at"] = time.time()
            self._write_record(path, record)
        finally:
            os.close(fd)
            self._invalidate_list_record(duty_id)

    def bind_retire_handoff(self, duty_id: str, ref: str) -> dict | None:
        """Attach an accepted card without changing a retire's identity or phase."""
        path = self._record_path(duty_id)
        fd = self._lock(duty_id)
        try:
            record = _read_record(path)
            if (record is None or record["intent"].get("kind") != "retire"
                    or record.get("state") == "cancelled"):
                return None
            if record.get("state") != "complete" and record["intent"].get("handoff_ref") != ref:
                record["intent"]["handoff_ref"] = ref
                record["revision"] = int(record.get("revision", 0)) + 1
                record["updated_at"] = time.time()
                self._write_record(path, record)
            return record
        finally:
            os.close(fd)
            self._invalidate_list_record(duty_id)

    def bind_retire_lifetime(self, duty_id: str, foreground: dict) -> dict | None:
        """Give an unsent retire the process its booking could not read; a known one never changes."""
        path = self._record_path(duty_id)
        fd = self._lock(duty_id)
        try:
            record = _read_record(path)
            if (record is None or record["intent"].get("kind") != "retire"
                    or record.get("state") not in _PENDING_STATES
                    or (record.get("observation") or {}).get("phase", "waiting") != "waiting"
                    or record["intent"]["identity"].get("foreground") is not None):
                return record
            record["intent"]["identity"]["foreground"] = foreground
            record["revision"] = int(record.get("revision", 0)) + 1
            record["updated_at"] = time.time()
            self._write_record(path, record)
            return record
        finally:
            os.close(fd)
            self._invalidate_list_record(duty_id)


def stable_duty_id(kind: str, identity: dict, discriminator: str = "") -> str:
    if kind not in _DUTY_KINDS:
        raise ObligationError("peer-obligation-kind-invalid")
    raw = json.dumps([kind, identity, discriminator], sort_keys=True,
                     separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return kind + "-" + hashlib.sha256(raw).hexdigest()[:32]


def _handoff_legacy_runner(store: ObligationStore, lock_path: Path, *,
                          reconciliation_required=False, service_current=None):
    """Replace only an exact observer whose old code cannot process this duty.

    Accepted work stays in the existing store; the same flock fences its next
    observer. A pidfd prevents a recycled PID from ever receiving the signal.
    """
    # Any newly accepted active duty may require code newer than the runner
    # already holding this lease. Consult only active markers so this handoff
    # never scans settled history on the producer callback.
    active_duties = store.has_active(kinds={"registered-batch", "run-notice"})
    if not active_duties and not reconciliation_required:
        return False
    if not service_current:
        return False
    from dispatch_contract import pidfd_open
    state_root = str(store.root.parents[1])
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue
        pidfd = None
        try:
            pidfd = pidfd_open(int(proc.name))
            argv = (proc / "cmdline").read_bytes().decode().rstrip("\0").split("\0")
            if (len(argv) < 3 or Path(argv[1]).name != "peer-steward.py"
                    or argv[2] != "__obligation-runner"
                    or argv[argv.index("--state-root") + 1] != state_root):
                continue
            lock_fd = argv[argv.index("--lock-fd") + 1]
            if (proc / "fd" / lock_fd).resolve() != lock_path.resolve():
                continue
            result = replace_managed_observer(
                int(proc.name), _proc_start_identity(int(proc.name)) or "", lock_path,
                "utilities/peer-steward.py",
                ("__obligation-runner", "--lock-fd", lock_fd,
                 "--state-root", state_root),
                service_current, lock_fd_option="--lock-fd",
            )
            if result in {"current", "replaced"}:
                return result
        except (OSError, ValueError, IndexError, UnicodeError):
            continue
        finally:
            if pidfd is not None:
                os.close(pidfd)
    return False


def _ensure_runner(root, *, service_current=None, use_remembered=False,
                   remember_binding=False, reconciliation_required=False,
                   store=None, recovery_lock_fd=None):
    store = (store if store is not None else
             ObligationStore(root, allow_state_root_creation=False))
    if (root is not None
            and Path(root).expanduser().resolve(strict=False) != store.state_root):
        return False
    if not store._state_root_identity_is_current():
        return False
    recovery_directory_fd = getattr(store, "_ensure_recovery_directory_fd", None)

    def recovery_lock_is_current():
        if recovery_lock_fd is None:
            return True
        return (recovery_directory_fd is not None
                and store._file_binding_is_current(
                    recovery_directory_fd, recovery_lock_fd,
                    "ensure-obligations.lock"))

    if not recovery_lock_is_current():
        return False
    # Producer callbacks already know which duty they just accepted. Consult
    # only active markers here so a cold migration over terminal history never
    # delays the callback that starts the shared runner.
    duties = store.has_active()
    lock_path = store.root / RUNNER_LOCK_NAME
    if not duties and not remember_binding and not reconciliation_required:
        if not use_remembered or not lock_path.exists():
            return False
    if not store.ensure_directory():
        return False
    directory_fd = store._obligations_fd(create=False)
    if directory_fd is None:
        return False
    fd = None
    try:
        try:
            current_lock = os.stat(RUNNER_LOCK_NAME, dir_fd=directory_fd,
                                   follow_symlinks=False)
        except FileNotFoundError:
            current_lock = None
        if current_lock is not None and stat.S_ISLNK(current_lock.st_mode):
            raise ObligationError("peer-obligation-runner-lock-symlink")
        fd = os.open(RUNNER_LOCK_NAME,
                     os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
                     0o600, dir_fd=directory_fd)
        if not store._file_binding_is_current(directory_fd, fd, RUNNER_LOCK_NAME):
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if not store._file_binding_is_current(directory_fd, fd, RUNNER_LOCK_NAME):
                return False
            handoff = _handoff_legacy_runner(
                store, lock_path, reconciliation_required=reconciliation_required,
                service_current=service_current)
            if handoff == "current":
                return recovery_lock_is_current()
            if handoff != "replaced":
                return not reconciliation_required and recovery_lock_is_current()
            deadline = time.monotonic() + 2
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        return False
                    time.sleep(0.02)
            if not store._file_binding_is_current(directory_fd, fd, RUNNER_LOCK_NAME):
                return False
        code_root = _code_root()
        binding = validate_service_binding(service_current, root=code_root)
        if use_remembered:
            binding = _remembered_service_binding(fd, root=code_root)
        elif remember_binding and binding:
            payload = _runner_control_payload(binding, root=code_root)
            if payload is None:
                binding = None
            else:
                _write_runner_control(fd, payload)
        if not duties and not reconciliation_required:
            return False
        os.set_inheritable(fd, True)
        active_root = active_service_root(binding, root=code_root) if binding else None
        runner_root = active_root or code_root
        runner = runner_root / "utilities" / "peer-steward.py"
        state_root = Path(root).resolve() if root else store.state_root
        child_env = _user_service_environment(
            _service_exec_environment(code_root, runner_root) if binding else None)
        argv = [sys.executable, str(runner), "__obligation-runner", "--lock-fd", str(fd),
                "--state-root", str(state_root)]
        if binding:
            argv.extend(("--service-current", binding))
        _RUNNERS[:] = [process for process in _RUNNERS if process.poll() is None]
        if not store._file_binding_is_current(directory_fd, fd, RUNNER_LOCK_NAME):
            return False
        if not recovery_lock_is_current():
            return False
        from dispatch_contract_base import governance_environment
        process = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            # The runner is a shared service, not the starting worker's descendant: without its attempt tag,
            # and not in its folder, which would stay in use after the worker ended.
            cwd=str(state_root),
            close_fds=True, pass_fds=(fd,), start_new_session=True, env=governance_environment(child_env),
        )
        end_with_test(process)
        _RUNNERS.append(process)
        return True
    except (OSError, subprocess.SubprocessError):
        return False
    finally:
        if fd is not None:
            os.close(fd)
        os.close(directory_fd)


def ensure_runner(root: str | Path | None = None, *,
                  service_current: str | Path | None = None,
                  reconciliation_required=False) -> bool:
    """Start a fixed-root runner unless an explicit internal binding is supplied."""
    return _ensure_runner(root, service_current=service_current,
                          reconciliation_required=reconciliation_required)


def ensure_normal_runner(root: str | Path | None = None, *, lifecycle_root=None,
                         reconciliation_required=False, _store=None,
                         _recovery_lock_fd=None) -> bool:
    """Ensure a producer runner using only verified lifecycle provenance.

    Lifecycle callbacks may establish the binding while holding the existing
    runner lock, including when no duty currently needs a process. Ordinary
    producers reuse only a validated binding already in that lock's payload.
    """
    if lifecycle_root is not None:
        binding = managed_service_binding(lifecycle_root)
        return _ensure_runner(root, service_current=binding,
                              remember_binding=binding is not None,
                              reconciliation_required=reconciliation_required,
                              store=_store, recovery_lock_fd=_recovery_lock_fd)
    return _ensure_runner(root, use_remembered=True,
                          reconciliation_required=reconciliation_required,
                          store=_store, recovery_lock_fd=_recovery_lock_fd)


def request_dispatch_reconciliation(state_root: str | Path) -> bool:
    """Request the existing runner through detached recovery for a carrier.

    Compatibility roots remain read-only. Worker and subsession carriers use
    this same entry even when they have no session-projection hook.
    """
    from dispatch_contract import dispatch_state_roots, resolve_agent_home
    home = resolve_agent_home()
    roots = dispatch_state_roots(home)
    root = Path(state_root).resolve(strict=False)
    if not roots or root != Path(roots[0]).resolve(strict=False):
        return False
    if not (root / "jobs.log").is_file():
        return False
    # Dispatch storage and peer storage may be separate roots. Preserve the
    # common detached request rather than creating another store under jobs or
    # running runner setup on the carrier's activation path.
    return request_obligation_recovery(lifecycle_root=home)


@contextmanager
def legacy_runner_lock(store: ObligationStore):
    """Serialize retire side effects with a runner from before input separation."""
    path = store.root / "runner.lock"
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(fd)


def pane_readiness(
    *,
    server: str,
    pane: str,
    harness: str,
    session_id: str,
    pid_birth: str,
    identity_verified: bool,
    native_turn: str,
    form_state: str = "unknown",
    draft_state: str = "unknown",
    bound_work: tuple[RegisteredWorkObservation | RetireWorkBlocker, ...] = (),
    bindings_state: str = "observed",
    provenance: tuple[tuple[str, str], ...] = (),
    purpose: str = "completion",
):
    observation = PaneObservation(
        server=server, pane=pane, harness=harness, session_id=session_id,
        pid_birth=pid_birth, identity_verified=identity_verified,
        native_turn=native_turn, form_state=form_state, draft_state=draft_state,
        bound_work=bound_work, bindings_state=bindings_state, provenance=provenance,
    )
    return completion_readiness(observation, purpose=purpose)


def without_window(bound) -> tuple[tuple, tuple]:
    """``(held, going)``: the bound work of a window that goes on on another server, split into what still needs the
    window here and what does not.

    Each row is judged by its own facts, not by the reason a retire waits for it. One that runs, or may, and one with
    a result nobody read go on without the window where its session is told of it, or of its owner's end for a stage;
    one whose result cannot be read keeps it. Of any other nothing is lost, whatever its route says."""
    going = tuple(work for work in bound if isinstance(work, RetireWorkBlocker) and work.delivery != "unknown" and (
        work.told or work.process == "quiescent" and not work.delivery))
    return tuple(work for work in bound if work not in going), going


def execution_attempts_for_processes(processes: Iterable[dict]) -> tuple[str, ...]:
    """Read only the exact foreground processes' existing dispatch tags."""
    from dispatch_contract import ATTEMPT_DESCENDANT_ENV, _runtime_ancestry_proc_stat

    attempts = set()
    key = ATTEMPT_DESCENDANT_ENV.encode() + b"="
    for process in processes:
        try:
            pid = int(process["pid"])
            before = _runtime_ancestry_proc_stat(pid)
            if before is None:
                continue
            try:
                raw = (Path("/proc") / str(pid) / "environ").read_bytes()
            except OSError as exc:
                if before == _runtime_ancestry_proc_stat(pid):
                    raise ObligationError("pane-execution-unavailable") from exc
                continue
            if before != _runtime_ancestry_proc_stat(pid):
                continue
            for item in raw.split(b"\0"):
                if item.startswith(key):
                    attempt = item[len(key):].decode("utf-8")
                    if _SAFE_ID.fullmatch(attempt):
                        attempts.add(attempt)
        except ObligationError:
            raise
        except (OSError, ValueError, KeyError, TypeError, UnicodeError):
            continue
    return tuple(sorted(attempts))


def _retire_deliveries(jobs, rows):
    """Current results can include batch notices with no delivery ID on the row."""
    from dispatch_completion_join import (
        materialize_backstop_due,
        owner_delivery_admission,
        unpersistable_recipient_kind,
    )
    import dispatch_pending_delivery as pending

    scopes = {}
    for status, metadata in rows:
        scopes.setdefault(metadata["parent_sid"], {})[metadata["attempt_id"]] = (status, metadata)
    unread, unknown = set(), set()
    for recipient, attempts in scopes.items():
        named = {}
        for attempt, (_, metadata) in attempts.items():
            delivery_id = metadata.get("delivery_id", "")
            if delivery_id.startswith("delivery-") and _SAFE_ID.fullmatch(delivery_id):
                named.setdefault(delivery_id, set()).add(attempt)
            elif metadata.get("delivery_intent") == "1":
                unknown.add(attempt)
        directory = pending.record_directory(jobs.parent, recipient)
        try:
            ids = {path.stem for path in directory.iterdir()
                   if path.name.startswith("delivery-") and path.suffix == ".json"}
        except FileNotFoundError:
            ids = set()
        except OSError:
            unknown.update(attempts)
            continue
        for delivery_id in sorted(ids | named.keys()):
            expected = named.get(delivery_id, set())
            members = set()
            try:
                # Observe the backstop first. If a record is then gone, pruning
                # wrote its marker before unlinking it. A newly published record
                # still gets read even when the backstop no longer thinks it is due.
                due = expected and materialize_backstop_due(jobs.parent, recipient, delivery_id)
                with contextlib.suppress(FileNotFoundError):
                    if not stat.S_ISREG((directory / (delivery_id + ".json")).lstat().st_mode):
                        raise ValueError("delivery-record-not-regular")
                record = pending.read(jobs.parent, recipient, delivery_id)
                if record is None:
                    if due:
                        for attempt in expected:
                            status, metadata = attempts[attempt]
                            if metadata.get("delivery_intent") != "1" or unpersistable_recipient_kind(metadata):
                                continue
                            state = owner_delivery_admission(jobs, status, metadata)
                            if state in {"ready", "pending"}:
                                unread.add(attempt)
                            elif state == "unknown":
                                unknown.add(attempt)
                    continue
                members = set(record["attempt_ids"]) & attempts.keys()
                if not (expected or members):
                    continue
                pending.received_ack_identity(record, recipient, delivery_id)
                for attempt in expected:
                    _, metadata = attempts[attempt]
                    if not _registered_delivery_matches(
                            record, delivery_id, attempt, metadata,
                            metadata.get("parent_completion_delivery")):
                        unknown.add(attempt)
                if record["state"] in pending.OPEN_STATES:
                    unread.update(members - unknown)
            except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError):
                unknown.update(expected | members or attempts)
    return unread, unknown


def _retire_bound_work(jobs, view, rows):
    """Check only live processes, open routes and current unread results."""
    from capacity_auto_resume import pending_capacity_resume
    from dispatch_attempt_policy import TERMINAL_STATES
    from dispatch_contract import attempt_row_never_started, observed_attempt_liveness
    from dispatch_completion_join import route_free_delivery
    from dispatch_notice_state import bound_route, closed_outcome
    from dispatch_replacement import effective_attempts
    from harness_capabilities import HARNESSES, parent_completion
    from owner_route_binding import CURRENT_ROUTE_STATUSES, resolve_owner_route_lifecycle

    def binding(metadata):
        if metadata.get("worker_type") == "owner" and (
                metadata.get("owner_route_file") or not metadata.get("route_file")):
            current, state = resolve_owner_route_lifecycle(
                jobs, owner_attempt_id=metadata["attempt_id"])
            if current is None or state not in CURRENT_ROUTE_STATUSES:
                raise ValueError("owner-route-unavailable")
            return current.route_file, current.route_id, current.route_hash
        prefix = "" if metadata.get("route_file") else "owner_"
        return tuple(metadata.get(prefix + key, "") for key in ("route_file", "route_id", "route_hash"))

    @cache
    def open_route(path, route, digest):
        if not all((path, route, digest)):
            raise ValueError("registered-route-unavailable")
        route_path, definition = bound_route(
            {"route_file": path, "route_id": route, "route_hash": digest}, jobs)
        outcome = closed_outcome(route_path, definition)
        if (not outcome or outcome.get("finish_pending")
                or pending_capacity_resume(jobs, route_path, definition, outcome)):
            return definition
        return None

    @cache
    def latest_attempt(path, route, digest, owner_attempt):
        candidates = {record.order: record for record in view.route_alias_candidates(route, digest)}
        for record in view.completion_attempt_records(owner_attempt):
            candidates[record.order] = record
        ranked = []
        for record in candidates.values():
            candidate = record.completion_metadata()
            attempt = candidate.get("attempt_id", "")
            try:
                if binding(candidate) != (path, route, digest):
                    continue
            except (OSError, ValueError, KeyError, TypeError, RuntimeError):
                continue  # An unconfirmed sibling cannot supersede this attempt.
            timestamp = datetime.fromisoformat(record.fields[0])
            if not timestamp.tzinfo or _conflicting_retire_rows(view, attempt):
                raise ValueError("registered-route-order-unavailable")
            ranked.append((timestamp, record.order, attempt))
        return max(ranked)[-1] if ranked else None

    unread, unknown = _retire_deliveries(jobs, rows)
    carriers = {parent_completion(harness)["carrier"] for harness in HARNESSES}
    for status, metadata in rows:
        attempt = metadata["attempt_id"]
        route = metadata.get("route_id") or metadata.get("owner_route_id", "")
        try:
            process = observed_attempt_liveness(status, metadata).process_state
        except (OSError, ValueError, KeyError, TypeError, RuntimeError):
            process = "unknown"
        never_started = all(attempt_row_never_started(list(record.fields))
                            for record in view.completion_attempt_records(attempt))
        answering = _retire_answering_row(view, metadata)
        facts = {"told": answering.get("parent_completion_delivery") in carriers, "answers": answering["attempt_id"],
                 "process": "quiescent" if never_started and process != "live" else process,
                 "delivery": ("" if process == "live" else         # (what runs has no result yet)
                              "unread" if attempt in unread else "unknown" if attempt in unknown else "")}
        if process == "live":
            yield RetireWorkBlocker(attempt, route, "pending", "registered-process-live", **facts)
            continue
        if attempt in unread:
            yield RetireWorkBlocker(attempt, route, "pending", "registered-delivery-unread", **facts)
            continue
        try:
            route_open = False
            if status not in TERMINAL_STATES or not route_free_delivery(metadata):
                path, route, digest = binding(metadata)
                definition = open_route(path, route, digest)
                if definition and metadata.get("worker_type") == "owner":
                    current, _ = effective_attempts(jobs, {attempt})
                    route_open = attempt in current
                elif definition:
                    latest = latest_attempt(path, route, digest, definition.get("owner_attempt_id", ""))
                    route_open = latest in {None, attempt}
            route_known = True
        except (OSError, ValueError, KeyError, TypeError, RuntimeError):
            route_open, route_known = False, False
        if route_open:
            yield RetireWorkBlocker(attempt, route, "pending", "registered-route-open", **facts)
        elif process != "quiescent":
            yield RetireWorkBlocker(attempt, route, "unknown", "registered-process-unknown", **facts)
        elif attempt in unknown:
            yield RetireWorkBlocker(attempt, route, "unknown", "registered-delivery-unknown", **facts)
        elif not route_known:
            yield RetireWorkBlocker(attempt, route, "unknown", "registered-route-unknown", **facts)


def _conflicting_retire_rows(view, attempt):
    return len({record.fields for record in view.completion_attempt_records(attempt)}) > 1


def _retire_answering_row(view, metadata):
    """The row whose holder answers for this one. A stage answers to its owner and goes where the
    owner goes, though its own row keeps the session both were launched for. Without one readable
    owner row of that same session, its own row decides."""
    attempt = metadata.get("parent_attempt_id") if metadata.get("dispatch_depth") == "2" else ""
    if not attempt or _conflicting_retire_rows(view, attempt):
        return metadata
    _status, owner = view.handover_attempt(attempt) or ("", {})
    return owner if owner.get("parent_sid") == metadata.get("parent_sid") else metadata


def bound_work_for_pane(pane: str, harness: str, session_id: str, *,
                        jobs: str | Path | None = None,
                        execution_attempt_ids: tuple[str, ...] = (),
                        include_parent: bool = True,
                        retiring: bool = False,
                        read_context=None,
                        registry_append_only: bool = False,
                        authority_out: dict | None = None,
                        selected_rows: list[dict] | tuple[dict, ...] | None = None,
                        expected_handover_keys: list | tuple | None = None,
                        ) -> tuple[tuple[RegisteredWorkObservation | RetireWorkBlocker, ...], str]:
    """Read exact executor, registered-parent or handed-over attempt bindings.

    Input readiness considers executor bindings only, so it passes
    ``include_parent=False`` and skips observing every parented attempt.
    Retirement checks current live work for each child held by the seat.
    """
    from dispatch_contract import (
        observed_attempt_liveness,
        parse_registry_metadata,
        resolve_agent_home,
        resolve_dispatch_state_root,
    )
    from dispatch_terminal_commit import owner_completion_state
    from dispatch_seat_handover import owns as seat_owns, effective_parent_harness
    from dispatch_registry_cache import registry_read_scope, registry_view

    if jobs is None:
        state_root = resolve_dispatch_state_root(resolve_agent_home())
        jobs_path = state_root / "jobs.log"
    else:
        jobs_path = Path(jobs).expanduser().resolve()
        state_root = jobs_path.parent
    if selected_rows is None:
        try:
            context_view = getattr(read_context, "registry_view", None)
            view = (context_view(jobs_path, append_only=registry_append_only)
                    if callable(context_view)
                    else registry_view(jobs_path, append_only=registry_append_only))
            if view is not None:
                view.require_complete_text()
        except FileNotFoundError:
            view = None
        except (OSError, UnicodeError):
            return (), "unknown"
        if view is None:
            return (), "observed"
        if view.malformed_rows:
            return (), "unknown"
    elif retiring:
        return (), "unknown"  # Retirement needs the current registry, including route peers.
    else:
        view = None
        if not isinstance(selected_rows, (list, tuple)):
            return (), "unknown"
        normalized_rows = []
        for row in selected_rows:
            if (not isinstance(row, dict)
                    or not isinstance(row.get("status"), str)
                    or not isinstance(row.get("metadata"), dict)
                    or not isinstance(row.get("completion_metadata"), dict)
                    or not isinstance(row.get("fields"), (list, tuple))):
                return (), "unknown"
            normalized_rows.append({
                "status": row["status"],
                "metadata": row["metadata"],
                "completion_metadata": row["completion_metadata"],
                "fields": list(row["fields"]),
            })
        try:
            expected_keys = ([] if expected_handover_keys is None else
                             [list(key) for key in expected_handover_keys])
        except (TypeError, ValueError):
            return (), "unknown"
        import shared_readiness
        if not shared_readiness.valid_watch_authority(
                {"rows": normalized_rows, "handover_keys": expected_keys}):
            return (), "unknown"
        selected_rows = normalized_rows

    if read_context is None:
        from peer_read_context import PeerReadContext
        read_context = PeerReadContext(registry_append_only=registry_append_only)
    candidates = {}
    if selected_rows is None:
        for attempt_id in execution_attempt_ids:
            for record in view.completion_attempt_records(attempt_id):
                candidates[record.order] = (record.status, record)
    else:
        for order, row in enumerate(selected_rows):
            candidates[order] = (row["status"], {
                "metadata": row["metadata"],
                "completion_metadata": row["completion_metadata"],
                "fields": row["fields"],
            })
    binding_keys = ()
    if include_parent:
        try:
            from dispatch_seat_handover import _handover_binding_keys_for_session
            binding_keys = _handover_binding_keys_for_session(
                jobs_path, session_id, read_context=read_context)
        except (OSError, ValueError, TypeError):
            return (), "unknown"
        if authority_out is not None:
            authority_out["handover_keys"] = [list(key) for key in binding_keys]
        if expected_handover_keys is not None:
            try:
                expected_keys = tuple(sorted(tuple(key) for key in expected_handover_keys))
            except (TypeError, ValueError):
                return (), "unknown"
            if expected_keys != tuple(sorted(binding_keys)):
                return (), "unknown"
    if include_parent and selected_rows is None:
        for record in view.completion_parent_records(session_id):
            candidates[record.order] = (record.status, record)
        try:
            for _status, record in view.handover_candidates(session_id, binding_keys):
                candidates[record.order] = (record.status, record)
        except (OSError, ValueError, TypeError):
            # The current registered-parent rows remain visible; a failed
            # handover observation cannot grant inherited ownership.
            pass

    if view is not None and selected_rows is None and include_parent:
        for status, record in tuple(candidates.values()):
            metadata = (record.completion_metadata() if not isinstance(record, dict)
                        else record["metadata"])
            if (metadata.get("workflow_completion") != "runtime-v1"
                    or metadata.get("worker_type") != "owner"):
                continue
            attempt_id = metadata.get("attempt_id", "")
            route_id = metadata.get("owner_route_id") or metadata.get("route_id") or ""
            route_hash = metadata.get("owner_route_hash") or metadata.get("route_hash") or ""
            if attempt_id and route_id and route_hash:
                for related in view.completion_related(attempt_id, route_id, route_hash):
                    candidates[related.order] = (related.status, related)

    selected_registry_rows = []
    authority_rows = []
    authority_complete = authority_out is not None
    authority_size = None
    if authority_complete:
        import shared_readiness
        authority_size = shared_readiness.bounded_json_size(
            {"handover_keys": authority_out.get("handover_keys", []), "rows": []},
            shared_readiness.MAX_WATCH_AUTHORITY_BYTES)
        authority_complete = authority_size is not None
    for status, record in (candidates[key] for key in sorted(candidates)):
        if isinstance(record, dict):
            metadata = dict(record["metadata"])
            fields = list(record["fields"])
            completion_metadata = dict(record["completion_metadata"])
        else:
            fields = list(record.fields)
            metadata = parse_registry_metadata(record.fields[5])
            completion_metadata = record.completion_metadata()
        selected_registry_rows.append((fields, completion_metadata))
        if authority_complete:
            row = {"status": status, "metadata": metadata,
                   "completion_metadata": completion_metadata, "fields": fields}
            separator_size = 1 if authority_rows else 0
            row_size = shared_readiness.bounded_json_size(
                row, shared_readiness.MAX_WATCH_AUTHORITY_BYTES - authority_size - separator_size)
            if row_size is None:
                # Do not publish a valid-looking prefix of the selected rows.
                authority_complete = False
                authority_rows.clear()
            else:
                authority_rows.append(row)
                authority_size += separator_size + row_size
    if authority_out is not None:
        authority_out["rows"] = authority_rows if authority_complete else None

    result: list[RegisteredWorkObservation | RetireWorkBlocker] = []
    retire_rows = []
    for status, record in (candidates[key] for key in sorted(candidates)):
        if isinstance(record, dict):
            metadata = record["metadata"]
        else:
            fields = record.fields
            metadata = parse_registry_metadata(fields[5])
        executor = (metadata.get("attempt_id") in execution_attempt_ids
                    and metadata.get("harness") == harness)
        if include_parent:
            answering = _retire_answering_row(view, metadata) if retiring else metadata
            parent_owned = seat_owns(answering, session_id, jobs_path,
                                     read_context=read_context)
            if parent_owned is None and not executor:
                # Whose work this is cannot be read now: neither this session's nor
                # another's, so the observation is unknown, as for an unreadable registry.
                return (), "unknown"
            parent_harness = effective_parent_harness(
                answering, jobs_path, read_context=read_context)
        else:
            parent_owned = False
            parent_harness = ""
        parent = (include_parent and parent_owned
                  and parent_harness in {None, "", harness})
        if not executor and not parent:
            continue
        attempt_id = metadata.get("attempt_id", "")
        if not attempt_id or (retiring and _conflicting_retire_rows(view, attempt_id)):
            return (), "unknown"
        if retiring and parent and not executor:
            retire_rows.append((status, metadata))
            continue
        live = observed_attempt_liveness(status, metadata)
        decision = decide_attempt(
            status, metadata, process_state=live.process_state,
            process_reason=live.process_reason,
            terminal_observed=live.state == "reconcile-needed",
        )
        cancelled = False
        if (decision.action == "settle-cancellation" and live.process_state == "quiescent"
                and metadata.get("parent_close_settled") == "1" and not terminal_conflict_pending(metadata)):
            from route_parent_close import cancellation_settled
            try:
                cancelled = cancellation_settled(metadata, jobs_path) is True
            except (OSError, ValueError, KeyError, TypeError, RuntimeError):
                pass
        if parent and not (executor and cancelled):
            # Parent watch readiness is derived from the exact result
            # delivery below; owner closure is a separate completion controller.
            closure_state = "pending"
        else:
            try:
                closure = owner_completion_state(
                    jobs_path, status, metadata,
                    selected_registry_rows=selected_registry_rows).state
            except Exception:
                closure = "unknown"
            closure_state = ("settled" if closure in {"not-applicable", "complete"}
                             else "unknown" if closure == "unknown" else "pending")
        delivery_state = "unknown"
        if (parent and status == "done") or cancelled:
            if metadata.get("delivery_intent") != "1":
                if not cancelled or not metadata.get("delivery_persistence_refused"):
                    delivery_state = "not-required"
            else:
                delivery_id = metadata.get("delivery_id")
                expected_digest = metadata.get("delivery_receipt_digest")
                expected_revision = metadata.get("delivery_row_revision")
                if delivery_id and expected_digest and expected_revision:
                    try:
                        import dispatch_pending_delivery as pending
                        recipient = metadata.get("parent_sid", "")
                        carrier = metadata.get("parent_completion_delivery")
                        delivery = pending.read(state_root, recipient, delivery_id)
                        if (delivery and _registered_delivery_matches(
                                delivery, delivery_id, attempt_id, metadata, carrier)
                                and delivery.get("recipient_digest") == pending.recipient_digest(recipient)):
                            delivery_state = (delivery.get("state") if delivery.get("state") in {
                                "pending", "claimed", "queued", "unverified", "sent-ambiguous",
                                "acked", "rejected", "expired"} else "unknown")
                        elif delivery is None and (decision.action == "advance" or cancelled):
                            terminal = _registered_terminal_state(
                                state_root, recipient, delivery_id, attempt_id, metadata, carrier)
                            if terminal and not cancelled:
                                from dispatch_notice_state import route_obligation_outcome
                                outcome = route_obligation_outcome(metadata, jobs_path)
                                if not outcome or outcome.get("terminal_gate_proven") is not True:
                                    terminal = None
                            delivery_state = terminal or "unknown"
                    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
                        pass
        result.append(RegisteredWorkObservation(
            attempt_id=attempt_id, decision=decision,
            process_state=live.process_state,
            evidence_state=metadata.get("receipt_state", metadata.get("note", "unclassified")),
            owner_completion_state=closure_state,
            cleanup_state=("pending" if metadata.get("cleanup_pending") == "1" else "settled"),
            pane_relation="executor" if executor else "parent",
            delivery_state=delivery_state, cancellation_settled=cancelled,
            route_id=(metadata.get("parent_close_route_id") or metadata.get("owner_route_id")
                      or metadata.get("route_id", "")),
            provenance=(("jobs", str(jobs_path)), ("registry_status", status),
                        ("registry_state_root", str(state_root))),
        ))
    if retire_rows:
        with registry_read_scope(pinned=view):
            if registry_view(jobs_path) is not view:
                return (), "unknown"
            result.extend(_retire_bound_work(jobs_path, view, retire_rows))
    return tuple(result), "observed"
