#!/usr/bin/env python3
"""Ensure a usable Node.js runtime at install time (user-space, verified).

Claude plugin lifecycle hooks (openai-codex SessionStart/SessionEnd/Stop,
agent-note SessionEnd) execute ``node``; a host without it raises a hook
error at every session boundary. Policy (2026-08-21 user decision, matching
the Cairn Node dependency policy): reuse a compatible Node >= 20.9.0 from
PATH; otherwise install the latest verified LTS into user space and expose
it on the launcher bin dir. Every failure degrades to a warning — ensure
never raises and never blocks the install.

Standalone and Python-stdlib-only, like ``host_probes.py``. Ownership
boundary: only symlinks this module itself created (targets inside our
node root) are ever replaced; a foreign ``node`` on PATH or a foreign file
at the expose path is reported, never touched.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import platform
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

import safe_fs

MIN_NODE = (20, 9, 0)
DIST_INDEX_URL = "https://nodejs.org/dist/index.json"
DIST_BASE_URL = "https://nodejs.org/dist"
INDEX_LIMIT = 8 * 1024 * 1024
MAX_ARCHIVE_BYTES = 512 * 1024 * 1024
EXPOSED = ("node", "npm", "npx")

# The names Node.js gives its builds, by what ``platform`` calls the host.
_SYSTEMS = {"Linux": "linux", "Darwin": "darwin"}
_ARCHES = {"x86_64": "x64", "aarch64": "arm64", "arm64": "arm64"}


def _result(status: str, detail: str) -> dict:
    return {"id": "host.node-runtime", "status": status, "detail": detail}


def _node_root() -> Path:
    data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return data / "hearting" / "node"


def _bin_dir() -> Path:
    return Path(os.environ.get("HARNESS_BIN_DIR") or Path.home() / ".local" / "bin")


def _parse_version(text: str) -> tuple | None:
    match = re.match(r"v?(\d+)\.(\d+)\.(\d+)", text.strip())
    if match is None:
        return None
    return tuple(int(part) for part in match.groups())


def _current_node_version(node: str | None = None) -> tuple | None:
    node = node or shutil.which("node")
    if node is None:
        return None
    try:
        probe = subprocess.run(
            [node, "--version"], capture_output=True, text=True, timeout=10
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    if probe.returncode != 0:
        return None
    return _parse_version(probe.stdout)


def _fetch_bytes(url: str, limit: int) -> bytes:
    request = urllib.request.Request(
        url, headers={"User-Agent": "hearting-installer/1"}
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        payload = response.read(limit + 1)
    if len(payload) > limit:
        raise OSError(f"response exceeds size limit: {url}")
    return payload


def _latest_lts() -> str:
    rows = json.loads(_fetch_bytes(DIST_INDEX_URL, INDEX_LIMIT))
    for row in rows:
        if isinstance(row, dict) and row.get("lts") and row.get("version"):
            return row["version"]
    raise OSError("no LTS entry in the Node.js dist index")


def _expected_checksum(version: str, archive_name: str) -> str:
    text = _fetch_bytes(f"{DIST_BASE_URL}/{version}/SHASUMS256.txt", INDEX_LIMIT).decode(
        "utf-8", errors="replace"
    )
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == archive_name:
            return parts[0]
    raise OSError(f"no checksum for {archive_name}")


def _remaining(limit: float, deadline: float | None) -> float:
    """``limit`` seconds, or less when the caller's deadline is nearer."""
    if deadline is None:
        return limit
    left = deadline - time.monotonic()
    if left <= 0:
        raise OSError("node install ran out of time")
    return min(limit, left)


def _download_verified(
    url: str, destination: Path, expected: str, deadline: float | None = None
) -> None:
    request = urllib.request.Request(
        url, headers={"User-Agent": "hearting-installer/1"}
    )
    digest = hashlib.sha256()
    total = 0
    with urllib.request.urlopen(request, timeout=_remaining(120, deadline)) as response:
        # ``read1`` returns what has arrived, so a slow transfer still meets the deadline.
        read = getattr(response, "read1", response.read)
        with destination.open("xb") as handle:
            while True:
                _remaining(120, deadline)
                chunk = read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_ARCHIVE_BYTES:
                    raise OSError("node archive exceeds size limit")
                digest.update(chunk)
                handle.write(chunk)
    if digest.hexdigest() != expected:
        raise OSError(f"checksum mismatch for {url}")


def _extract(
    archive: Path, staging: Path, top_level: str, deadline: float | None = None
) -> Path:
    subprocess.run(
        ["tar", "-xJf", str(archive), "-C", str(staging)],
        capture_output=True,
        text=True,
        timeout=_remaining(600, deadline),
        check=True,
    )
    extracted = staging / top_level
    if not (extracted / "bin" / "node").is_file():
        raise OSError(f"archive did not contain {top_level}/bin/node")
    return extracted


def _owned_link(path: Path, root: Path) -> bool:
    if not path.is_symlink():
        return False
    try:
        target = Path(os.readlink(path))
    except OSError:
        return False
    if not target.is_absolute():
        target = path.parent / target
    try:
        target.resolve().relative_to(root.resolve())
        return True
    except (OSError, ValueError):
        return False


