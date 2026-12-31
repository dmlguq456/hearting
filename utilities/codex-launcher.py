#!/usr/bin/env python3
"""Start the recorded real Codex CLI, and tell its interactive invocations from the others."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import sys

try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None


PASSTHROUGH_COMMANDS = {
    "agents",
    "app",
    "app-server",
    "apply",
    "a",
    "archive",
    "cloud",
    "completion",
    "debug",
    "delete",
    "doctor",
    "e",
    "exec",
    "exec-server",
    "features",
    "help",
    "login",
    "logout",
    "mcp",
    "mcp-server",
    "migrate-rollouts",
    "plugin",
    "queue",
    "remote-control",
    "review",
    "sandbox",
    "unarchive",
    "update",
}
INTERACTIVE_COMMANDS = {"resume", "fork"}
VALUE_OPTIONS = {
    "-a",
    "--add-dir",
    "--ask-for-approval",
    "-c",
    "--cd",
    "--config",
    "-C",
    "--disable",
    "--enable",
    "-i",
    "--image",
    "--local-provider",
    "-m",
    "--model",
    "-p",
    "--profile",
    "--remote",
    "--remote-auth-token-env",
    "-s",
    "--sandbox",
}
PASSTHROUGH_FLAGS = {"-h", "--help", "-V", "--version"}


class LauncherError(RuntimeError):
    """Installed launcher state is unsafe or incomplete."""


LOCK_NAME = "codex-launcher.lock"
# A nested sandbox may read the installed lock without modifying its directory.
# Lock acquisition failures remain refusals; per-file atomic reads do not replace
# the installer's multi-file transaction lock.
_READ_FLAGS = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)


def _open_lock_descriptor(path: Path) -> int:
    try:
        return os.open(path, _READ_FLAGS)
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise LauncherError(f"unsafe Codex launcher lock: {path}") from exc
    create = (
        os.O_RDWR | os.O_CREAT | os.O_EXCL
        | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    )
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        return os.open(path, create, 0o600)
    except FileExistsError:
        # Join the winner's lock; a failed reopen must not bypass synchronization.
        try:
            return os.open(path, _READ_FLAGS)
        except OSError as exc:
            raise LauncherError(f"unsafe Codex launcher lock: {path}") from exc
    except OSError as exc:
        raise LauncherError(f"Codex launcher lock unavailable: {path}") from exc


def _launcher_lock(home: Path) -> int:
    """Join the installer's lock protocol as a reader, without writing to it.

    `tools/install/codex_launcher.py` holds this lock `LOCK_EX` for the whole
    install transaction, so a reader still has to take it -- otherwise it can
    read a `codex-launcher.json` whose recorded ingress and vendor binary are
    only half in place. But the launcher never mutates that state, so it needs
    the reader half: a shared flock on a descriptor opened read-only.

    Taking it exclusively (`open("a+b")` plus an unconditional `chmod`) is what
    made every managed `codex` invocation exit 69 with `[Errno 30] Read-only
    file system` under a nested sandboxed reviewer, including pass-through
    commands such as `codex exec` that read nothing but the recorded command.

    A missing lock may be created only if the directory permits it. Otherwise
    refuse, as before: an unlocked read cannot preserve the install transaction.
    """
    path = home / ".harness" / LOCK_NAME
    for _ in range(5):
        descriptor = _open_lock_descriptor(path)
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
                raise LauncherError(f"unsafe Codex launcher lock: {path}")
            if fcntl is None:
                return descriptor
            fcntl.flock(descriptor, fcntl.LOCK_SH)
            try:
                current = os.stat(path, follow_symlinks=False)
            except FileNotFoundError:
                current = None
            if current is not None and (current.st_dev, current.st_ino) == (info.st_dev, info.st_ino):
                return descriptor
        except BaseException:
            os.close(descriptor)
            raise
        os.close(descriptor)  # orphaned inode (installer discard_pathname); retry on the live name
    raise LauncherError(f"Codex launcher lock kept changing: {path}")


def _unlock(descriptor: int | None) -> None:
    if descriptor is None:
        return
    try:
        if fcntl is not None:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)


def _read_private_file(path: Path, limit: int, unavailable: str, unsafe: str) -> str:
    """Read one owner-private launcher file through a single descriptor.

    Type, size, owner, and mode are all checked with `fstat` on the descriptor
    the bytes come from, so an installer's atomic replace can never pair one
    inode's permissions with another inode's content. `O_NOFOLLOW` rejects a
    symlinked pathname the same way the previous `is_symlink()` check did.
    """
    try:
        descriptor = os.open(path, _READ_FLAGS)
    except OSError as exc:
        raise LauncherError(unavailable) from exc
    try:
        with os.fdopen(descriptor, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
                raise LauncherError(unavailable)
            if info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise LauncherError(unsafe)
            payload = handle.read(limit + 1)
    except OSError as exc:
        raise LauncherError(unavailable) from exc
    if len(payload) > limit:
        raise LauncherError(unavailable)
    try:
        return payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise LauncherError(unavailable) from exc


def _codex_home() -> Path:
    raw = os.environ.get("CODEX_HOME")
    home = Path(raw).expanduser() if raw else Path.home() / ".codex"
    return home.absolute()


def launcher_state_home(runtime_home: Path) -> Path:
    """Resolve the global CLI binding without hijacking a private CODEX_HOME."""

    runtime_state = runtime_home / ".harness" / "codex-launcher.json"
    if runtime_state.is_file() and not runtime_state.is_symlink():
        return runtime_home
    default_home = (Path.home() / ".codex").absolute()
    default_state = default_home / ".harness" / "codex-launcher.json"
    if default_home != runtime_home and default_state.is_file() and not default_state.is_symlink():
        return default_home
    return runtime_home


def _state(home: Path) -> dict:
    if home.is_symlink() or not home.is_dir():
        raise LauncherError(f"managed CODEX_HOME is unsafe: {home}")
    harness_state = home / ".harness"
    if harness_state.is_symlink() or not harness_state.is_dir():
        raise LauncherError(f"managed launcher state directory is unsafe: {harness_state}")
    path = home / ".harness" / "codex-launcher.json"
    raw = _read_private_file(
        path,
        32_768,
        f"managed launcher state is unavailable: {path}",
        f"managed launcher state permissions are unsafe: {path}",
    )
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise LauncherError(f"managed launcher state is invalid: {path}") from exc
    if not isinstance(value, dict) or value.get("schema") not in {1, 2} or value.get("phase") != "installed":
        raise LauncherError(f"managed launcher state is incomplete: {path}")
    real = Path(str(value.get("real_command") or value.get("vendor_binding", {}).get("command_path", "")))
    if not real.is_absolute() or not real.exists() or not os.access(real, os.X_OK):
        raise LauncherError(f"real Codex command is unavailable: {real}")
    if _is_harness_wrapper(real):
        raise LauncherError(
            f"real Codex command resolves to an hearting launcher wrapper: {real}"
        )
    value["real_command"] = str(real)
    ingress = Path(str(value.get("ingress_path") or value.get("wrapper_path", "")))
    if not ingress.is_absolute() or ingress.name != "codex":
        raise LauncherError("managed launcher ingress path is invalid")
    try:
        if ingress.resolve(strict=False).parent == home.resolve(strict=False) / ".harness" / "bin":
            pass
    except OSError as exc:
        raise LauncherError("managed launcher ingress path is invalid") from exc
    return value


def _is_harness_wrapper(command: Path) -> bool:
    """A recorded binding must never point at any install's launcher ingress."""
    try:
        if command.is_symlink() or not command.is_file() or command.stat().st_size > 4096:
            return False
        payload = command.read_bytes()
    except OSError:
        return False
    return b"hearting" in payload and b"codex-launcher.py" in payload


