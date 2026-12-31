#!/usr/bin/env python3
"""Managed Hearting release installation and automatic updates.

This module is standalone and Python-stdlib-only so the release builder can
embed it in the same-tag install.sh asset before a harness root exists. Runtime
activation is delegated to the verified release after extraction.
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import datetime as dt
import functools
import hashlib
import json
import os
import plistlib
import queue
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path, PurePosixPath
from typing import Iterable, NamedTuple, Optional


DEFAULT_REPOSITORY = "dmlguq456/hearting"
ARCHIVE_NAME = "hearting.tar.gz"
CHECKSUM_NAME = ARCHIVE_NAME + ".sha256"
STATE_SCHEMA = 1
RUNTIMES = ("claude", "codex", "opencode")
MAX_METADATA_BYTES = 2 * 1024 * 1024
MAX_CHECKSUM_BYTES = 64 * 1024
MAX_ARCHIVE_BYTES = 256 * 1024 * 1024
MAX_EXTRACTED_BYTES = 512 * 1024 * 1024
MAX_MEMBERS = 20_000
REQUIRED_RELEASE_FILES = (
    "RELEASE_VERSION",
    "harness-manifest.json",
    "core/CORE.md",
    "tools/install/harness.sh",
    "tools/install/installer.py",
    "tools/install/distribution.py",
    "utilities/compute-hosts",
    "utilities/compute-hosts.py",
    "tools/fleet/fleet.sh",
    "tools/fleet/fleet-monitor.sh",
    "tools/fleet/fleet2.sh",
    "tools/memory/mem.py",
    "tools/memory/protocol_v2.py",
    "tools/memory/git_exchange_v2.py",
    "tools/memory/sync_v2.py",
    "tools/memory/migration_v2.py",
)
TOOL_LAUNCHERS = (
    ("fleet", "tools/fleet/fleet.sh"),
    ("fleet-monitor", "tools/fleet/fleet-monitor.sh"),
    ("fleet2", "tools/fleet/fleet2.sh"),
    ("mem", "tools/memory/mem.py"),
    ("compute-hosts", "utilities/compute-hosts"),
)
_REPOSITORY_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SHA256_RE = re.compile(
    rf"^([0-9a-fA-F]{{64}})[ \t]+[*]?{re.escape(ARCHIVE_NAME)}[ \t]*$"
)


class DistributionError(RuntimeError):
    """Safe user-facing distribution failure."""


class _LeafState(NamedTuple):
    """Exact public identity for a standalone-installer mutation target."""

    kind: str
    device: int | None = None
    inode: int | None = None
    mode: int | None = None
    size: int | None = None
    digest: str | None = None
    target: str | None = None


def _env_path(name: str, default: Path, environ=None) -> Path:
    value = (os.environ if environ is None else environ).get(name)
    path = Path(value).expanduser() if value else default.expanduser()
    if not path.is_absolute():
        raise DistributionError(f"{name} must be an absolute path: {path}")
    return path


def _home() -> Path:
    return _env_path("HOME", Path.home())


def _xdg_data_home() -> Path:
    return _env_path("XDG_DATA_HOME", _home() / ".local/share")


def _xdg_state_home() -> Path:
    return _env_path("XDG_STATE_HOME", _home() / ".local/state")


def _xdg_config_home() -> Path:
    return _env_path("XDG_CONFIG_HOME", _home() / ".config")


def data_root() -> Path:
    return _env_path("HARNESS_DATA_ROOT", _xdg_data_home() / "hearting")


def state_root() -> Path:
    return _env_path("HARNESS_STATE_ROOT", _xdg_state_home() / "hearting")


def state_path() -> Path:
    return state_root() / "distribution.json"


def bin_dir() -> Path:
    return _env_path("HARNESS_BIN_DIR", _home() / ".local/bin")


def launcher_path() -> Path:
    return bin_dir() / "hearting"


def legacy_launcher_path() -> Path:
    """`harness` predates the rename to Hearting and stays installed beside it.

    Existing shells, scripts, and scheduler units all reach for `harness`;
    dropping it would break them for no gain, so both names point at the same
    launcher and removing either is a user decision, not an install step.
    """
    return bin_dir() / "harness"


def current_path() -> Path:
    return data_root() / "current"


def _utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def _canonical_leaf(path: Path) -> Path:
    if not path.is_absolute():
        raise DistributionError(f"mutation target must be absolute: {path}")
    leaf = Path(os.path.abspath(os.fspath(path)))
    current = Path(leaf.anchor)
    for index, part in enumerate(leaf.parts[1:], start=1):
        current /= part
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) and index != len(leaf.parts) - 1:
            raise DistributionError(f"mutation target parent is a symlink: {current}")
        if index != len(leaf.parts) - 1 and not stat.S_ISDIR(info.st_mode):
            raise DistributionError(f"mutation target parent is not a directory: {current}")
    protected = {Path(leaf.anchor), _home(), *Path(leaf.anchor).parents, *_home().parents}
    if leaf in protected:
        raise DistributionError(f"refusing protected mutation target: {leaf}")
    fixture_raw = os.environ.get("HEARTING_FIXTURE_ROOT")
    if fixture_raw:
        fixture = Path(os.path.abspath(os.fspath(Path(fixture_raw).expanduser())))
        try:
            leaf.relative_to(fixture)
        except ValueError as exc:
            raise DistributionError(
                f"target-outside-fixture: {leaf}: fixture_root={fixture}"
            ) from exc
    return leaf


def _capture_leaf(path: Path) -> _LeafState:
    leaf = _canonical_leaf(path)
    try:
        before = os.lstat(leaf)
    except FileNotFoundError:
        return _LeafState("missing")
    common = {
        "device": before.st_dev,
        "inode": before.st_ino,
        "mode": stat.S_IMODE(before.st_mode),
        "size": before.st_size,
    }
    if stat.S_ISLNK(before.st_mode):
        target = os.readlink(leaf)
        after = os.lstat(leaf)
        if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
            raise DistributionError(f"expected-state-mismatch: {leaf}")
        return _LeafState("symlink", target=target, **common)
    if stat.S_ISREG(before.st_mode):
        payload = leaf.read_bytes()
        after = os.lstat(leaf)
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
            after.st_dev,
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
        ):
            raise DistributionError(f"expected-state-mismatch: {leaf}")
        return _LeafState(
            "file", digest=hashlib.sha256(payload).hexdigest(), **common
        )
    if stat.S_ISDIR(before.st_mode):
        return _LeafState("directory", **common)
    return _LeafState("other", **common)


def _standalone_lock_root() -> Path:
    uid = os.geteuid() if hasattr(os, "geteuid") else 0
    base = (
        Path("/tmp") if os.name == "posix" else Path(tempfile.gettempdir())
    ) / f"hearting-path-locks-{uid}"
    if not base.exists():
        try:
            os.mkdir(base, 0o700)
        except FileExistsError:
            pass
    info = os.lstat(base)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise DistributionError(f"unsafe target-lock root: {base}")
    if hasattr(os, "geteuid") and (
        info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise DistributionError(f"target-lock root is not owner-only: {base}")
    return base


@contextlib.contextmanager
def _target_lock(path: Path):
    leaf = _canonical_leaf(path)
    key = hashlib.sha256(os.fsencode(os.fspath(leaf))).hexdigest()
    lock = _standalone_lock_root() / f"{key}.lock"
    flags = os.O_RDWR | os.O_CREAT
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = os.open(lock, flags, 0o600)
    handle = os.fdopen(descriptor, "r+b", buffering=0)
    try:
        try:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        except ImportError:
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        opened = os.fstat(handle.fileno())
        current = os.lstat(lock)
        if (
            not stat.S_ISREG(opened.st_mode)
            or not stat.S_ISREG(current.st_mode)
            or (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino)
            or (
                hasattr(os, "geteuid")
                and (opened.st_uid != os.geteuid() or current.st_uid != os.geteuid())
            )
        ):
            raise DistributionError(f"unsafe target-lock identity: {lock}")
        os.fchmod(handle.fileno(), 0o600)
        yield
    finally:
        try:
            if "fcntl" in sys.modules:
                sys.modules["fcntl"].flock(handle.fileno(), sys.modules["fcntl"].LOCK_UN)
        finally:
            handle.close()


def _assert_leaf(path: Path, expected: _LeafState) -> None:
    current = _capture_leaf(path)
    if current != expected:
        raise DistributionError(
            f"expected-state-mismatch: {path}: expected={expected} current={current}"
        )


def _fsync_parent(path: Path) -> None:
    try:
        descriptor = os.open(path.parent, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)


# destructive-ok: reason=commit CAS-validated bytes and discard the helper-created sibling temp; boundary=one exact caller target and one mkstemp sibling
def _atomic_bytes(
    path: Path,
    payload: bytes,
    mode: int = 0o600,
    *,
    expected: _LeafState | None = None,
) -> _LeafState:
    leaf = _canonical_leaf(path)
    with _target_lock(leaf):
        wanted = _capture_leaf(leaf) if expected is None else expected
        _assert_leaf(leaf, wanted)
        if wanted.kind not in {"missing", "file"}:
            raise DistributionError(f"refusing non-file state target: {leaf}")
        leaf.parent.mkdir(parents=True, exist_ok=True)
        _canonical_leaf(leaf)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{leaf.name}.hearting-", dir=leaf.parent)
        try:
            os.fchmod(fd, mode)
            with os.fdopen(fd, "wb") as handle:
                fd = -1
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            _assert_leaf(leaf, wanted)
            os.replace(tmp_name, leaf)
            _fsync_parent(leaf)
            return _capture_leaf(leaf)
        finally:
            if fd >= 0:
                os.close(fd)
            # STANDALONE_SAFE_FS_INTERNAL: exact mkstemp sibling owned by this call.
            try:
                Path(tmp_name).unlink(missing_ok=True)
            except OSError:
                pass


def _atomic_json(
    path: Path, value: dict, *, expected: _LeafState | None = None
) -> _LeafState:
    payload = json.dumps(
        value, ensure_ascii=False, sort_keys=True, indent=2
    ).encode("utf-8") + b"\n"
    return _atomic_bytes(path, payload, expected=expected)


def _load_state() -> Optional[dict]:
    path = state_path()
    if not path.exists() and not path.is_symlink():
        return None
    if path.is_symlink() or not path.is_file():
        raise DistributionError(f"invalid distribution state path: {path}")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise DistributionError(f"invalid distribution state: {path}: {exc}") from exc
    if not isinstance(value, dict) or value.get("schema") != STATE_SCHEMA:
        raise DistributionError(f"unsupported distribution state schema: {path}")
    required_strings = (
        "repository",
        "version",
        "archive_sha256",
        "release_root",
    )
    if any(not isinstance(value.get(name), str) for name in required_strings):
        raise DistributionError(f"distribution state lacks required string fields: {path}")
    if not _REPOSITORY_RE.fullmatch(value["repository"]):
        raise DistributionError(f"distribution state has an invalid repository: {path}")
    if not _VERSION_RE.fullmatch(value["version"]):
        raise DistributionError(f"distribution state has an invalid version: {path}")
    if not re.fullmatch(r"[0-9a-f]{64}", value["archive_sha256"]):
        raise DistributionError(f"distribution state has an invalid checksum: {path}")
    if not Path(value["release_root"]).is_absolute():
        raise DistributionError(f"distribution state release_root must be absolute: {path}")
    runtimes = value.get("runtimes")
    if (
        not isinstance(runtimes, list)
        or not runtimes
        or any(runtime not in RUNTIMES for runtime in runtimes)
    ):
        raise DistributionError(f"distribution state has invalid runtimes: {path}")
    channel = value.get("channel", "stable")
    if channel not in {"stable", "pinned"}:
        raise DistributionError(f"distribution state has an invalid channel: {path}")
    if channel == "pinned" and not _VERSION_RE.fullmatch(
        value.get("pinned_version", "")
    ):
        raise DistributionError(f"distribution state has an invalid pin: {path}")
    return value


def is_managed() -> bool:
    """Return whether this user has a valid managed distribution state."""
    state = _load_state()
    return bool(state and state.get("release_root") and state.get("version"))


def managed_status() -> Optional[dict]:
    """Return the validated managed-release identity for status surfaces.

    Runtime projection manifests can predate a managed release activation and
    therefore cannot identify the installed distribution version. Keep this
    public view small and derive it from the same validated state that owns
    install and update decisions. (Restored after ecaeedfb dropped it while
    installer.py's status surface still calls it.)
    """

    state = _load_state()
    if state is None:
        return None
    failure = state.get("auto_update_failure")
    if not (isinstance(failure, dict) and all(
        isinstance(failure.get(key), str) for key in ("at", "reason", "detail")
    )):
        failure = None
    return {
        "channel": "managed-release",
        "version": state["version"],
        "release_root": state["release_root"],
        "runtimes": list(state["runtimes"]),
        "pinned_version": state.get("pinned_version"),
        "auto_update_failure": failure,
    }


@contextlib.contextmanager
def _distribution_lock():
    root = state_root()
    if root.exists() or root.is_symlink():
        if root.is_symlink() or not root.is_dir():
            raise DistributionError(f"distribution state root must be a directory: {root}")
    lock = root / "distribution.lock"
    if lock.is_symlink():
        raise DistributionError(f"distribution lock must not be a symlink: {lock}")
    lock.parent.mkdir(parents=True, exist_ok=True)
    handle = lock.open("a+b")
    try:
        try:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        except ImportError:
            try:
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            except ImportError as exc:
                raise DistributionError("no supported file-lock implementation") from exc
        yield
    finally:
        try:
            if "fcntl" in sys.modules:
                sys.modules["fcntl"].flock(handle.fileno(), sys.modules["fcntl"].LOCK_UN)
        finally:
            handle.close()


def _validate_repository(repository: str) -> str:
    if not _REPOSITORY_RE.fullmatch(repository):
        raise DistributionError(f"invalid GitHub repository: {repository!r}")
    return repository


def _validate_version(version: str) -> str:
    if not _VERSION_RE.fullmatch(version):
        raise DistributionError(
            "release tag must use only letters, digits, dot, underscore, and dash"
        )
    return version


def _allow_url(url: str) -> None:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme == "https":
        return
    if parsed.scheme == "file" and os.environ.get("HARNESS_ALLOW_FILE_RELEASES") == "1":
        return
    raise DistributionError(f"release URL must use HTTPS: {url}")


def _request_headers(url: str) -> dict[str, str]:
    """Build release headers without leaking GitHub credentials to overrides."""
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "hearting-installer/1",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if urllib.parse.urlparse(url).hostname != "api.github.com":
        return headers
    for name in ("GH_TOKEN", "GITHUB_TOKEN"):
        token = os.environ.get(name)
        if token is None or token == "":
            continue
        if token != token.strip() or any(ord(char) < 32 for char in token):
            raise DistributionError(f"{name} contains invalid whitespace or control characters")
        headers["Authorization"] = "Bearer " + token
        break
    return headers


def _read_url(url: str, limit: int) -> bytes:
    _allow_url(url)
    request = urllib.request.Request(url, headers=_request_headers(url))
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            _allow_url(response.geturl())
            payload = response.read(limit + 1)
    except (OSError, urllib.error.URLError) as exc:
        raise DistributionError(f"release request failed: {url}: {exc}") from exc
    if len(payload) > limit:
        raise DistributionError(f"release response exceeds size limit: {url}")
    return payload


def _release_api_url(repository: str, version: str) -> str:
    override = os.environ.get("HARNESS_RELEASE_INDEX_URL")
    if override:
        return override.replace("{version}", urllib.parse.quote(version, safe=""))
    repository = _validate_repository(repository)
    if version == "latest":
        return f"https://api.github.com/repos/{repository}/releases/latest"
    return (
        f"https://api.github.com/repos/{repository}/releases/tags/"
        + urllib.parse.quote(_validate_version(version), safe="")
    )


def _release_metadata(repository: str, version: str) -> dict:
    url = _release_api_url(repository, version)
    try:
        value = json.loads(_read_url(url, MAX_METADATA_BYTES))
    except json.JSONDecodeError as exc:
        raise DistributionError(f"invalid release metadata: {url}: {exc}") from exc
    if not isinstance(value, dict):
        raise DistributionError(f"release metadata must be an object: {url}")
    tag = value.get("tag_name")
    if not isinstance(tag, str):
        raise DistributionError("release metadata lacks tag_name")
    tag = _validate_version(tag)
    if version != "latest" and tag != version:
        raise DistributionError(
            f"release metadata tag mismatch: requested={version} returned={tag}"
        )
    assets = value.get("assets")
    if not isinstance(assets, list):
        raise DistributionError("release metadata lacks assets")
    selected = {}
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = asset.get("name")
        if name not in {ARCHIVE_NAME, CHECKSUM_NAME}:
            continue
        if name in selected:
            raise DistributionError(f"release has duplicate asset: {name}")
        download_url = asset.get("browser_download_url")
        if not isinstance(download_url, str):
            raise DistributionError(f"release asset lacks download URL: {name}")
        _allow_url(download_url)
        selected[name] = download_url
    missing = sorted({ARCHIVE_NAME, CHECKSUM_NAME} - set(selected))
    if missing:
        raise DistributionError("release is missing asset(s): " + ", ".join(missing))
    return {"version": tag, "assets": selected, "metadata_url": url}


def _expected_checksum(url: str) -> str:
    try:
        text = _read_url(url, MAX_CHECKSUM_BYTES).decode("ascii", errors="strict")
    except UnicodeDecodeError as exc:
        raise DistributionError(f"{CHECKSUM_NAME} must be ASCII") from exc
    matches = []
    for line in text.splitlines():
        match = _SHA256_RE.fullmatch(line)
        if match:
            matches.append(match.group(1).lower())
    if len(matches) != 1:
        raise DistributionError(
            f"{CHECKSUM_NAME} must contain exactly one SHA-256 entry for {ARCHIVE_NAME}"
        )
    return matches[0]


# destructive-ok: reason=discard failed or mismatched release download; boundary=one mkstemp download owned by this call
def _download_archive(url: str, destination: Path, expected: str) -> None:
    _allow_url(url)
    request = urllib.request.Request(
        url, headers={"User-Agent": "hearting-installer/1"}
    )
    digest = hashlib.sha256()
    total = 0
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            _allow_url(response.geturl())
            with destination.open("xb") as handle:
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_ARCHIVE_BYTES:
                        raise DistributionError("release archive exceeds size limit")
                    digest.update(chunk)
                    handle.write(chunk)
    except (OSError, urllib.error.URLError) as exc:
        destination.unlink(missing_ok=True)
        raise DistributionError(f"release download failed: {url}: {exc}") from exc
    actual = digest.hexdigest()
    if actual != expected:
        destination.unlink(missing_ok=True)
        raise DistributionError(
            f"release checksum mismatch: expected={expected} actual={actual}"
        )


def _normal_member_path(name: str) -> PurePosixPath:
    if not name or "\\" in name:
        raise DistributionError(f"invalid archive member path: {name!r}")
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts or path.parts[0] != "hearting":
        raise DistributionError(f"archive member escapes release root: {name}")
    return path


def _normal_link_target(member: tarfile.TarInfo, path: PurePosixPath) -> None:
    target = member.linkname
    if not target or "\\" in target:
        raise DistributionError(f"invalid archive link target: {member.name} -> {target}")
    pure = PurePosixPath(target)
    if pure.is_absolute():
        raise DistributionError(f"archive link is absolute: {member.name} -> {target}")
    combined = path.parent.joinpath(pure) if member.issym() else pure
    normalized = []
    for part in combined.parts:
        if part in {"", "."}:
            continue
        if part == "..":
            if not normalized:
                raise DistributionError(
                    f"archive link escapes release root: {member.name} -> {target}"
                )
            normalized.pop()
        else:
            normalized.append(part)
    if not normalized or normalized[0] != "hearting":
        raise DistributionError(
            f"archive link escapes release root: {member.name} -> {target}"
        )


def _safe_extract(archive: Path, extraction_root: Path, version: str) -> Path:
    extracted_bytes = 0
    with tarfile.open(archive, mode="r:gz") as bundle:
        members = bundle.getmembers()
        if not members or len(members) > MAX_MEMBERS:
            raise DistributionError("release archive has an invalid member count")
        for member in members:
            path = _normal_member_path(member.name)
            if member.ischr() or member.isblk() or member.isfifo() or member.isdev():
                raise DistributionError(
                    f"release archive contains a special file: {member.name}"
                )
            if not (
                member.isfile()
                or member.isdir()
                or member.issym()
                or member.islnk()
            ):
                raise DistributionError(
                    f"release archive contains unsupported member: {member.name}"
                )
            if member.isfile():
                extracted_bytes += member.size
                if extracted_bytes > MAX_EXTRACTED_BYTES:
                    raise DistributionError("release archive expands beyond size limit")
            if member.issym() or member.islnk():
                _normal_link_target(member, path)
        extraction_root.mkdir(parents=True, exist_ok=False)
        bundle.extractall(extraction_root)

    root = extraction_root / "hearting"
    if root.is_symlink() or not root.is_dir():
        raise DistributionError("release archive lacks one hearting root")
    resolved_root = root.resolve(strict=True)
    for relative in REQUIRED_RELEASE_FILES:
        candidate = root / relative
        if candidate.is_symlink() or not candidate.is_file():
            raise DistributionError(f"release archive lacks required file: {relative}")
        try:
            candidate.resolve(strict=True).relative_to(resolved_root)
        except ValueError as exc:
            raise DistributionError(f"required release file escapes root: {relative}") from exc
    marker = (root / "RELEASE_VERSION").read_text(encoding="utf-8").strip()
    if marker != version:
        raise DistributionError(
            f"release marker mismatch: metadata={version} archive={marker!r}"
        )
    return root


def _release_metadata_path(root: Path) -> Path:
    return root / ".hearting-release.json"


# destructive-ok: reason=publish verified staging by atomic rename; boundary=one versioned staging directory and absent release destination
def _publish_release(
    extracted_root: Path, version: str, checksum: str
) -> tuple[Path, bool]:
    root = data_root()
    if root.exists() or root.is_symlink():
        if root.is_symlink() or not root.is_dir():
            raise DistributionError(f"distribution data root must be a directory: {root}")
    releases = root / "releases"
    if releases.is_symlink():
        raise DistributionError(f"release directory must not be a symlink: {releases}")
    releases.mkdir(parents=True, exist_ok=True)
    target = releases / _validate_version(version)
    metadata = {
        "schema": STATE_SCHEMA,
        "version": version,
        "archive_sha256": checksum,
        "published_at": _utc_now(),
    }
    if target.exists() or target.is_symlink():
        if target.is_symlink() or not target.is_dir():
            raise DistributionError(f"invalid existing release root: {target}")
        existing_path = _release_metadata_path(target)
        try:
            existing = json.loads(existing_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise DistributionError(f"existing release lacks valid metadata: {target}") from exc
        if (
            existing.get("version") != version
            or existing.get("archive_sha256") != checksum
        ):
            raise DistributionError(
                f"existing release conflicts with downloaded asset: {target}"
            )
        return target, False
    _atomic_json(_release_metadata_path(extracted_root), metadata)
    os.replace(extracted_root, target)
    return target, True


def _read_link(path: Path) -> Optional[str]:
    if path.is_symlink():
        return os.readlink(path)
    if path.exists():
        raise DistributionError(f"managed pointer collides with a regular path: {path}")
    return None


# destructive-ok: reason=commit a CAS-validated symlink and discard the helper-created sibling temp; boundary=one exact managed pointer and one mkstemp sibling
def _atomic_symlink(
    path: Path,
    target: Path | str,
    *,
    expected: _LeafState | None = None,
) -> _LeafState:
    leaf = _canonical_leaf(path)
    with _target_lock(leaf):
        wanted = _capture_leaf(leaf) if expected is None else expected
        _assert_leaf(leaf, wanted)
        if wanted.kind not in {"missing", "symlink"}:
            raise DistributionError(f"refusing non-pointer target: {leaf}")
        leaf.parent.mkdir(parents=True, exist_ok=True)
        _canonical_leaf(leaf)
        descriptor, raw_temp = tempfile.mkstemp(
            prefix=f".{leaf.name}.hearting-", dir=leaf.parent
        )
        os.close(descriptor)
        temporary = Path(raw_temp)
        # STANDALONE_SAFE_FS_INTERNAL: convert this call's empty sibling temp.
        temporary.unlink()
        try:
            temporary.symlink_to(target)
            _assert_leaf(leaf, wanted)
            os.replace(temporary, leaf)
            _fsync_parent(leaf)
            return _capture_leaf(leaf)
        finally:
            # STANDALONE_SAFE_FS_INTERNAL: exact sibling temp owned by this call.
            temporary.unlink(missing_ok=True)


# destructive-ok: reason=remove one CAS-validated standalone-installer leaf; boundary=one exact caller target under its canonical target lock
def _remove_exact(path: Path, expected: _LeafState) -> _LeafState:
    leaf = _canonical_leaf(path)
    with _target_lock(leaf):
        _assert_leaf(leaf, expected)
        if expected.kind == "missing":
            return expected
        if expected.kind not in {"file", "symlink"}:
            raise DistributionError(f"refusing unsupported removal target: {leaf}")
        leaf.unlink()
        _fsync_parent(leaf)
        return _capture_leaf(leaf)


def _restore_link(path: Path, previous: _LeafState, postimage: _LeafState) -> None:
    current = _capture_leaf(path)
    if current == previous:
        return
    if current != postimage:
        raise DistributionError(
            f"concurrent-successor: {path}: postimage={postimage} current={current}"
        )
    if previous.kind == "missing":
        _remove_exact(path, current)
    elif previous.kind == "symlink" and previous.target is not None:
        _atomic_symlink(path, previous.target, expected=current)
    else:
        raise DistributionError(f"cannot restore unsupported pointer preimage: {path}")


def _restore_bytes(
    path: Path, previous: _LeafState, postimage: _LeafState, payload: bytes | None
) -> None:
    current = _capture_leaf(path)
    if current == previous:
        return
    if current != postimage:
        raise DistributionError(
            f"concurrent-successor: {path}: postimage={postimage} current={current}"
        )
    if previous.kind == "missing":
        _remove_exact(path, current)
    elif previous.kind == "file" and payload is not None:
        _atomic_bytes(
            path,
            payload,
            int(previous.mode or 0o600),
            expected=current,
        )
    else:
        raise DistributionError(f"cannot restore unsupported file preimage: {path}")


def _assert_rollback_candidate(
    path: Path, previous: _LeafState, postimage: _LeafState
) -> None:
    current = _capture_leaf(path)
    if current not in {previous, postimage}:
        raise DistributionError(
            f"concurrent-successor: {path}: postimage={postimage} current={current}"
        )


def _launcher_is_harness_link(path: Path) -> bool:
    if not path.is_symlink():
        return False
    raw = Path(os.readlink(path))
    target = raw if raw.is_absolute() else path.parent / raw
    return target.as_posix().endswith("/tools/install/harness.sh")


def _launcher_destination(path: Path) -> Optional[Path]:
    if not path.is_symlink():
        return None
    try:
        raw = Path(os.readlink(path))
        target = raw if raw.is_absolute() else path.parent / raw
        return target.resolve(strict=False)
    except (OSError, RuntimeError):
        return None


def _managed_runtime_bundle_roots() -> set[Path]:
    """Return immutable runtime bundle sources owned by this installer.

    Activation advances before shared launchers are repointed, so the launcher
    can legitimately still reference the immediately previous bundle.  Scan
    the installer-owned bundle containers instead of trusting only the current
    activation record.  Symlinked bundle entries and source roots remain
    foreign.
    """
    roots = set()
    for runtime in RUNTIMES:
        bundles = _runtime_home(runtime) / ".harness" / "bundles"
        try:
            entries = list(bundles.iterdir())
        except OSError:
            continue
        for entry in entries:
            source = entry / "source"
            try:
                if (
                    not entry.is_symlink()
                    and entry.is_dir()
                    and not source.is_symlink()
                    and source.is_dir()
                ):
                    roots.add(source.resolve(strict=False))
            except OSError:
                continue
    return roots


def _known_tool_launcher_roots(state: Optional[dict]) -> set[Path]:
    roots = {_home() / "hearting", _home() / "agent_setting"}
    if state and state.get("release_root"):
        roots.add(Path(state["release_root"]))
    current = _launcher_destination(current_path())
    if current is not None:
        roots.add(current)
    for runtime in RUNTIMES:
        activation = _activation_state(runtime)
        source = activation.get("source_root") if activation else None
        if source and Path(source).is_absolute():
            roots.add(Path(source))
    roots.update(_managed_runtime_bundle_roots())
    return {root.resolve(strict=False) for root in roots}


def _tool_launcher_is_owned(
    path: Path, relative_source: str, state: Optional[dict]
) -> bool:
    try:
        raw = Path(os.readlink(path))
        lexical = raw if raw.is_absolute() else path.parent / raw
        if lexical.absolute() == (current_path() / relative_source).absolute():
            return True
    except OSError:
        return False
    destination = _launcher_destination(path)
    if destination is None:
        return False
    return destination in {
        (root / relative_source).resolve(strict=False)
        for root in _known_tool_launcher_roots(state)
    }


_TOOL_LAUNCHER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def _release_extra_tool_launchers(root: Path) -> tuple[tuple[str, str], ...]:
    """Return launchers the target release declares beyond this installer's table.

    The running installer may be older than the release it activates, so its
    own ``TOOL_LAUNCHERS`` misses commands the new release added. The table is
    read as a literal from the release source, never executed; an unreadable
    or malformed table yields no extras.
    """
    try:
        tree = ast.parse(
            (root / "tools/install/distribution.py").read_text(encoding="utf-8")
        )
    except (OSError, SyntaxError, ValueError, UnicodeDecodeError):
        return ()
    value = None
    for node in tree.body:
        targets = (
            node.targets if isinstance(node, ast.Assign)
            else [node.target] if isinstance(node, ast.AnnAssign) and node.value
            else []
        )
        if any(isinstance(t, ast.Name) and t.id == "TOOL_LAUNCHERS" for t in targets):
            try:
                value = ast.literal_eval(node.value)
            except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
                return ()
    if not isinstance(value, (tuple, list)):
        return ()
    known = {name for name, _relative in TOOL_LAUNCHERS}
    extras = []
    for entry in value:
        if not (
            isinstance(entry, (tuple, list))
            and len(entry) == 2
            and all(isinstance(item, str) for item in entry)
        ):
            return ()
        name, relative = entry
        relative_path = Path(relative)
        if (
            not _TOOL_LAUNCHER_NAME_RE.match(name)
            or relative_path.is_absolute()
            or ".." in relative_path.parts
            or not relative_path.parts
        ):
            return ()
        if name not in known and name not in {item[0] for item in extras}:
            extras.append((name, relative))
    return tuple(extras)


def _snapshot_extra_tool_launchers(
    state: Optional[dict], launchers: Iterable[tuple[str, str]]
) -> tuple[tuple[tuple[str, str], ...], dict[str, _LeafState]]:
    """Snapshot release-declared extra launchers, skipping names we do not own."""
    selected = []
    snapshot = {}
    for name, relative_source in launchers:
        path = bin_dir() / name
        if path.exists() and not path.is_symlink():
            continue
        if path.is_symlink() and not _tool_launcher_is_owned(
            path, relative_source, state
        ):
            continue
        selected.append((name, relative_source))
        snapshot[name] = _capture_leaf(path)
    return tuple(selected), snapshot


def _snapshot_tool_launchers(state: Optional[dict]) -> dict[str, _LeafState]:
    snapshot = {}
    for name, relative_source in TOOL_LAUNCHERS:
        path = bin_dir() / name
        if path.exists() and not path.is_symlink():
            raise DistributionError(
                f"Hearting launcher already exists and is not owned: {path}"
            )
        if path.is_symlink() and not _tool_launcher_is_owned(
            path, relative_source, state
        ):
            raise DistributionError(f"Hearting launcher is a foreign symlink: {path}")
        snapshot[name] = _capture_leaf(path)
    return snapshot


def _install_tool_launchers(
    root: Path,
    expected_states: dict[str, _LeafState] | None = None,
    postimages: dict[str, _LeafState] | None = None,
    launchers: Iterable[tuple[str, str]] = TOOL_LAUNCHERS,
) -> bool:
    changed = False
    for name, relative_source in launchers:
        source = root / relative_source
        if source.is_symlink() or not source.is_file():
            raise DistributionError(
                f"managed release lacks launcher source: {relative_source}"
            )
        path = bin_dir() / name
        desired = current_path() / relative_source
        before = (
            expected_states[name]
            if expected_states is not None
            else _capture_leaf(path)
        )
        if before.kind not in {"missing", "symlink"}:
            raise DistributionError(f"Hearting launcher is not a pointer: {path}")
        if before.kind != "symlink" or Path(before.target or "") != desired:
            after = _atomic_symlink(path, desired, expected=before)
            changed = True
        else:
            after = before
        if postimages is not None:
            postimages[name] = after
    return changed


def _restore_tool_launchers(
    snapshot: dict[str, _LeafState], postimages: dict[str, _LeafState]
) -> None:
    for name in postimages:
        _restore_link(bin_dir() / name, snapshot[name], postimages[name])


def _repair_managed_pointers(state: dict) -> bool:
    target = Path(state["release_root"])
    if target.is_symlink() or not target.is_dir():
        raise DistributionError(f"managed release root is missing or unsafe: {target}")
    try:
        metadata = json.loads(
            _release_metadata_path(target).read_text(encoding="utf-8")
        )
    except (OSError, json.JSONDecodeError) as exc:
        raise DistributionError(f"managed release metadata is invalid: {target}") from exc
    if (
        metadata.get("version") != state.get("version")
        or metadata.get("archive_sha256") != state.get("archive_sha256")
    ):
        raise DistributionError(f"managed release metadata does not match state: {target}")
    resolved_target = target.resolve(strict=True)
    for relative in REQUIRED_RELEASE_FILES:
        candidate = target / relative
        if candidate.is_symlink() or not candidate.is_file():
            raise DistributionError(f"managed release lacks required file: {relative}")
        try:
            candidate.resolve(strict=True).relative_to(resolved_target)
        except ValueError as exc:
            raise DistributionError(
                f"managed release file escapes root: {relative}"
            ) from exc

    tool_preimages = _snapshot_tool_launchers(state)

    changed = False
    current = current_path()
    current_raw = _read_link(current)
    current_target = None
    if current_raw is not None:
        raw = Path(current_raw)
        current_target = raw if raw.is_absolute() else current.parent / raw
    if current_target is None or current_target.resolve(strict=False) != resolved_target:
        _atomic_symlink(current, target, expected=_capture_leaf(current))
        changed = True

    launcher = launcher_path()
    if launcher.exists() and not launcher.is_symlink():
        raise DistributionError(f"harness launcher already exists and is not owned: {launcher}")
    if launcher.is_symlink() and not _launcher_is_harness_link(launcher):
        raise DistributionError(f"harness launcher is a foreign symlink: {launcher}")
    desired = current / "tools/install/harness.sh"
    if not launcher.is_symlink() or Path(os.readlink(launcher)) != desired:
        _atomic_symlink(launcher, desired, expected=_capture_leaf(launcher))
        changed = True

    legacy = legacy_launcher_path()
    if legacy.exists() and not legacy.is_symlink():
        raise DistributionError(f"harness launcher already exists and is not owned: {legacy}")
    if legacy.is_symlink() and not _launcher_is_harness_link(legacy):
        raise DistributionError(f"harness launcher is a foreign symlink: {legacy}")
    if not legacy.is_symlink() or Path(os.readlink(legacy)) != desired:
        _atomic_symlink(legacy, desired, expected=_capture_leaf(legacy))
        changed = True
    if _install_tool_launchers(target, tool_preimages):
        changed = True
    extras, extra_preimages = _snapshot_extra_tool_launchers(
        state, _release_extra_tool_launchers(target)
    )
    if _install_tool_launchers(target, extra_preimages, launchers=extras):
        changed = True
    return changed


# A registered worker runs under a private config home that its builder
# (`tools/profile/build-home.py`) marks with `worker-home.json`, naming the
# home it replaced. Update and its scheduler are the user's own operations, so
# they read and activate the user's homes behind that mask, followed through
# nested workers, as the shared runner does (`utilities/peer_obligations.py`).
# A home the user chose (a custom or isolated config dir) is kept.
_WORKER_MASKED_HOMES = (("CLAUDE_CONFIG_DIR", ".claude"), ("CODEX_HOME", ".codex"))


def _is_worker_built_home(path) -> bool:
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


def _usable_worker_pin(pinned) -> Optional[Path]:
    """The pinned home behind a worker, when it is a real non-worker directory."""
    if not isinstance(pinned, str) or not pinned:
        return None
    pin = Path(pinned).expanduser()
    if not pin.is_absolute() or _is_worker_built_home(pin) or not pin.is_dir():
        return None
    return pin


def _home_behind_worker(value: str, pinned=None) -> Optional[Path]:
    # A missing, legacy, damaged or circular manifest falls back to the pin
    # (as `utilities/peer_obligations._original_home` does); with no usable
    # pin the home behind the worker is unknown and None is returned.
    pin = _usable_worker_pin(pinned)
    current = Path(value).expanduser()
    for _hop in range(8):
        manifest = current / "worker-home.json"
        if not os.path.isfile(manifest):
            return current
        try:
            recorded = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return pin
        step = (
            recorded.get("model_config_home") or recorded.get("codex_config_home")
            if isinstance(recorded, dict) else None
        )
        if not isinstance(step, str) or not Path(step).is_absolute():
            return pin
        current = Path(step)
    return pin


def _data_root_from_state(environ) -> Optional[Path]:
    """The managed data root recorded in the (user-pinned) distribution state."""
    state_root = environ.get("HARNESS_STATE_ROOT")
    if state_root:
        path = Path(state_root).expanduser() / "distribution.json"
    else:
        home = Path(environ.get("HOME") or Path.home()).expanduser()
        path = Path(environ.get("XDG_STATE_HOME") or home / ".local/state").expanduser() / "hearting/distribution.json"
    try:
        recorded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    root = recorded.get("release_root") if isinstance(recorded, dict) else None
    if not isinstance(root, str) or not Path(root).is_absolute():
        return None
    release = Path(root)
    return release.parent.parent if release.parent.name == "releases" else None


def _user_environment(environ) -> dict:
    """`environ` with each worker-built config home replaced by the user's own."""
    env = dict(environ)
    home = Path(env.get("HOME") or Path.home()).expanduser()
    worker_home = env.get("HEARTING_WORKER_HOME") or None
    pinned = env.get("HEARTING_MODEL_CONFIG_HOME")
    masked = []
    for name, default in _WORKER_MASKED_HOMES:
        value = env.get(name)
        if not value:
            continue
        own = bool(worker_home) and _same_directory(value, worker_home)
        if own or _is_worker_built_home(value):
            masked.append((name, default, value, own))
    # The pin names the home this worker replaced, so it may only restore that
    # worker's own masked variable (or the sole masked one when the worker
    # marker is absent); applying it to another harness would cross homes.
    own_names = {name for name, _, _, own in masked if own}
    if own_names:
        pin_names = own_names
    elif len(masked) == 1 and not worker_home:
        # No marker: the sole masked variable is taken as the pin's harness, an estimate.
        pin_names = {masked[0][0]}
    else:
        pin_names = set()
    for name, default, value, own in masked:
        if own and not _is_worker_built_home(value):
            restored = _usable_worker_pin(pinned) if name in pin_names else None
        else:
            restored = _home_behind_worker(value, pinned if name in pin_names else None)
        if restored is None:
            # Unknown behind a broken manifest: keep the worker value so the
            # runtime is skipped there instead of writing the default home.
            continue
        if restored.resolve(strict=False) == (home / default).resolve(strict=False):
            env.pop(name)
        else:
            env[name] = str(restored)

    # A v1 OpenCode worker also masks XDG_CONFIG_HOME/XDG_DATA_HOME (its
    # runtime/config/opencode links back to its worker home), which would
    # hide the user's OpenCode home and move data_root() under the worker.
    opencode_worker = None
    opencode_dir = env.get("OPENCODE_CONFIG_DIR")
    if opencode_dir and ((worker_home and _same_directory(opencode_dir, worker_home))
                          or _is_worker_built_home(opencode_dir)):
        opencode_worker = Path(opencode_dir).expanduser()
    xdg_config = env.get("XDG_CONFIG_HOME")
    if xdg_config:
        linked = (Path(xdg_config).expanduser() / "opencode").resolve(strict=False)
        if _is_worker_built_home(linked):
            opencode_worker = opencode_worker or linked
    restored_opencode = None
    if opencode_worker is not None:
        own_opencode = bool(worker_home) and _same_directory(opencode_worker, worker_home)
        use_pin = own_opencode or (not worker_home and not masked)
        if _is_worker_built_home(opencode_worker):
            restored_opencode = _home_behind_worker(
                str(opencode_worker), pinned if use_pin else None)
        elif own_opencode:
            restored_opencode = _usable_worker_pin(pinned) if use_pin else None
        if restored_opencode is not None:
            default_opencode = home / ".config" / "opencode"
            if restored_opencode.resolve(strict=False) == default_opencode.resolve(strict=False):
                env.pop("XDG_CONFIG_HOME", None)
            else:
                env["XDG_CONFIG_HOME"] = str(restored_opencode.parent)
            if opencode_dir:
                env["OPENCODE_CONFIG_DIR"] = str(restored_opencode)
        runtime = opencode_worker.resolve(strict=False) / "runtime"
        xdg_data = env.get("XDG_DATA_HOME")
        if xdg_data and _same_directory(xdg_data, runtime / "data"):
            # With HARNESS_DATA_ROOT already pinned, data_root() needs no
            # recovery and the state path must not rewrite XDG_DATA_HOME.
            data_root = _data_root_from_state(env) if "HARNESS_DATA_ROOT" not in env else None
            if data_root is not None and data_root.name == "hearting":
                env["XDG_DATA_HOME"] = str(data_root.parent)
            else:
                auth = runtime / "data/opencode/auth.json"
                if auth.is_symlink():
                    env["XDG_DATA_HOME"] = str(auth.resolve(strict=False).parent.parent)
                elif data_root is not None:
                    env["HARNESS_DATA_ROOT"] = str(data_root)
                    env.pop("XDG_DATA_HOME", None)
                elif restored_opencode is not None:
                    env.pop("XDG_DATA_HOME", None)
        xdg_state = env.get("XDG_STATE_HOME")
        if xdg_state and _same_directory(xdg_state, runtime / "state"):
            pinned_state = env.get("HARNESS_STATE_ROOT")
            if pinned_state and Path(pinned_state).name == "hearting":
                env["XDG_STATE_HOME"] = str(Path(pinned_state).expanduser().parent)
            elif restored_opencode is not None:
                env.pop("XDG_STATE_HOME", None)
    if env.pop("HEARTING_WORKER_HOME", None):
        # The worker's model-home pin names one harness's home for every harness.
        env.pop("HEARTING_MODEL_CONFIG_HOME", None)
    return env


@contextlib.contextmanager
def _as_user_environment():
    names = (*(name for name, _ in _WORKER_MASKED_HOMES),
             "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME",
             "OPENCODE_CONFIG_DIR", "HARNESS_DATA_ROOT",
             "HEARTING_WORKER_HOME", "HEARTING_MODEL_CONFIG_HOME")
    saved = {name: os.environ.get(name) for name in names}
    user = _user_environment(os.environ)
    for name in names:
        if name in user:
            os.environ[name] = user[name]
        else:
            os.environ.pop(name, None)
    try:
        yield
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def _runtime_home(runtime: str) -> Path:
    if runtime == "claude":
        return _env_path("CLAUDE_CONFIG_DIR", _home() / ".claude")
    if runtime == "codex":
        return _env_path("CODEX_HOME", _home() / ".codex")
    if runtime == "opencode":
        return _xdg_config_home() / "opencode"
    raise DistributionError(f"unknown runtime: {runtime}")


def _activation_state(runtime: str) -> Optional[dict]:
    path = _runtime_home(runtime) / ".harness/activation.json"
    if not path.is_file() or path.is_symlink():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def _activation_source(runtime: str) -> Optional[Path]:
    activation = _activation_state(runtime)
    value = activation.get("source_root") if activation else None
    return Path(value).resolve(strict=False) if value else None


def _claude_words_outdated() -> bool:
    """The hook lines this install recorded are not in the declared language."""
    try:
        import claude_settings_config
    except ImportError:  # the standalone copy in install.sh; the next `hearting update` follows it
        return False
    managed = (_activation_state("claude") or {}).get("managed_config")
    hooks = managed.get("claude_hooks") if isinstance(managed, dict) else None
    return isinstance(hooks, dict) and hooks != claude_settings_config.hooks_in_user_language(
        hooks, claude_settings_config.rewake_lines())


def _version_key(value) -> Optional[tuple]:
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r"v?(\d+(?:\.\d+)*)(?:[-._].*)?", value.strip())
    return tuple(int(part) for part in match.group(1).split(".")) if match else None