def _expose(install_dir: Path, root: Path) -> list:
    """Symlink node/npm/npx into the bin dir; never replace a foreign entry."""
    bin_dir = _bin_dir()
    bin_dir.mkdir(parents=True, exist_ok=True)
    skipped = []
    current = root / "current"
    current_state = safe_fs.capture_state(current)
    if current_state.kind != "missing" and not _owned_link(current, root):
        raise OSError(f"managed Node current pointer is foreign: {current}")
    current_auth = safe_fs.authority(
        current,
        owner="node-runtime:current-pointer",
        allowed_roots=(root,),
        expected=current_state,
    )
    safe_fs.atomic_write_symlink(
        current_auth, str(install_dir), create_parents=True, target_is_directory=True
    )
    for name in EXPOSED:
        source = current / "bin" / name
        if not source.exists():
            continue
        link = bin_dir / name
        if link.exists() or link.is_symlink():
            if not _owned_link(link, root):
                skipped.append(name)
                continue
        link_state = safe_fs.capture_state(link)
        link_auth = safe_fs.authority(
            link,
            owner=f"node-runtime:exposed-{name}",
            allowed_paths=(link,),
            expected=link_state,
        )
        safe_fs.atomic_write_symlink(link_auth, str(source), create_parents=True)
    return skipped


def _reuse_managed(dry_run: bool) -> dict | None:
    """The copy this module installed earlier, when the caller's PATH misses it.

    Release updates run from timers and shells without ``~/.local/bin``; they
    must not download Node again for a host that already has it.
    """
    root = _node_root()
    current = root / "current"
    if not _owned_link(current, root) or not (current / "bin" / "node").is_file():
        return None
    version = _current_node_version(str(current / "bin" / "node"))
    if version is None or version < MIN_NODE:
        return None
    if not dry_run:
        _expose(Path(os.readlink(current)), root)
    return _result("ok", "reusing managed node v%d.%d.%d" % version + f" at {current}")


def _reuse_installed() -> dict | None:
    """Any other Node the panel can use that the caller's PATH misses.

    A shell like ``ssh host 'hearting update'`` sees neither ``~/.local/bin``
    nor a version manager; that host needs no second Node.
    """
    try:
        import session_shell_install

        node = session_shell_install.installed_node()
    except Exception:  # an unreadable panel source leaves the download path as it was
        return None
    return None if node is None else _result("ok", f"reusing node at {node}")


def ensure_node(dry_run: bool = False, deadline: float | None = None) -> dict:
    """Reuse a compatible node, else install a verified LTS. Never raises.

    A dry run stops before the network and the filesystem: it only reports
    whether an install would happen and where it would put the launchers.
    ``deadline`` (``time.monotonic`` seconds) bounds a download made inside a
    caller that is itself on a clock; running out is a warning like any other.
    """
    try:
        if os.environ.get("HARNESS_NO_NODE_INSTALL") == "1":
            return _result("ok", "node ensure skipped (HARNESS_NO_NODE_INSTALL=1)")
        found = _current_node_version()
        if found is not None and found >= MIN_NODE:
            return _result(
                "ok", "reusing node v%d.%d.%d from PATH" % found
            )
        present = _reuse_managed(dry_run) or _reuse_installed()
        if present is not None:
            return present
        system, arch = _SYSTEMS.get(platform.system()), _ARCHES.get(platform.machine())
        if system is None or arch is None:
            return _result(
                "warning",
                f"no compatible node and no managed build for "
                f"{platform.system()}/{platform.machine()}; install Node >= "
                "%d.%d.%d manually" % MIN_NODE,
            )
        if dry_run:
            return _result(
                "would-install",
                "no node >= %d.%d.%d on PATH; " % MIN_NODE
                + f"would install the latest LTS into {_node_root()} and "
                f"expose {'/'.join(EXPOSED)} in {_bin_dir()}",
            )
        version = _latest_lts()
        root = _node_root()
        install_dir = root / version
        top_level = f"node-{version}-{system}-{arch}"
        if not (install_dir / "bin" / "node").is_file():
            archive_name = f"{top_level}.tar.xz"
            expected = _expected_checksum(version, archive_name)
            root.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=root) as staging:
                staging_path = Path(staging)
                archive = staging_path / archive_name
                _download_verified(
                    f"{DIST_BASE_URL}/{version}/{archive_name}", archive, expected,
                    deadline=deadline,
                )
                extracted = _extract(archive, staging_path, top_level, deadline=deadline)
                if install_dir.exists():
                    install_state = safe_fs.capture_state(install_dir)
                    install_auth = safe_fs.authority(
                        install_dir,
                        owner="node-runtime:incomplete-version",
                        allowed_roots=(root,),
                        expected=install_state,
                    )
                    safe_fs.remove_exact(install_auth, recursive=True)
                extracted.rename(install_dir)
        smoke = subprocess.run(
            [str(install_dir / "bin" / "node"), "--version"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if smoke.returncode != 0 or _parse_version(smoke.stdout) is None:
            return _result(
                "warning", f"installed node failed its version check: {smoke.stderr.strip()}"
            )
        skipped = _expose(install_dir, root)
        detail = f"installed node {version} at {install_dir}"
        if found is not None:
            detail += "; existing node v%d.%d.%d on PATH is below %d.%d.%d and was left untouched" % (
                found + MIN_NODE
            )
        if skipped:
            detail += (
                f"; kept foreign {'/'.join(skipped)} in {_bin_dir()} — "
                f"use {_node_root() / 'current' / 'bin'} directly"
            )
        elif str(_bin_dir()) not in os.environ.get("PATH", "").split(os.pathsep):
            detail += f"; add {_bin_dir()} to PATH"
        return _result("installed", detail)
    except subprocess.CalledProcessError as exc:
        stderr = (exc.stderr or "").strip().splitlines()
        return _result(
            "warning", f"node install failed: {stderr[0] if stderr else exc}"
        )
    except (OSError, urllib.error.URLError, http.client.HTTPException, ValueError,
            subprocess.TimeoutExpired, safe_fs.SafetyError) as exc:
        # HTTPException: a response cut off in transit is a failed fetch like any other.
        return _result("warning", f"node install failed: {exc}")
