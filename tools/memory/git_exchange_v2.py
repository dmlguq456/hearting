#!/usr/bin/env python3
"""Hardened Git transport for Hearting memory protocol v2.

The exchange repository is private transport state. Protocol objects are read
and written with Git plumbing; fetched trees are never checked out and
repository-provided hooks, attributes, filters, and merge drivers are never
executed. Remote history is transport evidence only.
"""

from __future__ import annotations

import configparser
import contextlib
from dataclasses import dataclass, field, replace
import hashlib
import os
from pathlib import Path
import re
import secrets
import signal
import stat
import subprocess
from typing import Callable, Iterable, Iterator, Mapping
from urllib.parse import unquote, urlparse

from protocol_v2 import (
    Classification,
    MAX_ENVELOPE_BYTES,
    ProtocolError,
    ValidatedOperation,
    canonical_bytes,
    classify_operations,
    operation_path,
    validate_operation,
)


DEFAULT_REF = "refs/heads/hearting-memory-v2"
FETCH_REF = "refs/hearting/memory/v2/fetched"
INTEGRATION_REF = "refs/hearting/memory/v2/integration"
RENDERED_REF = "refs/hearting/memory/v2/rendered"
GUARD_REF = "refs/hearting/memory/v2/remote-guard"
# Per-device files outside the operation log: `<ref>-<kind>/<replica>`, one parentless commit holding one file.
SIDE_FILES = {"filing": "filing.jsonl", "recovery": "recovery.json"}
_SIDE_TREE_ENTRIES = {
    kind: re.compile(rb"100644 blob ([0-9a-f]{40}|[0-9a-f]{64})\t" + re.escape(name.encode("ascii")))
    for kind, name in SIDE_FILES.items()}
_FILING_REPLICA = re.compile(r"[0-9a-f]{32,255}")
_FILING_MAX_REPLICAS = 256
MAX_TREE_OBJECTS = 1_000_000
MAX_HISTORY_COMMITS = 100_000
MAX_TREE_BYTES = 256 * 1024 * 1024
_OP_PATH = re.compile(
    r"^protocol/v2/ops/([0-9a-f]{2})/([0-9a-f]{64})\.json$"
)
_SHARD_PATH = re.compile(r"^protocol/v2/ops/[0-9a-f]{2}$")
_TREE_FOLDERS = 3 + 256   # protocol, v2, ops and the shards: listed beside the operations
# Loose-ref bytes Git can read back as an object id; anything else is torn.
_LOOSE_OID = re.compile(rb"(?:[0-9a-f]{40}|[0-9a-f]{64})(?:\s[\s\S]*)?")
_REF_NAMES = {FETCH_REF: "fetched", INTEGRATION_REF: "integration",
              RENDERED_REF: "rendered", GUARD_REF: "remote-guard"}
# Git messages that place a failure in the local exchange, not the transport.
_LOCAL_FAULTS = (
    ("ref-broken", re.compile(r"broken ref|reference broken|bad object refs/")),
    ("exchange-ref-locked", re.compile(r"\.lock'?: File exists")),
    ("exchange-object-corrupt", re.compile(
        r"is corrupt|object file \S+ is empty|inflate: |bad object [0-9a-f]{7}")),
    ("exchange-not-writable", re.compile(
        r"No space left on device|Disk quota exceeded|Read-only file system"
        r"|insufficient permission|unable to create temporary file")),
)


def _local_fault(stderr: bytes) -> str | None:
    """Name a Git failure that lies in the local exchange as a fixed token.

    Lines the remote sent are skipped, and only the token leaves here: the
    message itself can carry paths. A broken ref names which exchange ref it is.
    """
    for line in stderr.decode("utf-8", errors="replace").splitlines():
        if line.startswith("remote:"):
            continue
        for token, pattern in _LOCAL_FAULTS:
            if pattern.search(line):
                if token == "ref-broken":
                    name = next((short for ref, short in _REF_NAMES.items()
                                 if ref in line), "exchange")
                    return f"{name}-ref-broken"
                return token
    return None


class ExchangeError(RuntimeError):
    status = "hard-failure"
    exit_code = 2

    def __init__(self, message: str = "", *, check: str | None = None,
                 where: Path | str | None = None):
        super().__init__(message)
        # ``check`` is a fixed vocabulary token naming the environment check
        # that failed; ``where`` is the path it failed on. Only these two ever
        # reach status and notices, never the free-form message.
        self.check = check
        self.where = where


def _short_where(path: Path | str | None) -> str | None:
    """Reduce a path to a fixed, name-free form: home, a top-level dir, or ``…``."""
    if path is None:
        return None
    target = Path(path)
    try:
        home = Path.home().resolve(strict=False)
        if target.resolve(strict=False) == home or target == Path.home():
            return "~"
        for base in (Path.home(), home):
            if target != base and base in target.parents:
                return "~/…"
    except (OSError, RuntimeError):
        pass
    return str(target) if len(target.parts) <= 2 else "/…"


def failure_label(exc: ExchangeError) -> str:
    """Fixed-form reason for an environment failure: ``<check> at <short path>``."""
    check = getattr(exc, "check", None)
    if not check:
        return ""
    where = _short_where(getattr(exc, "where", None))
    return f"{check} at {where}" if where else str(check)


class ExchangeUnavailable(ExchangeError):
    status = "offline"
    exit_code = 1


class RemoteRewind(ExchangeError):
    status = "remote-rewind"


class PushRetryExhausted(ExchangeError):
    status = "retry-exhausted"
    exit_code = 1


class ExchangeBlocked(ExchangeError):
    status = "dependency-blocked"
    exit_code = 1


@dataclass(frozen=True)
class ExchangeSnapshot:
    """One tip as this exchange read it.

    ``files`` lists every operation path in the tree with its blob id. ``operations`` and
    ``raw_objects`` hold only what was read: all of it, or, beside a local store, what the store
    does not have. ``classification`` judges the whole set, stored and read together.
    An indexed store already knows its prefix, so only checked additions are
    carried in that snapshot's classification.
    ``shards`` are the listed folders whose tree can stand unchanged in a new commit.
    """

    tip: str | None
    operations: dict[str, object]
    raw_objects: dict[str, bytes]
    classification: object | None = None
    files: Mapping[str, str] = field(default_factory=dict)
    shards: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class PublishResult:
    tip: str
    confirmed: tuple[str, ...]
    attempts: int
    snapshot: ExchangeSnapshot | None = None


@dataclass(frozen=True)
class RenderResult:
    commit: str
    op_ids: tuple[str, ...]