def _version_less(left: tuple, right: tuple) -> bool:
    width = max(len(left), len(right))
    return left + (0,) * (width - len(left)) < right + (0,) * (width - len(right))


def _managed_release_version(source: Path, releases: Path) -> Optional[tuple]:
    """Version of a real managed release under `releases/`, else None (garbage)."""
    if source.parent != releases:
        return None
    version = _version_key(source.name)
    if version is None:
        return None
    metadata = source / ".hearting-release.json"
    if metadata.is_file():
        try:
            recorded = json.loads(metadata.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(recorded, dict) or recorded.get("version") != source.name:
            return None
    marker = source / "RELEASE_VERSION"
    if marker.is_file():
        try:
            if marker.read_text(encoding="utf-8").strip() != source.name:
                return None
        except OSError:
            return None
    elif not metadata.is_file():
        return None
    return version


def _selected_update_runtimes(state: dict, requested: Iterable[str]) -> tuple[list[str], dict]:
    old_root = Path(state["release_root"]).resolve(strict=False)
    # An earlier release of this managed install is still its own: a runtime an
    # earlier update skipped (it read another config home, or ran with a
    # `--runtime` subset) catches up instead of staying behind as foreign.
    releases = (data_root() / "releases").resolve(strict=False)
    selected = []
    skipped = {}
    for runtime in requested:
        activation = _activation_state(runtime)
        if not activation:
            skipped[runtime] = "missing"
            continue
        mode = activation.get("mode")
        source_value = activation.get("source_root")
        source = Path(source_value).resolve(strict=False) if source_value else None
        if mode == "linked":
            skipped[runtime] = "linked"
        elif mode != "packaged" or source is None or (
            source != old_root and _managed_release_version(source, releases) is None
        ):
            skipped[runtime] = "foreign"
        else:
            selected.append(runtime)
    return selected, skipped


def _ordered_runtimes(*groups: Iterable[str]) -> list[str]:
    """Union of runtime names in canonical order; nothing recorded is dropped."""
    seen = {name for group in groups for name in group}
    ordered = [name for name in RUNTIMES if name in seen]
    ordered.extend(sorted(seen - set(RUNTIMES)))
    return ordered


def _managed_update_runtimes(state: dict) -> list[str]:
    """Recorded runtimes plus any runtime already packaged at the managed release."""
    adopted, _ = _selected_update_runtimes(state, RUNTIMES)
    return _ordered_runtimes(state.get("runtimes", RUNTIMES), adopted)


def _release_projection_referenced(target: Path) -> bool:
    resolved = target.resolve(strict=False)
    current = current_path()
    if current.is_symlink():
        try:
            if current.resolve(strict=False) == resolved:
                return True
        except OSError:
            return True
    for runtime in RUNTIMES:
        activation = _activation_state(runtime)
        source = activation.get("source_root") if activation else None
        if source and Path(source).resolve(strict=False) == resolved:
            return True
    return False


def reconnect_cached_displays(active_root: str | Path) -> bool:
    """Queue the existing activation callback; its child verifies outer commit."""
    root = Path(active_root).resolve()
    utility = root / "utilities" / "human_wait_state.py"
    if not utility.is_file():
        return False
    try:
        subprocess.Popen([sys.executable, str(utility), "--reconnect-cache"],
            env={**os.environ, "AGENT_HOME": str(root), "PYTHONDONTWRITEBYTECODE": "1"},
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            close_fds=True, start_new_session=True)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def _activate_release(root: Path, runtimes: Iterable[str]) -> dict:
    selected = list(runtimes)
    if not selected:
        return {"runtimes": [], "session_action": {}}
    command = ["sh", str(root / "tools/install/harness.sh"), "runtime", "activate"]
    for runtime in selected:
        command.extend(["--runtime", runtime])
    command.extend(
        [
            "--mode",
            "packaged",
            "--source",
            str(root),
            "--json",
        ]
    )
    env = os.environ.copy()
    env["AGENT_HOME"] = str(root)
    try:
        result = subprocess.run(
            command, env=env, capture_output=True, text=True, timeout=300
        )
    except subprocess.TimeoutExpired as exc:
        # The expired command's text carries the release and home paths.
        raise DistributionError(
            f"runtime activation timed out after {exc.timeout:g}s"
        ) from exc
    try:
        report = json.loads(result.stdout)
    except json.JSONDecodeError:
        report = None
    if result.returncode != 0 or not isinstance(report, dict):
        detail = _activation_failure_detail(result.stdout, result.stderr)
        # A table the activation edited before it failed stays edited: say what was done.
        done = _model_follow_lines_of(report)
        raise DistributionError(
            f"runtime activation failed ({result.returncode}): {detail}"
            + (" · " + " · ".join(done) if done else "")
        )
    rows = report.get("runtimes")
    if not isinstance(rows, list):
        rows = [report]
    return {
        "runtimes": selected,
        "session_action": {
            row["runtime"]: row.get("session_action")
            for row in rows
            if isinstance(row, dict) and row.get("runtime")
        },
        "report": report,
    }


def _runtime_installed() -> bool:
    """Hearting already works in some runtime here: an install from before managed releases has no
    release state, but it is not a first one."""
    return any(os.path.lexists(_runtime_home(runtime) / ".harness" / record)
               for runtime in RUNTIMES for record in ("activation.json", "manifest.json"))


def _first_connection(root: Path, activation: dict) -> list[str]:
    """Connect what is signed in after a first install, and the table that says so.

    Only for a policy file this activation made. Activation asks no runtime CLI, so the sign-in
    check runs here; if it cannot, the file stays as made and one line says so.
    """
    report = activation.get("report")
    rows = report.get("runtimes") if isinstance(report, dict) else None
    made = [row["routing_config"].get("status") for row in (rows if isinstance(rows, list) else [report])
            if isinstance(row, dict) and isinstance(row.get("routing_config"), dict)]
    if "created" not in made:
        return []
    try:
        done = subprocess.run(
            ["sh", str(root / "tools/install/harness.sh"), "connect", "--first", *activation["runtimes"], "--json"],
            env={**os.environ, "AGENT_HOME": str(root)}, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=90)
        lines = json.loads(done.stdout)["lines"]
        return [line for line in lines if isinstance(line, str)]
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as exc:
        return [f"harness connection: unchanged (sign-in not checked: {type(exc).__name__}); see `hearting connect`"]


def _model_follow_lines_of(report) -> list[str]:
    """The `model follow:` lines of a `runtime activate|refresh --json` report (a failed one
    keeps them in its `lines`), without a duplicate."""
    found: list[str] = []
    if isinstance(report, dict):
        rows = [report, *(row for row in report.get("runtimes", ()) if isinstance(row, dict))]
        for row in rows:
            for key in ("model_follow_lines", "lines"):
                for line in row.get(key, ()) if isinstance(row.get(key), list) else ():
                    if isinstance(line, str) and line.startswith("model follow:") and line not in found:
                        found.append(line)
    return found


def _activation_failure_detail(stdout: str, stderr: str) -> str:
    """Select and sanitize a bounded child activation diagnostic."""

    def tail(value: str) -> str:
        raw = value if isinstance(value, str) else str(value or "")
        return raw.encode("utf-8", "replace")[-65536:].decode("utf-8", "replace")

    stdout_tail = tail(stdout)
    stderr_tail = tail(stderr)
    selected = ""
    try:
        parsed = json.loads(stdout_tail)
    except (TypeError, ValueError):
        parsed = None
    if isinstance(parsed, dict):
        for key in ("error", "detail"):
            value = parsed.get(key)
            if isinstance(value, str) and value.strip():
                selected = value
                break
        if not selected and isinstance(parsed.get("lines"), list):
            for value in reversed(parsed["lines"]):
                if isinstance(value, str) and value.strip():
                    selected = value
                    break
    if not selected:
        for stream in (stderr_tail, stdout_tail):
            lines = [line for line in stream.splitlines() if line.strip()]
            if lines:
                selected = lines[-1]
                break

    selected = "".join(
        " " if unicodedata.category(char).startswith("C") else char
        for char in selected
    )
    selected = re.sub(r"\s+", " ", selected).strip()
    selected = re.sub(r"(?i)\b(bearer)\s+[^\s,;]+", r"\1 [REDACTED]", selected)
    assignment = re.compile(
        r"(?i)\b(token|password|secret|authorization|api[-_]?key)\b"
        r"(\s*[=:]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;?&#]+)"
    )
    selected = assignment.sub(r"\1\2[REDACTED]", selected)
    selected = re.sub(
        r"(?i)(\b[a-z][a-z0-9+.-]*://)[^/?#\s@]+@",
        r"\1[REDACTED]@",
        selected,
    )
    selected = re.sub(
        r"(?i)([?&])([a-z0-9_.~-]+)(=)([^&#\s]*)",
        r"\1\2\3[REDACTED]",
        selected,
    )
    return selected[:1000]


def _reconcile_codex_launcher() -> dict:
    """Retire legacy interactive Codex ingress during release reconciliation.

    This deliberately imports the launcher implementation from the active
    release instead of duplicating its transaction here.  Callers hold the
    distribution lock, so the launcher lock is acquired second.
    """
    try:
        import codex_launcher
    except (ImportError, OSError) as exc:
        return {
            "action": "managed-launcher",
            "status": "skipped-unavailable",
            "detail": f"launcher module unavailable: {exc}",
        }
    try:
        return codex_launcher.uninstall()
    except codex_launcher.CodexUnavailableError as exc:
        return {
            "action": "managed-launcher",
            "status": "skipped-unavailable",
            "detail": str(exc),
        }
    except codex_launcher.CodexLauncherError as exc:
        raise DistributionError(f"Codex launcher reconciliation failed: {exc}") from exc


def _write_distribution_state(
    value: dict, *, expected: _LeafState | None = None
) -> _LeafState:
    if os.environ.get("HARNESS_TEST_FAIL_STATE_COMMIT") == "1":
        raise DistributionError("injected distribution state commit failure")
    value = dict(value)
    value.pop("profile", None)
    return _atomic_json(state_path(), value, expected=expected)


def _relative_to_release(value_path: Path, candidate: Path) -> Optional[Path]:
    """Return `value_path`'s path relative to `candidate`, or None if it is
    not actually nested under it.

    Tries the literal (pointer-form) spelling first -- a chain-(3) writer
    records its self-ref paths in AGENT_HOME's pointer form verbatim
    (`dispatch_contract.resolve_agent_home`'s "stored/compared state paths
    must keep pointer form"), and `candidate` here carries that same
    spelling family. Falls back to a resolved-identity comparison
    (`agent_home_equivalent`'s approach) for a sidecar recorded under a
    different but equivalent spelling. `Path.relative_to` is a real
    path-component match, not a string prefix -- unlike the `str.startswith`
    this replaces, it cannot mistake `.../v0.9.1/...` for a path nested
    under `.../v0.9` (review round-5 S-1).
    """

    try:
        return value_path.relative_to(candidate)
    except ValueError:
        pass
    try:
        return value_path.resolve(strict=False).relative_to(candidate.resolve(strict=False))
    except ValueError:
        return None


def _reanchor_succeeded_attempt_links(directory: Path, old_release: Path, new_release: Path) -> bool:
    """Re-anchor a succeeded sidecar's self-referential paths (review Q-1).

    A `<node>.<attempt>.attempt.json` sidecar records its own location
    (`completion_marker`, `completion_marker_history`); readers verify that
    identity, so a byte-for-byte copy at a new root evaluates as missing and
    a same-attempt republish afterward hard-fails write_once's byte-identity
    check. Mirrors utilities/capability-route.py's
    `_rewrite_migrated_attempt_links` in effect -- same two keys, same
    `json.dumps(..., indent=2, ensure_ascii=False) + "\\n"` serialization
    (review N-5) -- so a republish comparing against a fresh write_once()
    call sees identical bytes. Only these two keys are rewritten; everything
    else, and the origin directory, stays untouched (design constraint 7).

    Returns False if a sidecar could not be read or re-anchored so the
    caller can withhold the candidate release from deletion instead of
    treating a silently skipped or partially applied re-anchor as success
    (review round-5 S-2).
    """

    ok = True
    for link_path in directory.glob("*.attempt.json"):
        try:
            link = json.loads(link_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            ok = False
            continue
        changed = False
        for key in ("completion_marker", "completion_marker_history"):
            value = link.get(key)
            if not isinstance(value, str):
                continue
            relative = _relative_to_release(Path(value), old_release)
            if relative is not None:
                link[key] = str(new_release / relative)
                changed = True
        if changed:
            try:
                link_path.write_text(
                    json.dumps(link, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
            except OSError:
                ok = False
    return ok


_REGISTRY_CARRY_NAMES = ("jobs.log", "jobs.log.lock")
_REGISTRY_ROW_RANK = {"open": 0, "running": 1, "done": 2}


def _registry_row_identity(fields: list[str]) -> tuple[str, ...] | None:
    """stdlib-only mirror of utilities/dispatch_contract.py::_row_identity."""
    if len(fields) != 6:
        return None
    metadata = dict(part.split("=", 1) for part in fields[5].split(",") if "=" in part)
    if metadata.get("attempt_id"):
        return ("attempt", metadata["attempt_id"])
    route_id = metadata.get("route_id")
    route_node = metadata.get("route_node")
    parent = metadata.get("parent")
    if route_id and route_node and parent:
        return ("legacy", route_id, route_node, parent, fields[4])
    return None


def _registry_row_rank(fields: list[str]) -> int | None:
    """None for an unknown state word -- never let it lose a comparison."""
    if len(fields) != 6:
        return None
    return _REGISTRY_ROW_RANK.get(fields[1])


def _merge_registry_rows(
    live_lines: list[str], stale_lines: list[str]
) -> tuple[list[str], bool]:
    """Pure row-wise merge. Returns (merged_lines, ok).

    ``ok=False`` means "processed without losing a row, but the merge
    cannot vouch for completeness" -- the caller must write nothing and
    treat this the same as a copy failure (candidate release retained).
    """

    def _prepare(raw_lines: list[str]) -> tuple[list[dict], bool]:
        prepared: list[dict] = []
        seen_identity: dict[tuple[str, ...], int] = {}
        dropped_duplicate = False
        for line in raw_lines:
            if not line.strip():
                continue
            fields = line.split("\t")
            identity = _registry_row_identity(fields)
            rank = _registry_row_rank(fields)
            entry = {"line": line, "fields": fields, "identity": identity, "rank": rank}
            if identity is None:
                prepared.append(entry)
                continue
            if identity in seen_identity:
                # Rule 6: two rows in one file sharing an identity is not a
                # normal registry shape. Keep the earliest-occurring row with
                # the highest rank as the representative and drop the rest
                # from this file; the caller decides whether that matters.
                index = seen_identity[identity]
                existing_rank = prepared[index]["rank"]
                existing_rank = -1 if existing_rank is None else existing_rank
                new_rank = -1 if rank is None else rank
                if new_rank > existing_rank:
                    prepared[index] = entry
                dropped_duplicate = True
                continue
            seen_identity[identity] = len(prepared)
            prepared.append(entry)
        return prepared, dropped_duplicate

    live_rows, live_dropped_duplicate = _prepare(live_lines)
    stale_rows, _stale_dropped_duplicate = _prepare(stale_lines)

    ok = True
    if live_dropped_duplicate:
        # A live registry should never legitimately hold two rows for the
        # same attempt identity -- unlike the stale side (rule 6 below),
        # this is not an expected shape, so treat it as incomplete.
        ok = False
    if any(row["identity"] is None and len(row["fields"]) != 6 for row in live_rows):
        ok = False
    if any(row["identity"] is None and len(row["fields"]) != 6 for row in stale_rows):
        ok = False
    # Rule 6 asymmetry: a duplicate identity dropped from the *stale* file
    # is never reported as data loss here, because that file's release is
    # rmtree-d by this function's caller immediately after this call
    # succeeds -- there is no surviving copy of the stale file for a
    # dropped duplicate to have been the only record of, so the live
    # registry (the sole surviving copy of record) loses nothing.

    live_identity_index = {
        row["identity"]: index
        for index, row in enumerate(live_rows)
        if row["identity"] is not None
    }
    live_literals = {row["line"] for row in live_rows}
    merged = [row["line"] for row in live_rows]

    stale_identity_seen: set[tuple[str, ...]] = set()
    for row in stale_rows:
        identity = row["identity"]
        if identity is None:
            if row["line"] not in live_literals:
                merged.append(row["line"])
                live_literals.add(row["line"])
            continue
        if identity in stale_identity_seen:
            continue
        stale_identity_seen.add(identity)
        if identity in live_identity_index:
            index = live_identity_index[identity]
            live_rank = live_rows[index]["rank"]
            stale_rank = row["rank"]
            if live_rank is not None and stale_rank is not None and stale_rank > live_rank:
                merged[index] = row["line"]
            # Rule 5: a rank tie, or either side's rank unknown, preserves
            # the live row untouched.
        else:
            merged.append(row["line"])
            live_literals.add(row["line"])

    # Rule 8 -- post-write invariants. A violation here means the rules
    # above disagree with their own contract; refuse to write rather than
    # let that disagreement pass silently.
    def _identity_ranks(rows: list[dict]) -> dict[tuple[str, ...], int | None]:
        return {row["identity"]: row["rank"] for row in rows if row["identity"] is not None}

    live_identity_ranks = _identity_ranks(live_rows)
    stale_identity_ranks = _identity_ranks(stale_rows)
    required_identities = set(live_identity_ranks) | set(stale_identity_ranks)

    merged_identity_ranks: dict[tuple[str, ...], list[int | None]] = {}
    for line in merged:
        fields = line.split("\t")
        identity = _registry_row_identity(fields)
        if identity is not None:
            merged_identity_ranks.setdefault(identity, []).append(_registry_row_rank(fields))

    if any(len(ranks) != 1 for ranks in merged_identity_ranks.values()):
        return [], False
    for identity in required_identities:
        if identity not in merged_identity_ranks:
            return [], False
        merged_rank = merged_identity_ranks[identity][0]
        candidate_ranks = [
            rank
            for rank in (live_identity_ranks.get(identity), stale_identity_ranks.get(identity))
            if rank is not None
        ]
        # An unranked merged row (unrecognized state word) is a legitimate
        # rule-5 outcome -- e.g. live keeps a row whose own state word this
        # merge does not recognize rather than comparing it away -- so a
        # None merged rank is excluded from this check the same way a None
        # live/stale rank is excluded from `candidate_ranks` above.
        if candidate_ranks and merged_rank is not None and merged_rank < max(candidate_ranks):
            return [], False

    required_literals = {row["line"] for row in live_rows if row["identity"] is None} | {
        row["line"] for row in stale_rows if row["identity"] is None
    }
    if not required_literals <= set(merged):
        return [], False

    return merged, ok


_REGISTRY_LOCK_LOCAL = threading.local()


def _registry_lock_state() -> dict:
    """Return this process/thread's lock table, dropping fork-inherited fds.

    A thread-local survives ``fork()`` in the calling child thread. Close only
    the exact handles recorded by the parent before allowing the child to
    acquire the same lock; the parent's descriptor remains open in its own
    process and continues to own the flock.
    """
    pid = os.getpid()
    thread_id = threading.get_ident()
    state = getattr(_REGISTRY_LOCK_LOCAL, "state", None)
    if state is not None and (state["pid"] != pid or state["thread_id"] != thread_id):
        for entry in state["owned"].values():
            try:
                entry["handle"].close()
            except OSError:
                pass
        state = None
    if state is None:
        state = {"pid": pid, "thread_id": thread_id, "owned": {}}
        _REGISTRY_LOCK_LOCAL.state = state
    return state


def _registry_lock_identity(lock_path: Path) -> str:
    """Canonical identity used only to deduplicate this process's lock holds."""
    return os.path.normcase(os.path.realpath(lock_path))


@contextlib.contextmanager
def _registry_lock(jobs: Path):
    """flock `<jobs>.lock`, reentrant only for nested calls on this thread.

    Cleanup takes a stable ordered set of registry admission locks while its
    carry helpers also use `_registry_lock()` for individual merges. The
    thread-local ownership table lets those nested calls reuse the already-held
    OS lock. Other threads and processes open their own descriptor and remain
    serialized by flock.
    """
    jobs.parent.mkdir(parents=True, exist_ok=True)
    lock_path = Path(f"{jobs}.lock")
    if lock_path.is_symlink():
        raise OSError(f"dispatch registry lock must not be a symlink: {lock_path}")
    identity = _registry_lock_identity(lock_path)
    state = _registry_lock_state()
    owned = state["owned"]
    if identity in owned:
        owned[identity]["depth"] += 1
        try:
            yield
        finally:
            owned[identity]["depth"] -= 1
        return
    handle = lock_path.open("a+b")
    owner_pid = os.getpid()
    owner_state = state
    lock_entry = None
    try:
        try:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        except ImportError:
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        stat = os.fstat(handle.fileno())
        lock_entry = {
            "depth": 1,
            "handle": handle,
            "fd": handle.fileno(),
            "device": stat.st_dev,
            "inode": stat.st_ino,
            "path": lock_path,
        }
        owned[identity] = lock_entry
        yield
    finally:
        # A forked child may unwind the parent's Python stack after resetting
        # its inherited ownership table and acquiring its own descriptor.
        # Only the creating process/state may release this entry.
        if (os.getpid() == owner_pid
                and getattr(_REGISTRY_LOCK_LOCAL, "state", None) is owner_state
                and (lock_entry is None or owned.get(identity) is lock_entry)):
            owned.pop(identity, None)
            try:
                if "fcntl" in sys.modules:
                    sys.modules["fcntl"].flock(handle.fileno(), sys.modules["fcntl"].LOCK_UN)
            finally:
                handle.close()


def _registry_lock_owned_fds() -> dict[int, tuple[int, int]]:
    """Exact lock descriptors owned by this current process and thread."""
    state = _registry_lock_state()
    owned_fds = {}
    for entry in state["owned"].values():
        try:
            stat = os.fstat(entry["handle"].fileno())
        except OSError:
            continue
        if (stat.st_dev, stat.st_ino) == (entry["device"], entry["inode"]):
            owned_fds[entry["fd"]] = (entry["device"], entry["inode"])
    return owned_fds


def _installed_legacy_registry_paths(candidate: Path | None) -> list[Path]:
    """Enumerate legacy release registries that can admit release-bound work.

    Include every real managed release `.dispatch/jobs.log`, not only the
    candidate's and current release's registries: a writer may use a pinned
    legacy jobs path while its `launch_home` names a different release. The
    stable registry is added separately by `_dispatch_writer_boundary()`.
    """
    jobs_paths = set()
    if candidate is not None:
        jobs_paths.add(candidate / ".dispatch" / "jobs.log")
    releases = data_root() / "releases"
    if releases.is_dir() and not releases.is_symlink():
        try:
            with os.scandir(releases) as entries:
                for entry in entries:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    dispatch = Path(entry.path) / ".dispatch"
                    # Keep absent registry paths in the ephemeral input index
                    # too: a newly created legacy registry is a changed input.
                    jobs_paths.add(dispatch / "jobs.log")
        except OSError as exc:
            raise OSError(f"could not enumerate legacy dispatch registries under {releases}") from exc
    try:
        live_release = current_path().resolve(strict=True)
    except OSError:
        live_release = None
    if live_release is not None:
        live_dispatch = live_release / ".dispatch"
        jobs_paths.add(live_dispatch / "jobs.log")
    return sorted(jobs_paths, key=lambda jobs: _registry_lock_identity(Path(f"{jobs}.lock")))


def _dispatch_writer_boundary_paths(candidate: Path, environ: dict[str, str]) -> list[Path]:
    """Return the stable and extant legacy admission registries in lock order."""
    jobs_paths = {stable_state_root(environ) / "jobs.log"}
    for jobs in _installed_legacy_registry_paths(candidate):
        if jobs.parent.is_dir() and not jobs.parent.is_symlink():
            jobs_paths.add(jobs)
    by_identity = {}
    for jobs in jobs_paths:
        lock_path = Path(f"{jobs}.lock")
        if lock_path.is_symlink():
            raise OSError(f"dispatch registry lock must not be a symlink: {lock_path}")
        by_identity.setdefault(_registry_lock_identity(lock_path), jobs)
    return [by_identity[key] for key in sorted(by_identity)]


def _dispatch_cleanup_boundary_paths(
    environ: dict[str, str], extra_jobs_paths: Iterable[Path] = (),
    legacy_registry_paths: Iterable[Path] | None = None,
) -> list[Path]:
    """Resolve one update's stable and installed legacy admission lock set."""
    jobs_paths = {stable_state_root(environ) / "jobs.log"}
    legacy_paths = (legacy_registry_paths if legacy_registry_paths is not None
                    else _installed_legacy_registry_paths(None))
    jobs_paths.update(
        jobs for jobs in legacy_paths
        if jobs.parent.is_dir() and not jobs.parent.is_symlink()
    )
    for jobs in extra_jobs_paths:
        path = Path(jobs)
        if path.parent.is_dir() and not path.parent.is_symlink():
            jobs_paths.add(path)
    by_identity = {}
    for jobs in jobs_paths:
        lock_path = Path(f"{jobs}.lock")
        if lock_path.is_symlink():
            raise OSError(f"dispatch registry lock must not be a symlink: {lock_path}")
        by_identity.setdefault(_registry_lock_identity(lock_path), jobs)
    return [by_identity[key] for key in sorted(by_identity)]


@contextlib.contextmanager
def _dispatch_writer_boundary(
    candidate: Path | None,
    environ: dict[str, str],
    *,
    jobs_paths: Iterable[Path] | None = None,
):
    """Hold every known stable/legacy admission lock through release removal."""
    with contextlib.ExitStack() as stack:
        paths = (list(jobs_paths) if jobs_paths is not None
                 else _dispatch_writer_boundary_paths(candidate, environ))
        for jobs in paths:
            stack.enter_context(_registry_lock(jobs))
        yield stack


# destructive-ok: reason=atomically replace one dispatch registry; boundary=one validated jobs registry and its mkstemp sibling
def _atomic_registry_write(jobs: Path, lines: list[str]) -> None:
    """stdlib mirror of `dispatch_contract._atomic_registry_replace`."""
    fd, tmp_name = tempfile.mkstemp(prefix=f".{jobs.name}.carry-", dir=str(jobs.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as registry:
            registry.write("\n".join(lines) + "\n" if lines else "")
            registry.flush()
            os.fsync(registry.fileno())
        os.replace(tmp_name, jobs)
        dir_fd = os.open(str(jobs.parent), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass


def _succeed_registry_rows(stale_jobs: Path, live_jobs: Path) -> bool:
    """Merge `stale_jobs` into `live_jobs` row-wise with terminal precedence,
    instead of the byte-copy `_succeed_dispatch_state` uses for every other
    file under `.dispatch`. A byte copy either skips the whole live registry
    (destination exists) or clobbers it outright; neither preserves rows the
    live registry gained after the stale snapshot was taken. This helper
    acquires its stale and live locks one at a time. Cleanup may already hold
    both through its deterministic outer admission boundary; the nested calls
    then reuse those same-thread lock descriptors.
    """
    if not stale_jobs.is_file():
        return True

    def _reject(reason: str) -> None:
        print(
            "harness release: dispatch registry carry-forward rejected for "
            f"{stale_jobs}: {reason}",
            file=sys.stderr,
        )

    try:
        with _registry_lock(stale_jobs):
            stale_text = stale_jobs.read_text(encoding="utf-8", errors="replace")
    except OSError:
        _reject("stale-unreadable")
        return False

    try:
        with _registry_lock(live_jobs):
            try:
                live_text = (
                    live_jobs.read_text(encoding="utf-8", errors="replace")
                    if live_jobs.is_file()
                    else ""
                )
            except OSError:
                _reject("live-unreadable")
                return False
            merged, ok = _merge_registry_rows(live_text.splitlines(), stale_text.splitlines())
            if not ok:
                # Rule 3/6 malformed-row rejections and rule 8 invariant
                # failures both collapse to this single boolean from
                # _merge_registry_rows; there is no finer-grained "reason"
                # signal to report than the fact that the merge could not
                # vouch for completeness.
                _reject("merge-invariant-violated")
                return False
            if merged == live_text.splitlines():
                # No-op merge: skip the write entirely rather than
                # `os.replace`-ing an identical file. A repeat carry-forward
                # call (e.g. a second rotation's succession pass over
                # already-fully-merged state) must never mint a new inode or
                # ctime for unchanged content -- SD-112 B-1 depends on the
                # stable registry's device/inode/ctime staying put across
                # rotations that have nothing new to carry.
                return True
            try:
                _atomic_registry_write(live_jobs, merged)
            except OSError:
                _reject("write-failed")
                return False
    except OSError:
        _reject("lock-unavailable")
        return False
    return True


def _mode_bits(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _env_absolute(value: str, field: str) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise DistributionError(f"{field} must be an absolute path: {path}")
    return path


def stable_state_root(environ: dict[str, str]) -> Path:
    """Standalone stdlib-only mirror of `utilities/dispatch_contract.py`'s
    `stable_state_root()` (SD-112 decision 6). The installer cannot import
    `utilities/` -- it is embedded in the install.sh asset before a harness
    root exists -- so this copy is bound to that runtime helper by a parity
    fixture instead of a shared import: both must resolve
    `HARNESS_STATE_ROOT` / `XDG_STATE_HOME` / `HOME` from the *passed*
    mapping only (never `os.environ` directly) to the same absolute path,
    `.../dispatch`, for the same env matrix.
    """

    harness_state_root = environ.get("HARNESS_STATE_ROOT")
    if harness_state_root:
        base = _env_absolute(harness_state_root, "HARNESS_STATE_ROOT")
    else:
        xdg_state_home = environ.get("XDG_STATE_HOME")
        if xdg_state_home:
            base = _env_absolute(xdg_state_home, "XDG_STATE_HOME") / "hearting"
        else:
            home = environ.get("HOME")
            if not home:
                raise DistributionError(
                    "dispatch-state-root-unresolved: none of HARNESS_STATE_ROOT, "
                    "XDG_STATE_HOME, HOME are set"
                )
            base = _env_absolute(home, "HOME") / ".local" / "state" / "hearting"
    return base / "dispatch"


def _attestation_refs_path(environ: dict[str, str]) -> Path:
    """Standalone stdlib-only mirror of the smoke-attestation writer's path.

    `tools/smoke-attestation.py` records release-tree inputs at this exact
    leaf; the installer cannot import `utilities/` (see
    `stable_state_root()`), so the writer and this reader are bound by a
    parity fixture instead of a shared import (same handling as
    `_commit_forced_prune_gap_record`)."""

    return stable_state_root(environ) / "attestation-refs.jsonl"


def _attestation_refs_snapshot(environ: dict[str, str]) -> list[tuple[str, str]]:
    """Read `(attestation, input)` pairs from the attested-input reference file.

    A missing file is an empty snapshot. An unreadable file is uncertain
    evidence: the caller keeps every candidate rather than guessing. A single
    torn, non-object, wrong-schema, or mistyped line is skipped -- it cannot
    name a release input by itself -- while the remaining lines still count."""

    path = _attestation_refs_path(environ)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except (OSError, UnicodeDecodeError) as exc:
        raise DistributionError(f"attestation-refs-unreadable:{path}") from exc
    snapshot: list[tuple[str, str]] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get("schema_version") != 1:
            continue
        attestation = row.get("attestation")
        inputs = row.get("inputs")
        if not isinstance(attestation, str) or not os.path.isabs(attestation):
            continue
        if not isinstance(inputs, list) or not all(isinstance(item, str) for item in inputs):
            continue
        snapshot.extend((attestation, item) for item in inputs)
    return snapshot


def _ensure_new_directory_mode(path: Path, mode: int) -> None:
    """Force `mode` only when `path` doesn't exist yet -- an existing
    symlink, non-directory, or a different mode is a typed refusal, never a
    chmod of something this process didn't just create (SD-112 §13.33.2-(7),
    mirrors `dispatch_contract._ensure_new_directory_mode`)."""

    if path.is_symlink():
        raise DistributionError(f"dispatch-state-root-unwritable: {path}: refusing symlink")
    if path.exists():
        if not path.is_dir():
            raise DistributionError(f"dispatch-state-root-unwritable: {path}: not a directory")
        existing = _mode_bits(path)
        if existing != mode:
            raise DistributionError(
                f"dispatch-state-root-mode-violation: {path}: "
                f"mode={oct(existing)} expected={oct(mode)}"
            )
        return
    path.mkdir(parents=True, exist_ok=False)
    os.chmod(path, mode)


def _ensure_new_file_mode(path: Path, mode: int) -> None:
    """`_ensure_new_directory_mode` for a stable-root file (the migration
    journal): force `mode` only on first creation, never chmod an existing
    file."""

    if path.is_symlink():
        raise DistributionError(f"dispatch-state-root-unwritable: {path}: refusing symlink")
    if path.exists():
        if not path.is_file():
            raise DistributionError(f"dispatch-state-root-unwritable: {path}: not a regular file")
        existing = _mode_bits(path)
        if existing != mode:
            raise DistributionError(
                f"dispatch-state-root-mode-violation: {path}: "
                f"mode={oct(existing)} expected={oct(mode)}"
            )
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    os.close(fd)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _alias_digest(hex_digest: str) -> str:
    """Journal digests use the repository-wide `sha256:<64 hex>` spelling.

    `_sha256_file`/`_scoped_tree_digest` return bare hex because the copy
    verifier only ever compares them to each other. The migration journal is
    read by `dispatch_contract._alias_record_valid`, which fails closed on any
    digest that is not well formed, so every value that reaches a record has
    to carry the prefix -- the same spelling `route_hash` and the launch
    compatibility tuple already use.
    """

    return "sha256:" + hex_digest


def _dispatch_tree_has_unsafe_entries(root: Path) -> bool:
    """Treat unreadable, symlinked, or special dispatch entries as unknown."""
    pending = [root]
    while pending:
        directory = pending.pop()
        try:
            info = directory.lstat()
        except FileNotFoundError:
            return False if directory == root else True
        except OSError:
            return True
        if not stat.S_ISDIR(info.st_mode):
            return True
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    try:
                        mode = entry.stat(follow_symlinks=False).st_mode
                    except OSError:
                        return True
                    if stat.S_ISLNK(mode):
                        return True
                    if stat.S_ISDIR(mode):
                        pending.append(Path(entry.path))
                    elif not stat.S_ISREG(mode):
                        return True
        except OSError:
            return True
    return False


def _migration_relative_files(root: Path) -> list[str]:
    """Every regular file under `root`, relative-posix, excluding the
    registry (merged separately with terminal precedence, not byte-compared)."""

    if not root.is_dir():
        return []
    out = []
    for path in root.rglob("*"):
        if path.is_file() and not path.is_symlink():
            relative = path.relative_to(root).as_posix()
            if relative in _REGISTRY_CARRY_NAMES:
                continue
            out.append(relative)
    return sorted(out)


def _scoped_tree_digest(root: Path, relatives: list[str]) -> str:
    digest = hashlib.sha256()
    for relative in relatives:
        path = root / relative
        file_digest = _sha256_file(path) if path.is_file() else ""
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(file_digest.encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


def _tree_total_bytes(root: Path) -> int:
    if not root.is_dir():
        return 0
    total = 0
    for path in root.rglob("*"):
        if path.is_file() and not path.is_symlink():
            try:
                total += path.stat().st_size
            except OSError:
                pass
    return total


def _count_open_rows(jobs_path: Path) -> int:
    if not jobs_path.is_file():
        return 0
    try:
        text = jobs_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return 0
    count = 0
    for line in text.splitlines():
        if not line.strip():
            continue
        fields = line.split("\t")
        if len(fields) >= 2 and fields[1] == "open":
            count += 1
    return count


MIGRATION_ALIAS_RECORD_VERSION = 1
MIGRATION_JOURNAL_FILENAME = "migration-journal.jsonl"


def _migration_journal_path(stable_root: Path) -> Path:
    return stable_root / MIGRATION_JOURNAL_FILENAME


def _append_migration_journal(stable_root: Path, record: dict) -> None:
    path = _migration_journal_path(stable_root)
    try:
        _ensure_new_file_mode(path, 0o600)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, sort_keys=True, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as exc:
        raise DistributionError(
            f"dispatch-state-root-unwritable: journal write failed: {path}: {exc}"
        ) from exc


def _read_migration_journal(stable_root: Path) -> list[dict]:
    path = _migration_journal_path(stable_root)
    if not path.is_file():
        return []
    records: list[dict] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def _latest_completed_alias(stable_root: Path, legacy_jobs_path: Path) -> Optional[dict]:
    target_path = str(Path(legacy_jobs_path).expanduser().resolve(strict=False))
    match = None
    for record in _read_migration_journal(stable_root):
        if record.get("record_version") != MIGRATION_ALIAS_RECORD_VERSION:
            continue
        if record.get("status") != "completed":
            continue
        legacy = record.get("legacy_jobs_identity")
        if not isinstance(legacy, dict) or legacy.get("path") != target_path:
            continue
        match = record  # append-only journal; the latest completed record wins
    return match


def _dispatch_migration_promoted(environ: dict[str, str]) -> bool:
    """M4 promotion switch (decision 3): true once *any* structurally-valid
    `completed` migration-alias record exists in the stable journal. This is
    the one and only signal `_succeed_dispatch_state()` uses to retarget."""

    try:
        stable_root = stable_state_root(environ)
    except DistributionError:
        return False
    for record in _read_migration_journal(stable_root):
        if (
            record.get("record_version") == MIGRATION_ALIAS_RECORD_VERSION
            and record.get("status") == "completed"
        ):
            return True
    return False


# destructive-ok: reason=remove a successful migration probe; boundary=one probe created inside the selected stable state root
def _migration_m0_preflight(source_dispatch: Path, stable_root: Path) -> dict:
    """M0 preflight (SD-112 §13.33.2-(4)): create/verify the stable root is
    writable, measure cross-device-ness and legacy inventory (open row
    count, total bytes -- SD-OPEN-14 observability). Failure is a typed
    refusal that blocks the entire `harness update`, never just pruning."""

    try:
        stable_root.parent.mkdir(parents=True, exist_ok=True)
        _ensure_new_directory_mode(stable_root, 0o700)
        probe = stable_root / f".m0-write-probe-{uuid.uuid4().hex}"
        probe.write_bytes(b"")
        probe.unlink()
    except OSError as exc:
        raise DistributionError(f"dispatch-state-root-unwritable: {stable_root}: {exc}") from exc

    cross_device = True
    if source_dispatch.is_dir():
        try:
            cross_device = os.stat(source_dispatch).st_dev != os.stat(stable_root).st_dev
        except OSError:
            cross_device = True
    return {
        "cross_device": cross_device,
        "open_rows": _count_open_rows(source_dispatch / "jobs.log"),
        "total_bytes": _tree_total_bytes(source_dispatch),
    }


# destructive-ok: reason=commit a verified migration copy; boundary=one destination and its mkstemp sibling under stable state
def _atomic_migrate_copy(
    source: Path, destination: Path, *, replace: bool = True
) -> bool:
    """M2 per-file atomic copy for the new migration path only (decision 8):
    copy to a same-directory `.tmp`, verify the digest, fsync the file,
    `os.replace`, fsync the parent directory. Cross-device safe -- this never
    relies on `os.rename` across filesystems, always a real copy. `replace=False`
    links the verified temporary file without replacing an existing destination.
    Returns False (leaving no partial destination) on any verification failure."""

    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        source_digest = _sha256_file(source)
    except OSError:
        return False
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{destination.name}.migrate-", dir=str(destination.parent)
    )
    ok = False
    try:
        with os.fdopen(fd, "wb") as tmp_handle, open(source, "rb") as src:
            shutil.copyfileobj(src, tmp_handle)
            tmp_handle.flush()
            os.fsync(tmp_handle.fileno())
        if _sha256_file(Path(tmp_name)) != source_digest:
            return False
        if replace:
            os.replace(tmp_name, destination)
        else:
            # The observation archive is content-addressed. Never repair or
            # replace an existing object: the caller must verify its bytes.
            os.link(tmp_name, destination)
        ok = True
    except OSError:
        ok = False
    finally:
        if os.path.lexists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                ok = False
    if not ok:
        return False
    dir_fd = os.open(str(destination.parent), os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)
    return True


_DISPATCH_OBSERVATION_FILES = {"logs/dispatch-session-sweep.log"}
_DISPATCH_OBSERVATION_SLUG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")


def _dispatch_observation_file(relative: Path) -> bool:
    if relative.as_posix() in _DISPATCH_OBSERVATION_FILES:
        return True
    parts = relative.parts
    if len(parts) == 2 and parts[0] == "logs" and parts[1].endswith(".heartbeat"):
        slug = parts[1][:-len(".heartbeat")]
        return _DISPATCH_OBSERVATION_SLUG_RE.fullmatch(slug) is not None
    if len(parts) == 1 and parts[0].startswith("plugin-load.") and parts[0].endswith(".mark"):
        slug = parts[0][len("plugin-load."):-len(".mark")]
        return _DISPATCH_OBSERVATION_SLUG_RE.fullmatch(slug) is not None
    return False


def _path_has_symlink_from(path: Path, boundary: Path) -> bool:
    """Refuse a symlink anywhere below a trusted root, including dangling leaves."""
    try:
        relative = path.relative_to(boundary)
    except ValueError:
        return True
    current = boundary
    if current.is_symlink():
        return True
    for component in relative.parts:
        current /= component
        if current.is_symlink():
            return True
    return False


def _archive_dispatch_observation(
    source_root: Path, source: Path, relative: Path, source_digest: str
) -> bool:
    """Keep one classified legacy observation without making it dispatch authority."""
    if not _dispatch_observation_file(relative):
        return False
    try:
        if source.is_symlink() or not stat.S_ISREG(source.lstat().st_mode):
            return False
        source_root_real = source_root.resolve(strict=True)
        source_real = source.resolve(strict=True)
        expected_source = source_root_real / relative
        if source_real != expected_source or _path_has_symlink_from(source, source_root):
            return False
        if _sha256_file(source) != source_digest:
            return False
        state = state_root()
        archive_root = state / "dispatch-observation-archive"
        root_digest = hashlib.sha256(os.fsencode(str(source_root_real))).hexdigest()
        destination = archive_root / root_digest / relative / source_digest
        state.mkdir(parents=True, exist_ok=True, mode=0o700)
        if state.is_symlink() or not state.is_dir():
            return False
        # Build private path components one at a time and never traverse an
        # existing symlink or replace a corrupt content-addressed object.
        parent = state
        for component in destination.parent.relative_to(state).parts:
            parent /= component
            if parent.is_symlink():
                return False
            try:
                parent.mkdir(mode=0o700)
            except FileExistsError:
                if parent.is_symlink() or not parent.is_dir():
                    return False
            if stat.S_IMODE(parent.lstat().st_mode) & 0o077:
                return False
        if _path_has_symlink_from(destination, state):
            return False
        try:
            info = destination.lstat()
        except FileNotFoundError:
            if not _atomic_migrate_copy(source, destination, replace=False):
                return False
            info = destination.lstat()
        if (not stat.S_ISREG(info.st_mode) or destination.is_symlink()
                or stat.S_IMODE(info.st_mode) & 0o077):
            return False
        return _sha256_file(destination) == source_digest
    except (OSError, RuntimeError, ValueError):
        return False


def _dispatch_file_matches(
    source: Path,
    destination: Path,
    source_root: Path,
    target_root: Path,
    relative: Path,
) -> bool:
    """Verify carry-forward bytes, with one explicit observation exception."""
    if (source.is_symlink() or destination.is_symlink()
            or _path_has_symlink_from(source, source_root)
            or _path_has_symlink_from(destination, target_root)):
        return False
    if not stat.S_ISREG(source.lstat().st_mode) or not stat.S_ISREG(destination.lstat().st_mode):
        return False
    source_digest = _sha256_file(source)
    if source_digest == _sha256_file(destination):
        return True
    if _dispatch_observation_file(relative):
        return _archive_dispatch_observation(
            source_root, source, relative, source_digest
        )
    return _semantic_reanchor_equal(source, destination, source_root, target_root)


def _migrate_tree_additive(source_root: Path, target_root: Path) -> bool:
    """M2 additive copy + the copy-side half of M3 verification.

    Existing destinations are never clobbered. Ordinary collisions must be
    byte-equal (or exact sidecar re-anchors); the classified observation
    collision is archived before it can count as reconciled. New files use
    the per-file atomic copy used by this migration path."""

    if _dispatch_tree_has_unsafe_entries(source_root):
        return False
    ok = True
    touched_dirs: set[Path] = set()
    for source in source_root.rglob("*"):
        if not source.is_file() or source.is_symlink():
            continue
        relative = source.relative_to(source_root)
        if relative.as_posix() in _REGISTRY_CARRY_NAMES:
            continue
        if relative.as_posix() == MIGRATION_JOURNAL_FILENAME:
            continue
        destination = target_root / relative
        if destination.exists():
            if source.name.endswith(".attempt.json"):
                if (_path_has_symlink_from(destination, target_root)
                        or destination.is_symlink() or not destination.is_file()):
                    ok = False
                else:
                    touched_dirs.add(destination.parent)
            else:
                try:
                    if not _dispatch_file_matches(
                        source, destination, source_root, target_root, relative
                    ):
                        ok = False
                except OSError:
                    ok = False
            continue
        if _path_has_symlink_from(destination, target_root):
            ok = False
            continue
        if not _atomic_migrate_copy(source, destination):
            ok = False
            continue
        touched_dirs.add(destination.parent)
    if not _succeed_registry_rows(source_root / "jobs.log", target_root / "jobs.log"):
        ok = False
    for source in source_root.rglob("*.attempt.json"):
        if not source.is_file():
            continue
        destination = target_root / source.relative_to(source_root)
        if destination.exists():
            if (_path_has_symlink_from(destination, target_root)
                    or destination.is_symlink() or not destination.is_file()):
                ok = False
            else:
                touched_dirs.add(destination.parent)
    for directory in touched_dirs:
        if not _reanchor_succeeded_attempt_links(directory, source_root, target_root):
            ok = False
    for source in source_root.rglob("*"):
        if not source.is_file():
            continue
        relative = source.relative_to(source_root)
        if relative.as_posix() in _REGISTRY_CARRY_NAMES or relative.as_posix() == MIGRATION_JOURNAL_FILENAME:
            continue
        try:
            if not _dispatch_file_matches(
                source, target_root / relative, source_root, target_root, relative
            ):
                ok = False
        except OSError:
            ok = False
    return ok


def _migration_verify(source_root: Path, target_root: Path) -> bool:
    """M3: verify carried bytes and the one archived observation exception.

    This retry-safe re-check is independent of what the copy pass returned;
    a no-op retry cannot succeed unless every source file is reconciled."""

    if _dispatch_tree_has_unsafe_entries(source_root):
        return False
    for source in source_root.rglob("*"):
        if not source.is_file() or source.is_symlink():
            continue
        relative = source.relative_to(source_root)
        if relative.as_posix() in _REGISTRY_CARRY_NAMES:
            continue
        if relative.as_posix() == MIGRATION_JOURNAL_FILENAME:
            continue
        try:
            if not _dispatch_file_matches(
                source, target_root / relative, source_root, target_root, relative
            ):
                return False
        except OSError:
            return False
    return True


def run_dispatch_state_migration(
    source_dispatch: Path, *, environ: dict[str, str] | None = None
) -> dict:
    """M0-M6 (SD-112 §13.33.2-(4)): migrate one release-embedded `.dispatch`
    tree into the stable canonical dispatch state root, verify it, and (M4)
    append a `completed` migration-alias record once verified -- the one
    switch `_succeed_dispatch_state()` and `_migration_deletion_precondition`
    use to retarget. Idempotent per source jobs.log identity+content: a
    second call against the same, unchanged source is a no-op
    (`already-completed`, zero copies). M1-M3/M5 failures never raise --
    they abort just this migration attempt (status `aborted`); only M0
    (stable root unwritable) raises and blocks the caller's whole update."""

    env = os.environ if environ is None else environ
    stable_root = stable_state_root(env)
    m0 = _migration_m0_preflight(source_dispatch, stable_root)

    if not source_dispatch.is_dir() or not any(source_dispatch.iterdir()):
        return {"status": "no-op", "migration_id": None, **m0}

    source_jobs = source_dispatch / "jobs.log"
    legacy_path_identity = str(source_jobs.expanduser().resolve(strict=False))
    relatives = _migration_relative_files(source_dispatch)
    source_digest = _alias_digest(_scoped_tree_digest(source_dispatch, relatives))
    # A legacy tree with no jobs.log has no registry to alias. The tree still
    # migrates and still promotes, but the resulting record carries an empty
    # digest and is therefore not a claimable alias -- continuation falls
    # through to the compat window, which is the correct answer here.
    source_jobs_digest = (
        _alias_digest(_sha256_file(source_jobs)) if source_jobs.is_file() else ""
    )

    existing = _latest_completed_alias(stable_root, source_jobs)
    if (
        existing is not None
        and existing.get("legacy_jobs_identity", {}).get("content_digest") == source_jobs_digest
        and existing.get("source_digest") == source_digest
    ):
        return {"status": "already-completed", "migration_id": existing.get("migration_id"), **m0}

    migration_id = hashlib.sha256(
        f"{legacy_path_identity}:{source_digest}:{source_jobs_digest}".encode("utf-8")
    ).hexdigest()[:32]

    legacy_identity = {"path": legacy_path_identity, "content_digest": source_jobs_digest}
    _append_migration_journal(
        stable_root,
        {
            "record_version": MIGRATION_ALIAS_RECORD_VERSION,
            "migration_id": migration_id,
            "status": "open",
            "legacy_jobs_identity": legacy_identity,
            "target_root": str(stable_root),
            "started_at": _utc_now(),
            "source_inventory_digest": source_digest,
        },
    )  # M1

    copy_ok = _migrate_tree_additive(source_dispatch, stable_root)  # M2
    verify_ok = copy_ok and _migration_verify(source_dispatch, stable_root)  # M3

    if not verify_ok:
        _append_migration_journal(
            stable_root,
            {
                "record_version": MIGRATION_ALIAS_RECORD_VERSION,
                "migration_id": migration_id,
                "status": "aborted",
                "reason": "copy-or-verify-failed",
                "legacy_jobs_identity": legacy_identity,
            },
        )  # M5
        return {"status": "aborted", "migration_id": migration_id, **m0}

    target_jobs = stable_root / "jobs.log"
    target_jobs_digest = (
        _alias_digest(_sha256_file(target_jobs)) if target_jobs.is_file() else ""
    )
    _append_migration_journal(
        stable_root,
        {
            "record_version": MIGRATION_ALIAS_RECORD_VERSION,
            "migration_id": migration_id,
            "status": "completed",
            "legacy_jobs_identity": legacy_identity,
            "stable_jobs_identity": {
                "path": str(target_jobs.expanduser().resolve(strict=False)),
                "content_digest": target_jobs_digest,
            },
            "source_digest": source_digest,
            "target_digest": _alias_digest(_scoped_tree_digest(stable_root, relatives)),
            "completed_at": _utc_now(),
        },
    )  # M4
    return {"status": "completed", "migration_id": migration_id, **m0}


def _semantic_reanchor_equal(
    source: Path, target: Path, source_root: Path, target_root: Path
) -> bool:
    """Accept only the exact sidecar bytes our re-anchor operation produces.

    Preserve every other field, including extensions such as owner-closure
    proof. Reject ambiguous/lossy source JSON instead of normalizing it into
    evidence that a release can safely be deleted. I/O errors reach the
    caller's existing delta-unreadable refusal.
    """
    if not source.name.endswith(".attempt.json"):
        return False

    def unique_object(pairs: list[tuple[str, object]]) -> dict:
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError("duplicate sidecar key")
            value[key] = item
        return value

    try:
        original = source.read_bytes()
        link = json.loads(original.decode("utf-8"), object_pairs_hook=unique_object)
        if not isinstance(link, dict):
            return False
        # The producer and re-anchor writer use this serialization. Require
        # a lossless round trip before changing either path (e.g. floats).
        serialized = json.dumps(link, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
        if serialized.encode("utf-8") != original:
            return False
        changed = False
        for key in ("completion_marker", "completion_marker_history"):
            value = link.get(key)
            if not isinstance(value, str):
                continue
            relative = _relative_to_release(Path(value), source_root)
            if relative is None:
                continue
            if ".." in relative.parts:
                return False
            link[key] = str(target_root / relative)
            changed = changed or link[key] != value
        expected = json.dumps(link, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
        return changed and target.read_bytes() == expected.encode("utf-8")
    except (ValueError, RecursionError):
        return False


def _migration_deletion_precondition(candidate: Path, environ: dict[str, str]) -> tuple[bool, str]:
    """Source-deletion precondition (SD-112 §13.33.2-(5)): once migration is
    promoted, a candidate's leftover `.dispatch` may be deleted only after
    (1) the journal is `completed` (implied by promotion), (2) its
    legacy-bound writers are quiescent/reconciled -- the caller's
    `_succeed_dispatch_state(candidate)` carry-forward already did that sweep
    (M6) -- and (3) the final delta digest verifies clean here. Any
    undecidable, unsafe, or unreconciled state is a typed refusal
    (`dispatch-state-migration-blocked-live-attempt`). A regular-file digest
    mismatch remains a distinct proof-gap result; the prune caller may proceed
    only through the existing explicit forced-prune gap commit. The retention
    floor in `_cleanup_releases` is a time delay, not evidence, and plays no
    part in this decision."""

    if not _dispatch_migration_promoted(environ):
        return True, ""
    stale_dispatch = candidate / ".dispatch"
    if not stale_dispatch.is_dir():
        return True, ""
    if _dispatch_tree_has_unsafe_entries(stale_dispatch):
        return False, "dispatch-state-migration-blocked-live-attempt:delta-unreadable"
    stable_root = stable_state_root(environ)
    for relative in _migration_relative_files(stale_dispatch):
        target = stable_root / relative
        if not target.is_file():
            return False, "dispatch-state-migration-blocked-live-attempt:delta-unreconciled"
        try:
            if not _dispatch_file_matches(
                stale_dispatch / relative,
                target,
                stale_dispatch,
                stable_root,
                Path(relative),
            ):
                return False, "dispatch-state-migration-blocked-live-attempt:delta-digest-mismatch"
        except OSError:
            return False, "dispatch-state-migration-blocked-live-attempt:delta-unreadable"
    return True, ""


def _release_attempt_ids(dispatch_root: Path) -> set[str] | None:
    """`attempt_id=` set from `<dispatch_root>/jobs.log`. Absence is an empty
    set (nothing to prove); a read/parse failure is `None` (proof
    impossible) -- the two are never conflated (SD-115 §13.34.3-(2))."""

    jobs = dispatch_root / "jobs.log"
    if not jobs.is_file():
        return set()
    try:
        text = jobs.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    ids: set[str] = set()
    for line in text.splitlines():
        if not line.strip():
            continue
        fields = line.split("\t")
        if len(fields) < 6:
            return None
        for item in fields[5].split(","):
            if item.startswith("attempt_id="):
                value = item[len("attempt_id="):]
                if value:
                    ids.add(value)
    return ids


def _retention_containment_precondition(
    candidate: Path, environ: dict[str, str]
) -> tuple[bool, str]:
    """SD-115 axis 1 (§13.34.3-(2)): a fourth, additive precondition on
    release deletion -- `attempt_ids(stable_after) superset-of
    attempt_ids(release_local_before)`. Any undecidable input (unresolved
    destination, unreadable registry) refuses exactly like a broken
    containment proof: this precondition is never the one that is silently
    skipped."""

    before = _release_attempt_ids(candidate / ".dispatch")
    surviving = _surviving_dispatch_root(candidate, environ)
    if surviving is None:
        return False, "dispatch-registry-retention-unproven:surviving-root-unresolved"
    after = _release_attempt_ids(surviving)
    if before is None or after is None:
        return False, "dispatch-registry-retention-unproven:registry-unreadable"
    if not before.issubset(after):
        return False, f"dispatch-registry-retention-unproven:missing:{len(before - after)}"
    return True, ""


def _surviving_dispatch_root(candidate: Path, environ: dict[str, str]) -> Path | None:
    """Resolve the dispatch root that survives this candidate's pruning
    (SD-115 R1, plan.md §3): extracted verbatim from
    `_succeed_dispatch_state`'s promotion branch so the containment gate
    below and the carry-forward above can never disagree about the
    destination. `attempt_ids(stable_after)` in the spec means this root --
    whichever root carry-forward actually lands on -- not the stable root
    read literally, since a pre-promotion update never touches the stable
    root at all.

    Returns `None` when the destination cannot be determined (a resolution
    failure) or when `candidate` is itself the only live release (self is
    never a carry-forward destination)."""

    if _dispatch_migration_promoted(environ):
        # Decision 3: the *only* switch is an M4 `completed` journal record.
        # Post-promotion every carry-forward retargets straight to the
        # stable root -- never `stable_state_root()/"dispatch"` (that would
        # double-nest; `stable_state_root()` already *is* the dispatch root).
        try:
            return stable_state_root(environ)
        except DistributionError:
            return None
    try:
        live_release = current_path().resolve(strict=True)
    except OSError:
        return None
    if live_release == candidate:
        return None
    return live_release / ".dispatch"


def _succeed_dispatch_state(
    candidate: Path, *, return_detail: bool = False
) -> bool | tuple[bool, bool]:
    """Carry a pruned release's `.dispatch` tree forward into the live
    release before the candidate is deleted.

    A process that never had `AGENT_DISPATCH_JOBS` in its environment
    resolves dispatch state (registry, logs, supervisor-state, completion
    markers) beneath whichever release `current` pointed at when it ran
    (chain (3) in utilities/dispatch_contract.py). Rotation later retargets
    `current` and this function's caller deletes the old release outright,
    which would silently destroy that state -- exactly the loss
    core/OPERATIONS.md P0 §5.12 says must never happen. Copying is
    additive-only: anything already present under the live release's
    `.dispatch` wins, so an in-progress writer on the live release can never
    be clobbered by a stale copy -- except the registry itself, which is
    merged row-wise with terminal precedence so a carried snapshot can
    never revert a live terminal row to open.

    The normal result stays a conservative boolean: any failed carry step or
    regular-file content mismatch returns False. The prune boundary requests
    `return_detail=True` to distinguish those cases as
    `(carry_operations_succeeded, content_matches)`. Only the separate final
    migration-delta check can authorize a mismatch, and only through its
    existing explicit forced-prune gap record.
    """

    def result(carry_ok: bool, content_matches: bool = True) -> bool | tuple[bool, bool]:
        if return_detail:
            return carry_ok, content_matches
        return carry_ok and content_matches

    stale_dispatch = candidate / ".dispatch"
    if not stale_dispatch.is_dir():
        return result(True)
    if _dispatch_tree_has_unsafe_entries(stale_dispatch):
        return result(False)
    live_dispatch = _surviving_dispatch_root(candidate, os.environ)
    if live_dispatch is None:
        # base parity (C47-9): when `candidate` is itself the current live
        # release (pre-promotion), there is no destination to carry state
        # into and none needed -- base returned True for exactly this
        # branch, so this stays True even though the containment gate reads
        # the same `None` as `surviving-root-unresolved` (self-containment is
        # not something to prove).
        if not _dispatch_migration_promoted(os.environ):
            try:
                if current_path().resolve(strict=True) == candidate:
                    return result(True)
            except OSError:
                pass
        return result(False)
    touched_dirs: set[Path] = set()
    ok = True
    content_matches = True
    for source in stale_dispatch.rglob("*"):
        if not source.is_file():
            continue
        relative = source.relative_to(stale_dispatch)
        if relative.as_posix() in _REGISTRY_CARRY_NAMES:
            continue
        if (source.is_symlink() or _path_has_symlink_from(source, stale_dispatch)
                or not source.is_file()):
            ok = False
            continue
        destination = live_dispatch / relative
        if destination.exists():
            if (_path_has_symlink_from(destination, live_dispatch)
                    or destination.is_symlink() or not destination.is_file()):
                ok = False
            elif source.name.endswith(".attempt.json"):
                touched_dirs.add(destination.parent)
            else:
                try:
                    if not _dispatch_file_matches(
                        source, destination, stale_dispatch, live_dispatch, relative
                    ):
                        # A failed observation archive is an actual carry
                        # failure. Other regular-file mismatches are kept
                        # separate for the final migration proof and its
                        # existing explicit gap exception.
                        if _dispatch_observation_file(relative):
                            ok = False
                        else:
                            content_matches = False
                except OSError:
                    ok = False
            continue
        if _path_has_symlink_from(destination, live_dispatch):
            ok = False
            continue
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
        except OSError:
            ok = False
            continue
        touched_dirs.add(destination.parent)
    if not _succeed_registry_rows(
        stale_dispatch / "jobs.log", live_dispatch / "jobs.log"
    ):
        ok = False
    # Review V-1: a retry pass copies nothing (every destination already
    # exists), so re-anchor verification must not be derived from the copy
    # set alone -- that let a first-pass failure (malformed or unwritable
    # sidecar) turn into success on the next call and release the candidate
    # for deletion while the live copy was still wrong. Re-inspect every
    # destination directory that holds attempt links carried from this
    # candidate: re-anchoring is idempotent for already-correct files, and a
    # still-broken sidecar keeps the succession False until repaired.
    for source in stale_dispatch.rglob("*.attempt.json"):
        if not source.is_file():
            continue
        destination = live_dispatch / source.relative_to(stale_dispatch)
        if destination.exists():
            if (_path_has_symlink_from(destination, live_dispatch)
                    or destination.is_symlink() or not destination.is_file()):
                ok = False
            else:
                touched_dirs.add(destination.parent)
    for directory in touched_dirs:
        if not _reanchor_succeeded_attempt_links(directory, stale_dispatch, live_dispatch):
            ok = False
    for source in stale_dispatch.rglob("*"):
        if not source.is_file():
            continue
        relative = source.relative_to(stale_dispatch)
        if relative.as_posix() in _REGISTRY_CARRY_NAMES:
            continue
        destination = live_dispatch / relative
        if (source.is_symlink() or _path_has_symlink_from(source, stale_dispatch)
                or not source.is_file()
                or _path_has_symlink_from(destination, live_dispatch)
                or destination.is_symlink() or not destination.is_file()):
            ok = False
            continue
        try:
            if not _dispatch_file_matches(
                source, destination, stale_dispatch, live_dispatch, relative
            ):
                if _dispatch_observation_file(relative):
                    ok = False
                else:
                    content_matches = False
        except OSError:
            ok = False
    if _dispatch_tree_has_unsafe_entries(stale_dispatch):
        ok = False
    return result(ok, content_matches)


def _stable_registry_snapshot(environ: dict[str, str]) -> list[dict]:
    """Parse the stable per-user registry once, outside `_cleanup_releases`'s
    per-candidate loop (decision 2), into attempt-id-normalized open rows
    that carry a `launch_home`. An absent stable registry returns an empty
    snapshot -- candidate/live-release evaluation keeps working exactly as
    before (decision 2, "부재는 빈 snapshot"). An unreadable, malformed, or
    internally-conflicting registry is a typed refusal
    (`registry-unreadable:<stable-jobs-path>`) that stops cleanup/update
    outright -- never a silent skip, since silently skipping an unparseable
    stable registry could quietly stop protecting a release it should be
    protecting.

    Normalization: a byte-identical duplicate line collapses to one row: an
    `open`+`terminal` (`running`/`done`) duplicate for the same attempt id
    keeps only the terminal row (a stale open row must never hold a release
    hostage once its attempt finished); two *different* open rows for the
    same attempt id with different `launch_home` values are a genuine
    conflict, not a duplicate, and fail closed the same way.
    """

    try:
        stable_root = stable_state_root(environ)
    except DistributionError:
        return []
    jobs = stable_root / "jobs.log"
    if not jobs.is_file():
        return []
    try:
        text = jobs.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise DistributionError(f"registry-unreadable:{jobs}") from exc

    rank = {"open": 0, "running": 1, "done": 2}
    by_attempt: dict[str, dict] = {}
    seen_lines: set[str] = set()
    for line in text.splitlines():
        if not line.strip():
            continue
        if line in seen_lines:
            continue
        seen_lines.add(line)
        fields = line.split("\t")
        if len(fields) < 6:
            raise DistributionError(f"registry-unreadable:{jobs}")
        status = fields[1]
        attempt_id = fields[4]
        pipe = fields[5]
        launch_home = None
        for item in pipe.split(","):
            if item.startswith("launch_home="):
                launch_home = item[len("launch_home="):]
                break
        entry = {
            "status": status,
            "launch_home": launch_home,
            "rank": rank.get(status, 0),
            "fields": fields,
        }
        existing = by_attempt.get(attempt_id)
        if existing is None:
            by_attempt[attempt_id] = entry
            continue
        if existing["rank"] == entry["rank"] == 0 and existing["launch_home"] != entry["launch_home"]:
            raise DistributionError(f"registry-unreadable:{jobs}")
        if entry["rank"] > existing["rank"]:
            by_attempt[attempt_id] = entry
    return [entry for entry in by_attempt.values() if entry["status"] == "open"]


def _release_reference_registries(
    candidate: Path, registry_paths: Iterable[Path] | None = None
) -> list[Path]:
    """Registries that can name `candidate` as a launch home.

    Any installed release may still be the pinned `AGENT_DISPATCH_JOBS`
    writer root while its open row's `launch_home` points elsewhere. Read all
    extant release-local registries under the writer boundary, alongside the
    stable registry snapshot, so launch-home and jobs-path identities are not
    conflated.
    """
    return (list(registry_paths) if registry_paths is not None
            else _installed_legacy_registry_paths(candidate))


def _release_registry_snapshot(registry_paths: Iterable[Path]) -> list[dict]:
    """Read and parse every relevant release registry once under admission locks."""
    snapshot = []
    for registry in registry_paths:
        try:
            registry_stat = registry.stat()
        except FileNotFoundError:
            continue
        except OSError:
            snapshot.append({"registry": registry, "error": "registry-unreadable"})
            continue
        if not stat.S_ISREG(registry_stat.st_mode):
            snapshot.append({"registry": registry, "error": "registry-row-unparsable"})
            continue
        try:
            text = registry.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            snapshot.append({"registry": registry, "error": "registry-unreadable"})
            continue
        rows = []
        malformed = False
        for line in text.splitlines():
            if not line.strip():
                continue
            fields = line.split("\t")
            if len(fields) < 6:
                malformed = True
                break
            launch_home = None
            for item in fields[5].split(","):
                if item.startswith("launch_home="):
                    launch_home = item[len("launch_home="):]
                    break
            rows.append({"fields": fields, "launch_home": launch_home})
        snapshot.append({
            "registry": registry,
            "error": "registry-row-unparsable" if malformed else "",
            "rows": rows,
        })
    return snapshot


# SD-115 axis 4 (b): every registry loop above resolves `launch_home` at
# *judgment* time (`os.path.realpath` right below), so a row that sealed a
# mutable pointer such as `<share>/hearting/current` always resolves to
# whatever release is current *right now*, never to the release that was
# actually live when the row was written -- a sealed, still-open attempt is
# exactly the case this misses. `.runtime/routes/rt-*.json` route records
# carry `launch_home` **already resolved at compile time**
# (`capability-route.py:317 launch_compatibility_tuple()`), so they are the
# one source that still names the release a still-open attempt sealed
# against. These readers are installer-local, stdlib-only mirrors -- the same
# convention as `_commit_forced_prune_gap_record` above -- because
# `tools/install/*` cannot import `utilities/` (see `stable_state_root()`
# docstring).
_ROUTE_SCAN_MAX_FILES = 20000  # measured 1909 route files across 10 artifact roots
_ROUTE_RECORD_MAX_BYTES = 1_048_576  # same cap as claude-session-supervisor.py:107
_ROUTE_CHAIN_MAX_FILES = 4096
_ROUTE_CHAIN_MAX_BYTES = 1_048_576
_ROUTE_CHAIN_MAX_TOTAL_BYTES = 16 * 1_048_576
_ROUTE_CHAIN_HARNESSES = ("claude", "codex", "opencode")


class _Undecidable:
    """Sentinel: an open-shaped route record could not be read or parsed."""

    def __repr__(self) -> str:  # pragma: no cover - debug aid only
        return "_UNDECIDABLE"


_UNDECIDABLE = _Undecidable()


def _watch_discovery_path(inventory: dict | None, path: Path, *, directory: bool = False) -> None:
    if inventory is None:
        return
    path = Path(path)
    key = "directories" if directory else "files"
    inventory[key].add(path)
    starts = inventory["start_directories" if directory else "start_files"]
    if path not in starts:
        starts[path] = _path_fingerprint(path)


def _open_route_artifact_roots(
    environ: dict[str, str], inventory: dict | None = None,
) -> tuple[set[str], list[str], str]:
    """Union of every place an open route's artifact root or route file can
    be discovered from stable per-user state. Returns `(artifact_roots,
    explicit_route_files, unreliable_reason)`.

    Three additive sources (SD-115 axis 4 plan.md §3):
    - the stable registry's `artifact_root=` pipe field on every row -- the
      primary path (measured 443/443 rows carry it);
    - the same row's `owner_route_file=` pipe field, when present, naming a
      route file directly (measured 45/443 rows);
    - `owner-route-bindings/*.json`'s `route_file` key -- the only path left
      when the registry has no row at all for an attempt. Registry rows are
      not guaranteed for every attempt; bindings are published only for a
      registered depth-1 owner's first route compile
      (`owner_route_binding.py`), so they cover a narrower set than the
      registry but reach attempts the registry cannot.

    A single unreadable or malformed binding file is skipped, not
    escalated: binding *presence* is a discovery hint, never openness proof
    on its own (plan.md §3.1 -- every binding measured on disk today points
    at an already-closed route). But a failure to *list* the bindings
    directory itself is not a hint, it is the only surviving discovery path
    for a registry-row-less attempt going dark: `owner-route-bindings` is
    where that route's binding-only evidence lives (see
    `test_route_record_alone_protects_the_release_with_no_registry_row`), so
    a non-empty `unreliable_reason` here must make the caller treat every
    candidate release as in-use rather than silently scanning as if the
    directory were empty.
    """

    roots: set[str] = set()
    route_files: list[str] = []
    try:
        state_root = stable_state_root(environ)
    except DistributionError:
        return roots, route_files, ""

    jobs = state_root / "jobs.log"
    _watch_discovery_path(inventory, jobs)
    if inventory is not None:
        inventory["registries"].add(jobs)
    if jobs.is_file():
        try:
            text = jobs.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            text = ""
        for line in text.splitlines():
            if not line.strip():
                continue
            fields = line.split("\t")
            if len(fields) < 6:
                continue
            for item in fields[5].split(","):
                if item.startswith("artifact_root="):
                    roots.add(item[len("artifact_root="):])
                elif item.startswith("owner_route_file="):
                    route_files.append(item[len("owner_route_file="):])

    bindings_dir = state_root / "owner-route-bindings"
    _watch_discovery_path(inventory, bindings_dir, directory=True)
    if bindings_dir.is_dir():
        try:
            binding_files = list(bindings_dir.glob("*.json"))
        except OSError:
            return roots, route_files, f"route-discovery-unreliable:{bindings_dir}"
        for entry in binding_files:
            _watch_discovery_path(inventory, entry)
            try:
                payload = json.loads(entry.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                continue
            route_file = payload.get("route_file") if isinstance(payload, dict) else None
            if isinstance(route_file, str) and route_file:
                route_files.append(route_file)
    return roots, route_files, ""


# Mirror of `dispatch_subsession_advance.TERMINAL_STATUSES` /
# `dispatch_contract.PARENT_EXTINCTION_TERMINAL_STATUSES`. An **allowlist**, not
# the complement of the live states: a status word this reader does not
# recognise -- a partially written field, a hand-repaired row, a word a future
# cycle adds the way `killed`/`cancelled` were added before anything wrote them
# -- is an unknown, and every unknown must keep the pin. Written as a denylist
# first, which read `queued` as "this route is over" (review 🔴2).
_ROUTE_TERMINAL_ROW_STATES = frozenset({"done", "killed", "cancelled"})


def _route_registry_index(text: str) -> dict:
    """One pass over a registry: which routes are named, and which are still live.

    `{"malformed": bool, "seen": set[route_id], "live": set[route_id],
      "paused": set[route_id]}`.

    Built once per registry file rather than re-scanned per route record: the
    text cache alone left the work `O(open_records x registry_bytes)`, measured
    at 3.6 s for 2,000 records naming one 2.2 MB registry (review 🟡4). Today
    only four open-shaped records name one registry, so this is about the
    ceiling (`_ROUTE_SCAN_MAX_FILES`), not about now.

    **A depth-1 owner is not a route node**: its row carries `owner_route_id`
    and no `route_id` (`dispatch-progress.py`, `workflow-supervisor.py`,
    `dispatch_completion_join.py` all match on both keys). Matching only
    `route_id=` made a live owner invisible, so a route whose node rows were all
    terminal -- the normal state between two serial stages, and the whole of
    `code-report` -- read as finished and dropped its pin while its owner was
    still running. Measured on the live registry: 77 rows carry
    `owner_route_id=` and no `route_id=`, 49 of 96 routes have both an owner row
    and node rows, and 0 rows carry both keys (review 🔴1).
    """

    index: dict = {"malformed": False, "seen": set(), "live": set(), "paused": set()}
    owners: dict[str, tuple[str, dict[str, str]]] = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        fields = line.split("\t")
        if len(fields) < 6:
            index["malformed"] = True
            return index
        terminal = fields[1] in _ROUTE_TERMINAL_ROW_STATES
        metadata = dict(item.split("=", 1) for item in fields[5].split(",") if "=" in item)
        for key in ("route_id", "owner_route_id"):
            value = metadata.get(key)
            if not value:
                continue
            index["seen"].add(value)
            if not terminal:
                index["live"].add(value)
            if metadata.get("worker_type") == "owner":
                # Same latest-owner order as work_start._slot. A historical
                # BLOCKED must not pin a route whose replacement has finished.
                owners[value] = (fields[1], metadata)
    for route_id, (status, metadata) in owners.items():
        # Standalone install.sh cannot import the runtime. Mirror
        # Mirror route_authority.answerable_owner_end/owner_result_format_only_end/runtime_owner_can_resume:
        # a correction continues this route, so exit cannot release its code.
        # Unstarted or unsupervised deaths still have no settlement continuation.
        if status == "done" and (
            metadata.get("note") == "dead-worker-blocked"
            or (metadata.get("worker_type") == "owner"
                and metadata.get("note") == "dead-contract"
                and metadata.get("failure_class") == "contract"
                and metadata.get("classifier_source") == "supervisor-terminal-v1"
                and metadata.get("process_exit") == "0"
                and metadata.get("reconcile_reason") in {"final-handoff-invalid", "pass-blocker-not-none"}
                and metadata.get("terminal_event") in {
                    "claude-result", "opencode-result", "turn.completed", "step_finish.stop"})
            or (metadata.get("note") == "dead-worker-fail"
                and metadata.get("failure_class") == "fail")
            # Same columns as `dispatch_supervisor_terminal.runtime_ended_without_result`:
            # the supervisor recorded a runtime end, whatever the harness named the reason.
            or ((metadata.get("note") in {"dead-runtime-exit", "dead-runtime-error", "dead-auth"}
                 or (metadata.get("terminal_event") == "dispatch.supervisor.error"
                     and metadata.get("failure_class") in {"runtime", "protocol"}))
                and metadata.get("launch_started") == "1"
                and metadata.get("supervisor_lease") == "flock-v1"
                and bool(metadata.get("supervisor_lease_file")))
        ):
            index["paused"].add(route_id)
    return index


def _read_route_registry_index(
    jobs_path: str, cache: dict, watched_paths: set[Path] | None = None,
    inventory: dict | None = None,
):
    """Cached `_route_registry_index` for one registry path, or `None`.

    Keyed on `realpath` so two spellings of one file are one read and therefore
    one snapshot -- a registry appended to mid-scan otherwise reads in two
    states within a single pass. The whole file is read, unbounded, exactly as
    `_release_in_use` reads its reference registries; the 1 MiB
    `_ROUTE_RECORD_MAX_BYTES` two functions above caps a *route record*, and
    deliberately does not apply here (the live registry is already 2.2 MB). If a
    cap is ever added it must yield `None` -- undecidable -- never `True`.
    """

    try:
        key = os.path.realpath(jobs_path)
    except OSError:
        key = jobs_path
    if watched_paths is not None:
        watched_paths.add(Path(jobs_path))
    _watch_discovery_path(inventory, Path(jobs_path))
    if key not in cache:
        try:
            cache[key] = _route_registry_index(
                Path(jobs_path).read_text(encoding="utf-8")
            )
        except (OSError, UnicodeDecodeError):
            cache[key] = None
    return cache[key]


def _route_attempts_finished(
    route_id: str, raw: dict, cache: dict, environ: dict,
    watched_paths: set[Path] | None = None,
    inventory: dict | None = None,
):
    """Is every registry attempt of this route terminal? `None` = cannot tell.

    P2, mirroring the registry reference source. A release is pinned by a route
    record until that route is closed -- and a route whose only attempt *died*
    is never closed, because nobody runs `close` on a route that failed to
    launch. Measured 2026-09-06: `rt-0319e7bd` (v2.107.0,
    `dead-launch-runtime-root-mismatch`) and `rt-1ccafd47` (v2.109.1,
    `dead-invalid-envelope`) each held a release with a single `done` row, no
    completion marker, no live process, and no other reference source. The
    registry source had already released them; only this one had not.

    `route_id` is the caller's identity (the record's *filename stem*), which
    `_open_route_launch_homes` documents as authoritative. If the body disagrees
    the answer is `None`: two sources for one value is the shape that has bitten
    this repo repeatedly, and 83 records on disk already have stem != body.

    Finished is decided by the route's OWN sealed `jobs_path` -- a registry this
    route never wrote to cannot certify it (defect C, B2). Any OTHER registry may
    still veto: a live row anywhere keeps the pin. That asymmetry closes the
    `_jobs_path_alias_relieves_mismatch` hole (review 🟡6) without needing alias
    resolution the installer cannot import -- it can only ever be more
    conservative, never release something the sealed registry would have held.

    `None` -- no sealed jobs path, unreadable, a malformed row, or **no rows at
    all** -- is not completion evidence. The caller has one separate narrow
    no-row path for the current direct-inline shape; it also checks all known
    registries, the session route-chain ledger, and inline-finish state. Every
    other no-row shape remains pinned.
    """

    body_id = raw.get("route_id")
    if not isinstance(route_id, str) or not route_id:
        return None
    if isinstance(body_id, str) and body_id and body_id != route_id:
        return None
    tuple_ = raw.get("launch_compatibility_tuple")
    jobs = (tuple_ or {}).get("jobs_path") if isinstance(tuple_, dict) else None
    jobs_path = jobs.get("path") if isinstance(jobs, dict) else None
    if not isinstance(jobs_path, str) or not jobs_path:
        return None
    index = _read_route_registry_index(jobs_path, cache, watched_paths, inventory)
    if index is None or index["malformed"]:
        return None
    # Veto pass: any other registry that still shows this route live keeps the
    # pin, even though only the sealed one may declare it finished.
    for other in _veto_registry_paths(environ):
        veto = _read_route_registry_index(other, cache, watched_paths, inventory)
        if veto is not None and not veto["malformed"] and route_id in veto["live"] | veto["paused"]:
            return False
    if route_id in index["live"] | index["paused"]:
        return False
    return True if route_id in index["seen"] else None


def _historical_inline_route_shape(route_id: str, raw: dict) -> bool:
    """Whether this is the one supported no-attempt route shape.

    A missing registry row is ambiguous for every staged or older route. The
    only shape eligible for a separate no-row check is the current schema's
    direct one-shot owner: one depth-zero inline terminal node with no worker
    owner. Its route-chain and finish continuation evidence are checked
    separately. Keep this mirror exact; a new route shape stays protected until
    its continuation semantics are represented here.
    """

    nodes = raw.get("nodes")
    if not (
        raw.get("schema_version") == 2
        and raw.get("route_id") == route_id
        and raw.get("effective_intensity") == "direct"
        and raw.get("execution_topology") == "inline"
        and raw.get("owner_dispatch_depth") == 0
        and raw.get("max_dispatch_depth") == 0
        and isinstance(nodes, list)
        and len(nodes) == 1
    ):
        return False
    node = nodes[0]
    return bool(
        isinstance(node, dict)
        and node.get("id") == "inline"
        and node.get("kind") == "capability-owner"
        and node.get("dispatch_depth") == 0
        and node.get("execution_surface") == "inline"
        and node.get("registered_worker") is False
        and node.get("terminal") is True
        and node.get("completion_gate") == "inline-complete"
        and node.get("terminal_gate") == "inline-complete"
    )


def _inline_finish_absent(
    route_file: Path, route_id: str, inventory: dict | None = None,
) -> bool:
    """Prove no inline finish slot exists, watching its publication path.

    Any existing slot, including a finished or malformed one, is conservative:
    without the route's close outcome it may represent a continuation or an
    interrupted finish transaction. Directory fingerprints catch creation of
    the slot after discovery.
    """

    runtime_dir = route_file.parent.parent
    finish_root = runtime_dir / "inline-finish" / "v1"
    route_dir = finish_root / route_id
    finish_file = route_dir / "finish.json"
    for directory in (runtime_dir, finish_root, route_dir):
        _watch_discovery_path(inventory, directory, directory=True)
        try:
            info = directory.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return False
        if not stat.S_ISDIR(info.st_mode):
            return False
    _watch_discovery_path(inventory, finish_file)
    try:
        finish_file.lstat()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def _route_chain_absent(
    route_id: str, environ: dict[str, str], inventory: dict | None = None,
    route_chain_cache: dict | None = None,
) -> bool:
    """Prove no session route-chain entry can resume this open route.

    Depth-zero compose/start writes an existing per-session route-chain ledger,
    even when a direct inline route has no dispatch attempt row. Any matching
    entry therefore keeps the sealed launch home. This reader mirrors only the
    ledger's stable envelope and remains stdlib-only for the embedded installer.
    """

    try:
        explicit = environ.get("FLEET_ROUTE_CHAIN_DIR")
        if explicit:
            root = Path(os.path.abspath(os.path.expanduser(explicit)))
        else:
            state_home = environ.get("XDG_STATE_HOME")
            if state_home:
                root = _env_absolute(state_home, "XDG_STATE_HOME") / "agent-fleet" / "route-chains"
            else:
                home = environ.get("HOME")
                if not home:
                    return False
                root = _env_absolute(home, "HOME") / ".local" / "state" / "agent-fleet" / "route-chains"
    except (DistributionError, OSError, ValueError):
        return False
    cache_key = os.path.normcase(os.path.abspath(os.fspath(root)))
    if route_chain_cache is not None and cache_key in route_chain_cache:
        route_ids = route_chain_cache[cache_key]
        return route_ids is not None and route_id not in route_ids
    _watch_discovery_path(inventory, root, directory=True)
    try:
        root_info = root.lstat()
    except FileNotFoundError:
        if route_chain_cache is not None:
            route_chain_cache[cache_key] = set()
        return True
    except OSError:
        return False
    if not stat.S_ISDIR(root_info.st_mode):
        return False

    try:
        with os.scandir(root) as stream:
            root_entries = list(stream)
    except OSError:
        return False
    for entry in root_entries:
        try:
            unexpected_directory = entry.is_dir(follow_symlinks=False) or entry.is_symlink()
        except OSError:
            return False
        if entry.name not in _ROUTE_CHAIN_HARNESSES and unexpected_directory:
            return False

    scanned = 0
    scanned_bytes = 0
    route_ids: set[str] = set()
    for harness in _ROUTE_CHAIN_HARNESSES:
        directory = root / harness
        _watch_discovery_path(inventory, directory, directory=True)
        try:
            directory_info = directory.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return False
        if not stat.S_ISDIR(directory_info.st_mode):
            return False
        try:
            with os.scandir(directory) as stream:
                entries = [entry for entry in stream if entry.name.endswith(".jsonl")]
        except OSError:
            return False
        for entry in entries:
            scanned += 1
            if scanned > _ROUTE_CHAIN_MAX_FILES or entry.is_symlink():
                return False
            path = Path(entry.path)
            _watch_discovery_path(inventory, path)
            try:
                before = path.lstat()
                if not stat.S_ISREG(before.st_mode) or before.st_size > _ROUTE_CHAIN_MAX_BYTES:
                    return False
                with path.open("rb") as source:
                    opened = os.fstat(source.fileno())
                    if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
                        return False
                    payload = source.read(_ROUTE_CHAIN_MAX_BYTES + 1)
                if len(payload) > _ROUTE_CHAIN_MAX_BYTES:
                    return False
                payload.decode("utf-8")
            except (OSError, UnicodeDecodeError):
                return False
            scanned_bytes += len(payload)
            if scanned_bytes > _ROUTE_CHAIN_MAX_TOTAL_BYTES:
                return False
            for line in payload.splitlines():
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except (UnicodeDecodeError, json.JSONDecodeError):
                    return False
                if not isinstance(row, dict):
                    return False
                value = row.get("route_id")
                if isinstance(value, str) and value:
                    route_ids.add(value)
    if route_chain_cache is not None:
        route_chain_cache[cache_key] = route_ids
    return route_id not in route_ids


def _historical_inline_route_unused(
    path: Path, route_id: str, raw: dict, cache: dict, environ: dict,
    watched_paths: set[Path] | None = None,
    inventory: dict | None = None,
    route_chain_cache: dict | None = None,
) -> bool:
    """Is an exact direct route merely historical, with no continuation evidence?"""

    if not _historical_inline_route_shape(route_id, raw):
        return False
    tuple_ = raw.get("launch_compatibility_tuple")
    jobs = tuple_.get("jobs_path") if isinstance(tuple_, dict) else None
    jobs_path = jobs.get("path") if isinstance(jobs, dict) else None
    if (
        not isinstance(tuple_, dict)
        or tuple_.get("contract_version") != 1
        or not isinstance(jobs, dict)
        or jobs.get("kind") != "jobs_path"
        or not isinstance(jobs_path, str)
        or not os.path.isabs(jobs_path)
    ):
        return False
    sealed = _read_route_registry_index(jobs_path, cache, watched_paths, inventory)
    if sealed is None or sealed["malformed"] or route_id in sealed["seen"]:
        return False

    # A different registry cannot certify completion, but any related row or
    # unreadable registry can still be evidence of a lost owner binding.
    veto_paths = _veto_registry_paths(environ)
    if not veto_paths:
        return False
    seen_paths: set[str] = set()
    for registry in veto_paths:
        try:
            identity = os.path.realpath(registry)
        except OSError:
            identity = registry
        if identity in seen_paths:
            continue
        seen_paths.add(identity)
        index = _read_route_registry_index(registry, cache, watched_paths, inventory)
        if index is None or index["malformed"] or route_id in index["seen"]:
            return False

    if not _route_chain_absent(route_id, environ, inventory, route_chain_cache):
        return False
    return _inline_finish_absent(path, route_id, inventory)


def _veto_registry_paths(environ: dict) -> list[str]:
    """Registries that may only ever KEEP a pin, never release one."""

    paths: list[str] = []
    try:
        paths.append(str(stable_state_root(environ) / "jobs.log"))
    except (DistributionError, OSError):
        pass
    ambient = environ.get("AGENT_DISPATCH_JOBS")
    if ambient:
        paths.append(ambient)
    return paths


def _route_record_launch_home(
    path: Path, registry_cache: dict | None = None, environ: dict | None = None,
    watched_paths: set[Path] | None = None,
    inventory: dict | None = None,
    route_chain_cache: dict | None = None,
    *, settled: list | None = None,
):
    """`launch_compatibility_tuple.launch_home.path` from one route record.

    Returns `None` if the route is **closed** -- an `.outcome.json` sibling
    exists next to `path` (`capability-route.py:2296 outcome_path()`'s
    naming convention: `{stem}.outcome.json`) -- since a closed route's
    `launch_home` is stale by definition and must never block prune. A
    corrupt *closed* route record is likewise ignored: one rotten record
    among hundreds of closed ones must not block prune forever (over-eager
    fail-closed is its own bug).

    Also `None` when the route is unclosed but every one of its registry
    attempts is terminal and its current owner has no readable result or launched
    runtime continuation awaiting correction (`_route_attempts_finished`), or
    when the exact direct-inline no-row shape has no route-chain or pending
    finish continuation. "Unclosed" and "still working" are not the same thing,
    and a route that died at launch is never closed by anyone.

    Returns `_UNDECIDABLE` if the record looks open (no outcome sibling) but
    cannot be trusted: oversized, unreadable, unparsable, or missing the
    field. An open-shaped record that cannot be trusted is exactly the
    judgment-cannot-be-made case that C47-12's "undecidable = in_use" rule
    covers -- the caller must fail closed, never skip silently.

    Otherwise returns the resolved `launch_home` path string.

    `settled` collects `(path, launch_home)` for a record released only by
    its registry answers (attempts finished, or the historical inline shape):
    those answers can change after the scan read them, so the caller judges
    them again under the writer boundary before deleting what they name.
    """

    outcome = path.with_name(path.stem + ".outcome.json")
    _watch_discovery_path(inventory, path)
    _watch_discovery_path(inventory, outcome)
    if outcome.exists():
        return None
    try:
        if path.stat().st_size > _ROUTE_RECORD_MAX_BYTES:
            return _UNDECIDABLE
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return _UNDECIDABLE
    if not isinstance(raw, dict):
        return _UNDECIDABLE
    launch_home = (raw.get("launch_compatibility_tuple") or {}).get("launch_home")
    value = launch_home.get("path") if isinstance(launch_home, dict) else None
    if not isinstance(value, str) or not value:
        return _UNDECIDABLE
    # Checked only after the record parses and names a launch_home: an
    # undecidable record must stay undecidable, never be released by a
    # terminality answer derived from a body we could not trust.
    attempts_finished = _route_attempts_finished(
        path.stem, raw,
        registry_cache if registry_cache is not None else {},
        environ if environ is not None else os.environ,
        watched_paths,
        inventory,
    )
    if attempts_finished is True or (attempts_finished is None and _historical_inline_route_unused(
        path, path.stem, raw,
        registry_cache if registry_cache is not None else {},
        environ if environ is not None else os.environ,
        watched_paths,
        inventory,
        route_chain_cache,
    )):
        if settled is not None:
            settled.append((path, value))
        return None
    return value


# `capability-route.py` names every route record exactly `{route_id}.json`, and
# a route id is `"rt-" + route_hash[:16]` (16 lowercase hex).
_CANONICAL_ROUTE_NAME_RE = re.compile(r"^rt-[0-9a-f]{16}\.json$")


def _unrecognised_open_route_record(path: Path, listed_names: set[str] | None = None) -> bool:
    """Does this non-canonically-named file still look like an OPEN route record?

    The discriminator is content, not name: a real record carries `nodes` or a
    `launch_compatibility_tuple`; a sidecar (`.gate-release.json`, and whatever
    is invented next) carries neither. A closed record -- one with an
    `.outcome.json` sibling for its own stem, the same rule
    `_route_record_launch_home` applies -- is irrelevant either way.

    Unreadable, oversized or not-yet-JSON reads as "yes": we cannot prove it is
    safe to skip, and the cost of over-retaining is disk, while the cost of
    skipping a real record is deleting a release out from under it. The caller
    then keeps only the releases its bytes name, so a broken sidecar costs
    nothing more than what it spells.
    """

    outcome_name = path.stem + ".outcome.json"
    # A missing name in a completed directory listing may have appeared since
    # the listing; treating that route as open can only retain a release. When
    # the sibling was listed, still check its current existence before closing.
    if (
        (listed_names is None or outcome_name in listed_names)
        and path.with_name(outcome_name).exists()
    ):
        return False
    try:
        with path.open("rb") as handle:
            if os.fstat(handle.fileno()).st_size > _ROUTE_RECORD_MAX_BYTES:
                return True
            raw = handle.read(_ROUTE_RECORD_MAX_BYTES + 1)
        if len(raw) > _ROUTE_RECORD_MAX_BYTES:
            return True
        record = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return True
    if not isinstance(record, dict):
        return False
    return "nodes" in record or "launch_compatibility_tuple" in record


# An open route record that cannot be judged by its fields is searched for the
# releases it names; a record longer than this cannot be bounded and keeps all.
_ROUTE_RECORD_SCAN_MAX_BYTES = 16 * 1_048_576
# JSON escapes, undone before the search, so a release name whose dots are
# written as unicode escapes (backslash, `u002e`) or a path with escaped
# slashes is still found, also in a record that does not parse.
_JSON_ESCAPE_RE = re.compile(r"\\(?:u([0-9a-fA-F]{4})|(.))", re.S)


def _installed_release_names() -> dict[str, str] | None:
    """`{release directory name: path}` for every installed release, None if unlisted.

    No releases directory is an empty answer (there is nothing to delete); a
    listing that fails is not, since every record would then name nothing.
    """
    try:
        releases = data_root() / "releases"
        with os.scandir(releases) as stream:
            return {entry.name: os.path.abspath(entry.path) for entry in stream
                    if entry.is_dir(follow_symlinks=False)}
    except FileNotFoundError:
        return {}
    except (OSError, DistributionError):
        return None


def _uncertain_route_record_homes(
    path: Path, release_names: dict[str, str],
) -> tuple[list[str], str, bool]:
    """`(releases, unreadable_reason, complete)` an open record we cannot judge still holds.

    Such a record (an unexpected name, or a canonical one `_route_record_launch_home`
    calls undecidable) keeps exactly the installed releases it names anywhere in
    its text -- a launch-home path, a `release:<version>:` id, a bundle key all
    carry the release's directory name -- read whole up to
    `_ROUTE_RECORD_SCAN_MAX_BYTES`, as written and with its JSON escapes undone,
    and its parsed `launch_home`, however that is spelled. One that names none,
    like the old `nodes`-only shape (eight on this host on 2026-11-27, none
    naming a release), cannot need one particular release, so it keeps none.
    A name followed by another digit is a different release. Only bytes that
    cannot be read at all (or exceed the bound) leave the record's releases
    unknown; that is the one case left that keeps every release.

    `complete` says the bytes parse as JSON. One that does not is broken or
    still being written -- writers create the name first and fill it after
    (`artifact_lifecycle.admit_runtime_route`, `capability_route_base.write_once`)
    -- so the caller reads it again under the writer boundary.
    """

    try:
        with path.open("rb") as handle:
            data = handle.read(_ROUTE_RECORD_SCAN_MAX_BYTES + 1)
    except OSError:
        return [], f"route-record-unreadable:{path}", False
    if len(data) > _ROUTE_RECORD_SCAN_MAX_BYTES:
        return [], f"route-record-unreadable:{path}", False
    homes: set[str] = set()
    names = sorted(release_names, key=len, reverse=True)
    if names:
        pattern = re.compile(
            "(" + "|".join(re.escape(name) for name in names) + r")(?![0-9]|\.[0-9])"
        )
        text = data.decode("utf-8", "surrogateescape")
        unescaped = _JSON_ESCAPE_RE.sub(
            lambda match: chr(int(match.group(1), 16)) if match.group(1) else match.group(2),
            text,
        )
        for body in (text, unescaped):
            homes.update(release_names[match.group(1)] for match in pattern.finditer(body))
    complete = False
    try:
        record = json.loads(data.decode("utf-8"))
        complete = True
        # A parsed launch home counts however it is spelled (a link to a release).
        launch_home = (record.get("launch_compatibility_tuple") or {}).get("launch_home")
        if isinstance(launch_home, dict) and isinstance(launch_home.get("path"), str) \
                and launch_home["path"]:
            homes.add(launch_home["path"])
    except (UnicodeDecodeError, json.JSONDecodeError, AttributeError):
        pass
    return sorted(homes), "", complete


def _route_entry_homes(
    path: Path, canonical: bool, listed_names: set[str] | None,
    release_names: dict[str, str], registry_cache: dict, environ: dict,
    inventory: dict | None, route_chain_cache: dict, settled: list | None,
) -> tuple[list[tuple[str, str]], str, bool]:
    """`([(route_id, launch_home), ...], unreadable_reason, complete)` one route file holds.

    `complete` is False for bytes that are not yet a JSON document.
    """
    if not canonical:
        if not _unrecognised_open_route_record(path, listed_names=listed_names):
            return [], "", True
        homes, reason, complete = _uncertain_route_record_homes(path, release_names)
        return [(path.stem, home) for home in homes], reason, complete
    launch_home = _route_record_launch_home(
        path, registry_cache, environ,
        inventory["registries"] if inventory is not None else None,
        inventory, route_chain_cache, settled=settled,
    )
    if launch_home is None:
        return [], "", True
    if launch_home is _UNDECIDABLE:
        homes, reason, complete = _uncertain_route_record_homes(path, release_names)
        return [(path.stem, home) for home in homes], reason, complete
    return [(path.stem, launch_home)], "", True


def _open_route_launch_homes(
    environ: dict[str, str], *, inventory: dict | None = None,
    registry_cache: dict | None = None, watch_paths: Iterable[Path] = (),
    release_names: dict[str, str] | None = None,
) -> tuple[list[tuple[str, str]], str]:
    """`([(route_id, launch_home_path), ...], unreliable_reason)`.

    An empty `unreliable_reason` means the scan is trustworthy (possibly
    empty -- no open route found is not the same as a failed scan). A
    non-empty reason means the caller must treat every candidate release as
    in-use (판정 불가 = in_use) instead of trusting a partial or failed scan.
    An open record that cannot be judged by its fields -- an unexpected name,
    or an undecidable canonical record -- is not such a failure: it keeps the
    releases it names (`_uncertain_route_record_homes`), so its uncertainty
    stays with those releases. Only one whose bytes cannot be read fails the
    scan. `release_names` are the names a record can spell (the caller's own
    listing; one listed here when absent, and a listing that fails fails the
    scan). With an `inventory`, the scan also leaves `inventory["route_index"]`
    (what it listed, which routes only registry answers released, and which
    records were not yet JSON) for `_settle_route_evidence`.

    Only the canonical `<artifact_root>/.runtime/routes/*.json` directory is
    scanned per discovered artifact root -- the four legacy route locations
    (`capability-route.py`'s `classify_route_location()`) are compile-time
    write targets this reader does not need to trust, since D-2 already
    treats them as read-only historical drift, not the current write path.
    `route_id` is taken from the filename stem, not re-parsed from the JSON
    body -- `canonical_route_path()` names every route file exactly
    `{route_id}.json`, and the body has already been read once for
    `launch_home`; a second parse of the same bytes just to recover a value
    already encoded in the name would be pure waste.

    A discovered `artifact_root` that no longer exists, or whose
    `.runtime/routes` is missing or not a directory, is skipped, not an
    error -- a stale root name in stable state is not evidence of anything
    by itself (review requirement: explicit non-directory/absent handling).
    """

    if inventory is not None:
        inventory.clear()
        inventory.update({
            "files": set(), "directories": set(), "registries": set(),
            "start_files": {}, "start_directories": {},
        })
        for path in watch_paths:
            _watch_discovery_path(inventory, Path(path))
    sources_before = _discovery_sources_fingerprint(environ)
    roots, explicit_route_files, bindings_unreliable = _open_route_artifact_roots(
        environ, inventory
    )
    if bindings_unreliable:
        return [], bindings_unreliable
    if release_names is None:
        release_names = _installed_release_names()
        if release_names is None:
            return [], "route-discovery-unreliable:release-names"
    # What this scan listed, so `_settle_route_evidence` can bring it up to date
    # under a writer boundary by reading only what changed since.
    index: dict = {
        "roots": set(roots), "explicit": set(), "explicit_dirs": {}, "dirs": {},
        "settled": [], "release_names": release_names, "sources": sources_before,
        "unsettled": set(),
    }
    candidates: dict[str, tuple[Path, bool | None]] = {}
    unrecognised: list[tuple[Path, set[str]]] = []
    # Bounded set covers both discovery paths together (review 🟡4): an
    # unbounded explicit-route tail from `owner_route_file=`/bindings would
    # otherwise let the scan cap be walked around entirely by growing that
    # list instead of the directory glob.
    scanned = 0
    for root in roots:
        routes_dir = Path(root) / ".runtime" / "routes"
        _watch_discovery_path(inventory, routes_dir, directory=True)
        listed_at = _path_fingerprint(routes_dir)
        # Recorded even while absent: a route published there later is read
        # under the writer boundary once the directory appears.
        index["dirs"][routes_dir] = {"fingerprint": listed_at, "entries": {}}
        if not routes_dir.is_dir():
            continue
        try:
            with os.scandir(routes_dir) as stream:
                entries = [
                    (Path(entry.path), entry.is_file(), entry.inode())
                    for entry in stream if entry.name.endswith(".json")
                ]
        except OSError:
            return [], f"route-discovery-unreliable:{routes_dir}"
        names = {entry.name for entry, _is_file, _inode in entries}
        index["dirs"][routes_dir] = {
            "fingerprint": listed_at,
            "entries": {entry.name: inode for entry, _is_file, inode in entries},
        }
        for entry, is_file, _inode in entries:
            if not _CANONICAL_ROUTE_NAME_RE.fullmatch(entry.name):
                # Select route records by the name `canonical_route_path()`
                # actually writes, rather than skipping the sidecar shapes we
                # happen to know about. This used to exclude `.outcome.json`
                # only, so the later `.gate-release.json` sidecar was read as a
                # route record, came back undecidable, and made the whole scan
                # unreliable -- which marks EVERY release in use and disables
                # release pruning entirely. Measured 2026-09-06: 20 releases,
                # 606 MB, zero open attempts, all retained by one 354-byte
                # sidecar. A denylist of sidecars is a list that silently grows
                # stale.
                #
                # But a name this reader does not recognise must never be
                # skipped SILENTLY: skipping a real route record removes a
                # release's protection, and that is the one direction that
                # deletes data. So the name selects, and content adjudicates the
                # exceptions: anything that still looks like an open route
                # record under an unexpected name keeps every release it names
                # (`_uncertain_route_record_homes`). It no longer fails the
                # whole scan: on 2026-11-27 one such record in another project
                # kept all 221 releases. 79 legacy alias-basename records exist
                # on this machine from before the `rt-` generator; every one is
                # closed, so they cost nothing.
                if is_file:
                    unrecognised.append((entry, names))
                continue
            scanned += 1
            if scanned > _ROUTE_SCAN_MAX_FILES:
                return [], "route-discovery-unreliable:scan-cap"
            # Directory enumeration already supplies an absolute path. Avoid
            # resolving every route through NFS; an alias may be read twice,
            # but duplicates cannot remove a release-retention reference.
            candidates[os.path.abspath(entry)] = (entry, is_file)
            _watch_discovery_path(inventory, entry)
    for route_file in explicit_route_files:
        scanned += 1
        if scanned > _ROUTE_SCAN_MAX_FILES:
            return [], "route-discovery-unreliable:scan-cap"
        path = Path(route_file)
        candidates.setdefault(os.path.abspath(path), (path, None))
        index["explicit"].add(os.path.abspath(path))
        index["explicit_dirs"].setdefault(path.parent, _path_fingerprint(path.parent))
        _watch_discovery_path(inventory, path)
        _watch_discovery_path(inventory, path.parent, directory=True)

    results: list[tuple[str, str]] = []
    registry_cache = registry_cache if registry_cache is not None else {}
    route_chain_cache: dict = {}
    environ = environ or {}
    for path, scanned_file in candidates.values():
        if scanned_file is False or (scanned_file is None and not path.is_file()):
            continue
        homes, reason, complete = _route_entry_homes(
            path, True, None, release_names, registry_cache, environ, inventory,
            route_chain_cache, index["settled"],
        )
        if reason:
            return [], reason
        results.extend(homes)
        if not complete:
            index["unsettled"].add(Path(os.path.abspath(path)))
    for path, names in unrecognised:
        homes, reason, complete = _route_entry_homes(
            path, False, names, release_names, registry_cache, environ, inventory,
            route_chain_cache, None,
        )
        if reason:
            return [], reason
        results.extend(homes)
        if not complete:
            index["unsettled"].add(Path(os.path.abspath(path)))
    if inventory is not None:
        for collection in ("start_files", "start_directories"):
            if any(_path_fingerprint(path) != fingerprint
                   for path, fingerprint in inventory[collection].items()):
                inventory["unstable"] = True
        inventory["fingerprints"] = _snapshot_discovery_inputs(inventory, ())
        inventory["route_index"] = index
    return results, ""


def _path_fingerprint(path: Path) -> tuple | None:
    """Fingerprint both a path entry and its target for ephemeral refresh."""
    try:
        link_stat = path.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        return ("unreadable", exc.errno)
    link = (link_stat.st_dev, link_stat.st_ino, link_stat.st_mode,
            link_stat.st_size, link_stat.st_mtime_ns, link_stat.st_ctime_ns)
    try:
        target_stat = path.stat()
    except FileNotFoundError:
        return (link, None)
    except OSError as exc:
        return (link, "unreadable", exc.errno)
    target = (target_stat.st_dev, target_stat.st_ino, target_stat.st_mode,
              target_stat.st_size, target_stat.st_mtime_ns, target_stat.st_ctime_ns)
    return (link, target)


def _snapshot_discovery_inputs(inventory: dict, registry_paths: Iterable[Path]) -> dict:
    paths = set(inventory.get("files", ()))
    route_registries = set(inventory.get("registries", ()))
    admission_registries = {Path(path) for path in registry_paths}
    paths.update(route_registries)
    paths.update(admission_registries)
    directories = set(inventory.get("directories", ()))
    return {
        "files": {Path(path): _path_fingerprint(Path(path)) for path in paths},
        "route_registries": {
            Path(path): _path_fingerprint(Path(path)) for path in route_registries
        },
        "admission_registries": {
            Path(path): _path_fingerprint(Path(path)) for path in admission_registries
        },
        "directories": {
            Path(path): _path_fingerprint(Path(path)) for path in directories
        },
        "unstable": bool(inventory.get("unstable")),
    }


def _discovery_inputs_changed(snapshot: dict) -> bool:
    return bool(snapshot.get("unstable")) or any(
        _path_fingerprint(path) != fingerprint
        for collection in (snapshot.get("files", {}), snapshot.get("directories", {}))
        for path, fingerprint in collection.items()
    )


def _discovery_generation_changed(snapshot: dict) -> bool:
    """Check cheap publication generations between full global discoveries.

    A complete route record is immutable; outcomes and owner bindings publish
    by atomic rename. Their containing directory generations detect creation,
    replacement, and removal without statting every route file under each
    admission hold. Registry files are checked individually because accepted
    writers may append in place while holding their existing jobs lock (the
    attestation writer appends without one). `records` are the files
    `_settle_route_evidence` read under the boundary -- a record a writer had
    created but not yet filled among them -- each with the fingerprint taken
    just before its read, so a change during or after that read is seen here.
    """
    if snapshot.get("unstable"):
        return True
    return any(
        _path_fingerprint(path) != fingerprint
        for collection in (
            snapshot.get("directories", {}),
            snapshot.get("route_registries", {}),
            snapshot.get("admission_registries", {}),
            snapshot.get("records", {}),
        )
        for path, fingerprint in collection.items()
    )


def _discovery_sources_fingerprint(environ: dict[str, str]) -> tuple | None:
    """Fingerprints of the stable registry and bindings directory discovery reads."""
    try:
        state = stable_state_root(environ)
    except DistributionError:
        return None
    return (_path_fingerprint(state / "jobs.log"),
            _path_fingerprint(state / "owner-route-bindings"))


def _settle_route_evidence(
    evidence: dict, candidate: Path, environ: dict[str, str],
    legacy_registry_paths: Iterable[Path],
) -> str:
    """Bring one global observation up to date for `candidate`, under its writer boundary.

    The global route scan runs outside admission locks and takes seconds on NFS,
    while workers append to the registries every few seconds. Comparing the
    scan with the present and refusing on any difference kept every release on
    a busy host: 128 updates ended `route-discovery-unstable` (2026-11-27,
    221 releases, 23 GB). Instead what can have changed since the scan is read
    again here:

    - the stable, legacy and attestation registry snapshots;
    - a routes directory whose generation moved is listed again, and its new or
      replaced entries, and records whose outcome disappeared, are read;
    - artifact roots and route files discovery names now but did not name
      during the scan are read;
    - a record that was not yet a JSON document when last read is read again:
      writers create the name first and fill it after, so the same file can
      name a release later without its directory changing;
    - a route the scan found settled (every attempt terminal, or the historical
      inline shape) that names this candidate is judged again.

    One rule keeps every step honest: each input is read together with the
    fingerprint taken just before the read, and what this update read --
    routes, listings, fingerprints -- is kept only when all of its reads
    succeeded. A failed read leaves the observation as it was, so the next
    candidate reads the same input again instead of trusting an advanced
    fingerprint with nothing behind it. The final generation check before
    removal compares the pre-read fingerprints (`_discovery_generation_changed`),
    so an input that changes during or after its read -- an attestation
    reference appended without the jobs lock, a record filled after it was read,
    a registry under a `.dispatch` created after the boundary was taken --
    refuses the removal and the next attempt reads it again.

    A record first read here is never released by its registry answers in this
    update: its registry may sit outside the boundary taken before it was
    known. Each step can only add protection, never remove it, so an
    observation reused across candidates stays a superset of every one taken
    since the scan started. Returns "" or why this candidate cannot be judged now.
    """

    inventory = evidence["inventory"]
    index = inventory["route_index"]
    inputs = evidence["inputs"]
    routes, unreliable = evidence["route_snapshot"]
    if unreliable:
        return unreliable
    registries_before = {
        collection: {Path(path): _path_fingerprint(Path(path))
                     for path in inputs.get(collection, {})}
        for collection in ("route_registries", "admission_registries")
    }
    directories_now = {
        Path(path): _path_fingerprint(Path(path)) for path in inputs.get("directories", {})
    }
    try:
        stable_snapshot = _stable_registry_snapshot(environ)
        registry_snapshot = _release_registry_snapshot(legacy_registry_paths)
        attestation_snapshot = _attestation_refs_snapshot(environ)
    except (OSError, DistributionError) as exc:
        return f"dispatch-writer-boundary-unavailable:{exc}"
    results = list(routes)
    registry_cache: dict = {}
    route_chain_cache: dict = {}
    release_names = index["release_names"]
    # Every file read below, with its fingerprint from just before the read.
    read: dict = {"files": set(), "directories": set(), "registries": set(),
                  "start_files": {}, "start_directories": {}}
    staged = {
        "roots": set(index["roots"]), "explicit": set(index["explicit"]),
        "explicit_dirs": dict(index["explicit_dirs"]),
        "dirs": {path: dict(listing) for path, listing in index["dirs"].items()},
        "unsettled": set(index["unsettled"]), "sources": index["sources"],
    }
    seen: set[Path] = set()

    def read_record(path: Path, canonical: bool, listed: set[str] | None) -> str:
        path = Path(os.path.abspath(path))
        seen.add(path)
        _watch_discovery_path(read, path)
        settled_now: list = []
        homes, reason, complete = _route_entry_homes(
            path, canonical, listed, release_names, registry_cache, environ, read,
            route_chain_cache, settled_now,
        )
        if reason:
            return reason
        results.extend(homes)
        results.extend((Path(item).stem, home) for item, home in settled_now)
        if complete:
            staged["unsettled"].discard(path)
        else:
            staged["unsettled"].add(path)
        return ""

    sources_now = _discovery_sources_fingerprint(environ)
    if sources_now is None or sources_now != staged["sources"]:
        roots, explicit_route_files, reason = _open_route_artifact_roots(environ, None)
        if reason:
            return reason
        staged["sources"] = sources_now
    else:
        roots, explicit_route_files = staged["roots"], []
    for root in sorted(set(roots) - staged["roots"]):
        staged["roots"].add(root)
        routes_dir = Path(root) / ".runtime" / "routes"
        staged["dirs"].setdefault(routes_dir, {"fingerprint": False, "entries": {}})
    for routes_dir, listing in list(staged["dirs"].items()):
        if routes_dir not in directories_now:
            directories_now[routes_dir] = _path_fingerprint(routes_dir)
        now = directories_now[routes_dir]
        if now == listing["fingerprint"]:
            continue
        if not routes_dir.is_dir():
            staged["dirs"][routes_dir] = {"fingerprint": now, "entries": {}}
            continue
        try:
            with os.scandir(routes_dir) as stream:
                entries = {entry.name: (entry.inode(), entry.is_file())
                           for entry in stream if entry.name.endswith(".json")}
        except OSError:
            return f"route-discovery-unreliable:{routes_dir}"
        before = listing["entries"]
        reopened = {
            name[:-len(".outcome.json")] + ".json"
            for name in set(before) - set(entries) if name.endswith(".outcome.json")
        }
        changed = {name for name, (inode, _is_file) in entries.items()
                   if before.get(name) != inode}
        for name in sorted(changed | (reopened & set(entries))):
            if not entries[name][1]:
                continue
            reason = read_record(routes_dir / name,
                                 bool(_CANONICAL_ROUTE_NAME_RE.fullmatch(name)), set(entries))
            if reason:
                return reason
        staged["dirs"][routes_dir] = {
            "fingerprint": now,
            "entries": {name: inode for name, (inode, _is_file) in entries.items()},
        }
    for route_file in explicit_route_files:
        path = Path(os.path.abspath(route_file))
        if str(path) in staged["explicit"] or path.parent in staged["dirs"]:
            continue
        staged["explicit"].add(str(path))
        staged["explicit_dirs"].setdefault(path.parent, _path_fingerprint(path.parent))
        if path.is_file():
            reason = read_record(path, True, None)
            if reason:
                return reason
    for parent, before in list(staged["explicit_dirs"].items()):
        # A route file outside every listed directory, replaced since it was read.
        now = _path_fingerprint(parent)
        if parent in staged["dirs"] or now == before:
            continue
        staged["explicit_dirs"][parent] = now
        for name in sorted(staged["explicit"]):
            path = Path(name)
            if path.parent == parent and path.is_file():
                reason = read_record(path, True, None)
                if reason:
                    return reason
    for path in sorted(staged["unsettled"] - seen):
        if not path.is_file():
            staged["unsettled"].discard(path)
            continue
        reason = read_record(path, bool(_CANONICAL_ROUTE_NAME_RE.fullmatch(path.name)), None)
        if reason:
            return reason

    candidate_real = os.path.realpath(candidate)
    for path, home in index["settled"]:
        try:
            if os.path.commonpath((candidate_real, os.path.realpath(home))) != candidate_real:
                continue
        except (OSError, ValueError):
            results.append((Path(path).stem, home))
            continue
        if _route_record_launch_home(Path(path), registry_cache, environ, read["registries"],
                                     read, route_chain_cache) is not None:
            results.append((Path(path).stem, home))

    index.update(staged)
    inputs["directories"] = directories_now
    inputs.update(registries_before)
    inputs["records"] = {**read["start_files"], **read["start_directories"]}
    inputs["unstable"] = False
    evidence["route_snapshot"] = (results, "")
    evidence["stable_snapshot"] = stable_snapshot
    evidence["registry_snapshot"] = registry_snapshot
    evidence["attestation_snapshot"] = attestation_snapshot
    return ""


def _interpreted_script(arguments: list[str]) -> str | None:
    """The script path a python or POSIX shell process was started on, or None.

    None means unknown: no script, code given with `-c` or `-m` (alone or
    inside a combined short flag such as `-Ic<code>` or `-Bm mod`), or an
    interpreter this parser does not know. An unknown script never counts as
    a code root, so such a process keeps its release family.
    """
    if not arguments or not re.fullmatch(r"python[0-9.]*|(ba|da)?sh",
                                         os.path.basename(arguments[0])):
        return None
    for value in arguments[1:]:
        if value.startswith("-") and not value.startswith("--") and (
                "c" in value[1:] or "m" in value[1:]):
            return None
        if not value.startswith("-"):
            return value
    return None


# A process must start this long after the release pointer last moved before
# its start time, rather than the pointer's history, names what it can load.
_POINTER_ROTATION_MARGIN_SECONDS = 60.0


def _process_started_at(entry: Path) -> float | None:
    """Wall-clock start of one /proc entry, or None when it cannot be read."""
    try:
        fields = (entry / "stat").read_text(encoding="ascii").rsplit(") ", 1)[1].split()
        with open("/proc/stat", encoding="ascii") as handle:
            boot = next(int(line.split()[1]) for line in handle if line.startswith("btime "))
        return boot + int(fields[19]) / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError, StopIteration):
        return None


# The pointer's previous move, kept by this update before it moves `current`
# and the runtimes' projected links: {pointer path: (previous move time, previous target)}.
_PRIOR_POINTER_MOVES: dict[str, tuple[float, str]] = {}


def _pointer_moved_at(pointer: Path) -> float:
    """When a link last moved: the later of its mtime and ctime.

    `os.replace` always sets the moved link's ctime, while the mtime of a link
    made earlier and moved later -- or one touched with `utime` -- can lie in
    the past (review 2026-11-27).
    """
    info = os.lstat(pointer)
    return max(info.st_mtime, info.st_ctime)


def _remember_prior_pointer_move(pointer: Path) -> None:
    """Keep when a moving link last moved and where to, before this update moves it."""
    try:
        if os.path.islink(pointer):
            _PRIOR_POINTER_MOVES[str(pointer)] = (_pointer_moved_at(pointer),
                                                  os.path.realpath(pointer))
    except OSError:
        pass


def _names_linked_bundle(target: Path) -> bool:
    """Whether a link's text leads into a `<runtime home>/.harness/bundles/<key>/source`."""
    parts = target.parts
    return any(parts[index:index + 2] == (".harness", "bundles") and parts[index + 3] == "source"
               for index in range(len(parts) - 3))


def _remember_prior_projection_moves(home: Path) -> None:
    """Remember every link of a runtime home that activation moves, not only `hearting`.

    Hook files, `tools`, `utilities` and `statusline.sh` are links of their own. On a
    busy machine one of those hooks is running in most updates, and a single process
    behind a link without its previous move kept every superseded release (measured
    2026-12-25: about nine new hook processes a second; five updates kept 11 releases
    this way). The links a process is started through lie in the home and in its
    direct folders.
    """
    try:
        folders = [home, *(Path(entry.path) for entry in os.scandir(home)
                           if entry.is_dir(follow_symlinks=False))]
    except OSError:
        return
    for folder in folders:
        try:
            links = [entry.path for entry in os.scandir(folder) if entry.is_symlink()]
        except OSError:
            continue
        for link in links:
            with contextlib.suppress(OSError):
                if _names_linked_bundle(folder / os.readlink(link)):
                    _remember_prior_pointer_move(Path(link))


def _projection_pointer(value: str, family: str) -> Path | None:
    """The moving link a projected argument goes through, or None.

    Two kinds of link move when an update installs a release: the family's own
    `current`, and every link a runtime activation points into one of its
    linked bundles (`<runtime home>/.harness/bundles/<key>/source`, itself a
    fixed link to one release) -- the runtime's `hearting` projection and the
    hooks projected through a bundle. The walk expands each link's text as
    `realpath` does, so a launcher that goes through `current` is found too.
    A path that reaches the family through any other link names a release
    without saying when: None.
    """
    family_dir = family.rstrip("/")
    family_parent = os.path.dirname(family_dir)
    if not os.path.isabs(value):
        return None
    pending = list(Path(value).parts[1:])
    location = Path("/")
    hops = 0
    while pending:
        location = location / pending.pop(0)
        try:
            if not stat.S_ISLNK(os.lstat(location).st_mode):
                continue
            raw = os.readlink(location)
        except OSError:
            return None
        hops += 1
        if hops > 40:
            return None
        if location.name == "current" and os.path.realpath(location.parent) == family_parent:
            return location
        hop = Path(os.path.join(location.parent, raw))
        if _names_linked_bundle(hop):
            return location
        if ".." in Path(raw).parts:
            try:
                hop = Path(os.path.realpath(location))
            except OSError:
                return None
        pending = list(hop.parts[1:]) + pending
        location = Path("/")
    return None


def _release_root_of(target: str, family: str) -> str:
    """The release a resolved link leads into: a hook's own link names a file inside it."""
    return family + target[len(family):].split("/", 1)[0] if target.startswith(family) else target


def _projection_targets(started: float | None, projections: list[str],
                        family: str) -> set[str] | None:
    """The releases a process started through a moving link can lean on, or None.

    A process that holds its code root open -- `dispatch_contract._CODE_ROOT_FD`
    for dispatch and its hooks, and the same descriptor in the session shell's
    `entry.py` and `host.cjs` and the steward rewake hook -- is placed exactly
    by `_release_held_by_live_process` before this is asked. Without one, only
    the link's own move times place it (`_pointer_moved_at`): a process that
    started after the link last moved leans on its present target; one that
    started after the move before that, which this update remembered before
    moving the link, on that previous target or the present one. Anything older
    is None, the whole family.

    An older start cannot be placed by the activation history: re-activating a
    release reuses its linked bundle and leaves no trace, and each runtime moves
    its own link. Placing it that way lost a release an open shell window
    remembered three ways (review 2026-11-27): another harness's history, a link
    moved back to an old release and forward again, and a move time in the past.
    So a window older than its link's last move keeps the family until it is
    started again, and then holds its own release through its descriptor.
    """
    if not projections or started is None:
        return None
    margin = _POINTER_ROTATION_MARGIN_SECONDS
    targets: set[str] = set()
    for value in projections:
        pointer = _projection_pointer(value, family)
        if pointer is None:
            return None
        try:
            moved = _pointer_moved_at(pointer)
            target = _release_root_of(os.path.realpath(pointer), family)
        except OSError:
            return None
        prior = _PRIOR_POINTER_MOVES.get(str(pointer))
        if started >= moved + margin:
            targets.add(target)
        elif prior is not None and prior[0] <= moved and started >= prior[0] + margin:
            targets.update({target, _release_root_of(prior[1], family)})
        else:
            return None
    return targets


# Tools outside the harness that name one release on purpose, read only:
# {tool: (config path under the config home, key holding a release path)}.
_EXTERNAL_RELEASE_PINS = {
    # Cairn's sync pins its Hearting code by design (Cairn RUNBOOK).
    "cairn-sync": (("cairn-sync", "config.json"), "hearting_home"),
}


def _release_external_pin(candidate: Path) -> str:
    """The external tool whose own config names this release, or "".

    A missing, unreadable or malformed config is no pin; the file is never written.
    """
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    real = os.path.realpath(candidate)
    for tool, (parts, key) in _EXTERNAL_RELEASE_PINS.items():
        try:
            value = json.loads(config_home.joinpath(*parts).read_text(encoding="utf-8")).get(key)
        except (OSError, ValueError, AttributeError):
            continue
        if not isinstance(value, str) or not os.path.isabs(value):
            continue
        named = os.path.realpath(value)
        if named == real or named.startswith(real.rstrip("/") + "/"):
            return f"external-pin:{tool}"
    return ""


def _named_descriptors(arguments: list[str], pid: str) -> list[str]:
    """Descriptor numbers a process names as `/proc/self/fd/N` (or its own pid's)."""
    numbers = []
    for value in arguments:
        match = re.match(r"/proc/(?:self|thread-self|([0-9]+))/fd/([0-9]+)(?:/|$)", value)
        if match and match.group(1) in (None, pid):
            numbers.append(match.group(2))
    return numbers


class _ProcEntry:
    """One Linux `/proc` entry, read exactly as the release scan always read it."""

    def __init__(self, entry: Path) -> None:
        self.entry, self.pid = entry, entry.name

    def owner(self) -> int | None:
        try:
            return self.entry.stat().st_uid
        except OSError:
            return None

    def words(self, name: str) -> str | None:
        """`environ` or `cmdline` as NUL-separated text; None when unread."""
        try:
            return (self.entry / name).read_text(encoding="utf-8", errors="replace")
        except (OSError, UnicodeDecodeError):
            return None

    def paths(self) -> list[tuple[str, int | None]]:
        """`(path, descriptor)` for cwd, exe and each descriptor read; cwd and exe have none."""
        links = [self.entry / "cwd", self.entry / "exe"]
        try:
            links.extend((self.entry / "fd").iterdir())
        except OSError:
            pass
        found = []
        for link in links:
            try:
                value = os.readlink(link)
            except OSError:
                continue
            found.append((value, int(link.name) if link.parent == self.entry / "fd" else None))
        return found

    def identity(self, descriptor: int) -> tuple[int, int] | None:
        try:
            info = (self.entry / "fd" / str(descriptor)).stat()
        except OSError:
            return None
        return info.st_dev, info.st_ino

    def is_directory(self, descriptor: int) -> bool:
        return os.path.isdir(self.entry / "fd" / str(descriptor))

    def named_descriptors(self, arguments: list[str]) -> list[str]:
        return _named_descriptors(arguments, self.pid)

    def descriptor(self, number: str) -> str:
        return os.readlink(self.entry / "fd" / number)

    def alive(self) -> bool:
        return self.entry.exists()

    def started_at(self) -> float | None:
        return _process_started_at(self.entry)


class _LibprocProcess:
    """One macOS process, read through `utilities/process_row.py` (libproc, sysctl).

    The same kinds of facts as `_ProcEntry`: environment, argv, cwd, executable,
    open files. One differs: macOS withholds the environment of its platform
    binaries (`/bin/zsh`, `/bin/sh`, `/bin/bash`, `/bin/sleep`, `ssh`) and of some
    app helpers -- `KERN_PROCARGS2` ends after argv, so `environ()` reads an empty
    list (402 of 454 own processes on a Mac, 12-10). Such a process is judged by
    argv, cwd, executable and open files alone, and is not counted as unreadable.
    """

    def __init__(self, reader, pid: int) -> None:
        self.reader, self.number, self.pid = reader, pid, str(pid)
        self.directories: set[int] = set()

    def owner(self) -> int | None:
        # Another user's process reads as nothing (pid 1 too), like a gone one.
        row = self.reader.row(self.number)
        return None if row is None else row["uid"]

    def words(self, name: str) -> str | None:
        read = self.reader.environ if name == "environ" else self.reader.argv
        words = read(self.number)
        return None if words is None else b"\0".join(words).decode("utf-8", "replace")

    def paths(self) -> list[tuple[str, int | None]] | None:
        """As `_ProcEntry.paths`; None when the reads have not answered in time.

        libproc fills a stat of the cwd and of each open file (`vn_stat`), so a
        process working on a network mount that stopped answering stalls here.
        """
        answered, found = _answered(("paths", self.number), self._paths)
        return found if answered else None

    def _paths(self) -> list[tuple[str, int | None]]:
        found = [(_darwin_path(value), None)
                 for value in (self.reader.cwd(self.number), self.reader.executable(self.number))
                 if value]
        files = self.reader.open_files(self.number) or []
        self.directories = {descriptor for descriptor, _path, is_dir in files if is_dir}
        return found + [(_darwin_path(path), descriptor) for descriptor, path, _is_dir in files]

    def identity(self, descriptor: int) -> tuple[int, int] | None:
        # Asked only of this process's own descriptors.
        try:
            info = os.fstat(descriptor)
        except OSError:
            return None
        return info.st_dev, info.st_ino

    def is_directory(self, descriptor: int) -> bool:
        return descriptor in self.directories

    def named_descriptors(self, arguments: list[str]) -> list[str]:
        # `/proc/self/fd/N` names nothing on macOS: there is no `/proc`.
        return []

    def started_at(self) -> float | None:
        row = self.reader.row(self.number)
        return None if row is None else float(row["start"])  # whole seconds since the epoch


def _darwin_path(value: str) -> str:
    """A path macOS may name through the data volume, as the same path from `/`."""
    data = "/System/Volumes/Data/"
    return value[len(data) - 1:] if value.startswith(data) else value


# A Mac's network mount stops answering while its tunnel is down (12-10: 4 of
# 453 own processes had an argv path on nfs or autofs). Pruning runs inside the
# update's distribution lock and the dispatch admission locks, and the
# scheduled job has no time bound: one such path held every lock until it
# answered, asked again for each release (measured: 8 s per ask, 24 s for three).
# The same holds for libproc's cwd and open-file reads and for following a
# projected argv path to its pointer (review 2026-12-11).
_PATH_ANSWER_SECONDS = 5.0
_UNANSWERED_PATHS: set = set()  # what did not answer: ("path", p), ("paths", pid), ("pointer", ps)
_PATH_WORKER: list = []  # the requests queue of the thread answering now


def _answered(key: tuple, call) -> tuple[bool, object]:
    """`(True, call())`; on macOS `(False, None)` when it has not answered in time.

    The call runs on one daemon thread. A key that did not answer is not asked
    again in this process; the thread left waiting on it stays behind, and the
    next call gets a thread of its own. Linux calls directly, as before.
    """
    if sys.platform != "darwin":
        return True, call()
    if key in _UNANSWERED_PATHS:
        return False, None
    if not _PATH_WORKER:
        requests = queue.SimpleQueue()

        def serve() -> None:
            while True:
                asked, answer, done = requests.get()
                try:
                    answer.append((True, asked()))
                except Exception as exc:  # noqa: BLE001 - raised again by the asker
                    answer.append((False, exc))
                done.set()

        threading.Thread(target=serve, name="release-path-resolver", daemon=True).start()
        _PATH_WORKER.append(requests)
    answer, done = [], threading.Event()
    _PATH_WORKER[0].put((call, answer, done))
    if not done.wait(_PATH_ANSWER_SECONDS):
        _UNANSWERED_PATHS.add(key)
        _PATH_WORKER.clear()
        return False, None
    succeeded, value = answer[0]
    if not succeeded:
        raise value
    return True, value


def _resolved(value: str) -> str | None:
    """`os.path.realpath(value)`; on macOS None when it has not answered in time."""
    answered, resolved = _answered(("path", value), lambda: os.path.realpath(value))
    return resolved if answered else None


@functools.cache
def _process_row_module():
    """`utilities/process_row.py` of the release this file runs from, or None.

    The standalone copy in install.sh runs outside any release and has none.
    """
    here = Path(__file__).resolve()
    if here.parent.name != "install" or here.parent.parent.name != "tools":
        return None
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "_hearting_process_row", here.parents[2] / "utilities" / "process_row.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    except Exception:
        return None


def _live_processes() -> list | None:
    """Every process the release scan reads, or None when the list cannot be read.

    Linux reads `/proc`. macOS has none; `utilities/process_row.py` reads the
    same facts through libproc and sysctl, and without it the list is unreadable.
    """
    if sys.platform == "darwin":
        reader = _process_row_module()
        pids = None if reader is None else reader.pids()
        return None if pids is None else [_LibprocProcess(reader, pid) for pid in pids]
    try:
        return [_ProcEntry(entry) for entry in Path("/proc").iterdir() if entry.name.isdigit()]
    except OSError:
        return None


def _release_held_by_live_process(candidate: Path) -> tuple[bool, str]:
    """Is any live process running out of this release right now?

    The fifth reference source, and the only one that sees an *unregistered
    interactive* session. Measured 2026-09-06: three managed codex sessions had
    `AGENT_HOME=<releases/v2.110.1>` and had been alive for two days, while
    `jobs.log` held only two `done` rows for that release and no activation
    named it. Every existing source -- registry, stable registry, route records,
    activation -- looked straight past them, so restoring release pruning would
    have deleted the tree those processes resolve `adapters/.../preflight.sh`
    from at request time. The bug this fix repairs had been accidentally
    shielding them since 2026-09-04.

    Reads environment, argv, cwd and open files. Python's shared dispatch code
    holds its resolved code root open: argv may name a rotating projection,
    while that descriptor still names the original import tree. Older projected
    processes without a descriptor retain the install's release family until
    they exit; resolving their argv now cannot recover their original sys.path.
    A python or POSIX shell process whose script is a real path inside one
    release is taken to run from that release, the same single-root
    assumption the descriptor makes; its other argv projections are data.
    Contract: a harness script or service resolves its own code from
    `Path(__file__).resolve()` or `AGENT_HOME`, never from a projection path
    it receives as an argument; the assumption relies on that contract.
    A process list that cannot be
    enumerated returns in-use: undecidable is in use, like every other source
    here. A pid that disappears mid-scan is skipped -- that one is decidable
    (it is gone). Linux reads `/proc`; macOS reads the same facts through
    libproc (`_live_processes`), and the verdict below is the same for both.
    Known macOS limit, stated rather than hidden: most processes there (shells,
    `sleep`, `ssh`) show no environment, so a release named only in such a
    process's environment is not seen. On Linux (12-10) 1 of 55 holds came from
    the environment alone, an opencode process -- a kind macOS does read. Also
    macOS only: a path read that does not answer (`_answered`: an argv path, the
    cwd and open files libproc stats, a projected path's pointer) keeps the
    release instead of holding the update and its locks until it does.
    """

    real = os.path.realpath(candidate)
    prefix = real.rstrip("/") + "/"
    processes = _live_processes()
    if processes is None:
        return True, "proc-unreadable"
    uid = os.getuid()
    opaque = 0
    owned_fds = _registry_lock_owned_fds()
    for process in processes:
        if process.owner() != uid:
            # Noise reduction, not a correctness gate: another user's
            # process cannot be running out of this user's
            # `~/.local/share` release tree, and skipping them keeps the
            # opaque-process count below from naming hundreds of foreign
            # pids. Because unreadable processes are skipped rather than
            # treated as undecidable, removing this filter changes no
            # verdict -- so no test claims otherwise. A process gone
            # before it was read (no owner) is skipped too.
            continue
        readable = False
        arguments = []
        for name, separator in (("environ", "\0"), ("cmdline", "\0")):
            blob = process.words(name)
            if blob is None:
                continue
            readable = True
            for field in blob.split(separator):
                if not field:
                    continue
                value = field.split("=", 1)[1] if name == "environ" and "=" in field else field
                if value == real or value.startswith(prefix):
                    return True, f"live-process:{process.pid}"
                if name == "cmdline":
                    arguments.append(value)
        release_reference = False
        family = str(candidate.parent.resolve()).rstrip("/") + "/"
        # Assumption: a process whose python or shell script is a real path
        # inside release R loads its code from R (python puts the script's
        # directory first on sys.path; the shell reads the script from R).
        # That makes R its code root, the fact the descriptor below records
        # once dispatch_contract is imported. A script that instead loads code
        # through a projection it receives (for example importing a module
        # from a `<data>/current` argument) breaks this assumption and is not
        # detected here; see the contract in the docstring. A projected or
        # unknown script still leaves the release unknown and keeps the family.
        # The obligation runner an update starts carries
        # `--service-current <data>/current` and runs out of the new release;
        # before it opens its descriptor it must not hold the release it
        # superseded.
        script = _interpreted_script(arguments)
        if (script and script.startswith(family)
                and _resolved(script) == script):
            release_reference = True
        paths = process.paths()
        if paths is None:
            return True, f"live-process:{process.pid}:path-unanswered"
        for value, descriptor in paths:
            readable = True
            if process.pid == str(os.getpid()) and descriptor is not None:
                exact = owned_fds.get(descriptor)
                if exact is not None and process.identity(descriptor) == exact:
                    # Exclude only this thread's exact boundary-owned fd in
                    # this process. A second open of the same lock inode has
                    # another descriptor number and remains genuine use.
                    continue
            if value == real or value.startswith(prefix):
                return True, f"live-process:{process.pid}"
            if (descriptor is not None and Path(value).parent == candidate.parent.resolve()
                    and process.is_directory(descriptor)):
                release_reference = True
        # A descriptor the process names in its own arguments (dispatch passes
        # `--worktree /proc/self/fd/5`) is one it means to use. Read it again
        # here: if it cannot be read while the process still lives, it keeps
        # the release; only a process that is gone, or a closed descriptor,
        # leaves it (review 2026-11-27: one PermissionError dropped the hold).
        for number in process.named_descriptors(arguments):
            try:
                value = process.descriptor(number)
            except FileNotFoundError:
                continue
            except OSError:
                if process.alive():
                    return True, f"live-process:{process.pid}:descriptor-unreadable"
                continue
            if value == real or value.startswith(prefix):
                return True, f"live-process:{process.pid}"
        if not release_reference and candidate.parent.name == "releases":
            # Only actual absolute argv paths, never arbitrary command text.
            # A `/proc/self/...` argument (dispatch passes `--worktree
            # /proc/self/fd/5`) resolves against THIS scanner: under the writer
            # boundary its descriptors include lock files inside releases, so
            # it read as a projection into the family. The process's own
            # descriptors are read directly above.
            projections = []
            for value in arguments:
                if not value.startswith("/") or value.startswith("/proc/"):
                    continue
                resolved = _resolved(value)
                if resolved is None:
                    # It may lead anywhere, this release included.
                    return True, f"live-process:{process.pid}:path-unanswered"
                if resolved != value and resolved.startswith(family):
                    projections.append(value)
            if projections:
                started = process.started_at()
                answered, targets = _answered(
                    ("pointer", tuple(projections)),
                    lambda: _projection_targets(started, projections, family))
                if not answered:
                    return True, f"live-process:{process.pid}:path-unanswered"
                if targets is None or real in targets:
                    return True, f"live-process:{process.pid}:unsealed-projection"
            # Started through `current` after a known move: it holds only the
            # targets that pointer has named since, not this candidate.
        if not readable:
            opaque += 1
    if opaque:
        # Honest limit, stated rather than hidden: a handful of our own
        # processes (`(sd-pam)` and friends) deny `/proc` reads entirely, and
        # they are never harness processes. Failing closed on them would mark
        # every release in use -- the exact bug this change repairs -- so they
        # are skipped, and the count is printed so the skip is not silent.
        print(
            f"harness release: {opaque} own process(es) could not be inspected while "
            f"checking {candidate}; they were not treated as holding it",
            file=sys.stderr,
        )
    return False, ""


def _release_in_use(
    candidate: Path,
    stable_snapshot: list[dict],
    route_snapshot: tuple[list[tuple[str, str]], str] | None = None,
    registry_snapshot: list[dict] | None = None,
    attestation_snapshot: list[tuple[str, str]] | None = None,
) -> tuple[bool, str]:
    """Return (in_use, reason). Undecidable evidence returns (True, ...).

    `stable_snapshot` is `_stable_registry_snapshot()`'s pre-parsed result --
    the stable per-user registry's `launch_home`-bearing open rows. Release-
    local references are read from every installed legacy registry by
    `_release_reference_registries()`, so a pinned jobs path remains visible
    even when its row's `launch_home` names another release. A stable-registry
    open row with no `launch_home` is not candidate-local authority on its own.

    `route_snapshot` is `_open_route_launch_homes()`'s pre-parsed result
    (SD-115 axis 4 (b)) -- the fourth reference source, evaluated last and
    purely additive. It is the only source that names a release by its
    *compile-time-resolved* `launch_home`, so it is the one that still
    protects a release after `sealed_launch_home()` seals a mutable pointer
    (SD-115 axis 4 (a)) that a plain judgment-time `realpath()` on the
    registry row would otherwise re-resolve to whatever is current now.
    `route_snapshot=None` keeps the existing direct-call/test surface
    working unchanged. Production pruning takes a fresh route snapshot after
    acquiring the writer boundary; the earlier snapshot in `_cleanup_releases`
    is used only by the bounded orphan-cache pass.

    `attestation_snapshot` is `_attestation_refs_snapshot()`'s pre-parsed
    `(attestation, input)` pairs: a release named by an input whose attestation
    file still exists is bound for as long as that file exists. A reference
    whose attestation is gone is ignored (the person chose not to revive old
    seals); any other stat failure keeps the release. `None` keeps the direct
    call surface unchanged.
    """

    try:
        candidate_real = os.path.realpath(candidate)
    except OSError:
        candidate_real = str(candidate)

    references = (registry_snapshot if registry_snapshot is not None
                  else _release_registry_snapshot(
                      _release_reference_registries(candidate)
                  ))
    for reference in references:
        registry = reference["registry"]
        is_live_registry = registry.parent.parent != candidate
        if reference.get("error"):
            return True, f"{reference['error']}:{registry}"
        for row in reference.get("rows", []):
            fields = row["fields"]
            if fields[1] != "open":
                continue
            launch_home = row["launch_home"]
            pipe = fields[5]
            if launch_home is not None:
                try:
                    home_real = os.path.realpath(launch_home)
                    common = os.path.commonpath((candidate_real, home_real))
                except (OSError, ValueError):
                    continue
                if common == candidate_real:
                    attempt_id = None
                    for item in pipe.split(","):
                        if item.startswith("attempt_id="):
                            attempt_id = item[len("attempt_id="):]
                            break
                    identifier = attempt_id or fields[4]
                    return True, f"open-attempt:{identifier}"
                continue
            if not is_live_registry:
                return True, "legacy-open-row-in-release-registry"

    for entry in stable_snapshot:
        launch_home = entry["launch_home"]
        if launch_home is None:
            continue
        try:
            home_real = os.path.realpath(launch_home)
            common = os.path.commonpath((candidate_real, home_real))
        except (OSError, ValueError):
            continue
        if common == candidate_real:
            fields = entry["fields"]
            pipe = fields[5]
            attempt_id = None
            for item in pipe.split(","):
                if item.startswith("attempt_id="):
                    attempt_id = item[len("attempt_id="):]
                    break
            identifier = attempt_id or fields[4]
            return True, f"open-attempt:{identifier}"

    routes, unreliable = route_snapshot if route_snapshot is not None else ([], "")
    if unreliable:
        return True, unreliable
    for route_id, launch_home in routes:
        try:
            home_real = os.path.realpath(launch_home)
            common = os.path.commonpath((candidate_real, home_real))
        except (OSError, ValueError):
            return True, f"route-launch-home-unresolvable:{route_id}"
        if common == candidate_real:
            return True, f"open-route:{route_id}"
    for attestation, entry in attestation_snapshot or ():
        try:
            entry_real = os.path.realpath(entry)
            common = os.path.commonpath((candidate_real, entry_real))
        except (OSError, ValueError):
            continue
        if common != candidate_real:
            continue
        try:
            os.stat(attestation)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            return True, f"attested-input-unresolvable:{attestation}"
        return True, f"attested-input:{attestation}"
    return False, ""


def _canonical_json(row: dict) -> str:
    return json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _gap_event_id(row: dict) -> str:
    payload = {key: value for key, value in row.items() if key != "event_id"}
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _gap_id(from_ts: str, to_ts: str, evidence_digest: str) -> str:
    digest = hashlib.sha256(f"{from_ts}|{to_ts}|{evidence_digest}".encode("utf-8")).hexdigest()
    return f"gap-{digest[:16]}"


def _forced_prune_gap_interval(candidate: Path) -> tuple[str, str]:
    now_ts = _utc_now()
    jobs = candidate / ".dispatch" / "jobs.log"
    if not jobs.is_file():
        return now_ts, now_ts
    try:
        text = jobs.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return now_ts, now_ts
    timestamps = [line.split("\t", 1)[0] for line in text.splitlines() if line.strip()]
    if not timestamps:
        return now_ts, now_ts
    return min(timestamps), max(timestamps)


def _commit_forced_prune_gap_record(candidate: Path, environ: dict[str, str], reason: str) -> bool:
    """Installer-local mirror of `dispatch_registry_inventory.record_gap()`
    (SD-115 §13.34.3-(2) operator override). The installer cannot import
    `utilities/` (see `stable_state_root()` docstring), so this writer
    duplicates the runtime leaf's JSON row shape byte-for-byte; a parity
    fixture keeps the two in sync. Deletion proceeds only after this
    returns True."""

    try:
        state_root = stable_state_root(environ)
    except DistributionError:
        return False
    from_ts, to_ts = _forced_prune_gap_interval(candidate)
    before = _release_attempt_ids(candidate / ".dispatch") or set()
    evidence_digest = "sha256:" + hashlib.sha256(
        _canonical_json({"missing_attempt_ids": sorted(before), "reason": reason}).encode("utf-8")
    ).hexdigest()
    inventory_root = state_root / "inventory"
    lock_path = inventory_root / "gaps.lock"
    created_directories = []
    ancestor = inventory_root
    while not ancestor.exists():
        created_directories.append(ancestor)
        ancestor = ancestor.parent

    def _sync_directory(path: Path) -> None:
        directory_fd = os.open(str(path), os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)

    try:
        inventory_root.mkdir(parents=True, exist_ok=True)
        with open(str(lock_path), "a+b") as handle:
            try:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            except ImportError:
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            try:
                row = {
                    "schema_version": 1,
                    "gap_id": _gap_id(from_ts, to_ts, evidence_digest),
                    "from_ts": from_ts,
                    "to_ts": to_ts,
                    "evidence_digest": evidence_digest,
                    "cited_ledger_snapshot_digest": evidence_digest,
                    "recoverable": False,
                    "discovered_by": "forced-prune",
                    "recorded_at": _utc_now(),
                }
                row["event_id"] = _gap_event_id(row)
                gap_path = inventory_root / "gaps.jsonl"
                payload = (_canonical_json(row) + "\n").encode("utf-8")
                sync_directories = [inventory_root]
                for path in (*created_directories, ancestor, state_root):
                    if path not in sync_directories:
                        sync_directories.append(path)

                fd = os.open(
                    str(gap_path), os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600
                )
                original_size = os.fstat(fd).st_size
                try:
                    append_payload = payload
                    if original_size:
                        if os.lseek(fd, original_size - 1, os.SEEK_SET) != original_size - 1:
                            raise OSError("forced-prune gap tail position changed")
                        tail = os.read(fd, 1)
                        if len(tail) != 1:
                            raise OSError("forced-prune gap tail could not be read")
                        if tail != b"\n":
                            # Keep any interrupted prior bytes verbatim, but
                            # isolate them from this canonical JSONL row.
                            append_payload = b"\n" + payload
                    offset = 0
                    while offset < len(append_payload):
                        try:
                            written = os.write(fd, append_payload[offset:])
                        except InterruptedError:
                            continue
                        if written <= 0:
                            raise OSError("forced-prune gap append made no progress")
                        offset += written
                    os.fsync(fd)
                    for directory in sync_directories:
                        _sync_directory(directory)
                except OSError:
                    # The gap lock serializes this append with the runtime writer.
                    # Restore only this attempt's suffix so a normal retry can
                    # append a fresh complete JSONL row without losing prior rows.
                    try:
                        os.ftruncate(fd, original_size)
                        os.fsync(fd)
                        for directory in sync_directories:
                            _sync_directory(directory)
                    except OSError:
                        pass
                    os.close(fd)
                    return False
                os.close(fd)
                return True
            finally:
                try:
                    if "fcntl" in sys.modules:
                        sys.modules["fcntl"].flock(handle.fileno(), sys.modules["fcntl"].LOCK_UN)
                except OSError:
                    pass
    except OSError:
        return False


def _release_keep_message(candidate: Path, why: str) -> str:
    """The one line `_cleanup_releases` prints for a release it keeps on `_release_in_use` evidence.

    `_release_in_use` returns several kinds of reason, and only `open-attempt:` (or a legacy open
    row) is a live dispatch attempt. Until 2026-10-06 every kind was announced as "still referenced
    by a live dispatch attempt" -- four releases on one machine were kept for weeks by route records
    with no attempt row anywhere, and the line sent the reader looking for processes that did not
    exist. Name what the evidence actually is, and for a route say what settles it."""
    kind = why.split(":", 1)[0]
    if kind in {"open-attempt", "legacy-open-row-in-release-registry"}:
        return (f"harness release: {candidate} is still referenced by a live dispatch attempt ({why}); "
                "keeping it instead of deleting it")
    if kind == "open-route":
        return (f"harness release: {candidate} is still named by an unresolved route reference "
                f"({why}); current evidence does not establish that execution or continuation no "
                "longer needs it, so it is kept")
    if kind == "attested-input":
        return (f"harness release: {candidate} is still bound as an input by a smoke attestation "
                f"({why}); keeping it while that attestation exists")
    return (f"harness release: {candidate} cannot be proved unused ({why}); keeping it instead of "
            "deleting it")


def _gather_release_evidence(
    environ: dict[str, str], legacy_registry_paths: list[Path],
    release_names: dict[str, str] | None = None,
) -> dict:
    """One observation of every reference source release retention reads.

    The global route scan runs here, outside admission locks; each candidate
    then brings it up to date under its writer boundary
    (`_settle_route_evidence`) before anything is removed. Both the full pass
    (`_cleanup_releases`) and a single candidate
    (`_prune_release_under_writer_boundary`) start here, so the order of reads
    and fingerprints is decided once. Returns `{"error": why}` when a registry
    snapshot cannot be read.
    """
    try:
        stable_jobs = stable_state_root(environ) / "jobs.log"
        refs_path = _attestation_refs_path(environ)
    except DistributionError as exc:
        return {"error": f"dispatch-writer-boundary-unavailable:{exc}"}
    admission_registry_paths = [*legacy_registry_paths, stable_jobs, refs_path]
    if environ.get("AGENT_DISPATCH_JOBS"):
        admission_registry_paths.append(Path(environ["AGENT_DISPATCH_JOBS"]))
    inventory: dict = {}
    route_snapshot = _open_route_launch_homes(
        environ, inventory=inventory, watch_paths=admission_registry_paths,
        release_names=release_names,
    )
    inventory.setdefault("registries", set()).add(stable_jobs)
    inputs = inventory.get("fingerprints") or _snapshot_discovery_inputs(
        inventory, admission_registry_paths
    )
    indexed_files = dict(inputs.get("files", {}))
    indexed_route_registries = dict(inputs.get("route_registries", {}))
    admission_before = {
        Path(path): _path_fingerprint(Path(path)) for path in admission_registry_paths
    }
    route_registry_before = {
        Path(path): _path_fingerprint(Path(path)) for path in inventory.get("registries", ())
    }
    try:
        stable_snapshot = _stable_registry_snapshot(environ)
        registry_snapshot = _release_registry_snapshot(legacy_registry_paths)
    except OSError as exc:
        return {"error": f"dispatch-writer-boundary-unavailable:{exc}"}
    try:
        attestation_snapshot = _attestation_refs_snapshot(environ)
    except (OSError, DistributionError) as exc:
        return {"error": str(exc)}
    admission_after = {
        Path(path): _path_fingerprint(Path(path)) for path in admission_registry_paths
    }
    route_registry_after = {
        Path(path): _path_fingerprint(Path(path)) for path in inventory.get("registries", ())
    }
    inputs["files"] = indexed_files
    inputs["admission_registries"] = {
        Path(path): indexed_files.get(Path(path), admission_before[Path(path)])
        for path in admission_registry_paths
    }
    inputs["route_registries"] = {
        Path(path): indexed_route_registries.get(Path(path), value)
        for path, value in route_registry_before.items()
    }
    if (admission_before != admission_after
            or route_registry_before != route_registry_after
            or any(inputs["route_registries"].get(path) != value
                   for path, value in route_registry_after.items())
            or any(inputs["admission_registries"].get(path) != value
                   for path, value in admission_after.items())):
        inputs["unstable"] = True
    return {
        "inventory": inventory,
        "inputs": inputs,
        "route_snapshot": route_snapshot,
        "stable_snapshot": stable_snapshot,
        "registry_snapshot": registry_snapshot,
        "attestation_snapshot": attestation_snapshot,
        "unstable": bool(inventory.get("unstable") or inputs.get("unstable")
                          or _discovery_inputs_changed(inputs)),
    }


# destructive-ok: reason=remove only retention-proved version directories; boundary=canonical release child while stable and legacy admission locks remain held
def _prune_release_under_writer_boundary(
    candidate: Path, *, force_prune_unproven: bool = False,
    writer_boundary_held: bool = False,
    stable_snapshot: list[dict] | None = None,
    route_snapshot: tuple[list[tuple[str, str]], str] | None = None,
    registry_snapshot: list[dict] | None = None,
    attestation_snapshot: list[tuple[str, str]] | None = None,
    discovery_inputs: dict | None = None,
) -> tuple[bool, str]:
    """Carry, refresh deletion evidence, verify, and remove under admission locks.

    `_distribution_lock()` serializes installer operations, while the stable
    and release-local `<jobs>.lock` files serialize normal dispatch admission.
    The process and reference scans are repeated after acquiring those locks:
    an already-admitted legacy writer may write non-registry files without
    holding the jobs lock, so its pinned environment / argv / cwd / executable
    / descriptors and its fresh registry or route evidence must also be clear.
    """
    environ = os.environ
    if not writer_boundary_held:
        try:
            legacy_paths = _installed_legacy_registry_paths(None)
            evidence = _gather_release_evidence(environ, legacy_paths)
            if evidence.get("error"):
                return False, evidence["error"]
            route_inventory = evidence["inventory"]
            indexed = route_inventory.get("route_index") is not None
            if not indexed and evidence["unstable"]:
                return False, "route-discovery-inputs-changed"
            paths = _dispatch_cleanup_boundary_paths(
                environ, route_inventory.get("registries", ()), legacy_paths
            )
            with _dispatch_writer_boundary(None, environ, jobs_paths=paths):
                if indexed:
                    why = _settle_route_evidence(evidence, candidate, environ, legacy_paths)
                    if why:
                        return False, why
                elif _discovery_generation_changed(evidence["inputs"]):
                    return False, "route-discovery-inputs-changed"
                return _prune_release_under_writer_boundary(
                    candidate,
                    force_prune_unproven=force_prune_unproven,
                    writer_boundary_held=True,
                    stable_snapshot=evidence["stable_snapshot"],
                    route_snapshot=evidence["route_snapshot"],
                    registry_snapshot=evidence["registry_snapshot"],
                    attestation_snapshot=evidence["attestation_snapshot"],
                    discovery_inputs=evidence["inputs"],
                )
        except (OSError, DistributionError) as exc:
            return False, f"dispatch-writer-boundary-unavailable:{exc}"

    try:
        in_use, why = _release_in_use(
            candidate, stable_snapshot or [], route_snapshot, registry_snapshot,
            attestation_snapshot,
        )
        if in_use:
            return False, why
        held, why = _release_held_by_live_process(candidate)
        if held:
            return False, why
        if _release_projection_referenced(candidate):
            return False, "runtime-activation-reference"
        external = _release_external_pin(candidate)
        if external:
            return False, external

        # Merge helpers take `_registry_lock()` internally. Its same-thread
        # reentrancy reuses this boundary's exact descriptors; every other
        # normal admission waits on the underlying flock.
        carry_result = _succeed_dispatch_state(candidate, return_detail=True)
        if isinstance(carry_result, tuple) and len(carry_result) == 2:
            carry_ok, content_matches = carry_result
        else:
            # Keep test seams and compatible wrappers that return the normal
            # boolean conservative result working as before.
            carry_ok, content_matches = bool(carry_result), True
        if not carry_ok:
            return False, "dispatch-state-carry-forward-incomplete"
        if not content_matches and not force_prune_unproven:
            return False, "dispatch-state-carry-forward-incomplete"

        # SD-112 source quiescence and final delta stay inside this same writer
        # boundary. Only the exact regular-file digest proof gap can use the
        # existing forced-prune record; unsafe, missing, unreadable, copy,
        # registry, and re-anchor failures have already refused above or
        # remain typed refusals here.
        migration_ok, migration_reason = _migration_deletion_precondition(candidate, environ)
        unproven_reasons = []
        if not migration_ok:
            if (not force_prune_unproven
                    or migration_reason
                    != "dispatch-state-migration-blocked-live-attempt:delta-digest-mismatch"):
                return False, migration_reason
            unproven_reasons.append(migration_reason)
        elif not content_matches:
            # A mismatch outside the promoted migration delta proof is not
            # force-overridable, even when another retention proof is missing.
            return False, "dispatch-state-carry-forward-incomplete"

        containment_ok, containment_reason = _retention_containment_precondition(
            candidate, environ
        )
        if not containment_ok:
            if (not force_prune_unproven
                    or not containment_reason.startswith(
                        "dispatch-registry-retention-unproven:missing:"
                    )):
                return False, containment_reason
            unproven_reasons.append(containment_reason)

        for reason in unproven_reasons:
            if not _commit_forced_prune_gap_record(candidate, environ, reason):
                return False, "dispatch-registry-gap-record-commit-failed"

        # A route or reference may be published while the candidate's source
        # state is being carried and verified. Recheck only publication
        # generations and known registry files here; full route parsing and
        # refresh happen after this admission epoch is released.
        if (discovery_inputs is not None
                and _discovery_generation_changed(discovery_inputs)):
            return False, "route-discovery-inputs-changed"

        try:
            shutil.rmtree(candidate)
        except OSError as exc:
            return False, f"release-removal-failed:{exc}"
        if candidate.exists() or candidate.is_symlink():
            return False, "release-remains-after-prune"
        return True, ""
    except (OSError, DistributionError) as exc:
        return False, f"dispatch-writer-boundary-unavailable:{exc}"


def _release_pycache_base() -> Path | None:
    """Return the default PYTHONPYCACHEPREFIX subtree for managed releases."""
    try:
        releases = Path(os.path.abspath(data_root() / "releases"))
        state = state_root()
        if not releases.is_absolute() or not state.is_absolute():
            return None
        return (state / "pycache").joinpath(*releases.parts[1:])
    except (OSError, DistributionError, ValueError):
        return None


def _release_pycache_path(release: Path) -> Path | None:
    releases = Path(os.path.abspath(data_root() / "releases"))
    candidate = Path(os.path.abspath(release))
    if (candidate.parent != releases or candidate.name in {"", ".", ".."}
            or releases.is_symlink()):
        return None
    base = _release_pycache_base()
    return base / candidate.name if base is not None else None


def _safe_pycache_path(path: Path) -> bool:
    state = state_root()
    return not state.is_symlink() and not _path_has_symlink_from(path, state)


# destructive-ok: reason=remove only bytecode derived from one release that was actually pruned; boundary=canonical release-specific subtree under state_root/pycache
def _remove_release_pycache(release: Path) -> bool:
    cache = _release_pycache_path(release)
    if cache is None or not _safe_pycache_path(cache):
        return False
    if cache.is_symlink():
        return False
    if not cache.exists():
        return True
    if not cache.is_dir():
        return False
    try:
        shutil.rmtree(cache)
    except OSError:
        return False
    return not cache.exists() and not cache.is_symlink()


def _cleanup_orphan_release_pycache(
    releases: Path,
    keep: set[Path],
    stable_snapshot: list[dict],
    route_snapshot: tuple[list[tuple[str, str]], str],
    skip_names: set[str] | None = None,
    registry_snapshot: list[dict] | None = None,
    attestation_snapshot: list[tuple[str, str]] | None = None,
    discovery_inputs: dict | None = None,
) -> None:
    """Retry release-specific cache cleanup without scanning outside its exact prefix."""
    base = _release_pycache_base()
    if (base is None or not _safe_pycache_path(base) or base.is_symlink()
            or not base.is_dir()):
        return
    # A non-symlink current entry is malformed/unknown. Do not infer that any
    # missing release is unused while the active pointer cannot be resolved.
    current = current_path()
    if current.exists() and not current.is_symlink():
        print(
            f"harness release: current pointer {current} is not a symlink; "
            "keeping orphan release caches",
            file=sys.stderr,
        )
        return
    try:
        entries = sorted(base.iterdir(), key=lambda path: path.name)
    except OSError as exc:
        print(f"harness release: cannot inspect release pycache {base}: {exc}", file=sys.stderr)
        return
    for cache in entries:
        if (discovery_inputs is not None
                and _discovery_generation_changed(discovery_inputs)):
            print(
                "harness release: orphan pycache scan stopped because reference "
                "inputs changed; remaining caches will be retried on a later update",
                file=sys.stderr,
            )
            return
        if skip_names and cache.name in skip_names:
            continue
        release = releases / cache.name
        if (cache.is_symlink() or not cache.is_dir() or release.exists()
                or release.is_symlink()):
            continue
        if Path(os.path.abspath(release)) in {Path(os.path.abspath(item)) for item in keep}:
            continue
        in_use, why = _release_in_use(
            release, stable_snapshot, route_snapshot, registry_snapshot,
            attestation_snapshot,
        )
        if in_use:
            print(
                f"harness release: orphan pycache for {release} is retained "
                f"because release use is unresolved ({why})",
                file=sys.stderr,
            )
            continue
        held, why_held = _release_held_by_live_process(release)
        if held:
            print(
                f"harness release: orphan pycache for {release} is retained "
                f"because a live process refers to it ({why_held})",
                file=sys.stderr,
            )
            continue
        if _release_projection_referenced(release):
            print(
                f"harness release: orphan pycache for {release} is retained "
                "because a runtime activation still refers to it",
                file=sys.stderr,
            )
            continue
        if (discovery_inputs is not None
                and _discovery_generation_changed(discovery_inputs)):
            print(
                f"harness release: orphan pycache for {release} was retained because "
                "reference inputs changed during the check",
                file=sys.stderr,
            )
            return
        if not _remove_release_pycache(release):
            print(
                f"harness release: could not remove orphan pycache for {release}; "
                "it will be retried on a later update",
                file=sys.stderr,
            )


def _cleanup_releases(keep: set[Path], *, force_prune_unproven: bool = False) -> None:
    releases = data_root() / "releases"
    if not releases.is_dir() or releases.is_symlink():
        return
    candidates = sorted(
        (path for path in releases.iterdir() if path.is_dir() and not path.is_symlink()),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )

    # Route and artifact discovery is global and may traverse NFS trees. Keep
    # it outside admission locks, then bring it up to date for each candidate
    # under that candidate's writer boundary.
    environ = os.environ
    legacy_registry_paths = _installed_legacy_registry_paths(None)
    # The names a record can spell come from this listing: a second listing
    # that failed left every record naming nothing (review 2026-11-27).
    release_names = {path.name: os.path.abspath(path) for path in candidates}

    def discover() -> dict:
        return _gather_release_evidence(environ, legacy_registry_paths, release_names)

    evidence = discover()
    if evidence.get("error"):
        for candidate in candidates:
            if candidate not in keep:
                print(_release_keep_message(candidate, evidence["error"]), file=sys.stderr)
        return

    def indexed() -> bool:
        return evidence["inventory"].get("route_index") is not None

    # A scan that carries its route index is brought up to date under each
    # candidate's writer boundary (`_settle_route_evidence`), so a registry that
    # moved while it ran keeps only what it names, not every release. A scan
    # without one (it stopped early) is refreshed whole: the initial observation
    # plus at most three refreshes. Exhaustion is uncertainty, never deletion
    # authority.
    refreshes = 0
    while not indexed() and evidence["unstable"] and refreshes < 3:
        refreshes += 1
        evidence = discover()
        if evidence.get("error"):
            break
    if evidence.get("error") or (not indexed() and evidence.get("unstable")):
        why = evidence.get("error") or "route-discovery-unstable"
        for candidate in candidates:
            if candidate not in keep:
                print(_release_keep_message(candidate, why), file=sys.stderr)
        return

    retained = 0
    cache_failures: set[str] = set()
    pass_uncertain = False

    def note_removed(candidate: Path) -> None:
        # The source's own legacy registry disappears with it. Incorporate
        # that expected monotonic change so a quiet later candidate does not
        # trigger another global route scan. A route that actually depended
        # on a registry inside this source does require fresh route evidence.
        inputs = evidence["inputs"]
        candidate_real = Path(os.path.abspath(candidate))
        route_registry_removed = False
        for field in ("files", "directories", "route_registries", "admission_registries"):
            mapping = inputs.get(field, {})
            for path in list(mapping):
                try:
                    Path(os.path.abspath(path)).relative_to(candidate_real)
                except ValueError:
                    continue
                mapping[path] = None
                if field == "route_registries":
                    route_registry_removed = True
        evidence["registry_snapshot"] = [
            row for row in evidence["registry_snapshot"]
            if not Path(os.path.abspath(row["registry"])).is_relative_to(candidate_real)
        ]
        if route_registry_removed:
            evidence["refresh_required"] = True

    def report_kept(candidate: Path, why: str) -> None:
        if why.startswith("live-process:"):
            print(
                f"harness release: {candidate} is still in use by a live process "
                f"({why}); keeping it instead of deleting it",
                file=sys.stderr,
            )
        elif why.startswith("release-removal-failed:"):
            print(
                f"harness release: could not remove {candidate}: {why.partition(':')[2]}; "
                "keeping its pycache",
                file=sys.stderr,
            )
        elif why == "dispatch-state-carry-forward-incomplete":
            print(
                "harness release: dispatch state carry-forward incomplete for "
                f"{candidate}; keeping it and its pycache",
                file=sys.stderr,
            )
        elif why == "release-remains-after-prune":
            print(
                f"harness release: {candidate} {why}; keeping it and its pycache",
                file=sys.stderr,
            )
        else:
            print(_release_keep_message(candidate, why), file=sys.stderr)

    for candidate in candidates:
        if candidate in keep or retained < 2:
            retained += 1
            continue

        removed = False
        why = "route-discovery-inputs-changed"
        refreshed_for_candidate = 0
        while refreshed_for_candidate <= 3:
            if evidence.get("error"):
                why = evidence["error"]
                pass_uncertain = True
                break
            if indexed():
                # Settled again under the boundary below; a route registry that
                # left with a removed release is re-read there too.
                evidence.pop("refresh_required", None)
            elif evidence.get("refresh_required") or _discovery_generation_changed(
                evidence["inputs"]
            ):
                if refreshed_for_candidate == 3:
                    pass_uncertain = True
                    why = "route-discovery-refresh-exhausted"
                    break
                refreshed_for_candidate += 1
                evidence = discover()
                if evidence.get("error") or evidence.get("unstable"):
                    why = evidence.get("error") or "route-discovery-unstable"
                    continue
                evidence.pop("refresh_required", None)
                continue

            try:
                writer_paths = _dispatch_cleanup_boundary_paths(
                    environ, evidence["inventory"].get("registries", ()),
                    legacy_registry_paths,
                )
                with _dispatch_writer_boundary(None, environ, jobs_paths=writer_paths):
                    if indexed():
                        why = _settle_route_evidence(
                            evidence, candidate, environ, legacy_registry_paths
                        )
                    elif _discovery_generation_changed(evidence["inputs"]):
                        why = "route-discovery-inputs-changed"
                    else:
                        why = ""
                    if not why:
                        removed, why = _prune_release_under_writer_boundary(
                            candidate,
                            force_prune_unproven=force_prune_unproven,
                            writer_boundary_held=True,
                            stable_snapshot=evidence["stable_snapshot"],
                            route_snapshot=evidence["route_snapshot"],
                            registry_snapshot=evidence["registry_snapshot"],
                            attestation_snapshot=evidence["attestation_snapshot"],
                            discovery_inputs=evidence["inputs"],
                        )
            except (OSError, DistributionError) as exc:
                why = f"dispatch-writer-boundary-unavailable:{exc}"
                pass_uncertain = True
            if why.startswith("dispatch-writer-boundary-unavailable:"):
                pass_uncertain = True

            if why == "route-discovery-inputs-changed":
                if refreshed_for_candidate == 3:
                    # With an index only this candidate stays: the next one
                    # settles its own evidence again.
                    pass_uncertain = pass_uncertain or not indexed()
                    why = "route-discovery-refresh-exhausted"
                    break
                refreshed_for_candidate += 1
                if indexed():
                    continue
                evidence = discover()
                if evidence.get("error") or evidence.get("unstable"):
                    why = evidence.get("error") or "route-discovery-unstable"
                    if evidence.get("error"):
                        pass_uncertain = True
                    continue
                evidence.pop("refresh_required", None)
                continue
            break

        if removed:
            note_removed(candidate)
            # A derived cache is outside the source admission epoch. The
            # release was removed while its full state boundary was held.
            if not _remove_release_pycache(candidate):
                cache_failures.add(candidate.name)
                print(
                    f"harness release: could not remove pycache derived from {candidate}; "
                    "it will be retried on a later update",
                    file=sys.stderr,
                )
        else:
            report_kept(candidate, why)
            if pass_uncertain:
                break

    if pass_uncertain:
        return

    # A carry-forward may have changed a registry while the source was held.
    # Refresh outside the epoch before judging orphan caches; if the bounded
    # refresh cannot establish a current view, leave the remaining caches.
    refreshed_for_orphans = 0
    while evidence.get("refresh_required") or _discovery_generation_changed(evidence["inputs"]):
        if refreshed_for_orphans == 3:
            return
        refreshed_for_orphans += 1
        evidence = discover()
        if evidence.get("error") or evidence.get("unstable"):
            return
        evidence.pop("refresh_required", None)

    _cleanup_orphan_release_pycache(
        releases, keep, evidence["stable_snapshot"], evidence["route_snapshot"],
        cache_failures, evidence["registry_snapshot"],
        evidence["attestation_snapshot"], evidence["inputs"],
    )


# Bytecode whose source directory is gone is never read again, so it goes after one
# quiet hour (long enough for a process still writing there to finish).
_ORPHAN_PYCACHE_QUIET_SECONDS = 3600
# Deep enough for removed worktrees (/home/<…>/<repo>-wt/<name> is 7 parts) and the
# trees tests build under them; deeper gaps inside a live tree are not worth the stats.
_ORPHAN_PYCACHE_DEPTH = 12


def _changed_since(path: Path, threshold: float) -> bool:
    """Whether anything under ``path`` changed at or after ``threshold``."""
    for root, directories, files in os.walk(path):
        for name in (*directories, *files):
            try:
                if os.lstat(os.path.join(root, name)).st_mtime >= threshold:
                    return True
            except OSError:
                continue
    try:
        return os.lstat(path).st_mtime >= threshold
    except OSError:
        return False


# destructive-ok: reason=remove bytecode whose source directory no longer exists after one quiet hour; boundary=non-release subtrees of state_root/pycache, symlinks never followed
def _cleanup_orphan_source_pycache(*, now: float | None = None) -> list[Path]:
    """Remove shared-prefix bytecode of source trees that no longer exist.

    Python reads a prefixed `.pyc` only beside its existing source, so a cache
    tree whose source directory is gone (a test's temporary root, a removed
    worktree) is never read again; until now nothing removed it. Release caches
    keep their own pin rules above. Returns what was removed.
    """
    base = state_root() / "pycache"
    if not base.is_dir() or base.is_symlink() or not _safe_pycache_path(base):
        return []
    release_base = _release_pycache_base()
    threshold = (time.time() if now is None else now) - _ORPHAN_PYCACHE_QUIET_SECONDS
    removed = []
    pending = [(base, 0)]
    while pending:
        cache, depth = pending.pop()
        try:
            entries = [entry for entry in os.scandir(cache)
                       if entry.is_dir(follow_symlinks=False)]
        except OSError:
            continue
        for entry in entries:
            path = Path(entry.path)
            if release_base is not None and path == release_base:
                continue
            source = Path("/").joinpath(*path.relative_to(base).parts)
            if os.path.lexists(source) or (
                    release_base is not None and release_base.is_relative_to(path)):
                if depth + 1 < _ORPHAN_PYCACHE_DEPTH:
                    pending.append((path, depth + 1))
                continue
            if _changed_since(path, threshold):
                continue
            try:
                shutil.rmtree(path)
            except OSError as exc:
                print(f"harness release: could not remove orphan pycache {path}: {exc}",
                      file=sys.stderr)
                continue
            removed.append(path)
    return removed


def _activation_report_lines(activation_report) -> tuple[list[dict], list[str]]:
    """`(preserved, report_lines)` an update says from its activation's JSON report."""
    activation_rows = (
        activation_report.get("runtimes", [])
        if isinstance(activation_report, dict)
        else []
    )
    if isinstance(activation_report, dict) and not isinstance(activation_rows, list):
        activation_rows = []
    if isinstance(activation_report, dict) and not activation_rows and activation_report.get("runtime"):
        activation_rows = [activation_report]
    preserved = []
    for row in activation_rows:
        if not isinstance(row, dict):
            continue
        values = row.get("preserved", [])
        if isinstance(values, list):
            for value in values:
                path = value.get("path") if isinstance(value, dict) else value
                item = {"runtime": row.get("runtime"), "path": str(path)}
                if path and item not in preserved:
                    preserved.append(item)
    report_lines = [
        f"preserved user-changed: {item['path']}"
        for item in preserved
    ]
    # Activation notices (a skipped rule file, an edit kept aside) must
    # reach the person here too, not only through `harness runtime activate`.
    for row in activation_rows:
        notices = row.get("notices") if isinstance(row, dict) else None
        for notice in notices if isinstance(notices, list) else []:
            line = f"{row.get('runtime')}: {notice}"
            if isinstance(notice, str) and notice.startswith("model follow:"):
                continue  # the same line, said once below (an older release reads it here)
            if isinstance(notice, str) and line not in report_lines:
                report_lines.append(line)
    for row in activation_rows:
        for line in row.get("model_follow_lines", []) if isinstance(row, dict) else []:
            if isinstance(line, str) and line not in report_lines:
                report_lines.append(line)
    return preserved, report_lines


# destructive-ok: reason=rollback or discard one managed release staging transaction; boundary=version target staging root and state leaf selected by this invocation
def _install_or_update(
    *,
    repository: str,
    version: str,
    runtimes: Iterable[str],
    bootstrap: bool,
    channel: str,
    pinned_version: Optional[str],
    force_prune_unproven: bool = False,
) -> dict:
    repository = _validate_repository(repository)
    if version != "latest":
        _validate_version(version)
    requested = list(dict.fromkeys(runtimes))
    if not requested or any(runtime not in RUNTIMES for runtime in requested):
        raise DistributionError("at least one valid runtime is required")

    data_root().parent.mkdir(parents=True, exist_ok=True)
    with _distribution_lock():
        # M0 preflight (SD-112 §13.33.2-(4)/B-10): a stable dispatch state
        # root that cannot be created/written refuses the entire update --
        # never just prune -- before any download, activation, or rotation
        # happens. `dispatch-state-root-unwritable` propagates unchanged.
        try:
            _current_legacy_dispatch = current_path().resolve(strict=True) / ".dispatch"
        except OSError:
            _current_legacy_dispatch = current_path() / ".dispatch"
        _migration_m0_preflight(_current_legacy_dispatch, stable_state_root(os.environ))

        previous_state = _load_state()
        if bootstrap and previous_state:
            bootstrap = False
        first_install = bootstrap and not _runtime_installed()
        if not bootstrap and not previous_state:
            raise DistributionError("no managed release is installed")
        release = _release_metadata(repository, version)
        checksum = _expected_checksum(release["assets"][CHECKSUM_NAME])
        if (
            previous_state
            and previous_state.get("version") == release["version"]
            and previous_state.get("archive_sha256") == checksum
        ):
            previous_state_leaf = _capture_leaf(state_path())
            previous_state_bytes = state_path().read_bytes()
            state_postimage = previous_state_leaf
            try:
                repaired = _repair_managed_pointers(previous_state)
                launcher_result = _reconcile_codex_launcher()
                adopted, _ = _selected_update_runtimes(previous_state, requested)
                # A runtime still on an earlier managed release catches up now,
                # not only when the next version is published.
                current_root = Path(previous_state["release_root"])
                # Catch-up only moves forward: a runtime on a newer (or
                # unrecognised) release is left exactly where it is.
                releases = (data_root() / "releases").resolve(strict=False)
                current_version = _version_key(previous_state.get("version")) or _version_key(current_root.name)
                behind = []
                for runtime in adopted:
                    source = _activation_source(runtime)
                    if source is not None and source == current_root.resolve(strict=False):
                        # Current, but the words it wrote are in a language no longer declared.
                        if runtime == "claude" and _claude_words_outdated():
                            behind.append(runtime)
                        continue
                    if source is None:
                        continue
                    source_version = _managed_release_version(source, releases)
                    if (source_version is not None and current_version is not None
                            and _version_less(source_version, current_version)):
                        behind.append(runtime)
                caught_up = (
                    _activate_release(current_root, behind) if behind
                    else {"runtimes": [], "session_action": {}}
                )
                previous_state["runtimes"] = _ordered_runtimes(
                    previous_state.get("runtimes", []), adopted
                )
                previous_state["channel"] = channel
                previous_state["pinned_version"] = pinned_version
                previous_state["last_checked_at"] = _utc_now()
                previous_state.pop("auto_update_failure", None)
                state_postimage = _write_distribution_state(
                    previous_state, expected=previous_state_leaf
                )
            except Exception as original_error:
                rollback_error = None
                try:
                    _restore_bytes(
                        state_path(),
                        previous_state_leaf,
                        state_postimage,
                        previous_state_bytes,
                    )
                except Exception as exc:
                    rollback_error = str(exc)
                if rollback_error:
                    raise DistributionError(
                        "same-release reconfiguration failed and rollback was "
                        f"incomplete: {rollback_error}"
                    )
                if isinstance(original_error, DistributionError):
                    raise
                raise DistributionError(
                    f"same-release reconfiguration failed: {original_error}"
                ) from original_error
            if force_prune_unproven:
                # An explicit force pass on an already-current release still
                # walks the prune step: the flag is the operator's decision to
                # retire unproven superseded releases, independent of whether
                # this call changed the active version.
                _cleanup_releases(
                    {Path(previous_state["release_root"])},
                    force_prune_unproven=True,
                )
            result = {
                "status": "repaired" if repaired or caught_up["runtimes"] else "up-to-date",
                "version": release["version"],
                "release_root": previous_state["release_root"],
                "archive_sha256": checksum,
                "runtimes": caught_up["runtimes"],
                "skipped": {},
                "session_action": caught_up["session_action"],
                "launcher": launcher_result,
            }
            if caught_up["runtimes"]:
                result["preserved"], result["report_lines"] = _activation_report_lines(
                    caught_up.get("report")
                )
            return result

        if bootstrap:
            selected = requested
            skipped = {}
        else:
            selected, skipped = _selected_update_runtimes(previous_state, requested)

        current = current_path()
        launcher = launcher_path()
        previous_current_raw = _read_link(current)
        previous_current = _capture_leaf(current)
        _remember_prior_pointer_move(current)
        for runtime in RUNTIMES:
            # Activation moves each runtime's projected links below; a window or
            # hook started since its link's last move then holds that move's two targets.
            with contextlib.suppress(DistributionError):
                _remember_prior_projection_moves(_runtime_home(runtime))
        if (
            (previous_current_raw is None and previous_current.kind != "missing")
            or (
                previous_current_raw is not None
                and (
                    previous_current.kind != "symlink"
                    or previous_current.target != previous_current_raw
                )
            )
        ):
            raise DistributionError(f"current pointer changed during preflight: {current}")
        if launcher.exists() and not launcher.is_symlink():
            raise DistributionError(f"harness launcher already exists and is not owned: {launcher}")
        if launcher.is_symlink() and not _launcher_is_harness_link(launcher):
            raise DistributionError(f"harness launcher is a foreign symlink: {launcher}")
        previous_launcher = _capture_leaf(launcher)
        if previous_launcher.kind not in {"missing", "symlink"}:
            raise DistributionError(f"harness launcher changed during preflight: {launcher}")
        legacy_launcher = legacy_launcher_path()
        if legacy_launcher.exists() and not legacy_launcher.is_symlink():
            raise DistributionError(
                f"harness launcher already exists and is not owned: {legacy_launcher}"
            )
        if legacy_launcher.is_symlink() and not _launcher_is_harness_link(
            legacy_launcher
        ):
            raise DistributionError(
                f"harness launcher is a foreign symlink: {legacy_launcher}"
            )
        previous_legacy_launcher = _capture_leaf(legacy_launcher)
        if previous_legacy_launcher.kind not in {"missing", "symlink"}:
            raise DistributionError(
                f"harness launcher changed during preflight: {legacy_launcher}"
            )
        previous_tool_launchers = _snapshot_tool_launchers(previous_state)
        post_tool_launchers = dict(previous_tool_launchers)
        previous_state_leaf = _capture_leaf(state_path())
        previous_state_bytes = state_path().read_bytes() if state_path().is_file() else None
        old_root = (
            Path(previous_state["release_root"])
            if previous_state and previous_state.get("release_root")
            else None
        )
        staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=str(data_root().parent)))
        archive = staging / ARCHIVE_NAME
        published = False
        target = None
        activation = {"runtimes": [], "session_action": {}}
        post_current = previous_current
        post_launcher = previous_launcher
        post_legacy_launcher = previous_legacy_launcher
        state_postimage = previous_state_leaf
        try:
            _download_archive(release["assets"][ARCHIVE_NAME], archive, checksum)
            extracted = _safe_extract(archive, staging / "extract", release["version"])
            target, published = _publish_release(extracted, release["version"], checksum)
            activation = _activate_release(target, selected)
            post_current = _atomic_symlink(
                current, target, expected=previous_current
            )
            post_launcher = _atomic_symlink(
                launcher,
                current / "tools/install/harness.sh",
                expected=previous_launcher,
            )
            post_legacy_launcher = _atomic_symlink(
                legacy_launcher,
                current / "tools/install/harness.sh",
                expected=previous_legacy_launcher,
            )
            _install_tool_launchers(
                target, previous_tool_launchers, post_tool_launchers
            )
            # The running installer may predate this release: link the
            # launchers the new release adds so they exist after the first
            # update instead of only after a later repair.
            extra_launchers, extra_preimages = _snapshot_extra_tool_launchers(
                previous_state, _release_extra_tool_launchers(target)
            )
            previous_tool_launchers.update(extra_preimages)
            post_tool_launchers.update(extra_preimages)
            _install_tool_launchers(
                target,
                previous_tool_launchers,
                post_tool_launchers,
                launchers=extra_launchers,
            )
            next_state = {
                "schema": STATE_SCHEMA,
                "repository": repository,
                "version": release["version"],
                "archive_sha256": checksum,
                "release_root": str(target),
                "runtimes": _ordered_runtimes(
                    previous_state.get("runtimes", requested)
                    if previous_state
                    else requested,
                    activation["runtimes"],
                ),
                "updated_at": _utc_now(),
                "last_checked_at": _utc_now(),
                "metadata_url": release["metadata_url"],
                "auto_update": (
                    previous_state.get("auto_update")
                    if previous_state
                    else {"status": "pending"}
                ),
                "channel": channel,
                "pinned_version": pinned_version,
            }
            state_postimage = _write_distribution_state(
                next_state, expected=previous_state_leaf
            )
        except Exception as original_error:
            rollback_error = None
            rollback_conflict = False
            rollback_paths = [
                (current, previous_current, post_current),
                (launcher, previous_launcher, post_launcher),
                (
                    legacy_launcher,
                    previous_legacy_launcher,
                    post_legacy_launcher,
                ),
                (state_path(), previous_state_leaf, state_postimage),
            ]
            rollback_paths.extend(
                (
                    bin_dir() / name,
                    previous_tool_launchers[name],
                    post_tool_launchers[name],
                )
                for name in post_tool_launchers
            )
            try:
                for rollback_path, preimage, postimage in rollback_paths:
                    _assert_rollback_candidate(rollback_path, preimage, postimage)
            except Exception as exc:
                rollback_error = str(exc)
                rollback_conflict = True
            if not rollback_conflict and old_root and selected:
                try:
                    _activate_release(old_root, selected)
                except Exception as exc:
                    rollback_error = str(exc)
            try:
                if not rollback_conflict:
                    _restore_link(current, previous_current, post_current)
                    _restore_link(launcher, previous_launcher, post_launcher)
                    _restore_link(
                        legacy_launcher,
                        previous_legacy_launcher,
                        post_legacy_launcher,
                    )
                    _restore_tool_launchers(
                        previous_tool_launchers, post_tool_launchers
                    )
                    _restore_bytes(
                        state_path(),
                        previous_state_leaf,
                        state_postimage,
                        previous_state_bytes,
                    )
            except Exception as exc:
                rollback_error = rollback_error or str(exc)
                rollback_conflict = True
            if (
                not rollback_conflict
                and published
                and target
                and target.exists()
                and not _release_projection_referenced(target)
            ):
                shutil.rmtree(target, ignore_errors=True)
            if rollback_error:
                raise DistributionError(
                    f"release transaction failed and rollback was incomplete: {rollback_error}"
                )
            if isinstance(original_error, DistributionError):
                raise
            raise DistributionError(
                f"release transaction failed: {original_error}"
            ) from original_error
        finally:
            shutil.rmtree(staging, ignore_errors=True)

        keep = {target}
        if old_root:
            keep.add(old_root)
            # Succession is owed at ROTATION, not at deletion. `keep` plus the
            # `retained < 2` floor in _cleanup_releases means the release we
            # just rotated away from is never a prune candidate, so the
            # prune-time call below never fired for it: on 2026-08-20 v2.55.6
            # held 19 registered attempt rows while the live v2.55.8 registry
            # had 3, which reset balanced allocation's round-robin history and
            # pinned every owner to the declared_order head. Copying is
            # additive-only (live release wins), so an in-progress writer on
            # the live release cannot be clobbered, and the prune-time call
            # stays as a second net.
            if not _succeed_dispatch_state(old_root):
                print(
                    "harness release: dispatch state carry-forward incomplete for "
                    f"{old_root}; rotated state may be stranded until the next update",
                    file=sys.stderr,
                )
        _cleanup_releases(keep, force_prune_unproven=force_prune_unproven)
        _cleanup_orphan_source_pycache()
        # M1-M6: migrate whatever legacy dispatch state just landed under the
        # newly-activated release into the stable root and, once verified,
        # promote it (M4). Unlike M0 above, a migration-internal failure here
        # never fails the update that already succeeded -- it is recorded
        # `aborted` in the journal and retried on the next update call.
        try:
            run_dispatch_state_migration(target / ".dispatch", environ=os.environ)
        except DistributionError as exc:
            print(
                f"harness release: dispatch state migration deferred: {exc}",
                file=sys.stderr,
            )
        preserved, report_lines = _activation_report_lines(activation.get("report"))
        if first_install:
            report_lines += _first_connection(target, activation)
        return {
            "status": "installed" if previous_state is None else "updated",
            "version": release["version"],
            "previous_version": previous_state.get("version") if previous_state else None,
            "release_root": str(target),
            "archive_sha256": checksum,
            "runtimes": activation["runtimes"],
            "skipped": skipped,
            "session_action": activation["session_action"],
            "launcher": (
                activation.get("report", {}).get("managed_launcher")
                if isinstance(activation.get("report"), dict)
                else None
            ),
            "preserved": preserved,
            "report_lines": report_lines,
        }


def bootstrap(
    repository: str,
    version: str,
    runtimes: Iterable[str],
    auto_update: bool,
) -> dict:
    # A release-bound installer always names its own tag, so that tag is not a
    # person's pin: with the daily check on, the install follows the latest
    # release.  `--no-auto-update` keeps the installer's release, and
    # `update --version <tag>` remains the explicit pin.
    channel = "stable" if version == "latest" or auto_update else "pinned"
    result = _install_or_update(
        repository=repository,
        version=version,
        runtimes=runtimes,
        bootstrap=True,
        channel=channel,
        pinned_version=None if channel == "stable" else version,
    )
    if auto_update:
        try:
            scheduler = enable_auto_update()
        except Exception as exc:
            scheduler = {
                "status": "manual",
                "kind": scheduler_kind(),
                "detail": f"scheduler setup failed; run harness update manually: {exc}",
            }
    else:
        scheduler = {"status": "disabled", "kind": scheduler_kind()}
    try:
        _record_auto_update(scheduler)
    except Exception as exc:
        scheduler["detail"] = (
            scheduler.get("detail", "") + f"; scheduler state was not recorded: {exc}"
        ).strip("; ")
    result["auto_update"] = scheduler
    result["launcher"] = str(launcher_path())
    result["path_hint"] = str(bin_dir())
    return result


def _model_follow_pass(harnesses: Optional[Iterable[str]] = None) -> tuple[list[str], list[str]]:
    """Let the user's model tables follow newer models: (result lines, harnesses written).

    Runs at the end of every update, whichever way it went (a new release, an up-to-date one,
    `--auto`, a pinned one): the model lists change without a Hearting release. Only the
    harnesses this update handles (`harnesses`; none given means all) are read or written, and
    the table's lock is waited for a short time only. Never raises.
    """
    try:
        utilities = str(Path(__file__).resolve().parents[2] / "utilities")
        if utilities not in sys.path:
            sys.path.insert(0, utilities)
        import model_follow
        chosen = None if harnesses is None else set(harnesses)
        results = [model_follow.apply_harness(harness) for harness in model_follow.HARNESSES
                   if chosen is None or harness in chosen]
        written = [row["harness"] for row in results if row.get("written") or row.get("reverted")]
        return model_follow.lines(results), written
    except Exception:
        return [], []


def _redraw_agent_definitions(root: Path, harnesses: Iterable[str]) -> list[str]:
    """Refresh the harnesses whose table was just written, so their default agent definitions
    are drawn from it in the same update. A refresh that cannot run is one line."""
    notes = []
    for harness in harnesses:
        try:
            done = subprocess.run(
                ["sh", str(root / "tools/install/harness.sh"), "runtime", "refresh",
                 "--runtime", harness, "--json"],
                env={**os.environ, "AGENT_HOME": str(root)},
                capture_output=True, text=True, timeout=300)
            failed = done.returncode != 0
            try:  # what that refresh did to the table is said too, never dropped
                notes.extend(_model_follow_lines_of(json.loads(done.stdout)))
            except ValueError:
                pass
        except (OSError, subprocess.SubprocessError):
            failed = True
        if failed:
            notes.append(f"model follow: {harness} table updated; run `harness runtime refresh "
                         f"--runtime {harness}` to redraw its agent definitions")
    return notes


def _list_refresh_begin(harnesses: Iterable[str]):
    """Have the installed CLIs write their model lists once for this whole update: the activation
    of the new release, this update's own pass and the agent-definition refresh each read the
    list, and a CLI that ends late or never would otherwise be waited for in each of them. The
    environment (which the child activations inherit) then says, with this update's pid, which
    lists were asked for (and the CLI's version, so it is asked for once). Never raises;
    `_list_refresh_end` puts the environment back."""
    try:
        utilities = str(Path(__file__).resolve().parents[2] / "utilities")
        if utilities not in sys.path:
            sys.path.insert(0, utilities)
        import model_follow
        return model_follow.list_refresh_done(model_follow.refresh_lists_once(list(harnesses)))
    except Exception:
        return None


def _list_refresh_end(token) -> None:
    if token is None:
        return
    try:
        import model_follow
        model_follow.list_refresh_restore(token)
    except Exception:
        pass


def _handled_runtimes(runtimes: Optional[Iterable[str]]) -> list[str]:
    """The harnesses an update handles: the chosen `--runtime`, else the activated ones. A
    harness that is uninstalled, or not chosen, is not this update's to touch."""
    try:
        if runtimes:
            return [runtime for runtime in runtimes]
        return [runtime for runtime in RUNTIMES if _activation_state(runtime)]
    except Exception:
        return []


# Fixed reason words for a failed scheduled update, first match wins.
_UPDATE_FAILURE_REASONS = (
    ("rollback-incomplete", "rollback was incomplete"),
    ("activation-timeout", "runtime activation timed out"),
    ("activation-failed", "runtime activation failed"),
    ("release-unavailable", "release request failed"),
    ("release-unavailable", "release download failed"),
    ("release-unavailable", "invalid release metadata"),
)


def _short_path(text: str) -> str:
    """The memory exchange's `_short_where` rule: home, a top-level dir, or `/…`."""
    target = Path(text)
    with contextlib.suppress(OSError, RuntimeError):
        for home in (_home(), _home().resolve(strict=False)):
            if target == home:
                return "~"
            if home in target.parents:
                return "~/…"
    return text if len(target.parts) <= 2 else "/…"


def _record_update_failure(error: BaseException, started: str) -> None:
    """Keep when and why the scheduled update failed in the install state.

    Only a fixed reason word and one short line with secrets redacted and every
    absolute path shortened are kept; a message of several lines is joined so
    its first, the cause, stays. A later successful update writes the state
    without them, and an update that succeeded after this one `started` (one
    run by hand that waited for the lock) is not written over. Never raises:
    the failure itself is what is reported.
    """
    message = " ".join(line.strip() for line in str(error).splitlines() if line.strip())
    reason = next(
        (word for word, text in _UPDATE_FAILURE_REASONS if text in message),
        "update-failed",
    )
    detail = re.sub(
        r"(?<![\w.~])/[^\s'\"`,;:()\[\]{}<>]*",
        lambda match: _short_path(match.group(0)),
        _activation_failure_detail("", message[:1000]),
    )[:200]
    with contextlib.suppress(Exception):
        with _distribution_lock():
            state = _load_state()
            if not state:
                return
            with contextlib.suppress(TypeError, ValueError):
                checked = dt.datetime.fromisoformat(state.get("last_checked_at"))
                if checked > dt.datetime.fromisoformat(started):
                    return
            state["auto_update_failure"] = {
                "at": _utc_now(), "reason": reason, "detail": detail,
            }
            _write_distribution_state(state)


def update(
    version: Optional[str] = None,
    runtimes: Optional[Iterable[str]] = None,
    automatic: bool = False,
    force_prune_unproven: bool = False,
) -> dict:
    with _as_user_environment():
        started = _utc_now()
        handled = _handled_runtimes(runtimes)
        token = _list_refresh_begin(handled)
        try:
            try:
                result = _update_release(version, runtimes, automatic, force_prune_unproven)
            except Exception as exc:
                # No one reads a scheduled run's output; a run by hand says it on the terminal.
                if automatic:
                    _record_update_failure(exc, started)
                raise
            lines, written = _model_follow_pass(handled)
            if written and isinstance(result, dict):
                try:
                    root = Path(result.get("release_root") or _load_state()["release_root"])
                    lines = [*lines, *_redraw_agent_definitions(root, written)]
                except Exception:
                    pass
        finally:
            _list_refresh_end(token)
    if lines and isinstance(result, dict):
        result["report_lines"] = list(dict.fromkeys([*result.get("report_lines", []), *lines]))
    return result


def _update_release(
    version: Optional[str] = None,
    runtimes: Optional[Iterable[str]] = None,
    automatic: bool = False,
    force_prune_unproven: bool = False,
) -> dict:
    state = _load_state()
    if not state:
        raise DistributionError("no managed release is installed")
    channel = state.get("channel", "stable")
    pinned_version = state.get("pinned_version")
    if automatic and channel == "pinned":
        return _refresh_update_timer(
            {
                "status": "pinned",
                "version": state["version"],
                "release_root": state["release_root"],
                "archive_sha256": state["archive_sha256"],
                "runtimes": [],
                "skipped": {},
                "session_action": {},
            },
            automatic,
        )
    if version is None:
        requested_version = pinned_version if channel == "pinned" else "latest"
    elif version == "latest":
        requested_version = "latest"
        channel = "stable"
        pinned_version = None
    else:
        requested_version = _validate_version(version)
        channel = "pinned"
        pinned_version = requested_version
    return _refresh_update_timer(
        _install_or_update(
            repository=state["repository"],
            version=requested_version,
            runtimes=runtimes or _managed_update_runtimes(state),
            bootstrap=False,
            channel=channel,
            pinned_version=pinned_version,
            force_prune_unproven=force_prune_unproven,
        ),
        automatic,
    )


def scheduler_kind() -> str:
    platform = os.environ.get("HARNESS_TEST_PLATFORM", sys.platform)
    if platform.startswith("linux"):
        return "systemd-user"
    if platform == "darwin":
        return "launch-agent"
    return "unsupported"


def _systemd_paths() -> tuple[Path, Path]:
    root = _xdg_config_home() / "systemd/user"
    return root / "hearting-update.service", root / "hearting-update.timer"


def _systemd_quote(path: Path) -> str:
    value = str(path).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    if "\n" in value or "\r" in value:
        raise DistributionError("scheduler path contains a newline")
    return f'"{value}"'


def _scheduler_environment() -> dict[str, str]:
    values = {
        "HOME": str(_home()),
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "XDG_CONFIG_HOME": str(_xdg_config_home()),
        "XDG_DATA_HOME": str(_xdg_data_home()),
        "XDG_STATE_HOME": str(_xdg_state_home()),
        "HARNESS_BIN_DIR": str(bin_dir()),
    }
    user = _user_environment(os.environ)
    for name, default in (
        ("XDG_CONFIG_HOME", _home() / ".config"),
        ("XDG_DATA_HOME", _home() / ".local/share"),
        ("XDG_STATE_HOME", _home() / ".local/state"),
    ):
        values[name] = str(_env_path(name, default, user))
    for name in (
        "HARNESS_DATA_ROOT",
        "HARNESS_STATE_ROOT",
        "CODEX_HOME",
        "CLAUDE_CONFIG_DIR",
    ):
        if user.get(name):
            values[name] = str(_env_path(name, Path("/unused"), user))
    # A named memory store: a scheduled update has to see it too, or activation would
    # take the machine for a first install and create an empty default store.
    store = Path(os.environ.get("MEM_STORE") or ".").expanduser()
    if store.is_absolute():
        values["MEM_STORE"] = str(store)
    return values


def _systemd_environment_line(name: str, value: str) -> str:
    escaped = (
        f"{name}={value}"
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("%", "%%")
    )
    if "\n" in escaped or "\r" in escaped:
        raise DistributionError("scheduler environment contains a newline")
    return f'Environment="{escaped}"'


def _owned_scheduler_state(path: Path, kind: str) -> _LeafState:
    state = _capture_leaf(path)
    if state.kind == "missing":
        return state
    if state.kind != "file":
        raise DistributionError(f"scheduler unit is not an owned file: {path}")
    try:
        payload = path.read_bytes()
    except OSError as exc:
        raise DistributionError(f"scheduler unit cannot be read: {path}") from exc
    if _capture_leaf(path) != state:
        raise DistributionError(f"scheduler unit changed while reading: {path}")
    owned = False
    if kind == "systemd-service":
        owned = (
            b"Description=Update Hearting managed release\n" in payload
            and b"\nExecStart=" in payload
            and payload.endswith(b" update --auto\n")
        )
    elif kind == "systemd-timer":
        owned = (
            b"Description=Check for Hearting updates daily\n" in payload
            and b"\nOnUnitActiveSec=24h\n" in payload
            and payload.endswith(b"WantedBy=timers.target\n")
        )
    elif kind == "launch-agent":
        try:
            value = plistlib.loads(payload)
        except Exception:
            value = None
        arguments = value.get("ProgramArguments") if isinstance(value, dict) else None
        owned = (
            isinstance(value, dict)
            and value.get("Label") == "com.hearting.update"
            and isinstance(arguments, list)
            and len(arguments) >= 3
            and arguments[-2:] == ["update", "--auto"]
        )
    if not owned:
        raise DistributionError(f"ownership-unproved: foreign scheduler unit: {path}")
    return state


def _systemd_timer_body() -> str:
    # A calendar trigger always has a next elapse, so a user-manager restart
    # cannot leave this timer stuck in `elapsed` the way a monotonic
    # OnBootSec= does. Persistent= only applies to OnCalendar triggers and
    # catches up a day missed while the manager was down. OnUnitActiveSec is
    # kept because every installed release's ownership proof requires that
    # exact line (and it still caps a run at 24h after the last one).
    return (
        "[Unit]\n"
        "Description=Check for Hearting updates daily\n\n"
        "[Timer]\n"
        "OnCalendar=daily\n"
        "OnUnitActiveSec=24h\n"
        "RandomizedDelaySec=2h\n"
        "Persistent=true\n\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )


def _write_systemd_units() -> tuple[Path, Path]:
    service, timer = _systemd_paths()
    service_before = _owned_scheduler_state(service, "systemd-service")
    timer_before = _owned_scheduler_state(timer, "systemd-timer")
    environment = "\n".join(
        _systemd_environment_line(name, value)
        for name, value in _scheduler_environment().items()
    )
    service_body = (
        "[Unit]\n"
        "Description=Update Hearting managed release\n\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"{environment}\n"
        f"ExecStart={_systemd_quote(launcher_path())} update --auto\n"
    )
    _atomic_bytes(
        service, service_body.encode("utf-8"), 0o644, expected=service_before
    )
    _atomic_bytes(
        timer,
        _systemd_timer_body().encode("utf-8"),
        0o644,
        expected=timer_before,
    )
    return service, timer


def _launch_agent_path() -> Path:
    return _home() / "Library/LaunchAgents/com.hearting.update.plist"


# launchd throttles a `Background` job's CPU and I/O so hard that on a real Mac
# the runtime activation ran past its 300 s bound (over 480 s; 23 s as
# `Standard`) and every scheduled update rolled back. `Standard` is launchd's
# default class, the one a job without ProcessType gets. The check is set by the
# clock: launchd runs one missed in sleep at the next wake, while `StartInterval`
# counts awake time alone (24 h of it took a real Mac 29.6 h).
_LAUNCH_AGENT_TEMPLATE = {
    "Label": "com.hearting.update",
    "RunAtLoad": False,
    "StartCalendarInterval": {"Hour": 10, "Minute": 0},
    "ProcessType": "Standard",
}


def _write_launch_agent() -> Path:
    path = _launch_agent_path()
    before = _owned_scheduler_state(path, "launch-agent")
    payload = plistlib.dumps(
        {
            **_LAUNCH_AGENT_TEMPLATE,
            "ProgramArguments": [str(launcher_path()), "update", "--auto"],
            "EnvironmentVariables": _scheduler_environment(),
        },
        fmt=plistlib.FMT_XML,
        sort_keys=True,
    )
    _atomic_bytes(path, payload, 0o644, expected=before)
    return path


def _refresh_launch_agent() -> dict:
    """Keep an owned LaunchAgent on the current template and registered.

    As with the systemd service, the baked ProgramArguments and
    EnvironmentVariables stay. launchd only reads a plist when the job is
    bootstrapped, so a changed plist is registered again (`refreshed`), and a
    current one launchd does not hold, left so by a `bootstrap` that failed
    after its `bootout`, is bootstrapped (`registered`). One attempt per call,
    under the distribution lock, so a scheduled run is never stopped
    mid-transaction. A missing or foreign plist is left untouched (`absent`,
    `skipped`); an owned one this could not register is `configured-manual`.
    """

    path = _launch_agent_path()
    state = _owned_scheduler_state(path, "launch-agent")
    result = {"kind": "launch-agent", "files": [str(path)]}
    if state.kind == "missing":
        return {**result, "status": "absent"}
    domain = f"gui/{os.getuid()}"
    status = "registered"
    try:
        current = plistlib.loads(path.read_bytes())
        wanted = {**current, **_LAUNCH_AGENT_TEMPLATE}
        wanted.pop("StartInterval", None)       # an earlier release's trigger
        if wanted == current and _probe_command(
            ["launchctl", "print", f"{domain}/com.hearting.update"]
        )[0]:
            return {**result, "status": "current"}
        with _distribution_lock():
            if wanted != current:
                payload = plistlib.dumps(wanted, fmt=plistlib.FMT_XML, sort_keys=True)
                _atomic_bytes(path, payload, 0o644, expected=state)
                _run_scheduler(["launchctl", "bootout", domain, str(path)])
                status = "refreshed"
            active, detail = _run_scheduler(["launchctl", "bootstrap", domain, str(path)])
    except Exception as exc:  # launchctl that cannot run, a write or lock refused
        active, detail = False, str(exc)
    return {**result, "status": status if active else "configured-manual", "detail": detail}


def _run_scheduler(command: list[str]) -> tuple[bool, str]:
    if os.environ.get("HARNESS_SCHEDULER_NO_ACTIVATE") == "1":
        return False, "scheduler activation skipped by environment"
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=30)
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    detail = (result.stderr or result.stdout).strip()
    return result.returncode == 0, detail or f"exit={result.returncode}"


_PROBE_DETAIL_LIMIT = 200


def _probe_command(command: list[str]) -> tuple[bool, str]:
    """Run one exact, read-only scheduler inspection command."""
    allowed = {
        (
            "systemctl", "--user", "show", "hearting-update.timer",
            "--property=LoadState,ActiveState,UnitFileState,LastTriggerUSec",
        ),
        (
            "systemctl", "--user", "show", "hearting-update.service",
            "--property=Result,ExecMainCode,ExecMainStatus",
        ),
        ("launchctl", "print", f"gui/{os.getuid()}/com.hearting.update"),
    }
    if tuple(command) not in allowed:
        return False, "status probe command is not allowlisted"
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)[:_PROBE_DETAIL_LIMIT]
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        return False, (detail or f"exit={result.returncode}")[:_PROBE_DETAIL_LIMIT]
    # Parsers need the complete stdout payload. Only user-facing diagnostics
    # are bounded; truncating `launchctl print` here can discard its exit data.
    return True, (result.stdout or result.stderr or "").strip()


def _probe_result(kind: str, detail: str = "") -> dict:
    return {
        "probe": "unavailable",
        "loaded": None,
        "active": None,
        "enabled": None,
        "last_trigger": None,
        "last_result": None,
        "exit_status": None,
        "detail": detail[:_PROBE_DETAIL_LIMIT],
    }


def _key_values(output: str) -> dict[str, str]:
    values = {}
    for line in output.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            values[key] = value.strip()
    return values


def _probe_systemd() -> dict:
    _, timer = _systemd_paths()
    timer_cmd = [
        "systemctl", "--user", "show", timer.name,
        "--property=LoadState,ActiveState,UnitFileState,LastTriggerUSec",
    ]
    ok, timer_output = _probe_command(timer_cmd)
    if not ok:
        return _probe_result("systemd", timer_output)
    timer_values = _key_values(timer_output)
    required = ("LoadState", "ActiveState", "UnitFileState")
    if any(key not in timer_values for key in required):
        return _probe_result("systemd", "systemd timer output is incomplete")
    loaded_states = {"loaded": True, "not-found": False, "error": False, "masked": False}
    active_states = {"active": True, "inactive": False, "failed": False, "deactivating": False, "activating": False}
    enabled_states = {"enabled": True, "enabled-runtime": True, "disabled": False}
    if (timer_values["LoadState"] not in loaded_states
            or timer_values["ActiveState"] not in active_states
            or timer_values["UnitFileState"] not in enabled_states):
        return _probe_result("systemd", "systemd timer state is unrecognized")
    last_trigger = timer_values.get("LastTriggerUSec", "").strip()
    if last_trigger.casefold() in {"", "n/a", "never"}:
        last_trigger = None
    result = _probe_result("systemd")
    result.update(
        probe="ok",
        loaded=loaded_states[timer_values["LoadState"]],
        active=active_states[timer_values["ActiveState"]],
        enabled=enabled_states[timer_values["UnitFileState"]],
        last_trigger=last_trigger,
        detail="systemd user timer inspected",
    )
    if last_trigger is None:
        result["detail"] = "systemd user timer inspected; no recorded trigger"
        return result
    service, _ = _systemd_paths()
    service_cmd = [
        "systemctl", "--user", "show", service.name,
        "--property=Result,ExecMainCode,ExecMainStatus",
    ]
    service_ok, service_output = _probe_command(service_cmd)
    if not service_ok:
        result["detail"] = (
            "systemd user timer inspected; last result unavailable: "
            + service_output
        )[:_PROBE_DETAIL_LIMIT]
        return result
    service_values = _key_values(service_output)
    service_result = service_values.get("Result")
    if service_result:
        result["last_result"] = service_result
    status = service_values.get("ExecMainStatus")
    if status and re.fullmatch(r"-?\d+", status):
        result["exit_status"] = int(status)
    return result


def _probe_launch_agent() -> dict:
    domain = f"gui/{os.getuid()}/com.hearting.update"
    ok, output = _probe_command(["launchctl", "print", domain])
    if not ok:
        return _probe_result("launch-agent", output)
    state_match = re.search(r"^\s*state\s*=\s*(.*?)\s*$", output, re.MULTILINE)
    if not state_match:
        return _probe_result("launch-agent", "launchctl output has no state")
    state_text = state_match.group(1).lower()
    state = re.sub(r"[\s_-]+", "", state_text)
    # A periodic LaunchAgent normally has no running process between triggers.
    # Successful `launchctl print` proves that launchd has the job loaded; only
    # a throttled job is treated as not currently armed for healthy scheduling.
    active_states = {"running": True, "waiting": True, "exited": True,
                     "notrunning": True, "throttled": False}
    if state not in active_states:
        return _probe_result("launch-agent", "launchctl state is unrecognized")
    result = _probe_result("launch-agent")
    result.update(probe="ok", loaded=True, active=active_states[state], enabled=True,
                  detail=f"LaunchAgent inspected (state={state_text})")
    exit_match = re.search(
        r"^\s*last exit code\s*=\s*(.*?)\s*$",
        output,
        re.MULTILINE | re.IGNORECASE,
    )
    if exit_match:
        value = exit_match.group(1).strip()
        if value.casefold() in {"(never exited)", "never exited", "n/a"}:
            return result
        if not re.fullmatch(r"-?\d+", value):
            return _probe_result("launch-agent", "launchctl last exit code is invalid")
        result["exit_status"] = int(value)
        result["last_result"] = "success" if result["exit_status"] == 0 else "failed"
    return result


def _probe_scheduler(kind: str) -> dict:
    if kind == "systemd-user":
        return _probe_systemd()
    if kind == "launch-agent":
        return _probe_launch_agent()
    result = _probe_result(kind, "automatic updates are unsupported on this platform")
    result["probe"] = "unsupported"
    return result


def _scheduler_health(kind: str, configured: bool, probe: dict) -> str:
    if kind == "unsupported":
        return "unsupported"
    if not configured:
        return "degraded" if probe.get("probe") == "ok" and probe.get("loaded") else "disabled"
    if probe.get("probe") != "ok":
        return "unknown"
    if any(probe.get(key) is False for key in ("loaded", "active", "enabled")):
        return "degraded"
    if probe.get("exit_status") not in (None, 0):
        return "degraded"
    if probe.get("last_result") not in (None, "success", "Succeeded"):
        return "degraded"
    return "ok"


def enable_auto_update() -> dict:
    with _distribution_lock():
        state = _load_state()
        if not state:
            raise DistributionError(
                "auto-update requires a managed release; install one with install.sh first"
            )
        _repair_managed_pointers(state)
    kind = scheduler_kind()
    if kind == "systemd-user":
        service, timer = _write_systemd_units()
        ok_reload, reload_detail = _run_scheduler(["systemctl", "--user", "daemon-reload"])
        ok_enable, enable_detail = _run_scheduler(
            ["systemctl", "--user", "enable", timer.name]
        )
        # `enable --now` does nothing for a unit that is already active, so a
        # timer left in `elapsed` stays unarmed. Restart re-evaluates the new
        # trigger set and gives it a next elapse.
        ok_restart, restart_detail = _run_scheduler(
            ["systemctl", "--user", "restart", timer.name]
        )
        active = ok_reload and ok_enable and ok_restart
        if not ok_reload:
            detail = reload_detail
        elif not ok_enable:
            detail = enable_detail
        else:
            detail = restart_detail
        return {
            "status": "active" if active else "configured-manual",
            "kind": kind,
            "files": [str(service), str(timer)],
            "detail": "timer enabled" if active else detail,
            "reload_detail": reload_detail,
            "restart_detail": restart_detail,
        }
    if kind == "launch-agent":
        path = _write_launch_agent()
        domain = f"gui/{os.getuid()}"
        _run_scheduler(["launchctl", "bootout", domain, str(path)])
        active, detail = _run_scheduler(["launchctl", "bootstrap", domain, str(path)])
        return {
            "status": "active" if active else "configured-manual",
            "kind": kind,
            "files": [str(path)],
            "detail": detail,
        }
    return {
        "status": "manual",
        "kind": kind,
        "files": [],
        "detail": "automatic updates are unsupported; run harness update",
    }


def _refresh_systemd_timer() -> dict:
    """Move an owned, outdated update timer onto the current template.

    The service unit is never rewritten here: its Environment= lines bake the
    invoking process's environment into the scheduler. A missing or foreign
    unit pair is left untouched and never fails the update that carries this
    refresh.
    """

    service, timer = _systemd_paths()
    try:
        service_state = _owned_scheduler_state(service, "systemd-service")
        timer_state = _owned_scheduler_state(timer, "systemd-timer")
    except DistributionError as exc:
        return {"status": "skipped", "kind": "systemd-user", "detail": str(exc)}
    if service_state.kind == "missing" or timer_state.kind == "missing":
        return {"status": "absent", "kind": "systemd-user", "files": [str(timer)]}
    payload = _systemd_timer_body().encode("utf-8")
    try:
        current = timer.read_bytes()
    except OSError as exc:
        return {"status": "skipped", "kind": "systemd-user", "detail": str(exc)}
    if current == payload:
        return {"status": "current", "kind": "systemd-user", "files": [str(timer)]}
    try:
        _atomic_bytes(timer, payload, 0o644, expected=timer_state)
    except (OSError, DistributionError) as exc:
        return {"status": "skipped", "kind": "systemd-user", "detail": str(exc)}
    ok_reload, reload_detail = _run_scheduler(["systemctl", "--user", "daemon-reload"])
    ok_restart, restart_detail = _run_scheduler(
        ["systemctl", "--user", "try-restart", timer.name]
    )
    return {
        "status": "refreshed" if ok_reload and ok_restart else "configured-manual",
        "kind": "systemd-user",
        "files": [str(timer)],
        "reload_detail": reload_detail,
        "restart_detail": restart_detail,
    }


def _refresh_update_timer(result: dict, automatic: bool = False) -> dict:
    kind = scheduler_kind()
    refresh = {
        "systemd-user": _refresh_systemd_timer,
        "launch-agent": _refresh_launch_agent,
    }.get(kind)
    if refresh is None:
        result["timer_refresh"] = {"status": "not-applicable", "kind": kind}
        return result
    if automatic and kind == "launch-agent":
        # Registering the job again stops its running process, which is this
        # scheduled run. The next update run by hand moves it.
        result["timer_refresh"] = {"status": "deferred", "kind": kind}
        return result
    try:
        result["timer_refresh"] = refresh()
    except Exception as exc:  # a scheduler refresh must not fail an update
        result["timer_refresh"] = {
            "status": "skipped",
            "kind": kind,
            "detail": str(exc),
        }
    return result


def disable_auto_update() -> dict:
    kind = scheduler_kind()
    removed = []
    detail = ""
    if kind == "systemd-user":
        service, timer = _systemd_paths()
        _run_scheduler(["systemctl", "--user", "disable", "--now", timer.name])
        for path, unit_kind in (
            (service, "systemd-service"),
            (timer, "systemd-timer"),
        ):
            before = _owned_scheduler_state(path, unit_kind)
            if before.kind != "missing":
                _remove_exact(path, before)
                removed.append(str(path))
        _run_scheduler(["systemctl", "--user", "daemon-reload"])
    elif kind == "launch-agent":
        path = _launch_agent_path()
        domain = f"gui/{os.getuid()}"
        _run_scheduler(["launchctl", "bootout", domain, str(path)])
        before = _owned_scheduler_state(path, "launch-agent")
        if before.kind != "missing":
            _remove_exact(path, before)
            removed.append(str(path))
    else:
        detail = "automatic updates are unsupported on this platform"
    result = {
        "status": "disabled",
        "kind": kind,
        "files": removed,
        "detail": detail,
    }
    _record_auto_update(result)
    return result


def auto_update_status() -> dict:
    kind = scheduler_kind()
    if kind == "systemd-user":
        paths = _systemd_paths()
    elif kind == "launch-agent":
        paths = (_launch_agent_path(),)
    else:
        paths = ()
    configured = bool(paths) and all(path.is_file() and not path.is_symlink() for path in paths)
    state = _load_state()
    probe = _probe_scheduler(kind)
    channel = state.get("channel", "stable") if state else None
    pinned_version = state.get("pinned_version") if state and channel == "pinned" else None
    return {
        "status": "configured" if configured else "disabled",
        "kind": kind,
        "files": [str(path) for path in paths],
        "recorded": state.get("auto_update") if state else None,
        "version": state.get("version") if state else None,
        "channel": channel,
        "pinned_version": pinned_version,
        "health": _scheduler_health(kind, configured, probe),
        "scheduler": probe,
    }


def _record_auto_update(result: dict) -> None:
    with _distribution_lock():
        state = _load_state()
        if not state:
            return
        state["auto_update"] = result
        state["updated_at"] = _utc_now()
        _write_distribution_state(state)


def auto_update(operation: str) -> dict:
    """Manage the supported OS user scheduler."""
    if operation == "enable":
        result = enable_auto_update()
        _record_auto_update(result)
        return result
    if operation == "disable":
        return disable_auto_update()
    if operation == "status":
        return auto_update_status()
    raise DistributionError(f"unsupported auto-update operation: {operation}")


def _runtime_values(values: Optional[list[str]]) -> list[str]:
    if not values or "all" in values:
        return list(RUNTIMES)
    return list(dict.fromkeys(values))


PERMISSION_NOTICE = (
    "note: background Claude workers run in bypass mode unless "
    "headless.claude_permission_mode is allowlist in\n"
    "      ${XDG_CONFIG_HOME:-$HOME/.config}/hearting/dispatch-defaults.yaml "
    "(see docs/FAQ.md#what-permissions-do-background-workers-have)"
)


def _print_result(result: dict, as_json: bool, *, install_notice: bool = False) -> None:
    if as_json:
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return
    print(f"harness release: {result.get('status')} version={result.get('version', '-')}")
    if result.get("launcher"):
        print(f"launcher: {result['launcher']}")
    if result.get("runtimes"):
        print("activated: " + ", ".join(result["runtimes"]))
    for runtime, reason in result.get("skipped", {}).items():
        print(f"skipped: {runtime} ({reason})")
    panel = []  # an off panel is the last thing this output says
    for line in result.get("report_lines", []):
        if isinstance(line, str):
            if "session shell: " in line:
                panel.append(line)
            else:
                print(line)
    scheduler = result.get("auto_update")
    if scheduler:
        print(f"auto-update: {scheduler['status']} ({scheduler['kind']})")
    if result.get("path_hint"):
        print(f"PATH: ensure {result['path_hint']} is on PATH")
    if install_notice and "claude" in (result.get("runtimes") or ()):
        print(PERMISSION_NOTICE)
    for line in panel:
        print(line)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="hearting-distribution", allow_abbrev=False)
    sub = parser.add_subparsers(dest="command", required=True,
                                parser_class=functools.partial(argparse.ArgumentParser, allow_abbrev=False))
    bootstrap_parser = sub.add_parser("bootstrap")
    bootstrap_parser.add_argument(
        "--repository", default=os.environ.get("HARNESS_REPOSITORY", DEFAULT_REPOSITORY)
    )
    bootstrap_parser.add_argument(
        "--version", default=os.environ.get("HARNESS_VERSION", "latest")
    )
    bootstrap_parser.add_argument(
        "--runtime", action="append", choices=[*RUNTIMES, "all"]
    )
    bootstrap_parser.add_argument(
        "--no-auto-update",
        action="store_true",
        default=os.environ.get("HARNESS_NO_AUTO_UPDATE") == "1",
    )
    bootstrap_parser.add_argument("--json", action="store_true")
    update_parser = sub.add_parser("update")
    update_parser.add_argument(
        "--version", default=os.environ.get("HARNESS_VERSION")
    )
    update_parser.add_argument(
        "--runtime", action="append", choices=[*RUNTIMES, "all"]
    )
    update_parser.add_argument("--auto", action="store_true", help=argparse.SUPPRESS)
    update_parser.add_argument("--force-prune-unproven", action="store_true")
    update_parser.add_argument("--json", action="store_true")
    auto_parser = sub.add_parser("auto-update")
    auto_parser.add_argument("operation", choices=["status", "enable", "disable"])
    auto_parser.add_argument("--json", action="store_true")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "bootstrap":
            result = bootstrap(
                args.repository,
                args.version,
                _runtime_values(args.runtime),
                not args.no_auto_update,
            )
        elif args.command == "update":
            result = update(
                args.version,
                _runtime_values(args.runtime) if args.runtime else None,
                args.auto,
                args.force_prune_unproven,
            )
        else:
            result = auto_update(args.operation)
        _print_result(result, args.json, install_notice=args.command == "bootstrap")
        return 0
    except DistributionError as exc:
        if getattr(args, "json", False):
            print(json.dumps({"status": "failed", "error": str(exc)}, ensure_ascii=False))
        else:
            print(f"harness release: failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