def _first_positional(args: list[str]) -> str | None:
    index = 0
    while index < len(args):
        value = args[index]
        if value == "--":
            return args[index + 1] if index + 1 < len(args) else None
        if value in VALUE_OPTIONS:
            index += 2
            continue
        if any(value.startswith(option + "=") for option in VALUE_OPTIONS if option.startswith("--")):
            index += 1
            continue
        if value.startswith("-"):
            index += 1
            continue
        return value
    return None


def should_manage(args: list[str]) -> bool:
    if os.environ.get("AGENT_CODEX_LAUNCHER_BYPASS") == "1":
        return False
    if any(value == "--remote" or value.startswith("--remote=") for value in args):
        return False
    if any(value in {"-h", "--help", "-V", "--version"} for value in args):
        return False
    command = _first_positional(args)
    if command in INTERACTIVE_COMMANDS:
        return True
    if command in PASSTHROUGH_COMMANDS:
        return False
    if command is None and any(value in PASSTHROUGH_FLAGS for value in args):
        return False
    return True


def main() -> int:
    args = sys.argv[1:]
    runtime_home = _codex_home()
    try:
        # execv keeps the PID, so a circular binding (wrapper -> launcher ->
        # wrapper ...) re-enters this process. Spawned children get new PIDs
        # and are unaffected. Fail fast instead of looping forever.
        guard_pid = os.environ.get("AGENT_CODEX_LAUNCHER_GUARD_PID")
        if guard_pid == str(os.getpid()):
            raise LauncherError(
                "launcher re-entered itself; the recorded real Codex command is circular"
            )
        os.environ["AGENT_CODEX_LAUNCHER_GUARD_PID"] = str(os.getpid())
        state_home = launcher_state_home(runtime_home)
        lock = _launcher_lock(state_home)
        try:
            value = _state(state_home)
        finally:
            _unlock(lock)
        real = Path(value["real_command"])
        os.execv(str(real), [str(real), *args])
    except (LauncherError, OSError) as exc:
        print(f"hearting: Codex launcher failed: {exc}", file=sys.stderr)
        return 69


if __name__ == "__main__":
    raise SystemExit(main())