class GitExchange:
    """One contained, plumbing-only exchange repository."""

    def __init__(
        self,
        root: Path | str,
        remote: Path | str,
        ref: str = DEFAULT_REF,
        *,
        forbidden_roots: Iterable[Path | str] = (),
        guard_tip: str | None = None,
        max_objects: int = MAX_TREE_OBJECTS,
        stored: Callable[[], Mapping[str, bytes]] | None = None,
        receive: Callable[[Mapping[str, object]], None] | None = None,
        stored_blobs: Callable[[], Mapping[str, str] | None] | None = None,
        classify_append: Callable[..., Mapping[str, object] | None] | None = None,
    ):
        self.root = Path(root).expanduser()
        self.remote = str(remote)
        self.ref = str(ref)
        self.max_objects = int(max_objects)
        # The device's own store: ``stored`` gives the envelope of every operation it holds, by ID,
        # and ``receive`` adds operations to it. Without them every fetch reads the whole tree.
        # The optional blob index gives the SHA-1 and SHA-256 Git blob IDs for each stored operation.
        self._store_envelopes = stored
        self._store_blobs = stored_blobs
        self._classify_append = classify_append
        self._receive = receive
        if guard_tip is not None and not re.fullmatch(r"[0-9a-f]{40,64}", guard_tip):
            raise ExchangeError("persistent remote guard tip is invalid", check="guard-tip-invalid")
        self.guard_tip = guard_tip
        self._forbidden_roots = [Path(item).expanduser() for item in forbidden_roots]
        self._prepared = False
        self._stored: dict[bytes, str] = {}   # blobs written to this repository, and their ids
        self._login: list[tuple[str, str]] | None = None
        self._hooks_dir = self.root / "disabled-hooks"
        if (
            not self.ref.startswith("refs/heads/")
            or ".." in self.ref
            or "@{" in self.ref
            or "//" in self.ref
            or self.ref.endswith(("/", ".", ".lock"))
        ):
            raise ExchangeError("MEM_SYNC_REF must be a full refs/heads/* ref", check="ref-invalid")
        if (
            not self.remote
            or self.remote.startswith("-")
            or any(char in self.remote for char in ("\x00", "\n", "\r"))
        ):
            raise ExchangeError("remote URL is missing or invalid", check="remote-invalid")
        self._validate_location()

    def set_forbidden_roots(self, roots: Iterable[Path | str]) -> None:
        self._forbidden_roots = [Path(item).expanduser() for item in roots]

    @staticmethod
    def _within(path: Path, parent: Path) -> bool:
        try:
            path.relative_to(parent)
            return True
        except ValueError:
            return False

    @staticmethod
    def _git_marker_valid(marker: Path) -> bool:
        """True when ``marker`` is something Git itself would open as a repository.

        A ``.git`` directory counts only with a ``HEAD``; a ``.git`` file only
        when it points somewhere with ``gitdir:``; a symlink counts by what it
        points at. An empty directory (or one holding only ``config.worktree``)
        is leftover debris, not a project marker.
        """
        try:
            info = marker.stat()
            if stat.S_ISDIR(info.st_mode):
                (marker / "HEAD").lstat()
                return True
            if stat.S_ISREG(info.st_mode):
                with marker.open("rb") as handle:
                    return handle.read(512).startswith(b"gitdir:")
            return False
        except (FileNotFoundError, NotADirectoryError):
            return False
        except OSError as exc:
            raise ExchangeError(
                "cannot inspect synchronized project marker",
                check="marker-unreadable", where=marker.parent,
            ) from exc

    @classmethod
    def _git_worktree_ancestor(cls, path: Path) -> Path | None:
        """Return a containing Git worktree root without invoking Git."""
        for candidate in (path, *path.parents):
            if cls._git_marker_valid(candidate / ".git"):
                return candidate
        return None

    def _validate_location(self) -> None:
        if not self.root.is_absolute():
            raise ExchangeError("MEM_SYNC_DIR must be absolute",
                                check="exchange-dir-relative")
        probe = Path(self.root.anchor)
        for part in self.root.parts[1:]:
            probe = probe / part
            if probe.exists() and probe.is_symlink():
                raise ExchangeError(f"exchange path contains symlink: {probe}",
                                    check="exchange-dir-symlink", where=probe)
        resolved = self.root.resolve(strict=False)
        containing_worktree = self._git_worktree_ancestor(resolved)
        if containing_worktree is not None:
            raise ExchangeError(
                "exchange path is inside a Git project tree: "
                f"{containing_worktree}",
                check="exchange-in-git-tree", where=containing_worktree,
            )
        config_home = Path(
            os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")
        ).expanduser().resolve(strict=False)
        forbidden = [config_home]
        forbidden.extend(item.resolve(strict=False) for item in self._forbidden_roots)
        for item in forbidden:
            if resolved == item or self._within(resolved, item):
                raise ExchangeError(f"exchange path is inside a forbidden root: {item}",
                                    check="exchange-in-forbidden-root")
        remote_path = self._local_remote_path()
        if remote_path is not None:
            if not remote_path.is_absolute():
                raise ExchangeError("local remote path must be absolute",
                                    check="remote-path-relative")
            remote_resolved = remote_path.resolve(strict=False)
            remote_worktree = self._git_worktree_ancestor(remote_resolved)
            if remote_worktree is not None:
                raise ExchangeError(
                    "local remote is inside a Git project tree: "
                    f"{remote_worktree}",
                    check="remote-in-git-tree", where=remote_worktree,
                )
            for item in forbidden:
                if remote_resolved == item or self._within(remote_resolved, item):
                    raise ExchangeError(
                        f"local remote is inside a forbidden root: {item}",
                        check="remote-in-forbidden-root",
                    )

    def _local_remote_path(self) -> Path | None:
        """Resolve a local transport target without treating scp syntax as a path."""
        parsed = urlparse(self.remote)
        if parsed.scheme == "file":
            if parsed.netloc not in ("", "localhost"):
                raise ExchangeError("file remote must not name a remote host")
            return Path(unquote(parsed.path)).expanduser()
        if parsed.scheme:
            if parsed.scheme == "ext":
                raise ExchangeError("ext Git transport is forbidden")
            return None
        if re.match(r"^[^/\\]+@?[^/\\]*:", self.remote):
            return None
        return Path(self.remote).expanduser()

    def _validate_existing_tree(self) -> None:
        """Reject symlinks anywhere below an existing exchange before Git runs."""
        if not self.root.exists():
            return
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)

        def walk(directory_fd: int) -> None:
            for name in os.listdir(directory_fd):
                info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                if stat.S_ISLNK(info.st_mode):
                    raise ExchangeError(f"exchange repository contains symlink: {name}")
                if stat.S_ISDIR(info.st_mode):
                    child_fd = os.open(name, flags, dir_fd=directory_fd)
                    try:
                        walk(child_fd)
                    finally:
                        os.close(child_fd)
                elif not stat.S_ISREG(info.st_mode):
                    raise ExchangeError(
                        f"exchange repository contains unsafe file type: {name}"
                    )
                elif info.st_nlink != 1:
                    raise ExchangeError(
                        f"exchange repository contains multiply linked file: {name}"
                    )

        try:
            root_fd = os.open(self.root, flags)
            try:
                walk(root_fd)
            finally:
                os.close(root_fd)
        except OSError as exc:
            raise ExchangeError("cannot safely inspect exchange repository") from exc

    def _validate_local_config(self) -> None:
        """Accept only inert bare-repository metadata from local config."""
        path = self.root / "config"
        if not path.exists():
            return
        try:
            info = os.stat(path, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ExchangeError("exchange Git config is not a private regular file")
            parser = configparser.RawConfigParser(
                interpolation=None, strict=True, empty_lines_in_values=False
            )
            with path.open("r", encoding="utf-8", errors="strict") as handle:
                parser.read_file(handle)
        except (OSError, UnicodeError, configparser.Error) as exc:
            raise ExchangeError("exchange Git config is malformed or unreadable") from exc
        # ``git init --bare`` on macOS also writes ignorecase and
        # precomposeunicode; both only shape worktree paths, which a bare
        # plumbing-only exchange never has.
        allowed = {
            ("core", "repositoryformatversion"): {"0"},
            ("core", "filemode"): {"true", "false"},
            ("core", "bare"): {"true"},
            ("core", "logallrefupdates"): {"true", "false"},
            ("core", "ignorecase"): {"true", "false"},
            ("core", "precomposeunicode"): {"true", "false"},
            ("extensions", "objectformat"): {"sha1", "sha256"},
        }
        for section in parser.sections():
            for key, value in parser.items(section, raw=True):
                accepted = allowed.get((section.lower(), key.lower()))
                if accepted is None or value.strip().lower() not in accepted:
                    raise ExchangeError(
                        f"exchange Git config key is not allowlisted: {section}.{key}"
                    )

    def _prepare(self) -> None:
        if self._prepared:
            self._validate_location()
            self._validate_existing_tree()
            self._validate_local_config()
            return
        self._validate_location()
        self._validate_existing_tree()
        self._validate_local_config()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._validate_existing_tree()
        try:
            os.chmod(self.root, stat.S_IRWXU)
        except OSError as exc:
            raise ExchangeError(f"cannot make exchange root private: {exc}") from exc
        if not (self.root / "HEAD").exists():
            self._run("init", "--bare")
            self._run(
                "symbolic-ref", "HEAD", "refs/heads/hearting-memory-v2"
            )
        self._validate_local_config()
        self._hooks_dir.mkdir(mode=0o700, exist_ok=True)
        if any(self._hooks_dir.iterdir()):
            raise ExchangeError("trusted empty hooks directory is not empty")
        for name in ("HEAD", "config", "objects", "refs", "disabled-hooks"):
            if (self.root / name).is_symlink():
                raise ExchangeError(f"exchange repository contains symlink: {name}")
        self._prepared = True

    def _safe_detail(self, result: subprocess.CompletedProcess, fallback: str) -> str:
        lines = result.stderr.decode("utf-8", errors="replace").strip().splitlines()
        detail = lines[-1] if lines else fallback
        detail = detail.replace(self.remote, "<remote>").replace(
            str(self.root), "<exchange>"
        )
        detail = re.sub(r"://[^/@\s]+@", "://***@", detail)
        return detail[-512:]

    # Where a credential helper finds the login it keeps.
    _HELPER_ENV = ("XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS",
                   "GH_CONFIG_DIR", "GH_TOKEN", "GITHUB_TOKEN", "GNUPGHOME", "WSL_INTEROP")

    def _login_config(self) -> list[tuple[str, str]]:
        """This person's own `credential.*` git settings, in git's order, for an https remote; else nothing.

        Commands here read no git configuration, so an https remote had no login at all on a device
        whose ordinary git reaches it (12-23). With these git chooses and asks the helpers (gh, a
        keychain) just as it does for them. `MEM_SYNC_GIT_ASKPASS`, when set, stays the only login."""
        if self._login is None:
            self._login = []
            if self.remote.lower().startswith("https://") and not os.environ.get("MEM_SYNC_GIT_ASKPASS"):
                env = {name: value for name, value in os.environ.items()
                       if not name.startswith("GIT_") or name.startswith("GIT_CONFIG_")}
                found = b""
                with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                    # From `/`: no repository's own configuration is read.
                    found = subprocess.run(
                        ["git", "-C", "/", "config", "--null", "--get-regexp", r"^credential\."],
                        env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                        timeout=10).stdout
                for entry in filter(None, found.decode("utf-8", errors="surrogateescape").split("\0")):
                    name, _, value = entry.partition("\n")
                    self._login.append((name, value))
                if self._login:  # nobody may be there to answer a window
                    self._login.append(("credential.interactive", "false"))
        return self._login

    def _command_env(self, args: tuple[str, ...]) -> tuple[list[str], dict[str, str]]:
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(Path.home()),
            "LANG": os.environ.get("LANG", "C.UTF-8"),
            "GIT_AUTHOR_NAME": "Hearting memory sync",
            "GIT_AUTHOR_EMAIL": "memory-sync@localhost.invalid",
            "GIT_COMMITTER_NAME": "Hearting memory sync",
            "GIT_COMMITTER_EMAIL": "memory-sync@localhost.invalid",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG": "/dev/null",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_TERMINAL_PROMPT": "0",
        }
        askpass = os.environ.get("MEM_SYNC_GIT_ASKPASS")
        if askpass:
            askpass_path = Path(askpass)
            if not askpass_path.is_absolute() or askpass_path.is_symlink():
                raise ExchangeError("MEM_SYNC_GIT_ASKPASS must be an absolute regular path")
            env["GIT_ASKPASS"] = str(askpass_path)
        ssh_command = os.environ.get("MEM_SYNC_GIT_SSH_COMMAND")
        if ssh_command:
            env["GIT_SSH_COMMAND"] = ssh_command
        if os.environ.get("MEM_SYNC_ALLOW_SSH_AGENT") == "1":
            agent_socket = os.environ.get("SSH_AUTH_SOCK")
            if agent_socket:
                env["SSH_AUTH_SOCK"] = agent_socket
        command = [
            "git", "-c", f"core.hooksPath={self._hooks_dir}",
            "-c", "protocol.ext.allow=never",
            "-c", "core.symlinks=false",
            "-c", "core.fsyncObjectFiles=true",
            "-c", "filter.lfs.required=false",
            # Auto maintenance must finish before git returns: a detached run
            # keeps rewriting the exchange (lock files appear and vanish) while
            # the next validation walks the tree.
            "-c", "maintenance.autoDetach=false",
            "-c", "gc.autoDetach=false",
            "--git-dir", str(self.root), *args,
        ]
        if login := self._login_config():
            # In the environment, not the arguments: a helper line may hold what others should not list.
            env["GIT_CONFIG_COUNT"] = str(len(login))
            for index, (name, value) in enumerate(login):
                env[f"GIT_CONFIG_KEY_{index}"], env[f"GIT_CONFIG_VALUE_{index}"] = name, value
            env["GCM_INTERACTIVE"] = "never"
            env.pop("GIT_CONFIG")  # it would hide these from a helper's own `git config`
            for name in self._HELPER_ENV:
                if os.environ.get(name):
                    env[name] = os.environ[name]
        return command, env

    def _run(
        self,
        *args: str,
        input_bytes: bytes | None = None,
        check: bool = True,
        timeout: int = 30,
    ) -> subprocess.CompletedProcess:
        command, env = self._command_env(args)
        # A helper that does not answer goes with the git that asked it. Only then a group of its own:
        # ssh may ask its question at this terminal.
        apart = bool(self._login_config())
        try:
            with subprocess.Popen(
                command, stdin=subprocess.DEVNULL if input_bytes is None and apart else
                None if input_bytes is None else subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, start_new_session=apart,
            ) as process:
                try:
                    out, err = process.communicate(input_bytes, timeout=timeout)
                except BaseException:
                    if apart:
                        with contextlib.suppress(OSError):
                            os.killpg(process.pid, signal.SIGKILL)
                    process.kill()
                    raise
            result = subprocess.CompletedProcess(command, process.returncode, out, err)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ExchangeUnavailable(f"git transport unavailable: {exc}") from exc
        if check and result.returncode != 0:
            raise ExchangeError(
                self._safe_detail(result, f"git exited {result.returncode}"),
                check=_local_fault(result.stderr), where=self.root,
            )
        return result

    def _rev(self, ref: str) -> str | None:
        result = self._run("rev-parse", "--verify", ref, check=False)
        if result.returncode != 0:
            return None
        value = result.stdout.decode("ascii", errors="strict").strip()
        return value if re.fullmatch(r"[0-9a-f]{40,64}", value) else None

    def _is_ancestor(self, older: str, newer: str) -> bool:
        return self._run(
            "merge-base", "--is-ancestor", older, newer, check=False
        ).returncode == 0

    def _remote_tip(self) -> str | None:
        self._prepare()
        result = self._run(
            "ls-remote", "--refs", self.remote, self.ref, check=False, timeout=30
        )
        if result.returncode != 0:
            raise ExchangeUnavailable(self._safe_detail(result, "remote lookup failed"))
        output = result.stdout.decode("ascii", errors="strict").strip()
        if not output:
            return None
        first = output.splitlines()[0].split()[0]
        if not re.fullmatch(r"[0-9a-f]{40,64}", first):
            raise ExchangeError("remote returned an invalid object id")
        return first

    def _discard_torn_fetch_ref(self) -> None:
        """Unlink a loose scratch fetch ref whose bytes Git cannot read.

        Power loss can leave the file empty or torn. Git then ignores it as
        broken, refuses ``update-ref -d`` on it, and fails every later fetch,
        so the exchange stalls until someone removes it by hand. The ref only
        holds the last fetched tip and is replaced before each use, so nothing
        is lost. Integration, rendered, and remote-guard refs are never touched.
        """
        path = self.root.joinpath(*FETCH_REF.split("/"))
        try:
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        except FileNotFoundError:
            return
        except OSError:
            data = b""
        else:
            try:
                data = os.read(fd, 256)
            except OSError:
                data = b""
            finally:
                os.close(fd)
        if _LOOSE_OID.fullmatch(data):
            return
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise ExchangeError("cannot remove a torn fetch ref",
                                check="fetched-ref-broken", where=self.root) from exc

    def _fresh_fetch_tip(self) -> str | None:
        guarded = self._rev(GUARD_REF)
        guards = tuple(
            dict.fromkeys(value for value in (guarded, self.guard_tip) if value)
        )
        for _attempt in range(3):
            advertised = self._remote_tip()
            self._discard_torn_fetch_ref()
            self._run("update-ref", "-d", FETCH_REF, check=False)
            if advertised is None:
                if guards:
                    raise RemoteRewind("authoritative protected ref disappeared")
                return None
            result = self._run(
                "fetch", "--no-tags", self.remote, f"+{self.ref}:{FETCH_REF}",
                check=False, timeout=60,
            )
            if result.returncode != 0:
                fault = _local_fault(result.stderr)
                if fault:
                    raise ExchangeError("fresh fetch failed in the local exchange",
                                        check=fault, where=self.root)
                raise ExchangeUnavailable(self._safe_detail(result, "fresh fetch failed"))
            fetched = self._rev(FETCH_REF)
            confirmed_advertisement = self._remote_tip()
            if fetched != confirmed_advertisement:
                continue
            for guard in guards:
                if not self._is_ancestor(guard, fetched):
                    raise RemoteRewind(
                        "authoritative protected ref is not a descendant of guard"
                    )
            return fetched
        raise ExchangeUnavailable("authoritative ref changed during three fresh fetches")

    def _batch_blobs(self, oids: Iterable[str]) -> Iterator[bytes]:
        """Read bounded blobs, in order, through one long-lived cat-file process."""

        ordered = tuple(oids)
        if not ordered:
            return
        command, env = self._command_env(("cat-file", "--batch"))
        try:
            process = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
            )
        except OSError as exc:
            raise ExchangeUnavailable(f"git transport unavailable: {exc}") from exc
        assert process.stdin is not None and process.stdout is not None
        try:
            for expected in ordered:
                process.stdin.write(expected.encode("ascii") + b"\n")
                process.stdin.flush()
                header = process.stdout.readline(256)
                if not header.endswith(b"\n") or len(header) >= 256:
                    raise ExchangeError("invalid Git batch blob header")
                try:
                    actual, kind, raw_size = header[:-1].decode("ascii").split()
                    size = int(raw_size)
                except (UnicodeError, ValueError) as exc:
                    raise ExchangeError("invalid Git batch blob header") from exc
                if actual != expected or kind != "blob" or size < 0:
                    raise ExchangeError("Git batch returned an unexpected object")
                if size > MAX_ENVELOPE_BYTES:
                    raise ExchangeError(
                        f"operation envelope exceeds {MAX_ENVELOPE_BYTES} bytes"
                    )
                chunks = bytearray()
                while len(chunks) < size:
                    chunk = process.stdout.read(size - len(chunks))
                    if not chunk:
                        raise ExchangeError("Git blob ended before its declared size")
                    chunks.extend(chunk)
                if process.stdout.read(1) != b"\n":
                    raise ExchangeError("Git blob framing is invalid")
                yield bytes(chunks)
            process.stdin.close()
            returncode = process.wait(timeout=30)
            if returncode != 0:
                raise ExchangeError("Git batch blob inspection failed")
        except BaseException:
            if process.poll() is None:
                process.kill()
            process.wait()
            raise
        finally:
            if not process.stdin.closed:
                process.stdin.close()
            process.stdout.close()
            assert process.stderr is not None
            process.stderr.close()

    def _z_entries(
        self, *args: str, max_items: int, max_bytes: int
    ) -> list[bytes]:
        """Read a NUL-delimited Git stream with caps enforced while reading."""
        command, env = self._command_env(args)
        try:
            process = subprocess.Popen(
                command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env
            )
        except OSError as exc:
            raise ExchangeUnavailable(f"git transport unavailable: {exc}") from exc
        assert process.stdout is not None
        entries: list[bytes] = []
        pending = b""
        total = 0
        try:
            while True:
                chunk = process.stdout.read(64 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    process.kill()
                    raise ExchangeError("Git inspection output exceeds byte limit")
                pending += chunk
                pieces = pending.split(b"\0")
                pending = pieces.pop()
                for item in pieces:
                    if not item:
                        continue
                    entries.append(item)
                    if len(entries) > max_items:
                        process.kill()
                        raise ExchangeError("Git inspection output exceeds item limit")
            returncode = process.wait(timeout=30)
        except BaseException:
            if process.poll() is None:
                process.kill()
            process.wait()
            raise
        finally:
            process.stdout.close()
        if returncode != 0:
            raise ExchangeError("Git streaming inspection failed")
        if pending:
            raise ExchangeError("Git returned an unterminated tree entry")
        return entries

    def _validate_add_only_history(self, tip: str, guard: str | None) -> None:
        revision = f"{guard}..{tip}" if guard else tip
        result = self._run(
            "rev-list", "--reverse", "--topo-order", "--parents",
            f"--max-count={MAX_HISTORY_COMMITS + 1}", revision,
        )
        lines = result.stdout.decode("ascii", errors="strict").splitlines()
        if len(lines) > MAX_HISTORY_COMMITS:
            raise ExchangeError("exchange history exceeds traversal limit")
        commits = []
        for line in lines:
            fields = line.split()
            if not fields or not all(re.fullmatch(r"[0-9a-f]{40,64}", item)
                                     for item in fields):
                raise ExchangeError("invalid exchange commit history")
            commits.append(fields[0])
        if commits:
            changed = self._run(
                "diff-tree", "--stdin", "--root", "-r", "-m",
                "--no-commit-id", "--name-only", "--diff-filter=CDMRTUXB", "-z",
                input_bytes=("\n".join(commits) + "\n").encode("ascii"),
                check=False,
            )
            if changed.returncode != 0:
                raise ExchangeError("cannot validate immutable operation history")
            if changed.stdout:
                raise ExchangeError(
                    "immutable operation history changed or deleted an existing path"
                )

    def _listing(self, tip: str) -> tuple[list[tuple[str, str, str]], dict[str, str]]:
        """Every operation path with its ID and blob id, checked by name, and the reusable folders."""
        chunks = self._z_entries(
            "ls-tree", "-r", "-t", "-z", "--full-tree", tip,
            max_items=self.max_objects + _TREE_FOLDERS,
            max_bytes=max(4096, (self.max_objects + _TREE_FOLDERS) * 192),
        )
        entries: list[tuple[str, str, str]] = []
        seen_paths: set[str] = set()
        shards: dict[str, str] = {}
        nested: set[str] = set()
        for chunk in chunks:
            try:
                left, path_bytes = chunk.split(b"\t", 1)
                mode, obj_type, oid = left.decode("ascii").split(" ", 2)
                if obj_type == "tree":
                    # Folders are not tracked paths: they are only kept for writing.
                    folder = path_bytes.decode("ascii", errors="replace")
                    if _SHARD_PATH.fullmatch(folder):
                        shards[folder] = oid
                    else:
                        nested.add(folder.rpartition("/")[0])
                    continue
                path = path_bytes.decode("ascii")
            except (ValueError, UnicodeDecodeError) as exc:
                raise ExchangeError("invalid exchange tree entry") from exc
            match = _OP_PATH.fullmatch(path)
            if mode != "100644" or obj_type != "blob" or match is None:
                raise ExchangeError(f"unexpected or unsafe tracked path: {path}")
            op_id = match.group(2)
            if match.group(1) != op_id[:2]:
                raise ExchangeError(f"operation shard mismatch: {path}")
            if path in seen_paths:
                raise ExchangeError(f"duplicate operation path: {path}")
            seen_paths.add(path)
            entries.append((path, op_id, oid))
        if len(entries) > self.max_objects:
            raise ExchangeError("Git inspection output exceeds item limit")
        used = {path.rpartition("/")[0] for path in seen_paths} - nested
        return entries, {folder: oid for folder, oid in shards.items() if folder in used}

    def _read_operations(
        self, entries: list[tuple[str, str, str]],
        *, checked: Mapping[str, ValidatedOperation] | None = None,
    ) -> Iterator[dict[str, ValidatedOperation]]:
        """Read and check these files, in parts of at most ``MAX_TREE_BYTES``."""
        part: dict[str, ValidatedOperation] = {}
        total = 0
        blobs = self._batch_blobs(oid for _path, _op_id, oid in entries)
        for (path, op_id, oid), raw in zip(entries, blobs):
            if part and total + len(raw) > MAX_TREE_BYTES:
                yield part
                part, total = {}, 0
            total += len(raw)
            try:
                known = checked.get(path) if checked is not None else None
                if known is not None and known.raw == raw:
                    operation = known
                else:
                    operation = validate_operation(raw, path=path)
            except ProtocolError as exc:
                raise ExchangeError(
                    f"invalid protocol operation: {exc.code}"
                ) from exc
            part[op_id] = operation
        next(blobs, None)   # lets the reader end: its exit status is part of the read
        if part:
            yield part

    @staticmethod
    def _judge(operations: Iterable[object]):
        classification = classify_operations(operations)
        if classification.hard_failures:
            codes = ",".join(item.code for item in classification.hard_failures[:8])
            raise ExchangeError(f"whole-set protocol validation failed: {codes}")
        return classification

    def _judge_beside_store(self, operations, *, included=None, held=None):
        if self._classify_append:
            additions = self._classify_append(operations, included=included)
            if additions is not None:
                return Classification(additions, tuple(sorted(additions)), {}, {})
        if held is None:
            held = self._store_envelopes() if self._store_envelopes else {}
        kept = [raw for op_id, raw in held.items()
                if op_id not in operations and (included is None or op_id in included)]
        return self._judge([*kept, *operations.values()])

    @staticmethod
    def _blob_id(raw: bytes, width: int) -> str:
        """The id Git gives these bytes, in a repository whose ids are ``width`` long."""
        digest = hashlib.sha1() if width == 40 else hashlib.sha256()
        digest.update(b"blob %d\0" % len(raw))
        digest.update(raw)
        return digest.hexdigest()

    @staticmethod
    def _outline(operation):
        """What the whole-set judgement reads of an operation, without its body."""
        payload = {name: operation.payload[name] for name in
                   ("replica_id", "counter", "parents", "namespace_parents",
                    "project_key", "kind", "schema_minor") if name in operation.payload}
        if operation.supported:
            payload["mutations"] = [{"record_id": item["record_id"]}
                                    for item in operation.payload["mutations"]]
            if payload["kind"] == "rekey":
                payload["provenance"] = operation.payload["provenance"]
        return replace(operation, payload=payload, envelope={}, raw=b"")

    def _tree(self, tip: str | None, *, beside_store: bool = False) -> ExchangeSnapshot:
        if tip is None:
            return ExchangeSnapshot(None, {}, {})
        entries, shards = self._listing(tip)
        indexed = self._store_blobs() if beside_store and self._store_blobs else None
        held = (self._store_envelopes() if beside_store and indexed is None
                and self._store_envelopes else None)

        def holds(op_id, oid):
            if indexed is not None:
                blobs = indexed.get(op_id, "")
                return oid == (blobs[:40] if len(oid) == 40 else blobs[40:])
            raw = held.get(op_id) if held is not None else None
            return raw is not None and self._blob_id(raw, len(oid)) == oid

        # An operation the store holds is read again only if the listed file is not that very one.
        wanted = [
            (path, op_id, oid) for path, op_id, oid in entries
            if not holds(op_id, oid)
        ]
        parts = self._read_operations(wanted)
        operations = next(parts, {})
        if next(parts, None) is not None:
            parts.close()
            del operations
            if not beside_store or self._receive is None:
                raise ExchangeError("exchange operation bytes exceed configured limit")
            # More than one read may hold: judge all of it first, so a bad file anywhere
            # leaves the store as it was, then store it part by part and read the store.
            outlines = {item.op_id: self._outline(item) for part in self._read_operations(wanted)
                        for item in part.values()}
            self._judge_beside_store(outlines, held=held)
            for part in self._read_operations(wanted):
                self._receive(part)
            return self._tree(tip, beside_store=True)
        classification = (self._judge_beside_store(operations, held=held) if beside_store
                          else self._judge(operations.values()))
        raw_objects = {   # the same bytes, held once for every snapshot
            operation.path: operation.raw for operation in operations.values()
        }
        return ExchangeSnapshot(tip, operations, raw_objects, classification,
                                {path: oid for path, _op_id, oid in entries}, shards)

    def fetch_validate(self) -> ExchangeSnapshot:
        self._prepare()
        self._validate_location()
        guard = self._rev(GUARD_REF)
        tip = self._fresh_fetch_tip()
        if tip is not None:
            self._validate_add_only_history(tip, guard)
        return self._tree(tip, beside_store=True)

    fetch_and_validate = fetch_validate
    fetch = fetch_validate

    def side_tips(self, kind: str) -> dict[str, str]:
        """Advertise all branches of one kind in one call, outside the protected ref."""
        self._prepare()
        prefix = f"{self.ref}-{kind}/".encode("utf-8")
        result = self._run("ls-remote", "--refs", "--heads", self.remote, prefix.decode() + "*",
                           check=False)
        if result.returncode != 0:
            raise ExchangeUnavailable(f"{kind} branch lookup failed")
        tips = {}
        for line in result.stdout.splitlines():
            oid, sep, ref = line.partition(b"\t")
            if not sep or not ref.startswith(prefix):
                raise ExchangeError(f"invalid {kind} branch advertisement")
            replica = ref[len(prefix):].decode("ascii", errors="replace")
            if not _FILING_REPLICA.fullmatch(replica):
                continue
            if not re.fullmatch(rb"[0-9a-f]{40}|[0-9a-f]{64}", oid) or replica in tips:
                raise ExchangeError(f"invalid {kind} branch tip")
            tips[replica] = oid.decode("ascii")
            if len(tips) > _FILING_MAX_REPLICAS:
                raise ExchangeError(f"too many {kind} branches")
        return tips

    def has_side_tip(self, tip: str) -> bool:
        return self._run("cat-file", "-t", tip, check=False).stdout == b"commit\n"

    def fetch_side_tips(self, tips: Iterable[str]) -> None:
        """Fetch advertised objects without updating local refs (also on Git 2.25)."""
        wanted = tuple(dict.fromkeys(tips))
        if wanted:
            self._run("fetch", "--no-tags", "--no-auto-gc",
                      self.remote, *wanted, timeout=60)

    def read_side(self, kind: str, tip: str, *, max_bytes: int) -> bytes:
        entries = self._z_entries("ls-tree", "-z", "--full-tree", tip, max_items=1, max_bytes=512)
        if len(entries) != 1 or not (match := _SIDE_TREE_ENTRIES[kind].fullmatch(entries[0])):
            raise ExchangeError(f"unexpected {kind} tree")
        oid = match[1].decode("ascii")
        size = self._run("cat-file", "-s", oid).stdout.strip()
        if not size.isdigit() or int(size) > max_bytes:
            raise ExchangeError(f"{kind} snapshot exceeds byte limit")
        return self._run("cat-file", "blob", oid).stdout

    def side_commit(self, kind: str, data: bytes) -> str:
        """Produce a stable, parentless commit so an unchanged file needs no push."""
        tree = self._write_tree({SIDE_FILES[kind]: data})
        identity = "Hearting memory sync <memory-sync@localhost.invalid> 0 +0000"
        commit = (f"tree {tree}\nauthor {identity}\ncommitter {identity}\n\n"
                  f"Hearting memory {kind} snapshot\n").encode("ascii")
        return self._run("hash-object", "-w", "-t", "commit", "--stdin",
                         input_bytes=commit).stdout.decode("ascii").strip()

    def publish_side(self, kind: str, replica: str, commit: str, advertised: str | None) -> None:
        if not _FILING_REPLICA.fullmatch(replica):
            raise ExchangeError(f"invalid local {kind} replica")
        ref = f"{self.ref}-{kind}/{replica}"
        self._run("push", f"--force-with-lease={ref}:{advertised or ''}", self.remote,
                  f"{commit}:{ref}", timeout=60)

    def _write_tree(self, raw_objects: Mapping[str, bytes],
                    base: ExchangeSnapshot | None = None) -> str:
        """Write these files over ``base`` as one tree; only new bytes and changed folders are written.

        A union is the whole history of operations. One git for each of them took a slow device eleven
        minutes (12-23, 16,762 operations), so a faster one always pushed first and it began again.
        """
        files: dict[str, str] = {}
        for path, raw in raw_objects.items():
            if raw not in self._stored:
                self._stored[raw] = self._run(
                    "hash-object", "-w", "--stdin", input_bytes=raw
                ).stdout.decode("ascii").strip()
            files[path] = self._stored[raw]
        entries: dict[str, str] = {}
        if base is not None:
            changed = {path.rpartition("/")[0] for path, oid in files.items()
                       if base.files.get(path) != oid}
            same = {folder: oid for folder, oid in base.shards.items() if folder not in changed}
            entries = {folder: f"040000 tree {oid}" for folder, oid in same.items()}
            files = {path: oid for path, oid in {**base.files, **files}.items()
                     if path.rpartition("/")[0] not in same}
        entries.update((path, f"100644 blob {oid}") for path, oid in files.items())
        folders: dict[tuple[str, ...], dict[str, str]] = {(): {}}
        for path, entry in entries.items():
            *parents, name = path.split("/")
            folder = tuple(parents)
            for depth in range(len(folder), 0, -1):
                if folder[:depth] in folders:
                    break
                folders[folder[:depth]] = {}
            folders[folder][name] = entry

        def lines(folder: tuple[str, ...]) -> bytes:
            return b"".join(
                f"{entry}\t{name}".encode() + b"\0" for name, entry in folders[folder].items()
            )

        for depth in range(max(map(len, folders)), 0, -1):   # one git for all folders of a depth
            level = [folder for folder in folders if len(folder) == depth]
            made = self._run(
                "mktree", "-z", "--batch", input_bytes=b"\0".join(map(lines, level))
            ).stdout.decode("ascii").split()
            if len(made) != len(level):
                raise ExchangeError("Git wrote a different number of trees")
            for folder, oid in zip(level, made):
                parent = folders[folder[:-1]]
                if folder[-1] in parent:
                    raise ExchangeError("Git tree prefix collision")
                parent[folder[-1]] = f"040000 tree {oid}"
        return self._run("mktree", "-z", input_bytes=lines(())).stdout.decode("ascii").strip()

    def _commit_union(self, parent: str | None, objects: Mapping[str, bytes],
                      base: ExchangeSnapshot | None = None) -> str:
        tree = self._write_tree(objects, base)
        previous = self._rev(INTEGRATION_REF)
        parents = [parent] if parent else []
        if previous and previous != parent:
            if parent is None or not self._is_ancestor(previous, parent):
                parents.append(previous)
        if parent:
            current_tree = self._run(
                "rev-parse", f"{parent}^{{tree}}"
            ).stdout.decode("ascii").strip()
            if current_tree == tree and parents == [parent]:
                self._run("update-ref", INTEGRATION_REF, parent)
                return parent
        elif previous:
            previous_tree = self._run(
                "rev-parse", f"{previous}^{{tree}}"
            ).stdout.decode("ascii").strip()
            if previous_tree == tree:
                return previous
        args = ["commit-tree", tree]
        for commit_parent in parents:
            args.extend(["-p", commit_parent])
        commit = self._run(
            *args, input_bytes=b"hearting memory v2 immutable operation union\n"
        ).stdout.decode("ascii").strip()
        self._run("update-ref", INTEGRATION_REF, commit)
        return commit

    def _render_local(self, operations: Mapping[str, ValidatedOperation]) -> str:
        """Make local operation bytes durable and reachable before remote I/O."""
        objects = {path: op.raw for path, op in operations.items()}
        self._write_render_evidence(objects)
        tree = self._write_tree(objects)
        commit = self._run(
            "commit-tree", tree,
            input_bytes=b"hearting memory v2 durable rendered operations\n",
        ).stdout.decode("ascii").strip()
        self._run("update-ref", RENDERED_REF, commit)
        # These are this device's own writes, not something received: every part, no limit.
        entries, _shards = self._listing(commit)
        rendered = [item for part in self._read_operations(entries, checked=operations)
                    for item in part.values()]
        self._judge(rendered)
        if {item.path: item.raw for item in rendered} != dict(objects):
            raise ExchangeError("rendered operation evidence differs from local bytes")
        self._fsync_render_evidence(commit)
        return commit

    @staticmethod
    def _fsync_directory(path: Path) -> None:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def _fsync_render_evidence(self, commit: str) -> None:
        """Reopen and fsync the rendered ref and all containing directories."""
        ref_path = self.root / RENDERED_REF
        try:
            info = os.stat(ref_path, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ExchangeError("rendered Git ref is not a private regular file")
            fd = os.open(ref_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
            directories = {self.root / "objects"}
            cursor = ref_path.parent
            while True:
                directories.add(cursor)
                if cursor == self.root:
                    break
                cursor = cursor.parent
            for directory in sorted(
                directories,
                key=lambda item: len(item.parts), reverse=True,
            ):
                self._fsync_directory(directory)
        except OSError as exc:
            raise ExchangeError("cannot fsync rendered Git ref evidence") from exc

    def _write_render_evidence(self, objects: Mapping[str, bytes]) -> None:
        """Atomically persist canonical op bytes independently of Git packing."""
        evidence_dir = self.root / "rendered-evidence"
        evidence_dir.mkdir(mode=0o700, exist_ok=True)
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            directory_fd = os.open(evidence_dir, flags)
        except OSError as exc:
            raise ExchangeError("cannot open rendered evidence directory safely") from exc
        try:
            for path, raw in sorted(objects.items()):
                match = _OP_PATH.fullmatch(path)
                if match is None:
                    raise ExchangeError("rendered evidence path is invalid")
                name = f"{match.group(2)}.json"
                temporary = f".{name}.{secrets.token_hex(8)}.tmp"
                create_flags = (
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL
                    | getattr(os, "O_NOFOLLOW", 0)
                )
                fd = os.open(temporary, create_flags, 0o600, dir_fd=directory_fd)
                try:
                    view = memoryview(raw)
                    while view:
                        written = os.write(fd, view)
                        if written <= 0:
                            raise OSError("short rendered evidence write")
                        view = view[written:]
                    os.fsync(fd)
                finally:
                    os.close(fd)
                os.replace(
                    temporary, name,
                    src_dir_fd=directory_fd, dst_dir_fd=directory_fd,
                )
                os.fsync(directory_fd)
                verify_fd = os.open(
                    name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
                    dir_fd=directory_fd,
                )
                try:
                    info = os.fstat(verify_fd)
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        raise ExchangeError("rendered evidence is not a private regular file")
                    chunks = []
                    while True:
                        chunk = os.read(verify_fd, 65536)
                        if not chunk:
                            break
                        chunks.append(chunk)
                    if b"".join(chunks) != raw:
                        raise ExchangeError("rendered evidence bytes changed after rename")
                finally:
                    os.close(verify_fd)
        except OSError as exc:
            raise ExchangeError("cannot persist rendered operation evidence") from exc
        finally:
            os.close(directory_fd)

    def _validated_local_objects(
        self, operations: Iterable[Mapping | ValidatedOperation]
    ) -> tuple[dict[str, ValidatedOperation], set[str]]:
        local: dict[str, ValidatedOperation] = {}
        op_ids: set[str] = set()
        for operation in operations:
            validated = validate_operation(operation)
            op_id = validated.op_id
            path = operation_path(op_id)
            previous = local.get(path)
            if previous is not None and previous.raw != validated.raw:
                raise ExchangeError(f"local immutable path collision: {path}")
            local[path] = validated
            op_ids.add(op_id)
        return local, op_ids

    def render_operations(
        self,
        operations: Iterable[Mapping | ValidatedOperation],
        *,
        phase_callback: Callable[[str, str, tuple[str, ...]], None] | None = None,
    ) -> RenderResult:
        local, op_ids = self._validated_local_objects(operations)
        if not local:
            return RenderResult("", ())
        self._prepare()
        commit = self._render_local(local)
        ordered_ids = tuple(sorted(op_ids))
        if phase_callback is not None:
            phase_callback("rendered", commit, ordered_ids)
        return RenderResult(commit, ordered_ids)

    def publish_operations(
        self,
        operations: Iterable[Mapping | ValidatedOperation],
        *,
        max_attempts: int = 3,
        phase_callback: Callable[[str, str, tuple[str, ...]], None] | None = None,
        fold_callback: Callable[[ExchangeSnapshot], None] | None = None,
        initial_snapshot: ExchangeSnapshot | None = None,
    ) -> PublishResult:
        if not 1 <= int(max_attempts) <= 3:
            raise ExchangeError("push retry count must be between 1 and 3")
        local, op_ids = self._validated_local_objects(operations)
        if not local:
            snapshot = initial_snapshot or self.fetch_validate()
            classification = snapshot.classification
            if classification is not None and (
                classification.deferred or classification.quarantined
            ):
                raise ExchangeBlocked(
                    "deferred or quarantined operation prevents publish completion"
                )
            return PublishResult(snapshot.tip or "", (), 0, snapshot)
        self._prepare()
        rendered_commit = self._render_local(local)
        local_bytes = {path: op.raw for path, op in local.items()}
        if phase_callback is not None:
            phase_callback("rendered", rendered_commit, tuple(sorted(op_ids)))
        last_detail = "push rejected"
        for attempt in range(1, max_attempts + 1):
            snapshot = (
                initial_snapshot if attempt == 1 and initial_snapshot is not None
                else self.fetch_validate()
            )
            added = dict(snapshot.operations)
            for path, operation in sorted(local.items()):
                listed = snapshot.files.get(path)
                if listed is not None and listed != self._blob_id(operation.raw, len(listed)):
                    raise ExchangeError(f"remote immutable path collision: {path}")
                added[operation.op_id] = operation
            included = {path.rsplit("/", 1)[1][:-5] for path in snapshot.files} | op_ids
            held = (snapshot.classification.operations
                    if self._classify_append is None and snapshot.classification is not None else None)
            classification = self._judge_beside_store(added, included=included, held=held)
            if classification.deferred or classification.quarantined:
                raise ExchangeBlocked(
                    "deferred or quarantined operation prevents push and confirmation"
                )
            commit = self._commit_union(snapshot.tip, local_bytes, snapshot)
            if phase_callback is not None:
                phase_callback("committed", commit, tuple(sorted(op_ids)))
            if fold_callback is not None:
                fold_callback(ExchangeSnapshot(
                    commit,
                    added,
                    {operation.path: operation.raw for operation in added.values()},
                    classification,
                ))
            if snapshot.tip == commit:
                confirmed, authoritative = self._fresh_confirm_many(op_ids)
                return PublishResult(commit, confirmed, attempt, authoritative)
            result = self._run(
                "push", "--porcelain", self.remote, f"{commit}:{self.ref}",
                check=False, timeout=60,
            )
            if result.returncode == 0:
                confirmed, authoritative = self._fresh_confirm_many(op_ids)
                return PublishResult(commit, confirmed, attempt, authoritative)
            last_detail = self._safe_detail(result, "fast-forward push rejected")
        raise PushRetryExhausted(last_detail or "fast-forward push retry exhausted")

    publish = publish_operations
    sync = publish_operations

    def _fresh_confirm_many(
        self, op_ids: Iterable[str]
    ) -> tuple[tuple[str, ...], ExchangeSnapshot]:
        expected = tuple(sorted(set(op_ids)))
        snapshot = self.fetch_validate()
        classification = snapshot.classification
        if classification is not None and (
            classification.deferred or classification.quarantined
        ):
            raise ExchangeBlocked(
                "deferred or quarantined operation prevents fresh confirmation"
            )
        confirmed = tuple(
            op_id for op_id in expected if operation_path(op_id) in snapshot.files
        )
        if confirmed == expected and snapshot.tip is not None:
            old = self._rev(GUARD_REF)
            args = ["update-ref", GUARD_REF, snapshot.tip]
            if old:
                args.append(old)
            self._run(*args)
        return confirmed, snapshot

    def fresh_confirm(self, op_id: str) -> bool:
        confirmed, _snapshot = self._fresh_confirm_many((op_id,))
        return op_id in confirmed

    def confirm_validated_snapshot(
        self, snapshot: ExchangeSnapshot
    ) -> ExchangeSnapshot:
        """Advance rewind evidence from an already fresh validated snapshot."""

        classification = snapshot.classification
        if classification is not None and (
            classification.deferred or classification.quarantined
        ):
            raise ExchangeBlocked(
                "deferred or quarantined operation prevents snapshot confirmation"
            )
        if snapshot.tip is not None:
            old = self._rev(GUARD_REF)
            args = ["update-ref", GUARD_REF, snapshot.tip]
            if old:
                args.append(old)
            self._run(*args)
        return snapshot

    def confirm_snapshot(self, expected_tip: str | None) -> ExchangeSnapshot:
        """Freshly confirm the exact folded snapshot and advance rewind evidence."""
        snapshot = self.fetch_validate()
        if snapshot.tip != expected_tip:
            raise ExchangeUnavailable(
                "authoritative ref changed after fold; retry before confirmation"
            )
        return self.confirm_validated_snapshot(snapshot)

    confirm_operation = fresh_confirm
    confirm = fresh_confirm


__all__ = [
    "DEFAULT_REF",
    "ExchangeError",
    "ExchangeBlocked",
    "ExchangeSnapshot",
    "ExchangeUnavailable",
    "GitExchange",
    "PublishResult",
    "PushRetryExhausted",
    "RemoteRewind",
]
