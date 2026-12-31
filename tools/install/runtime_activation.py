#!/usr/bin/env python3
"""Cross-runtime source activation for Codex, Claude Code, and OpenCode.

The activation layer is deliberately offline.  It reads one explicit local
source, writes only harness discovery paths plus ``<runtime-home>/.harness``,
and never invokes a runtime CLI, marketplace, package manager, Git fetch, MCP,
or connector.  A small operation journal restores the previous projection on
any failure.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence

import paths

TOOLS_ROOT = Path(__file__).resolve().parents[1]
if str(TOOLS_ROOT) not in sys.path:
    sys.path.insert(0, str(TOOLS_ROOT))
UTILITIES_ROOT = Path(__file__).resolve().parents[2] / "utilities"
if str(UTILITIES_ROOT) not in sys.path:
    sys.path.insert(0, str(UTILITIES_ROOT))

import harness_manifest
import dispatch_contract
import model_config
import native_agents
try:  # ends a detached child with the test that started it; no-op outside tests
    from detached_lifetime import bind as end_with_test
except ImportError:  # a partial tree without it (e.g. a fixture release): no record
    def end_with_test(child):
        return child
import projector
import retired_memory_state
import safe_fs
import user_model_config
import codex_tui_config
import codex_override
import herdr_integration
import user_rules
import manifest


RUNTIMES = ("claude", "codex", "opencode")
MODES = ("linked", "packaged")
SCHEMA = 2
# A harness clears inherited caller names and other harnesses' session ids from its own tool commands
# (core/OPERATIONS.md). Claude's half is these `env` keys (blank values); the Codex half is the
# managed block.
CLAUDE_MANAGED_ENV_KEYS: tuple = (
    "AGENT_DISPATCH_CALLER_HARNESS",
    "CODEX_THREAD_ID",
    "CODEX_SESSION_ID",
    "OPENCODE_SESSION_ID",
)
CLAUDE_STATUSLINE_COMMAND = "bash $HOME/.claude/statusline.sh"

SESSION_ACTIONS = {
    "codex": {
        "instructions": "new-session",
        "skill": "auto-detect-reinvoke",
        "agent": "new-session",
        "hook_config": "new-session",
    },
    "claude": {
        "instructions": "new-session",
        "skill": "reinvoke",
        "agent": "new-session",
        "hook_config": "new-session",
    },
    "opencode": {
        "instructions": "restart-required",
        "skill": "restart-required",
        "agent": "restart-required",
        "hook_config": "restart-required",
    },
}

_IGNORE_NAMES = {
    ".git",
    ".dispatch",
    ".agent_reports",
    ".capability-grounding",
    ".claude_reports",
    ".core-grounding",
    ".route-grounding",
    # Keep release-local residue out of snapshots; active spec markers use state_root.
    ".spec-grounding",
    ".harness",
    ".venv",
    "__pycache__",
    "node_modules",
}


class ActivationError(RuntimeError):
    """A safe, user-facing activation failure."""


def _validate_scope(runtime: str, scope: str) -> None:
    if scope not in {"global", "project"}:
        raise ActivationError(f"unsupported activation scope: {scope}")
    if scope == "project":
        raise ActivationError(
            f"project-scoped runtime activation is outside Phase 1 for {runtime}; "
            "use global (legacy project install remains separate)"
        )


def validate_scope(runtime: str, scope: str) -> None:
    """Validate a public activation request without changing runtime state."""
    if runtime not in RUNTIMES:
        raise ActivationError(f"unsupported runtime: {runtime}")
    _validate_scope(runtime, scope)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class SettingsChangedError(ActivationError):
    """The file changed after it was read; the caller redoes its work from the new contents."""


def _atomic_json(path: Path, data: dict, *, expected: "safe_fs.PathState | None" = None) -> None:
    """Write `data` atomically. `expected` seals the state the caller computed `data` from;
    without it the state is captured now, which suits callers that never read first."""
    try:
        payload = json.dumps(
            data, sort_keys=True, ensure_ascii=False, indent=2
        ).encode("utf-8") + b"\n"
        current = expected if expected is not None else safe_fs.capture_state(path)
        auth = safe_fs.authority(
            path,
            owner="runtime-activation:state-json",
            allowed_paths=(path,),
            allow_leaf_symlink=False,
            expected=current,
        )
        safe_fs.atomic_write_bytes(auth, payload, 0o600, create_parents=True)
    except safe_fs.SafetyError as exc:
        if expected is not None and exc.code == "expected-state-mismatch":
            raise SettingsChangedError(str(exc)) from exc
        raise ActivationError(str(exc)) from exc


def _read_settings_once(config: Path):
    """Read a settings file one time: (bytes or None, state to seal the write against).

    The parse and the write expectation both come from these bytes. A leaf that is
    neither a regular file nor missing (a symlink) keeps the old read-through and
    no sealed state, so the write refuses it exactly as before.
    """
    try:
        state = safe_fs.capture_state(config, include_payload=True)
    except safe_fs.SafetyError as exc:
        if exc.code == "expected-state-mismatch":
            raise SettingsChangedError(str(exc)) from exc
        raise ActivationError(str(exc)) from exc
    if state.kind == "missing":
        return None, state
    if state.kind == "file":
        return state.payload, state
    return (config.read_bytes() if config.exists() else None), None


def _settings_never_settled(config: Path, what: str) -> ActivationError:
    return ActivationError(
        f"Claude settings kept changing during {what}: {config}. "
        "Close Claude and your editor, then run the install again."
    )


def _atomic_bytes(path: Path, data: bytes) -> None:
    try:
        current = safe_fs.capture_state(path)
        auth = safe_fs.authority(
            path,
            owner="runtime-activation:config-bytes",
            allowed_paths=(path,),
            allow_leaf_symlink=False,
            expected=current,
        )
        safe_fs.atomic_write_bytes(auth, data, 0o600, create_parents=True)
    except safe_fs.SafetyError as exc:
        raise ActivationError(str(exc)) from exc


def _load_json(path: Path) -> Optional[dict]:
    if not path.exists():
        return None
    try:
        with path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        raise ActivationError(f"invalid activation state: {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ActivationError(f"invalid activation state object: {path}")
    return data


def _state_path(runtime: str, scope: str = "global") -> Path:
    return paths.harness_state_dir(runtime, scope) / "activation.json"


def _ensure_runtime_destination(runtime: str, dest: Path, scope: str) -> None:
    """Reject lexical or symlink-parent escapes from the selected runtime home."""
    home = paths.runtime_home(runtime, scope)
    try:
        dest.relative_to(home)
    except ValueError as exc:
        raise ActivationError(f"destination escapes runtime home: {dest}") from exc
    try:
        resolved_home = home.resolve(strict=False)
        resolved_parent = dest.parent.resolve(strict=False)
    except RuntimeError as exc:
        raise ActivationError(f"destination path contains a symlink cycle: {dest}") from exc
    try:
        resolved_parent.relative_to(resolved_home)
    except ValueError as exc:
        raise ActivationError(f"destination parent escapes runtime home: {dest}") from exc


def _validate_state_dir(runtime: str, scope: str) -> None:
    state_dir = paths.harness_state_dir(runtime, scope)
    if state_dir.is_symlink():
        raise ActivationError(f"harness state directory must not be a symlink: {state_dir}")
    if _state_path(runtime, scope).is_symlink():
        raise ActivationError(
            f"activation state must not be a symlink: {_state_path(runtime, scope)}"
        )
    for name in ("transactions", "bundles", "config-backups", "disabled-plugins"):
        child = state_dir / name
        if child.is_symlink():
            raise ActivationError(f"harness state subdirectory must not be a symlink: {child}")
    _ensure_runtime_destination(runtime, state_dir / "activation.json", scope)


def _real_source(source: Optional[str]) -> Path:
    root = Path(source).expanduser() if source else paths.agent_home()
    try:
        root = root.resolve(strict=True)
    except OSError as exc:
        raise ActivationError(f"source does not exist: {root}") from exc
    if not root.is_dir():
        raise ActivationError(f"source is not a directory: {root}")
    return root


def _same_tree(left: Path, right: Path) -> bool:
    """True when two paths name one filesystem object, symlinks resolved."""
    try:
        return os.path.realpath(left) == os.path.realpath(right)
    except OSError:
        return False


def _validate_external_plugin_conflicts(runtime: str, scope: str) -> None:
    """Read-only conflict gate for native/plugin activation ownership.

    This runs from ``validate_request`` before the installer creates a launcher
    snapshot, runtime snapshot, lock, transaction, or activation record.  The
    installer never disables or quarantines an external plugin; the operator
    must remove the conflicting entry first.
    """

    if runtime == "codex":
        config = _config_path(runtime, scope, "config.toml")
        if not config.is_file():
            if config.exists():
                raise ActivationError(f"invalid Codex config: {config} is not a regular file")
            return
        try:
            text = config.read_text(encoding="utf-8")
            import tomllib

            data = tomllib.loads(text)
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            raise ActivationError(f"invalid Codex config: {config}: {exc}") from exc
        plugins = data.get("plugins", {})
        if not isinstance(plugins, dict):
            raise ActivationError(f"invalid Codex plugin table: {config}")
        for name, table in plugins.items():
            if not isinstance(name, str) or name.split("@", 1)[0] != "hearting-codex":
                continue
            if not isinstance(table, dict):
                raise ActivationError(f"invalid Codex plugin table: {config}")
            enabled = table.get("enabled", True)
            if not isinstance(enabled, bool):
                raise ActivationError(f"invalid Codex plugin enabled value: {config}")
            if enabled:
                raise ActivationError(
                    f"external plugin conflict: hearting-codex is active in {config}"
                )
        return

    if runtime == "claude":
        registry = _claude_plugins_path(scope)
        if registry.is_file():
            try:
                data = json.loads(registry.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ActivationError(
                    f"invalid Claude plugin registry: {registry}: {exc}"
                ) from exc
            if not isinstance(data, dict) or not isinstance(data.get("plugins", {}), dict):
                raise ActivationError(f"invalid Claude plugin registry object: {registry}")
            if any(
                isinstance(key, str) and key.split("@", 1)[0] == "hearting-claude"
                for key in data["plugins"]
            ):
                raise ActivationError(
                    f"external plugin conflict: hearting-claude is active in {registry}"
                )
        elif registry.exists():
            raise ActivationError(
                f"invalid Claude plugin registry: {registry} is not a regular file"
            )

        settings = _config_path(runtime, scope, "settings.json")
        if not settings.is_file():
            if settings.exists():
                raise ActivationError(f"invalid Claude settings: {settings} is not a regular file")
            return
        try:
            data = json.loads(settings.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ActivationError(f"invalid Claude settings: {settings}: {exc}") from exc
        if not isinstance(data, dict):
            raise ActivationError(f"invalid Claude settings object: {settings}")
        enabled_plugins = data.get("enabledPlugins", {})
        if enabled_plugins is None:
            return
        if not isinstance(enabled_plugins, dict):
            raise ActivationError(f"Claude settings enabledPlugins is not an object: {settings}")
        if any(
            isinstance(key, str)
            and key.split("@", 1)[0] == "hearting-claude"
            and value is not False
            for key, value in enabled_plugins.items()
        ):
            raise ActivationError(
                f"external plugin conflict: hearting-claude is active in {settings}"
            )
        return

    for config in _opencode_config_paths(scope):
        if not config.is_file():
            if config.exists():
                raise ActivationError(f"invalid OpenCode config: {config} is not a regular file")
            continue
        data = _read_opencode_config(config)
        for key in ("plugin", "plugins"):
            values = data.get(key, [])
            if values is None:
                continue
            if not isinstance(values, list):
                raise ActivationError(f"invalid OpenCode plugin list: {config}")
            if any(_is_harness_npm_plugin_entry(value) for value in values):
                raise ActivationError(
                    f"external plugin conflict: Hearting npm plugin is active in {config}"
                )


def validate_request(
    runtime: str,
    command: str,
    *,
    mode: Optional[str] = None,
    source: Optional[str] = None,
    scope: str = "global",
) -> dict:
    """Validate a complete public request without creating any state.

    Installer orchestration calls this for every selected runtime before the
    first snapshot or lock.  It intentionally performs reads only.
    """

    if runtime not in RUNTIMES:
        raise ActivationError(f"invalid-before-mutation: unsupported runtime: {runtime}")
    try:
        _validate_scope(runtime, scope)
    except ActivationError as exc:
        raise ActivationError(f"invalid-before-mutation: {exc}") from exc
    if command not in {"activate", "refresh", "status", "doctor"}:
        raise ActivationError(
            f"invalid-before-mutation: unknown runtime command: {command}"
        )
    if command == "activate":
        if mode not in MODES:
            raise ActivationError(
                f"invalid-before-mutation: unsupported activation mode: {mode}"
            )
        try:
            root = _real_source(source)
            _validate_source_symlinks(root)
        except ActivationError as exc:
            raise ActivationError(f"invalid-before-mutation: {exc}") from exc
        _validate_external_plugin_conflicts(runtime, scope)
        return {"runtime": runtime, "command": command, "source": str(root)}
    if command == "refresh":
        try:
            state = _load_json(_state_path(runtime, scope))
        except ActivationError as exc:
            raise ActivationError(f"invalid-before-mutation: {exc}") from exc
        if state is None:
            raise ActivationError(
                f"invalid-before-mutation: {runtime} has no activation state"
            )
        stored_mode = state.get("mode")
        stored_source = state.get("source_root")
        if stored_mode not in MODES or not isinstance(stored_source, str):
            raise ActivationError(
                f"invalid-before-mutation: {runtime} activation state is incomplete"
            )
        try:
            root = _real_source(stored_source)
            _validate_source_symlinks(root)
        except ActivationError as exc:
            raise ActivationError(f"invalid-before-mutation: {exc}") from exc
        _validate_external_plugin_conflicts(runtime, scope)
        return {"runtime": runtime, "command": command, "source": str(root)}
    if mode is not None and mode not in MODES:
        raise ActivationError(
            f"invalid-before-mutation: unsupported activation mode: {mode}"
        )
    if source is not None:
        raise ActivationError(
            f"invalid-before-mutation: {command} does not accept a source"
        )
    return {"runtime": runtime, "command": command}


def _real_child(parent: str, name: str, links: dict, depth: int = 0) -> str:
    """The real path of `name` in `parent`, itself a real path; `links` keeps every answer of one digest.

    `Path.resolve` asks about each parent directory again for every link, and a release tree holds
    thousands of links into a few directories. A loop is left to `Path.resolve`, which names it."""
    path = f"{parent}/{name}" if parent != "/" else f"/{name}"
    real = links.get(path)
    if real is None:
        try:
            target = os.readlink(path)
        except OSError:
            real = path  # not a link, or nothing there
        else:
            if depth >= 40:
                raise RecursionError(path)
            real = "/" if target.startswith("/") else parent
            for part in target.split("/"):
                if part == "..":
                    real = os.path.dirname(real)
                elif part not in ("", "."):
                    real = _real_child(real, part, links, depth + 1)
        links[path] = real
    return real


def _sha_path(
    path: Path, digest: "hashlib._Hash", label: str, stack: Optional[set] = None,
    skip=None, links: Optional[dict] = None,
) -> None:
    """`skip` is an optional extra per-path filter, applied ON TOP of `_IGNORE_NAMES`.

    It defaults to None so every existing caller — notably `_bundle_checksum`, whose
    value is persisted in bundle metadata — keeps its exact previous digest.
    `links` is one digest's memory of resolved links (`_real_child`).
    """
    stack = set() if stack is None else stack
    links = {} if links is None else links
    try:
        resolved_key = str(path.resolve(strict=False))
    except RuntimeError:
        digest.update(b"C\0" + label.encode() + b"\0")
        return
    kind = "link" if path.is_symlink() else "file" if path.is_file() else "dir" if path.is_dir() else ""
    _sha_entry(os.fspath(path), resolved_key, kind, digest, label, stack, skip, links)


def _sha_entry(
    path: str, resolved_key: str, kind: str, digest: "hashlib._Hash", label: str, stack: set, skip,
    links: dict,
) -> None:
    """One `_sha_path` node whose resolved path and kind are already known.

    A directory entry that is not a link resolves to its parent's resolved path plus its name, and
    the listing already says its kind, so only links are resolved: a release tree holds thousands of
    plain files, and resolving each one was most of the digest's time.
    """
    if resolved_key in stack:
        digest.update(b"C\0" + label.encode() + b"\0")
        return
    stack.add(resolved_key)
    if kind == "link":
        digest.update(b"L\0" + label.encode() + b"\0" + os.readlink(path).encode())
        try:  # where the link leads: already resolved for the cycle check
            mode = os.stat(resolved_key).st_mode
        except OSError:
            mode = None
        if mode is not None:
            _sha_entry(resolved_key, resolved_key,
                       "file" if stat.S_ISREG(mode) else "dir" if stat.S_ISDIR(mode) else "",
                       digest, label + "@target", stack, None, links)
    elif kind == "file":
        digest.update(b"F\0" + label.encode() + b"\0")
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                digest.update(chunk)
    elif kind == "dir":
        digest.update(b"D\0" + label.encode() + b"\0")
        with os.scandir(path) as listing:
            children = sorted(listing, key=lambda item: item.name)
        for child in children:
            if child.name in _IGNORE_NAMES or (skip is not None and skip(Path(child.path))):
                continue
            child_label = f"{label}/{child.name}"
            if child.is_symlink():
                child_kind = "link"
                try:
                    child_key = _real_child(resolved_key, child.name, links)
                except RecursionError:
                    try:
                        child_key = str(Path(child.path).resolve(strict=False))
                    except RuntimeError:
                        digest.update(b"C\0" + child_label.encode() + b"\0")
                        continue
            else:
                child_kind = ("file" if child.is_file(follow_symlinks=False)
                              else "dir" if child.is_dir(follow_symlinks=False) else "")
                child_key = os.path.join(resolved_key, child.name)
            _sha_entry(child.path, child_key, child_kind, digest, child_label, stack, skip, links)
    stack.remove(resolved_key)


def _digest_paths(items: Iterable[Path]) -> str:
    digest = hashlib.sha256()
    seen = set()
    for item in sorted((Path(p) for p in items), key=lambda p: str(p)):
        key = str(item.resolve(strict=False))
        if key in seen:
            continue
        seen.add(key)
        if item.exists() or item.is_symlink():
            _sha_path(item, digest, item.name)
        else:
            digest.update(b"M\0" + str(item).encode())
    return digest.hexdigest()


def _tree_digest(root: Path, skip=None) -> str:
    digest = hashlib.sha256()
    if root.is_dir():
        links: dict = {}
        for child in sorted(root.iterdir(), key=lambda item: item.name):
            if child.name in _IGNORE_NAMES or (skip is not None and skip(child)):
                continue
            _sha_path(child, digest, child.name, None, skip, links)
    elif root.exists() or root.is_symlink():
        _sha_path(root, digest, root.name, None, skip)
    else:
        digest.update(b"M\0" + str(root).encode())
    return digest.hexdigest()


def _release_content_skip(root: Path) -> Callable[[Path], bool]:
    """One top-level filter shared by cleanliness, copy, and digest.

    A root-level, untracked item (e.g. an unversioned `dist/` build output
    sitting beside the checkout) is not release content: it does not belong
    to the launch/dirty judgment, the packaged copy, or the bundle key. An
    untracked file inside a tracked source directory is unaffected -- it
    stays dirty and stays in the digest, in every mode. Not a git worktree at
    all means there is nothing to distinguish, so nothing is skipped.
    """
    if _git(["rev-parse", "--is-inside-work-tree"], root) != "true":
        return lambda _path: False
    tracked = (_git(["ls-files"], root) or "").splitlines()
    tracked_top = {Path(name).parts[0] for name in tracked if name}
    root = Path(root)

    def _skip(path: Path) -> bool:
        try:
            rel = path.relative_to(root)
        except ValueError:
            return False
        if not rel.parts:
            return False
        # The top-level component decides it, however deep `path` itself is:
        # `git status --untracked-files=all` lists an untracked directory's
        # files individually rather than the directory, so an unversioned
        # `dist/a.tgz` must be judged by `dist`, not by its own name.
        return rel.parts[0] not in tracked_top

    return _skip


def _git(runtime_args: Sequence[str], root: Path) -> Optional[str]:
    try:
        result = subprocess.run(
            ["git", *runtime_args], cwd=str(root), capture_output=True, text=True, timeout=10
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def source_revision(root: Path, *, runtime_launch: bool = False) -> str:
    # `runtime_launch` is kept only for caller compatibility (e.g.
    # utilities/capability-route.py). The root-level filter below now applies
    # the same way regardless of its value -- see `_release_content_skip`.
    del runtime_launch
    release_marker = root / "RELEASE_VERSION"
    if release_marker.is_file() and not release_marker.is_symlink():
        try:
            version = release_marker.read_text(encoding="utf-8").strip()
        except OSError:
            version = ""
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", version):
            return f"release:{version}:{_tree_digest(root)[:12]}"
    head = _git(["rev-parse", "HEAD"], root)
    if not head:
        return "tree:" + _tree_digest(root)[:20]
    dirty = _git(["status", "--porcelain=v1", "--untracked-files=all"], root) or ""
    # A checkout identifies its versioned source plus additions to existing
    # source directories. Root-level, unversioned work outputs (e.g. an
    # unversioned `dist/` build directory) are not executable release
    # content, in either the launch checkout or the packaged copy.
    skip = _release_content_skip(root)
    dirty = "\n".join(
        line for line in dirty.splitlines()
        if not line.startswith("?? ") or not skip(root / line[3:].split(" -> ")[-1])
    )
    if not dirty:
        return head
    digest = hashlib.sha256(dirty.encode())
    for line in dirty.splitlines():
        rel = line[3:].split(" -> ")[-1]
        candidate = root / rel
        if candidate.exists() and candidate.is_file():
            try:
                digest.update(candidate.read_bytes())
            except OSError:
                pass
    return f"{head}+dirty:{digest.hexdigest()[:12]}"


def _entry(source: Path, dest: Path, surface: str, kind: str = "symlink") -> dict:
    return {
        "source": str(source),
        "dest": str(dest),
        "surface": surface,
        "kind": kind,
    }


def _children(
    source: Path,
    dest: Path,
    surface: str,
    pattern: str = "*",
    allowed: Optional[set[str]] = None,
    exclude: Optional[set[str]] = None,
) -> List[dict]:
    if not source.is_dir():
        return []
    entries = []
    for item in sorted(source.glob(pattern)):
        if exclude is not None and item.name in exclude:
            continue
        identifier = item.stem if item.is_file() else item.name
        if allowed is not None and identifier not in allowed:
            continue
        entries.append(_entry(item, dest / item.name, surface))
    return entries


def _mode_entries(source: Path, dest: Path) -> List[dict]:
    """Project every mode file individually onto its adapter-relative path."""
    if not source.is_dir():
        return []
    entries = []
    for item in sorted(source.glob("*/*.md")):
        entries.append(_entry(item, dest / item.relative_to(source), "agent"))
    return entries


_OPENCODE_V2_SERVER_IMPORT = 'from "../hearting-guards.js"'
_OPENCODE_V2_TUI_IMPORT = 'from "../../tui/hearting-tui-identity.ts"'


def _opencode_v2_plugin_entry(entrypoint: Path, server: Path, dest: Path,
                              marker: str = _OPENCODE_V2_SERVER_IMPORT) -> dict:
    """The OpenCode 2 package entry as an activation-owned file, never a link.

    OpenCode 2 drops a plugin package whose entry resolves outside the package
    directory (v2.0.32 `config/plugin/source.ts`), so a link into the bundle is
    silently never loaded. The rendered entry stays inside the package and
    imports the activated module by absolute path; each release renders a new
    import, so the config watcher sees the change. The same rendering serves the
    terminal-client package, whose `tui` entry V2 discovers under `plugins/`
    while it skips a tui.json/cli.json entry that names a plain file.
    """
    if not entrypoint.is_file():
        return _entry(entrypoint, dest, "hook_config")
    try:
        content = projector.render_opencode_plugin(entrypoint, server, marker)
    except ValueError as exc:
        raise ActivationError(str(exc)) from exc
    entry = _entry(entrypoint, dest, "hook_config", kind="render")
    entry["content"] = content
    entry["content_sha256"] = hashlib.sha256(content.encode("utf-8")).hexdigest()
    return entry


def _opencode_bootstrap_entry(bootstrap: Path, dest: Path) -> dict:
    """The OpenCode bootstrap link, or a rendered copy led by the user's own rules.

    OpenCode auto-loads only ``<config>/AGENTS.md``, so the user's rules from
    Claude's user rule folder ride in front of the bootstrap as one marked block.
    """
    rules = user_rules.block(paths.runtime_home("claude"))
    if not rules or not bootstrap.is_file():
        return _entry(bootstrap, dest, "instructions")
    try:
        content = (rules + bootstrap.read_bytes()).decode("utf-8")
    except (OSError, UnicodeError) as exc:
        raise ActivationError(f"cannot render OpenCode bootstrap with user rules: {exc}") from exc
    entry = _entry(bootstrap, dest, "instructions", kind="render")
    entry["content"] = content
    entry["content_sha256"] = hashlib.sha256(content.encode("utf-8")).hexdigest()
    entry["mode"] = 0o600  # the user's rule files are commonly private
    return entry


def _opencode_carry_notices(previous: Optional[dict], scope: str,
                            skipped: List[str]) -> List[str]:
    """After activation: say when the carry started or stopped, and newly skipped rule files.

    Start and stop follow what AGENTS.md actually is now, so a link the user put
    there never reads as carried. A skipped file is named once, not every run.
    """
    dest = paths.runtime_home("opencode", scope) / "AGENTS.md"
    switch = user_rules.switch_path()
    prior = next((item.get("kind") for item in (previous or {}).get("owned_paths", [])
                  if isinstance(item, dict) and item.get("dest") == str(dest)), None)
    try:
        carried = (not dest.is_symlink() and dest.is_file()
                   and dest.read_bytes().startswith(user_rules.BEGIN))
    except OSError:
        carried = False
    managed = (previous or {}).get("managed_config")
    reported = managed.get("opencode_user_rules_skipped") if isinstance(managed, dict) else None
    reported = reported if isinstance(reported, list) else []
    notices = [f"OpenCode user rules: skipped {note}" for note in skipped if note not in reported]
    if carried and prior != "render":
        notices.append("OpenCode AGENTS.md now starts with your Claude user rules; to stop, put "
                       f"`opencode: off` on its own line under a `user_rules:` line in {switch}")
    elif not carried and prior == "render" and not user_rules.carry_enabled():
        notices.append("OpenCode AGENTS.md no longer carries your Claude user rules "
                       f"(the `opencode` value under `user_rules:` in {switch} is not an on value)")
    return notices


def _keep_edited_opencode_bootstrap(previous: Optional[dict], scope: str):
    """Copy a user's edit of the rendered OpenCode AGENTS.md aside so activation can rewrite it.

    The file is Hearting's (its header says to edit the rules folder instead).
    The edit is kept byte for byte beside it, and activation continues instead
    of stopping on a collision. Returns ``{destination: digest of the kept
    bytes}`` (the transaction rewrites it only while it still holds them) and
    one line.
    """
    home = paths.runtime_home("opencode", scope)
    dest = home / "AGENTS.md"
    record = next((item for item in (previous or {}).get("owned_paths", [])
                   if isinstance(item, dict) and item.get("dest") == str(dest)
                   and item.get("kind") == "render"), None)
    if record is None or dest.is_symlink() or not dest.is_file():
        return {}, []
    data = dest.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if digest == record.get("content_sha256"):
        return {}, []
    kept = next((path for path in sorted(home.glob("AGENTS.md.edited-*"))
                 if path.is_file() and not path.is_symlink() and path.read_bytes() == data), None)
    if kept is None:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        kept = home / f"AGENTS.md.edited-{stamp}"
        suffix = 1
        while kept.exists() or kept.is_symlink():
            kept = home / f"AGENTS.md.edited-{stamp}-{suffix}"
            suffix += 1
        _atomic_bytes(kept, data)
    return {str(dest): digest}, [f"OpenCode AGENTS.md had edits; kept them in {kept} and rewrote the file "
                                 "(edit rules in Claude's user rule folder instead)"]


def _kernel_agents(source_root: Path) -> set[str]:
    manifest_path = source_root / harness_manifest.MANIFEST_NAME
    if not manifest_path.is_file():
        return {"memory-scout"}  # a source older than the manifest shipped this one helper
    try:
        canonical = harness_manifest.load(manifest_path)
    except harness_manifest.ManifestError as exc:
        raise ActivationError(f"invalid canonical manifest: {exc}") from exc
    return set(canonical["kernel"]["agents"])


def _native_agent_catalog(source_root: Path, runtime: str) -> set[str]:
    """Native subagent type names declared by the adapter's model config.

    `CFG_NATIVE_AGENT_CATALOG` is the source of truth that each adapter's
    sync-native-agents.py generator turns into one agent definition carrying a
    derived model+effort pin. Those definitions ship in every release, so an
    activation that projects only the kernel helpers installs none of them.
    """

    config = source_root / "adapters" / runtime / "config" / "models.conf"
    names: set[str] = set()
    try:
        text = config.read_text(encoding="utf-8")
    except OSError:
        return names
    for line in text.splitlines():
        if not line.strip().startswith("CFG_NATIVE_AGENT_CATALOG="):
            continue
        raw = line.split("=", 1)[1].strip().strip('"').strip("'")
        for token in raw.split():
            name, separator, profile = token.partition(":")
            if name and separator and profile:
                names.add(name)
    return names


def _shipped_agent_links(
    runtime: str, source_root: Path, home: Path, allowed: set[str]
) -> List[dict]:
    """Link the shipped agent definitions named in `allowed` into the runtime home."""
    if runtime == "codex":
        return _children(
            source_root / "adapters/codex/agents", home / "agents", "agent", "*.toml",
            allowed=allowed,
        )
    if runtime == "claude":
        return _children(
            source_root / "adapters/claude/agents", home / "agents", "agent", "*.md",
            allowed=allowed,
        )
    entries = []
    agent_root = source_root / "adapters/opencode/agents"
    if agent_root.is_dir():
        for item in sorted(agent_root.glob("*/*.md")):
            if item.parent.name in allowed:
                entries.append(_entry(item, home / "agents" / item.name, "agent"))
    return entries


# One renderer run per (runtime, home, active source, selected conf bytes). The
# cache lives for one process, which activates one source per runtime: the key
# names the active root, so it never needs the activated source's own code in
# this process. `status`, `activate` and the ownership scans all reach it.
_NATIVE_AGENT_PLANS: Dict[tuple, tuple] = {}
_AGENT_FILE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _bytes_sha256(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return "absent"


def _native_agent_plan_key(runtime: str, active_root: Path, home: Path) -> tuple:
    return (
        runtime, str(active_root), str(home),
        _bytes_sha256(home / "agent-config" / "models.conf"),
        _bytes_sha256(active_root / "adapters" / runtime / "config" / "models.conf"),
        # The Codex renderer fits its model pins to the providers these files select.
        _bytes_sha256(home / "config.toml"),
        tuple((path.name, _bytes_sha256(path)) for path in native_agents.codex_profile_configs(home)),
        # Its sub-agent default needs the model lists those files select (PG-13).
        tuple((str(path), _bytes_sha256(path)) if path else None
              for path in native_agents.codex_model_lists(home)),
    )


def _native_agent_entries(
    runtime: str, active_root: Path, home: Path
) -> tuple[List[dict], List[str]]:
    """Agent projection entries and report lines for one runtime home.

    The activated source's own `sync-native-agents.py --runtime-home` decides
    every agent from the `models.conf` that home selects (the user's whole-file
    copy, else the shipped file), so the renderer, formatter and model_config
    are always the activated source's. Per agent: a link to the shipped
    definition when the render equals it, an activation-owned regular file when
    it differs, nothing when the selected config withholds its model. A source
    with no renderer keeps the shipped links (`renderer-unavailable`).
    """
    projected = _kernel_agents(active_root) | _native_agent_catalog(active_root, runtime)
    renderer = active_root / "adapters" / runtime / "bin" / "sync-native-agents.py"
    if not (active_root / "utilities" / "native_agents.py").is_file() or not renderer.is_file():
        return _shipped_agent_links(runtime, active_root, home, projected), []

    key = _native_agent_plan_key(runtime, active_root, home)
    if key not in _NATIVE_AGENT_PLANS:
        if len(_NATIVE_AGENT_PLANS) > 32:
            _NATIVE_AGENT_PLANS.clear()
        _NATIVE_AGENT_PLANS[key] = _run_native_agent_plan(runtime, active_root, home, renderer, projected)
    entries, lines = _NATIVE_AGENT_PLANS[key][:2]
    return [dict(entry) for entry in entries], list(lines)


def _native_agent_default(runtime: str, active_root: Path, home: Path) -> Optional[dict]:
    """The renderer's native sub-agent role default for this home (PG-13), or None.

    A source whose renderer predates the field, or a plan that cannot run, yields None:
    the runtime then keeps its own default and nothing is written for it.
    """
    try:
        _native_agent_entries(runtime, active_root, home)
    except ActivationError:
        return None
    plan = _NATIVE_AGENT_PLANS.get(_native_agent_plan_key(runtime, active_root, home))
    value = plan[2] if plan and len(plan) > 2 else None
    if isinstance(value, dict) and value and all(
            isinstance(k, str) and isinstance(v, str) and v for k, v in value.items()):
        return dict(value)
    return None


def _run_native_agent_plan(
    runtime: str, active_root: Path, home: Path, renderer: Path, projected: set[str]
) -> tuple[List[dict], List[str]]:
    try:
        proc = subprocess.run(
            [sys.executable, str(renderer), "--runtime-home", str(home), "--json"],
            capture_output=True, text=True, timeout=60, cwd=str(active_root),
        )
        if proc.returncode != 0:
            tail = " ".join((proc.stderr or proc.stdout).strip().splitlines()[-3:])
            raise ActivationError(f"{runtime} native agent render failed: {tail[:300]}")
        plan = json.loads(proc.stdout)
        default_subagent = plan.get("default_subagent")
        rows = plan["agents"]
        static_names = set(plan["static_names"])
        if plan["schema"] != "hearting.native-agents/v1" or not isinstance(rows, list):
            raise ValueError("unexpected plan schema")
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as exc:
        raise ActivationError(f"{runtime} native agent render unusable: {exc}") from exc

    agents_dir = active_root / "adapters" / runtime / "agents"
    entries: List[dict] = []
    lines: List[str] = []
    decided: set[str] = set()
    for row in rows:
        try:
            name, status = row["name"], row["status"]
            decided.add(name)
            if status in ("shipped", "rendered"):
                dest_name, relpath = row["dest_name"], row["shipped_relpath"]
                if not _AGENT_FILE_NAME.fullmatch(dest_name) or ".." in Path(relpath).parts \
                        or Path(relpath).is_absolute():
                    raise ValueError(f"unsafe agent path for {name}")
                shipped = agents_dir / relpath
                if status == "shipped" and runtime == "codex":
                    # Codex 0.163.0 opens a role file without following links and
                    # refuses a linked one ("agent type is currently not available";
                    # log: "failed to apply role to config: Symbolic link loop"), so
                    # its agents are written as files even when they equal the shipped.
                    status, row = "rendered", {**row, "content": shipped.read_text(encoding="utf-8")}
                if status == "shipped":
                    entries.append(_entry(shipped, home / "agents" / dest_name, "agent"))
                else:
                    content = row["content"]
                    entry = _entry(shipped if shipped.is_file() else renderer,
                                   home / "agents" / dest_name, "agent", kind="render")
                    entry["content"] = content
                    entry["content_sha256"] = hashlib.sha256(content.encode("utf-8")).hexdigest()
                    entries.append(entry)
            else:
                lines.append(f"{runtime} native agent {name} {status}: {row.get('reason', '')}")
        except (KeyError, TypeError, ValueError, OSError) as exc:
            raise ActivationError(f"{runtime} native agent plan row unusable: {exc}") from exc
    # Hand-written shipped definitions the renderer never decides (an older source's Claude memory-scout).
    entries.extend(_shipped_agent_links(runtime, active_root, home, static_names))
    for name in sorted(projected - decided - static_names):
        lines.append(f"{runtime} native agent {name} not-in-selected-catalog: "
                     "the selected models.conf does not list it, so no definition is projected")
    entries.sort(key=lambda entry: entry["dest"])
    withheld = frozenset(row["name"] for row in rows if row.get("status") == "withheld")
    return entries, lines, default_subagent, withheld


def _agents_withheld_by_policy(runtime: str, active_root: Path, home: Path) -> bool:
    """The renderer's plan for this home withheld every agent its selected models.conf lists (a model the
    file makes main-session-only). A plan missing a listed agent's row, or a catalog that lists no valid
    name or has a malformed entry, does not count."""
    plan = _NATIVE_AGENT_PLANS.get(_native_agent_plan_key(runtime, active_root, home))
    try:
        cfg, _ = model_config.resolve_config(runtime, runtime=home, source_root=active_root)
    except model_config.ModelConfigError:
        return False
    tokens, problems = native_agents.catalog_tokens(cfg)
    listed = {name for name, _ in tokens}
    return bool(plan) and bool(listed) and not problems and listed <= plan[3]


def _linked_entries(
    runtime: str,
    source_root: Path,
    scope: str = "global",
) -> List[dict]:
    home = paths.runtime_home(runtime, scope)
    entries: List[dict] = []

    if runtime == "codex":
        fixed = [
            (source_root, home / "hearting", "instructions"),
            (source_root / "adapters/codex/AGENTS.md", home / "AGENTS.md", "instructions"),
            (source_root / "core", home / "agent-core", "instructions"),
            (source_root / "capabilities", home / "agent-capabilities", "instructions"),
            (source_root / "roles", home / "agent-roles", "instructions"),
            (source_root / "adapters/codex/bin", home / "agent-bin", "hook_config"),
            (source_root / "adapters/codex/hooks", home / "agent-hooks", "hook_config"),
        ]
        entries.extend(_entry(src, dst, surface) for src, dst, surface in fixed)
        entries.append(_entry(source_root / "adapters/codex/hooks/herdr-agent-state.sh",
                              home / "herdr-agent-state.sh", "hook_config", kind="copy"))
        # A real hooks.json is user-owned. The Codex driver and Herdr migration
        # merge their exact owned entries in place; projecting a whole-file
        # symlink would discard unrelated callbacks and comments.
        hooks_json = home / "hooks.json"
        if not (hooks_json.exists() and not hooks_json.is_symlink()):
            entries.append(_entry(source_root / "adapters/codex/hooks/hooks.json",
                                  hooks_json, "hook_config"))
        entries.extend(
            _mode_entries(
                source_root / "adapters/codex/modes",
                home / "agent-modes",
            )
        )
        entries.extend(
            _children(
                source_root / "adapters/codex/skills",
                home / "skills",
                "skill",
                exclude=projector.main_hidden_skills(source_root),
            )
        )
        entries.extend(_native_agent_entries(runtime, source_root, home)[0])

    elif runtime == "claude":
        fixed = [
            (source_root, home / "hearting", "instructions"),
            (source_root / "adapters/claude/CLAUDE.md", home / "CLAUDE.md", "instructions"),
            (source_root / "core", home / "core", "instructions"),
            (source_root / "capabilities", home / "capabilities", "instructions"),
            (source_root / "roles", home / "roles", "instructions"),
            (source_root / "adapters/claude/bin", home / "bin", "hook_config"),
            (source_root / "adapters/claude/tools", home / "tools", "hook_config"),
            (source_root / "adapters/claude/utilities", home / "utilities", "hook_config"),
            (source_root / "adapters/claude/scaffolds", home / "scaffolds", "hook_config"),
            (source_root / "adapters/claude/statusline.sh", home / "statusline.sh", "hook_config"),
            # Owner-name-set union (docs/INSTALL_LAYOUT.md "owner-name-set
            # reconciliation"): `harness install claude` also projects these
            # three names (projector._CLAUDE_SYMLINK_NAMES). Once activation
            # exists it takes over the union so the same active_root/bundle
            # backs every harness-owned Claude symlink instead of leaving a
            # mixed layout where some names still point at the installer's
            # separate `claude_setting/` projection.
            (source_root / "README.md", home / "README.md", "instructions"),
            (source_root / "manifest.json", home / "manifest.json", "instructions"),
            (source_root / "adapters/claude/loops", home / "loops", "hook_config"),
        ]
        entries.extend(_entry(src, dst, surface) for src, dst, surface in fixed)
        # agent-modes runtime surface retired with the team agents: the unit catalog is
        # already projected through the wholesale `roles` entry (home/roles/units).
        entries.extend(
            _children(
                source_root / "adapters/claude/skills",
                home / "skills",
                "skill",
                exclude=projector.main_hidden_skills(source_root),
            )
        )
        entries.extend(_native_agent_entries(runtime, source_root, home)[0])
        entries.extend(
            _children(source_root / "adapters/claude/hooks", home / "hooks", "hook_config",
                      exclude={"herdr-agent-state.sh"})
        )
        entries.append(_entry(source_root / "hooks/herdr-agent-state.sh",
                              home / "hooks/herdr-agent-state.sh", "hook_config", kind="copy"))

    elif runtime == "opencode":
        entries.append(_entry(source_root, home / "hearting", "instructions"))
        entries.append(_opencode_bootstrap_entry(
            source_root / "adapters/opencode/AGENTS.md", home / "AGENTS.md"))
        fixed = [
            (source_root / "core", home / "agent-core", "instructions"),
            (source_root / "capabilities", home / "agent-capabilities", "instructions"),
            (source_root / "roles", home / "agent-roles", "instructions"),
        ]
        entries.extend(_entry(src, dst, surface) for src, dst, surface in fixed)
        entries.extend(
            _children(
                source_root / "adapters/opencode/skills",
                home / "skills",
                "skill",
                exclude=(projector.main_hidden_skills(source_root)
                         | projector.main_hidden_skills(source_root, "explicit_only_skill_names")),
            )
        )
        entries.extend(_native_agent_entries(runtime, source_root, home)[0])
        entries.extend(
            _children(
                source_root / "adapters/opencode/commands",
                home / "commands",
                "skill",
                "*.md",
            )
        )
        guard = projector.opencode_guard_layout(source_root, home, scope)
        if guard["issues"] and guard["generation"] != "unknown":
            raise ActivationError("; ".join(guard["issues"]))
        for planned in guard["entries"]:
            entry = dict(planned, kind=planned["action"], surface="hook_config")
            entry.pop("action")
            entries.append(entry)
        herdr_plugin = source_root / "adapters/opencode/plugins/herdr-agent-state.js"
        entries.append(_entry(herdr_plugin, home / "plugins/herdr-agent-state.js", "hook_config", kind="copy"))
        tui_entry = source_root / "adapters/opencode/tui/hearting-tui-identity.ts"
        entries.append(_entry(tui_entry, home / "tui/hearting-tui-identity.ts", "hook_config"))
        route_status = source_root / "adapters/opencode/tui/hearting-route-status.tsx"
        if route_status.is_file():
            entries.append(_entry(route_status, home / "tui/hearting-route-status.tsx", "hook_config"))
        tui_v2 = source_root / "adapters/opencode/plugins/hearting-tui-identity/tui.ts"
        entries.append(_opencode_v2_plugin_entry(
            tui_v2, tui_entry, home / "plugins/hearting-tui-identity/tui.ts",
            marker=_OPENCODE_V2_TUI_IMPORT))
        shell_tui = source_root / "adapters/opencode/tui/hearting-session-shell.js"
        entries.append(_entry(shell_tui, home / "plugins/hearting-session-shell/tui.js", "hook_config", kind="copy"))
        herdr_tui = source_root / "adapters/opencode/tui/herdr-tui-session.js"
        entries.append(_entry(herdr_tui, home / "herdr-tui-session.js", "hook_config", kind="copy"))
        herdr_tui_v2 = source_root / "adapters/opencode/tui/herdr-opencode/tui.js"
        entries.append(_entry(herdr_tui_v2, home / "herdr-opencode/tui.js", "hook_config", kind="copy"))
        # Owned scoped TUI config: dormant until an owned launch points
        # OPENCODE_TUI_CONFIG at it. Never auto-read (the loader only reads
        # tui.json/tui.jsonc by name), never merged into user files.
        owned_tui = source_root / "adapters/opencode/tui/owned-tui.json"
        entries.append(_entry(owned_tui, home / "tui/hearting-owned-tui.json", "hook_config"))
        owned_cli = source_root / "adapters/opencode/tui/owned-cli.json"
        entries.append(_entry(owned_cli, home / "tui/hearting-owned-cli.json", "hook_config"))
    else:
        raise ActivationError(f"unsupported runtime: {runtime}")

    existing = [entry for entry in entries if entry.get("guard") or Path(entry["source"]).exists()]
    if runtime == "claude" and not (
        source_root / "adapters/claude/statusline.sh"
    ).is_file():
        raise ActivationError(
            f"source {source_root} lacks Claude statusline.sh activation surface"
        )
    required_surfaces = {"instructions", "skill", "agent", "hook_config"}
    # The agent surface is the native agent files (Codex mode files do not stand in for them), or a plan
    # whose selected models.conf withholds every agent it lists: an empty surface by that policy only.
    present_surfaces = {entry["surface"] for entry in existing
                        if entry["surface"] != "agent" or Path(entry["dest"]).parent == home / "agents"}
    if "agent" not in present_surfaces and _agents_withheld_by_policy(runtime, source_root, home):
        present_surfaces.add("agent")
    missing = sorted(required_surfaces - present_surfaces)
    if missing:
        raise ActivationError(
            f"source {source_root} lacks {runtime} activation surfaces: {','.join(missing)}"
        )
    return existing


def _bundle_ignore(source_root: Path, skip: Callable[[Path], bool]) -> Callable[[str, List[str]], set]:
    # `copytree`'s `ignore` is called once per visited directory; the release-
    # content filter only applies at the root call (`skip` already refuses
    # anything below the top level), matching `_release_content_skip`.
    root_str = str(source_root)

    def _ignore(directory: str, names: List[str]) -> set:
        ignored = {name for name in names if name in _IGNORE_NAMES}
        if directory == root_str:
            ignored.update(name for name in names if skip(source_root / name))
        return ignored

    return _ignore


def _validate_source_symlinks(source_root: Path) -> None:
    """Activation sources may keep relative in-repo links, never outside links."""
    for directory, dirnames, filenames in os.walk(source_root, followlinks=False):
        dirnames[:] = [name for name in dirnames if name not in _IGNORE_NAMES]
        for name in list(dirnames) + filenames:
            item = Path(directory) / name
            if not item.is_symlink():
                continue
            raw = os.readlink(item)
            if os.path.isabs(raw):
                raise ActivationError(f"activation source has absolute symlink: {item} -> {raw}")
            try:
                target = item.resolve(strict=False)
            except RuntimeError as exc:
                raise ActivationError(f"activation source has a symlink cycle: {item}") from exc
            try:
                target.relative_to(source_root)
            except ValueError as exc:
                raise ActivationError(
                    f"activation source symlink escapes source root: {item} -> {raw}"
                ) from exc


def _managed_release_source(source_root: Path, revision: str) -> bool:
    """True when the activation source is an immutable managed release.

    `source_revision()` returns a `release:<version>:<digest>` revision only for a
    tree carrying a real `RELEASE_VERSION` marker, which is exactly the shape the
    release publisher produces and never what a dev checkout produces. That is the
    one signal for "this tree is already immutable and versioned", so it is also
    the condition under which copying it a second time buys nothing.
    """
    return revision.startswith("release:") and (source_root / "RELEASE_VERSION").is_file()


# destructive-ok: reason=publish or discard one immutable runtime bundle staging tree; boundary=one revision bundle and sibling staging directory below runtime state
def _build_bundle(runtime: str, source_root: Path, revision: str, scope: str) -> Path:
    """Materialize the packaged runtime root for one revision.

    An immutable managed release is *linked*, not copied. `packaged` was designed
    (e681b454, 2026-07-14) to give a runtime a checkout-independent immutable root
    back when the only alternative was a live dev checkout; the managed release
    tree now provides exactly that, per version, on its own. Copying it again
    produced a second path for one content, and `resolve_agent_home()` ranks the
    runtime's own bundle pointer above the managed `current` pointer -- so codex
    and opencode resolved AGENT_HOME to the bundle while the dispatch registry
    sealed `launch_home` at the release, and every launch without an explicit
    AGENT_HOME failed `launch-runtime-root-mismatch` (defect Q). The validity test
    asked "is this a hearting root?" and never "is it the same root everyone else
    agreed on".

    A link makes those two paths one filesystem object, so the question cannot be
    answered two ways. A dev checkout keeps the copy: it is mutable, so a bundle
    still has to freeze it.
    """
    if "+dirty:" in revision:
        raise ActivationError("packaged activation refuses a dirty git source")
    state_dir = paths.harness_state_dir(runtime, scope)
    _validate_source_symlinks(source_root)
    skip = _release_content_skip(source_root)
    key = re.sub(r"[^A-Za-z0-9._-]+", "-", revision)[:48]
    key += "-" + _tree_digest(source_root, skip=skip)[:12]
    bundle = state_dir / "bundles" / key
    bundle_source = bundle / "source"
    metadata_path = bundle / "bundle.json"
    linked = _managed_release_source(source_root, revision)
    _prune_dead_release_bundles(runtime, scope, bundle)
    if metadata_path.exists() and bundle_source.is_dir():
        metadata = _load_json(metadata_path) or {}
        if bool(metadata.get("source_link")) == linked and (
            metadata.get("source_revision") == revision
        ):
            if linked:
                # The link target is the identity; re-walking the tree would only
                # re-derive the release digest the key already carries.
                if bundle_source.is_symlink() and _same_tree(bundle_source, source_root):
                    return bundle_source
            elif metadata.get("checksum") == _tree_digest(bundle_source):
                return bundle_source

    staging = state_dir / "bundles" / (".staging-" + uuid.uuid4().hex)
    staging_source = staging / "source"
    if runtime == "codex":      # the bundle store is the first thing a packaged activation writes there
        codex_tui_config.ensure_codex_home(paths.runtime_home(runtime, scope))
    staging.parent.mkdir(parents=True, exist_ok=True)
    try:
        if linked:
            staging.mkdir(parents=True, exist_ok=True)
            os.symlink(source_root, staging_source, target_is_directory=True)
        else:
            shutil.copytree(
                source_root,
                staging_source,
                symlinks=True,
                ignore=_bundle_ignore(source_root, skip),
            )
        _atomic_json(
            staging / "bundle.json",
            {
                "schema": SCHEMA,
                "runtime": runtime,
                "source_root": str(source_root),
                "source_revision": revision,
                "source_link": linked,
                "checksum": _tree_digest(staging_source),
                "created_at": _utc_now(),
                "external_dependencies": [],
            },
        )
        if bundle.exists():
            # rmtree never follows a symlink into its target, so discarding a
            # linked bundle removes the link and leaves the release alone.
            shutil.rmtree(bundle)
        os.replace(staging, bundle)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return bundle_source


def _prune_dead_release_bundles(runtime: str, scope: str, keep: Path) -> None:
    """Retire linked bundles whose managed release no longer exists.

    A linked bundle is one symlink to its release, so once that release is
    removed the bundle holds nothing but a dangling link. Only a plain bundle
    directory that this activation marked `source_link` is eligible; copied
    bundles, staging directories, foreign entries, bundles whose link still
    resolves and the recorded active bundle are left alone. Cleanup is best
    effort and never fails an activation.
    """
    try:
        state_dir = paths.harness_state_dir(runtime, scope)
        bundles = state_dir / "bundles"
        if not bundles.is_dir() or bundles.is_symlink():
            return
        active = (_load_json(_state_path(runtime, scope)) or {}).get("active_root")
        active_bundle = Path(active).parent if isinstance(active, str) and active else None
        keep_root = keep.resolve(strict=False)
        active_root = active_bundle.resolve(strict=False) if active_bundle else None
        for entry in sorted(bundles.iterdir()):
            try:
                if entry.name.startswith(".") or entry.is_symlink() or not entry.is_dir():
                    continue
                if entry.resolve(strict=False) in {keep_root, active_root}:
                    continue
                source = entry / "source"
                metadata_path = entry / "bundle.json"
                if not source.is_symlink() or metadata_path.is_symlink() or not metadata_path.is_file():
                    continue
                if {child.name for child in entry.iterdir()} != {"source", "bundle.json"}:
                    continue
                metadata = _load_json(metadata_path)
                if not metadata or (
                    metadata.get("schema") != SCHEMA
                    or metadata.get("runtime") != runtime
                    or metadata.get("source_link") is not True
                    or not isinstance(metadata.get("source_root"), str)
                    or not isinstance(metadata.get("source_revision"), str)
                    or not metadata["source_revision"].startswith("release:")
                    or not isinstance(metadata.get("checksum"), str)
                ):
                    continue
                if source.resolve(strict=False) != Path(metadata["source_root"]).resolve(strict=False):
                    continue
                try:
                    source.stat()
                except FileNotFoundError:
                    pass
                except OSError:
                    continue
                else:
                    continue
                # destructive-ok: reason=retire one linked runtime bundle whose release was removed; boundary=one real bundle directory below runtime state bundles holding only its exact source and bundle metadata entries
                _remove_path(entry)
            except Exception:
                continue
    except Exception:
        return


def _desired_entries(
    runtime: str,
    mode: str,
    source_root: Path,
    active_root: Path,
    revision: str,
    scope: str,
) -> List[dict]:
    # Both modes use native runtime discovery.  Only the source changes: live
    # repo for linked, immutable local bundle for packaged.
    return _linked_entries(runtime, active_root, scope)


def _native_present(runtime: str, scope: str = "global") -> bool:
    home = paths.runtime_home(runtime, scope)
    state = _load_json(_state_path(runtime, scope))
    if state:
        for item in state.get("owned_paths", []):
            dest = Path(item.get("dest", ""))
            if dest.is_symlink() and item.get("surface") in {
                "instructions", "skill", "agent", "hook_config"
            }:
                return True
    candidates = []
    if runtime == "codex":
        candidates.extend((home / "skills").glob("*"))
        candidates.extend((home / "agents").glob("*.toml"))
    elif runtime == "claude":
        candidates.extend((home / "skills").glob("*"))
        candidates.extend((home / "agents").glob("*.md"))
    elif runtime == "opencode":
        candidates.extend((home / "skills").glob("*"))
        candidates.append(home / "plugins/hearting-guards.js")
        candidates.append(home / "plugins/hearting-guards/index.ts")
        layout = projector.opencode_guard_layout(paths.agent_home(), home, scope)
        if not projector.opencode_guard_health(layout) and any(
            entry["action"] == "render" and Path(entry["dest"]).is_file()
            for entry in layout["entries"]
        ):
            return True
    for candidate in candidates:
        if not candidate.is_symlink():
            continue
        if _native_harness_target(runtime, candidate):
            return True
    return False


def _native_harness_target(runtime: str, candidate: Path) -> bool:
    """Recognize only a canonical harness projection, never a path substring."""
    return projector.native_harness_target(runtime, candidate)


def _link_text_is_harness_shaped(runtime: str, candidate: Path) -> bool:
    """Whether a dangling link's own text names a harness tree.

    Only for links whose target root is already gone, so the manifest check in
    `_native_harness_target` cannot see them: the readlink text of an older
    installer's link still carries the canonical adapters/<runtime>/ or
    <runtime>_setting/ segment. Naming evidence only — discovery names such
    links, it never proves a user did not make them."""
    try:
        text = os.readlink(candidate)
    except OSError:
        return False
    segments = (f"/adapters/{runtime}/", f"/{runtime}_setting/")
    return any(segment in text for segment in segments)


def _discovered_harness_links(runtime: str, scope: str = "global") -> set[Path]:
    """Find bounded native links left by this or an older harness installer."""
    home = paths.runtime_home(runtime, scope)
    patterns = {
        "codex": ("skills/*", "agents/*.toml", "agent-modes/*/*.md"),
        "claude": ("skills/*", "agents/*.md", "agent-modes/*/*.md"),
        # The singular agent/ and command/ trees are the current OpenCode
        # projection dirs (projector._OPENCODE_TABLE); the plural spellings and
        # the root agent-* leaves are what older installers left. All of them
        # must be visible or status reads fresh over stale leftovers.
        "opencode": ("skills/*", "agents/*.md", "commands/*.md",
                     "agent/*/*.md", "agent/*.md", "command/*.md",
                     "agent-*", "agent-*/*.md"),
    }[runtime]
    found: set[Path] = set()
    for pattern in patterns:
        for candidate in home.glob(pattern):
            if candidate.is_symlink() and (
                    _native_harness_target(runtime, candidate)
                    or _link_text_is_harness_shaped(runtime, candidate)):
                found.add(candidate)
    return found


def _unexpected_harness_links(
    runtime: str, desired: List[dict], scope: str = "global",
    recorded: Iterable[str] = (),
) -> List[Path]:
    # A recorded dest is activation's own bookkeeping (status reads its
    # staleness as missing and refresh removes it); counting it here too
    # would report the same leftover twice, as a duplicate.
    desired_paths = {Path(item["dest"]) for item in desired}
    recorded_paths = {Path(dest) for dest in recorded if dest}
    return sorted(
        _discovered_harness_links(runtime, scope) - desired_paths - recorded_paths,
        key=lambda item: str(item),
    )


def _opencode_config_paths(scope: str = "global") -> List[Path]:
    result = []
    directory = paths.runtime_home("opencode", scope)
    for name in ("opencode.jsonc", "opencode.json"):
        config = directory / name
        if config.is_symlink():
            raise ActivationError(f"runtime config must not be a symlink: {config}")
        result.append(config)
    return result


def _opencode_npm_present(scope: str = "global") -> bool:
    for config in _opencode_config_paths(scope):
        if not config.is_file():
            continue
        data = _read_opencode_config(config)
        for key in ("plugin", "plugins"):
            values = data.get(key)
            if isinstance(values, list) and any(
                _is_harness_npm_plugin_entry(value) for value in values
            ):
                return True
    return False


def _opencode_jsonc_harness_present(scope: str = "global") -> bool:
    for config in _opencode_config_paths(scope):
        if config.suffix != ".jsonc" or not config.is_file():
            continue
        data = _read_opencode_config(config)
        for key in ("plugin", "plugins"):
            values = data.get(key)
            if isinstance(values, list) and any(
                _is_harness_npm_plugin_entry(value) for value in values
            ):
                return True
    return False


def _jsonc_without_comments(text: str) -> str:
    """Remove JSONC comments without interpreting comment text as config."""
    output: List[str] = []
    index = 0
    in_string = False
    escaped = False
    while index < len(text):
        char = text[index]
        if in_string:
            output.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            index += 1
            continue
        if char == '"':
            in_string = True
            output.append(char)
            index += 1
            continue
        if char == "/" and index + 1 < len(text) and text[index + 1] == "/":
            output.extend((" ", " "))
            index += 2
            while index < len(text) and text[index] not in "\r\n":
                output.append(" ")
                index += 1
            continue
        if char == "/" and index + 1 < len(text) and text[index + 1] == "*":
            output.extend((" ", " "))
            index += 2
            closed = False
            while index < len(text):
                if text[index] == "*" and index + 1 < len(text) and text[index + 1] == "/":
                    output.extend((" ", " "))
                    index += 2
                    closed = True
                    break
                output.append(text[index] if text[index] in "\r\n" else " ")
                index += 1
            if not closed:
                raise ActivationError("invalid OpenCode JSONC: unterminated block comment")
            continue
        output.append(char)
        index += 1
    return "".join(output)


def _json_without_trailing_commas(text: str) -> str:
    output: List[str] = []
    index = 0
    in_string = False
    escaped = False
    while index < len(text):
        char = text[index]
        if in_string:
            output.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            index += 1
            continue
        if char == '"':
            in_string = True
            output.append(char)
            index += 1
            continue
        if char == ",":
            lookahead = index + 1
            while lookahead < len(text) and text[lookahead].isspace():
                lookahead += 1
            if lookahead < len(text) and text[lookahead] in "]}":
                index += 1
                continue
        output.append(char)
        index += 1
    return "".join(output)


def _read_opencode_config(config: Path) -> dict:
    try:
        text = config.read_text(encoding="utf-8")
        if config.suffix == ".jsonc":
            text = _json_without_trailing_commas(_jsonc_without_comments(text))
        data = json.loads(text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ActivationError(f"invalid OpenCode config: {config}: {exc}") from exc
    if not isinstance(data, dict):
        raise ActivationError(f"invalid OpenCode config object: {config}")
    return data


def _opencode_plugin_name(value) -> Optional[str]:
    if isinstance(value, str):
        return value
    if (
        isinstance(value, list)
        and len(value) == 2
        and isinstance(value[0], str)
        and isinstance(value[1], dict)
    ):
        return value[0]
    return None


def _is_harness_npm_plugin_entry(value) -> bool:
    name = _opencode_plugin_name(value)
    return name is not None and _is_harness_npm_plugin(name)


def _is_harness_npm_plugin(value: str) -> bool:
    token = value.rstrip("/").rsplit("/", 1)[-1].lower()
    return bool(re.match(r"^hearting(?:-opencode)?(?:@[^/]*)?$", token))


def _config_path(runtime: str, scope: str, *parts: str) -> Path:
    path = paths.runtime_home(runtime, scope).joinpath(*parts)
    _ensure_runtime_destination(runtime, path, scope)
    if path.is_symlink() and not (runtime == "codex" and parts == ("config.toml",)):
        raise ActivationError(f"runtime config must not be a symlink: {path}")
    return path


def _ensure_owned_destination(runtime: str, dest: Path, scope: str) -> None:
    if runtime == "codex":
        config = paths.runtime_home(runtime, scope) / "config.toml"
        if config.is_symlink():
            try:
                if dest == config.resolve(strict=False):
                    return
            except (OSError, RuntimeError) as exc:
                raise ActivationError(f"cannot resolve Codex config target: {config}: {exc}") from exc
    _ensure_runtime_destination(runtime, dest, scope)


def _codex_plugin_ranges(lines: List[str]) -> List[tuple[int, int]]:
    header = re.compile(r'^\s*\[plugins\."?([^"\]]+)"?\]\s*(?:#.*)?$')
    table = re.compile(r"^\s*\[")
    starts = []
    for index, line in enumerate(lines):
        match = header.match(line.rstrip("\r\n"))
        if match and match.group(1).split("@", 1)[0] == "hearting-codex":
            starts.append(index)
    ranges = []
    for start in starts:
        end = len(lines)
        for index in range(start + 1, len(lines)):
            if table.match(lines[index]):
                end = index
                break
        ranges.append((start, end))
    return ranges


def _codex_plugin_active(scope: str = "global") -> bool:
    config = _config_path("codex", scope, "config.toml")
    if not config.is_file():
        return False
    try:
        lines = config.read_text(encoding="utf-8").splitlines(keepends=True)
    except (OSError, UnicodeDecodeError):
        return False
    enabled = re.compile(r"^\s*enabled\s*=\s*(true|false)\b", re.IGNORECASE)
    for start, end in _codex_plugin_ranges(lines):
        values = [enabled.match(lines[index]) for index in range(start + 1, end)]
        values = [match.group(1).lower() for match in values if match]
        if not values or values[-1] == "true":
            return True
    return False


def _claude_plugins_path(scope: str = "global") -> Path:
    return _config_path("claude", scope, "plugins", "installed_plugins.json")


def _claude_plugin_active(scope: str = "global") -> bool:
    registry = _claude_plugins_path(scope)
    if registry.is_file():
        try:
            data = json.loads(registry.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            data = None
        plugins = data.get("plugins", {}) if isinstance(data, dict) else {}
        if isinstance(plugins, dict) and any(
            key.split("@", 1)[0] == "hearting-claude" for key in plugins
        ):
            return True
    settings = _config_path("claude", scope, "settings.json")
    if not settings.is_file():
        return False
    try:
        data = json.loads(settings.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False
    enabled = data.get("enabledPlugins", {}) if isinstance(data, dict) else {}
    return isinstance(enabled, dict) and any(
        key.split("@", 1)[0] == "hearting-claude" and value is not False
        for key, value in enabled.items()
    )


def _claude_hook_source(active_root: Path) -> Path:
    source = active_root / "adapters/claude/settings.json"
    if not source.is_file():
        raise ActivationError(f"Claude hook settings source missing: {source}")
    return source


def _json_object_from_bytes(raw: bytes, path: Path, label: str) -> dict:
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ActivationError(f"invalid {label}: {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ActivationError(f"invalid {label} object: {path}")
    return data


def _read_json_object(path: Path, label: str) -> dict:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ActivationError(f"invalid {label}: {path}: {exc}") from exc
    return _json_object_from_bytes(raw, path, label)


def _claude_global_config_path() -> Path:
    """Claude's global config file: `$CLAUDE_CONFIG_DIR/.claude.json`, else `~/.claude.json`."""
    if os.environ.get("CLAUDE_CONFIG_DIR"):
        return paths.runtime_home("claude") / ".claude.json"
    return Path.home() / ".claude.json"


def _claude_managed_values(source: dict) -> dict:
    statusline = source.get("statusLine")
    if (
        not isinstance(statusline, dict)
        or statusline.get("type") != "command"
        or statusline.get("command") != CLAUDE_STATUSLINE_COMMAND
        or (
            "refreshInterval" in statusline
            and (
                not isinstance(statusline["refreshInterval"], int)
                or isinstance(statusline["refreshInterval"], bool)
                or statusline["refreshInterval"] <= 0
            )
        )
    ):
        raise ActivationError("Claude settings source has no valid statusLine command")
    auto_memory_enabled = source.get("autoMemoryEnabled")
    if not isinstance(auto_memory_enabled, bool):
        raise ActivationError("Claude settings source has no valid autoMemoryEnabled")
    managed_env = {}
    if CLAUDE_MANAGED_ENV_KEYS:
        source_env = source.get("env")
        if not isinstance(source_env, dict):
            raise ActivationError("Claude settings source has no env object")
        for key in CLAUDE_MANAGED_ENV_KEYS:
            value = source_env.get(key)
            if not isinstance(value, str):
                raise ActivationError(f"Claude settings source has no valid env.{key}")
            managed_env[key] = value
    values = {
        "statusLine": statusline,
        "autoMemoryEnabled": auto_memory_enabled,
        "idleCompaction": False,
        "env": managed_env,
    }
    if isinstance(source.get("attribution"), dict):
        values["attribution"] = source["attribution"]
    return values


def _normalize_claude_hook_command(command):
    """Normalize only Claude's two managed config-root spellings for identity."""
    if not isinstance(command, str):
        return command
    return command.replace(
        "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/", "$HOME/.claude/"
    )


def _claude_hook_group_identity(item) -> str:
    """Serialize a previous group while treating only root spelling as equal."""
    if not isinstance(item, dict) or not isinstance(item.get("hooks"), list):
        return json.dumps(item, sort_keys=True)
    normalized = dict(item)
    hooks = []
    for hook in item["hooks"]:
        if isinstance(hook, dict) and isinstance(hook.get("command"), str):
            normalized_hook = dict(hook)
            normalized_hook["command"] = _normalize_claude_hook_command(
                hook["command"]
            )
            hooks.append(normalized_hook)
        else:
            hooks.append(hook)
    normalized["hooks"] = hooks
    return json.dumps(normalized, sort_keys=True)


def _recorded_hook_keys(entries):
    """Event-local identities: the exact matcher and command previously recorded."""
    return {(group.get("matcher"), hook.get("command"))
            for group in entries if isinstance(group, dict) and isinstance(group.get("hooks"), list)
            for hook in group["hooks"] if isinstance(hook, dict)
            and isinstance(hook.get("command"), str)}


def _respell_claude_managed_hooks(entries: list, source_entries: list, *,
                                  recorded=(), **_unused) -> tuple[list, bool]:
    """Only a recorded exact command may change its equivalent config spelling."""
    source = {(g.get("matcher"), _normalize_claude_hook_command(h.get("command"))): h.get("command")
              for g in source_entries if isinstance(g, dict)
              for h in g.get("hooks", []) if isinstance(h, dict)
              and isinstance(h.get("command"), str)}
    import copy
    result = copy.deepcopy(entries)
    changed = False
    for group in result:
        if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
            continue
        for hook in group["hooks"]:
            if not isinstance(hook, dict) or not isinstance(hook.get("command"), str):
                continue
            command = hook["command"]
            if (group.get("matcher"), command) not in recorded:
                continue
            replacement = source.get((group.get("matcher"), _normalize_claude_hook_command(command)))
            if replacement is not None and replacement != command:
                hook["command"] = replacement
                changed = True
    return (result if changed else entries), changed


def _hook_keys(item) -> List[str]:
    """Which hooks a group runs: one key per hook, its matcher plus command.

    Timeout, async and other per-hook knobs are the user's to tune, and a user
    may drop one hook from a group. Comparing whole groups made any such group
    look foreign, so each install appended the template copy again and the
    hooks ran twice.
    """
    if not isinstance(item, dict):
        return [json.dumps(item, sort_keys=True)]
    hooks = item.get("hooks")
    return [
        json.dumps([
            item.get("matcher"),
            _normalize_claude_hook_command(hook.get("command", ""))
            if isinstance(hook, dict) else json.dumps(hook, sort_keys=True),
        ])
        for hook in (hooks if isinstance(hooks, list) else [])
    ]


def _event_hook_keys(entries) -> set:
    return {key for item in (entries if isinstance(entries, list) else []) for key in _hook_keys(item)}


def _without_hooks(entries: list, drop: set) -> list:
    """Remove the hooks whose key is in drop; a group left empty goes too."""
    kept = []
    for item in entries:
        if not isinstance(item, dict) or not isinstance(item.get("hooks"), list):
            if not set(_hook_keys(item)) & drop:
                kept.append(item)
            continue
        hooks = [
            hook
            for hook, key in zip(item["hooks"], _hook_keys(item))
            if key not in drop
        ]
        if len(hooks) == len(item["hooks"]):
            kept.append(item)
        elif hooks:
            kept.append(dict(item, hooks=hooks))
    return kept


def _recorded_old_dispatcher(command, previous):
    """Missing run-hook under a root explicitly recorded by the prior install."""
    import shlex
    if not isinstance(previous, dict) or not isinstance(command, str):
        return False
    # Avoid treating shell expansions, wrappers, pipelines or arguments as executable paths.
    if re.search(r"[\n\r$`;&|<>\\]", command):
        return False
    try:
        parts = shlex.split(command)
    except ValueError:
        return False
    if parts and parts[0] == "sh":
        parts = parts[1:]
    if not parts or not Path(parts[0]).is_absolute():
        return False
    # The roots the prior activation state really records (see the state written
    # by activate: `active_root` is the runtime root, `source_root` the tree it
    # was activated from); nothing is inferred from paths or manifests.
    for key in ("active_root", "source_root"):
        root = previous.get(key)
        if isinstance(root, str) and Path(root).is_absolute():
            script = Path(root) / "hooks" / "run-hook.sh"
            if parts[0] == str(script):
                try:
                    script.stat()
                except FileNotFoundError:
                    return True
                except OSError:
                    return False
    return False


def _stale_claude_hook_events(active_root: Path, actual_hooks: dict, scope: str) -> List[str]:
    """Name unrecognized hook commands; their shape is a hint, never deletion authority."""
    try:
        source = _read_json_object(_claude_hook_source(active_root), "Claude hook source")
    except ActivationError:
        return []
    expected = source.get("hooks") or {}
    found = []
    for event, groups in actual_hooks.items():
        if not isinstance(groups, list):
            continue
        source_keys = _recorded_hook_keys(expected.get(event, []))
        for group in groups:
            if not isinstance(group, dict):
                continue
            for hook in group.get("hooks", []):
                command = hook.get("command") if isinstance(hook, dict) else None
                normalized = (group.get("matcher"), _normalize_claude_hook_command(command))
                normalized_source = {(matcher, _normalize_claude_hook_command(cmd))
                                     for matcher, cmd in source_keys}
                if (isinstance(command, str) and "/hooks/" in command
                        and normalized not in normalized_source):
                    found.append(f"{event}: {command}")
    return found


def _merge_claude_settings_once(
    active_root: Path, previous: Optional[dict], scope: str = "global", *,
    context_window: str | None = None, context_only: bool = False,
    config_path: Path | None = None, native_locked: bool = False,
) -> dict:
    if context_only:
        config = config_path or _config_path("claude", scope, "settings.json")
        key = "CLAUDE_CODE_AUTO_COMPACT_WINDOW"
        desired = str(context_window) if context_window is not None else None
        def read_settings():
            data = _read_json_object(config, "Claude settings") if config.exists() else {}
            env = data.get("env", {})
            if not isinstance(env, dict):
                raise ActivationError(f"Claude settings env is not an object: {config}")
            return data, key in env, env.get(key), "env" in data

        data, present, before, env_present = read_settings()
        changed = desired is not None and before != desired
        if changed:
            if not native_locked:
                with safe_fs.TargetLock(config):
                    data, present, before, env_present = read_settings()
                    changed = before != desired
                    if changed:
                        env = data.get("env", {})
                        env[key] = desired
                        data["env"] = env
                        _atomic_json(config, data)
            else:
                env = data.get("env", {})
                env[key] = desired
                data["env"] = env
                _atomic_json(config, data)
        from native_context import CONTEXT_PREFIX, _native_key_record
        record = (_native_key_record(previous, "claude", present, before, desired,
                                     extra={"env_present": env_present})
                  if desired is not None else None)
        return {"kind": "claude-context-window-projected", "path": str(config),
                "previous_context_window": before, "context_changed": changed,
                "native_context": {"claude": {"keys": {f"env.{key}": record}}} if record else None,
                "managed_values": {"env": {key: desired}} if desired is not None else {},
                "report_lines": ([f"{CONTEXT_PREFIX} claude {before or 'unset'} -> {desired} tokens",
                                  f"settings: {config}"] if changed else [])}
    source = _read_json_object(_claude_hook_source(active_root), "Claude hook source")
    source_hooks = source.get("hooks")
    if not isinstance(source_hooks, dict) or not source_hooks:
        raise ActivationError("Claude hook source has no hooks object")
    import claude_settings_config
    rewake_lines = claude_settings_config.rewake_lines()
    source_hooks = claude_settings_config.hooks_in_user_language(source_hooks, rewake_lines)
    desired_values = _claude_managed_values(source)
    if context_window is not None:
        desired_values["env"]["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = str(context_window)
    config = config_path or _config_path("claude", scope, "settings.json")
    original, sealed = _read_settings_once(config)
    data = _json_object_from_bytes(original, config, "Claude settings") if original is not None else {}
    context_key = "CLAUDE_CODE_AUTO_COMPACT_WINDOW"
    original_env = data.get("env", {})
    context_present = isinstance(original_env, dict) and context_key in original_env
    context_before = original_env.get(context_key) if isinstance(original_env, dict) else None
    env_container_present = "env" in data
    if context_window is not None and "env" in data and not isinstance(data.get("env"), dict):
        raise ActivationError(f"Claude settings env is not an object: {config}")
    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ActivationError(f"Claude settings hooks is not an object: {config}")
    changed = False
    added = 0
    previous_hooks = (previous or {}).get("managed_config", {}).get("claude_hooks", {})
    if not isinstance(previous_hooks, dict):
        previous_hooks = {}
    stale_hook_events = []
    for event, groups in list(hooks.items()):
        if not isinstance(groups, list):
            continue
        old_groups = previous_hooks.get(event, [])
        new_groups = source_hooks.get(event, [])
        recorded = _recorded_hook_keys(old_groups)
        desired = _recorded_hook_keys(new_groups)
        previous_by_key = {(g.get("matcher"), h.get("command")): h
                           for g in old_groups if isinstance(g, dict)
                           and isinstance(g.get("hooks"), list)
                           for h in g["hooks"] if isinstance(h, dict)
                           and isinstance(h.get("command"), str)}
        desired_by_key = {(g.get("matcher"), _normalize_claude_hook_command(h.get("command"))): h
                          for g in new_groups if isinstance(g, dict)
                          and isinstance(g.get("hooks"), list)
                          for h in g["hooks"] if isinstance(h, dict)
                          and isinstance(h.get("command"), str)}
        remaining = []
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                remaining.append(group)
                continue
            kept = []
            for hook in group["hooks"]:
                command = hook.get("command") if isinstance(hook, dict) else None
                identity = (group.get("matcher"), command)
                equivalent = (group.get("matcher"), _normalize_claude_hook_command(command))
                desired_equivalent = {(matcher, _normalize_claude_hook_command(cmd))
                                      for matcher, cmd in desired}
                drop = isinstance(command, str) and identity not in desired and (
                    (identity in recorded and equivalent not in desired_equivalent)
                    or _recorded_old_dispatcher(command, previous))
                if drop:
                    stale_hook_events.append(event)
                else:
                    # An untouched registration takes the release's; one the user tuned
                    # only has Hearting's own line follow the declared language.
                    replacement = desired_by_key.get(equivalent)
                    renewed = hook
                    if isinstance(command, str) and replacement is not None:
                        renewed = (dict(replacement) if hook == previous_by_key.get(identity)
                                   else claude_settings_config.in_user_language(hook, rewake_lines))
                    changed = changed or renewed != hook
                    kept.append(renewed)
            if kept == group["hooks"]:
                remaining.append(group)
            elif kept:
                remaining.append(dict(group, hooks=kept))
        if remaining:
            hooks[event] = remaining
        else:
            hooks.pop(event, None)
    stale_hook_events = list(dict.fromkeys(stale_hook_events))
    stale_hook_backup = None
    if stale_hook_events:
        changed = True
        if original is not None:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S-%fZ")
            stale_hook_backup = config.with_name(f"{config.name}.pre-hearting-stale-hooks-{stamp}")
            try:
                with stale_hook_backup.open("xb") as handle:
                    handle.write(original)
            except OSError as exc:
                raise ActivationError(f"stale hook cleanup aborted: cannot back up {config} ({exc})") from exc
    for event, entries in source_hooks.items():
        if not isinstance(entries, list):
            raise ActivationError(f"Claude hook source event is not a list: {event}")
        current = hooks.setdefault(event, [])
        if not isinstance(current, list):
            raise ActivationError(f"Claude settings hook event is not a list: {event}")
        current, respelled = _respell_claude_managed_hooks(
            current, entries, recorded=_recorded_hook_keys(previous_hooks.get(event, [])), scope=scope)
        if respelled:
            hooks[event] = current
            changed = True
        known = _event_hook_keys(current)
        for item in entries:
            missing = [key for key in _hook_keys(item) if key not in known]
            if not missing:
                continue
            if len(missing) == len(_hook_keys(item)):
                addition = item
            else:
                # Only the hooks this settings file lacks, so the ones already
                # present (possibly tuned) do not run twice.
                addition = _without_hooks([item], set(_hook_keys(item)) - set(missing))[0]
            current.append(addition)
            known.update(missing)
            added += 1
            changed = True

    previous_values = {}
    if previous:
        candidate = previous.get("managed_config", {}).get("claude_values", {})
        if isinstance(candidate, dict):
            previous_values = candidate
    managed_values = {"env": {}}
    conflicts = []
    missing_value = object()

    desired_statusline = desired_values["statusLine"]
    current_statusline = data.get("statusLine", missing_value)
    previous_statusline = previous_values.get("statusLine", missing_value)
    if (
        current_statusline is missing_value
        or current_statusline == desired_statusline
        or (
            previous_statusline is not missing_value
            and current_statusline == previous_statusline
        )
    ):
        if current_statusline != desired_statusline:
            data["statusLine"] = desired_statusline
            changed = True
        managed_values["statusLine"] = desired_statusline
    else:
        conflicts.append("statusLine")

    from native_context import CONTEXT_PREFIX, _native_key_record
    idle_record = _native_key_record(previous, "claude", "idleCompaction" in data,
                                     data.get("idleCompaction"), False, key="idleCompaction")
    if data.get("idleCompaction") is not False:
        data["idleCompaction"] = False
        changed = True
    managed_values["idleCompaction"] = False

    desired_auto_memory = desired_values["autoMemoryEnabled"]
    current_auto_memory = data.get("autoMemoryEnabled", missing_value)
    previous_auto_memory = previous_values.get("autoMemoryEnabled", missing_value)
    if (
        current_auto_memory is missing_value
        or current_auto_memory == desired_auto_memory
        or (
            previous_auto_memory is not missing_value
            and current_auto_memory == previous_auto_memory
        )
    ):
        if current_auto_memory != desired_auto_memory:
            data["autoMemoryEnabled"] = desired_auto_memory
            changed = True
        managed_values["autoMemoryEnabled"] = desired_auto_memory
    else:
        conflicts.append("autoMemoryEnabled")

    # No signature line on commits and pull requests, as a default only: any
    # value the user wrote stays (no conflict), and only what Hearting wrote is
    # owned, so uninstall keeps a user's own identical setting.
    if "attribution" in desired_values:
        current_attribution = data.get("attribution", missing_value)
        if current_attribution is missing_value or (
            "attribution" in previous_values
            and current_attribution == previous_values["attribution"]
        ):
            if current_attribution != desired_values["attribution"]:
                data["attribution"] = desired_values["attribution"]
                changed = True
            managed_values["attribution"] = desired_values["attribution"]

    previous_env = previous_values.get("env", {})
    if not isinstance(previous_env, dict):
        previous_env = {}
    # A key a prior release managed but this one no longer does: drop it only
    # if the user never changed it away from the value that release set,
    # mirroring the exact-match hook-entry retirement above.
    retired_env = {
        key: value for key, value in previous_env.items()
        if key not in desired_values["env"]
    }
    current_env = data.get("env", missing_value)
    needs_env_object = bool(desired_values["env"]) or bool(retired_env)
    if current_env is missing_value:
        if needs_env_object:
            current_env = {}
            data["env"] = current_env
            changed = True
    elif not isinstance(current_env, dict):
        if needs_env_object:
            conflicts.append("env")
        current_env = None
    if isinstance(current_env, dict):
        for key, desired_value in desired_values["env"].items():
            current_value = current_env.get(key, missing_value)
            previous_value = previous_env.get(key, missing_value)
            if (
                (key == "CLAUDE_CODE_AUTO_COMPACT_WINDOW" and context_window is not None)
                or
                current_value is missing_value
                or current_value == desired_value
                or (
                    previous_value is not missing_value
                    and current_value == previous_value
                )
            ):
                if current_value != desired_value:
                    current_env[key] = desired_value
                    changed = True
                managed_values["env"][key] = desired_value
            else:
                conflicts.append(f"env.{key}")
        for key, previous_value in retired_env.items():
            current_value = current_env.get(key, missing_value)
            if current_value is missing_value:
                continue
            if current_value == previous_value:
                del current_env[key]
                changed = True
            else:
                conflicts.append(f"env.{key}")

    has_claude_v11 = herdr_integration.version_marker(
        active_root / "hooks/herdr-agent-state.sh", "claude", 11)
    existing_start = _event_hook_keys(hooks.get("SessionStart", []))
    herdr_key = _event_hook_keys([{"matcher": "*", "hooks": [
        {"command": herdr_integration.CLAUDE_SESSION_COMMAND}]}])
    changed = herdr_integration.migrate_hook_data(
        data, "claude", register=has_claude_v11 and not (existing_start & herdr_key),
        remove_existing=False) or changed
    def build_result():
        context_previous = context_before if context_present else None
        report_lines = []
        if config_path is None:
            # Claude reads this key only from its global config file, not settings.json.
            owned, notice = claude_settings_config.apply_left_arrow_default(
                _claude_global_config_path(),
                owned=previous_values.get(claude_settings_config.LEFT_ARROW_KEY) is False)
            if owned:
                managed_values[claude_settings_config.LEFT_ARROW_KEY] = False
            if notice:
                report_lines.append(notice)
        native_context = {"claude": {"keys": {"idleCompaction": idle_record}}}
        if context_window is not None:
            from native_context import _native_key_record
            record = _native_key_record(previous, "claude", context_present, context_before,
                                       str(context_window), extra={"env_present": env_container_present})
            native_context["claude"]["keys"][f"env.{context_key}"] = record
        if stale_hook_events:
            named = ", ".join(f"hooks.{event}" for event in stale_hook_events)
            backup_note = (f"; pre-cleanup settings kept at {stale_hook_backup}"
                           if stale_hook_backup else "")
            report_lines.append(
                f"removed stale hearting hook registrations ({named}) whose files are gone{backup_note}")
        return {
            "kind": "claude-settings-merged",
            "path": str(config),
            "added": added,
            "stale_hooks_removed": list(stale_hook_events),
            "managed_hooks": source_hooks,
            "managed_values": managed_values,
            "conflicts": conflicts,
            "previous_context_window": context_previous,
            "context_changed": context_window is not None and context_previous != str(context_window),
            "native_context": native_context,
            "report_lines": report_lines + ([f"{CONTEXT_PREFIX} claude {context_previous or 'unset'} -> {context_window} tokens",
                              f"settings: {config}"] if context_window is not None and context_previous != str(context_window) else []),
        }

    if changed:
        # A merge that removes and re-adds the same managed hooks marks
        # `changed` but serializes to the bytes already on disk. Do not rewrite
        # an identical file: the user's settings keep their mtime and the
        # install's change list stays honest.
        candidate = json.dumps(data, sort_keys=True, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
        if candidate != original:
            return build_result, data, sealed
    return build_result, None, sealed


def _merge_claude_settings(
    active_root: Path, previous: Optional[dict], scope: str = "global", *,
    context_window: str | None = None, context_only: bool = False,
    config_path: Path | None = None, native_locked: bool = False,
) -> dict:
    """Merge Claude settings, re-merging if the file changed under the merge.

    The merge reads the file once and computes over it; writing that stale
    result would discard an edit the user (or Claude itself) landed in
    between. The bytes first read are the expectation: if the file differs
    at write time, merge again from the new contents (bounded retries), and
    fail as an activation error if it never settles.
    """
    config = config_path or _config_path("claude", scope, "settings.json")
    for _attempt in range(3):
        try:
            outcome = _merge_claude_settings_once(
                active_root, previous, scope, context_window=context_window,
                context_only=context_only, config_path=config_path, native_locked=native_locked)
            if not isinstance(outcome, tuple):
                return outcome
            build_result, data, sealed = outcome
            if data is not None:
                _atomic_json(config, data, expected=sealed)
        except SettingsChangedError:
            continue
        return build_result()
    raise _settings_never_settled(config, "merge")


def _claude_settings_health(
    active_root: Path, scope: str = "global"
) -> tuple[bool, List[str]]:
    try:
        source = _read_json_object(_claude_hook_source(active_root), "Claude hook source")
        config = _read_json_object(
            _config_path("claude", scope, "settings.json"), "Claude settings"
        )
    except ActivationError:
        return True, []
    expected = source.get("hooks")
    actual = config.get("hooks")
    missing = False
    if not isinstance(expected, dict) or not isinstance(actual, dict):
        missing = True
    else:
        for event, entries in expected.items():
            if not isinstance(entries, list) or not isinstance(actual.get(event), list):
                missing = True
                continue
            if _event_hook_keys(entries) - _event_hook_keys(actual[event]):
                missing = True
        if not _hook_command_files_present(actual, scope):
            missing = True

    stale_hook_events = _stale_claude_hook_events(
        active_root, actual if isinstance(actual, dict) else {}, scope)

    try:
        desired_values = _claude_managed_values(source)
    except ActivationError:
        return True, []
    conflicts = []
    if "statusLine" not in config:
        missing = True
    elif config["statusLine"] != desired_values["statusLine"]:
        conflicts.append("statusLine")
    if "idleCompaction" in source and config.get("idleCompaction") is not False:
        missing = True
    if "attribution" in desired_values and "attribution" not in config:
        missing = True
    if "autoMemoryEnabled" not in config:
        missing = True
    elif config["autoMemoryEnabled"] != desired_values["autoMemoryEnabled"]:
        conflicts.append("autoMemoryEnabled")
    if desired_values["env"]:
        actual_env = config.get("env")
        if "env" not in config:
            missing = True
        elif not isinstance(actual_env, dict):
            conflicts.append("env")
        else:
            for key, value in desired_values["env"].items():
                if key not in actual_env:
                    missing = True
                elif actual_env[key] != value:
                    conflicts.append(f"env.{key}")

    statusline = paths.runtime_home("claude", scope) / "statusline.sh"
    if not statusline.is_file() or not os.access(statusline, os.X_OK):
        missing = True
    conflicts.extend(f"hooks.{event}" for event in stale_hook_events
                     if f"hooks.{event}" not in conflicts)
    return missing, conflicts


CODEX_IDENTITY_FRAGMENT = ("adapters", "codex", "config", "harness-identity.toml")
CODEX_IDENTITY_BEGIN = (
    "# >>> hearting harness identity (managed by runtime activation; edit outside this block) >>>"
)
CODEX_IDENTITY_END = "# <<< hearting harness identity <<<"
CODEX_IDENTITY_BACKUP = "config.toml.pre-harness-identity"
CODEX_INTERACTIVE_QUESTION_KEY = "default_mode_request_user_input"
CODEX_QUESTION_CONFLICT = "features." + CODEX_INTERACTIVE_QUESTION_KEY
_CODEX_FEATURE_HEADER = re.compile(
    r"""(?m)^[ \t]*\[[ \t]*(?:features|"features"|'features')[ \t]*\][ \t]*(?:#[^\n]*)?(?:\r?\n|\Z)"""
)
_CODEX_FEATURE_LINE = re.compile(
    r"(?m)^[ \t]*" + CODEX_INTERACTIVE_QUESTION_KEY + r"[ \t]*=[ \t]*true[ \t]*(?:#[^\n]*)?(?:\r?\n|\Z)"
)
_CODEX_FEATURE_LINE_TEXT = CODEX_INTERACTIVE_QUESTION_KEY + " = true\n"


def _codex_feature_value(data: dict):
    """``(present, value)``; ``features`` that is not a table is reported as a non-true value."""
    features = data.get("features")
    if features is None:
        return False, None
    if not isinstance(features, dict):
        return True, None
    if CODEX_INTERACTIVE_QUESTION_KEY not in features:
        return False, None
    return True, features[CODEX_INTERACTIVE_QUESTION_KEY]


def _codex_feature_state(text: str) -> str:
    """``true`` | ``missing`` | ``conflict`` for the interactive question feature in ``text``."""
    import tomllib

    try:
        data = tomllib.loads(text) if text.strip() else {}
    except ValueError:
        return "conflict"
    present, value = _codex_feature_value(data)
    if not present:
        return "missing"
    return "true" if value is True else "conflict"


def _codex_feature_insert(text: str, previous: Optional[dict]):
    """``(text, record, conflict)``: make the feature true without touching a user byte.

    An existing ``true`` is respected as written (a prior receipt is carried only while its key
    line is still present exactly once). A missing key is inserted as one line under a real
    ``[features]`` header, or under a new header at the end; every candidate is parsed and may
    differ from the original only by that key. Anything else is a conflict and stays untouched.
    """
    import copy
    import tomllib

    try:
        data = tomllib.loads(text) if text.strip() else {}
    except ValueError:
        return text, None, CODEX_QUESTION_CONFLICT
    present, value = _codex_feature_value(data)
    if present:
        if value is not True:
            return text, None, CODEX_QUESTION_CONFLICT
        carried = previous if isinstance(previous, dict) and previous.get("line") else None
        if carried and len(_CODEX_FEATURE_LINE.findall(text)) != 1:
            carried = None
        return text, carried, None
    if data.get("features") is not None and not isinstance(data.get("features"), dict):
        return text, None, CODEX_QUESTION_CONFLICT
    expected = copy.deepcopy(data)
    expected.setdefault("features", {})[CODEX_INTERACTIVE_QUESTION_KEY] = True

    def accepted(candidate: str) -> bool:
        try:
            return tomllib.loads(candidate) == expected
        except ValueError:
            return False

    for match in _CODEX_FEATURE_HEADER.finditer(text):
        lead = "" if match.group(0).endswith("\n") else "\n"
        candidate = text[:match.end()] + lead + _CODEX_FEATURE_LINE_TEXT + text[match.end():]
        if accepted(candidate):
            return candidate, {"line": _CODEX_FEATURE_LINE_TEXT, "header": ""}, None
    header = ""
    if text:
        header = ("" if text.endswith("\n") else "\n") + "\n"
    header += "[features]\n"
    candidate = text + header + _CODEX_FEATURE_LINE_TEXT
    if accepted(candidate):
        return candidate, {"line": _CODEX_FEATURE_LINE_TEXT, "header": header}, None
    return text, None, CODEX_QUESTION_CONFLICT


def _codex_feature_remove(text: str, record: Optional[dict]) -> str:
    """Remove only the recorded key line (and its activation-created header once empty).

    The user's own value wins: a key that is no longer ``true`` (or is gone) leaves the text as
    it is, and a header that still holds any user key is never removed or merged away.
    """
    import copy
    import tomllib

    if not isinstance(record, dict) or not record.get("line"):
        return text
    try:
        data = tomllib.loads(text) if text.strip() else {}
    except ValueError:
        return text
    present, value = _codex_feature_value(data)
    if not present or value is not True:
        return text
    expected = copy.deepcopy(data)
    del expected["features"][CODEX_INTERACTIVE_QUESTION_KEY]
    stripped = None
    for match in _CODEX_FEATURE_LINE.finditer(text):
        candidate = text[:match.start()] + text[match.end():]
        try:
            if tomllib.loads(candidate) == expected:
                stripped = candidate
                break
        except ValueError:
            continue
    if stripped is None:
        return text
    header = record.get("header")
    if isinstance(header, str) and header:
        # Only an activation-created header whose table holds no user key goes: removing it
        # must parse to exactly the data the file had without the key line.
        without_header = copy.deepcopy(expected)
        if without_header.get("features") == {}:
            del without_header["features"]
        position = stripped.find(header)
        while position != -1:
            candidate = stripped[:position] + stripped[position + len(header):]
            try:
                if tomllib.loads(candidate) == without_header:
                    return candidate
            except ValueError:
                pass
            position = stripped.find(header, position + 1)
    return stripped


def _toml_key(name: str) -> str:
    return name if re.fullmatch(r"[A-Za-z0-9_-]+", name) else json.dumps(name)


def _codex_table(data: dict, table: tuple):
    """The table at ``table`` in parsed ``data``; ``None`` when absent, ``False`` when not a table."""
    node = data
    for part in table:
        if not isinstance(node, dict):
            return False
        if part not in node:
            return None
        node = node[part]
    return node if isinstance(node, dict) else False


def _codex_key_line(key: str, value) -> str:
    return f"{_toml_key(key)} = {json.dumps(value)}\n"


def _codex_owned_keys(record) -> Optional[tuple]:
    """``(table, header, {key: {"value", "line"}})`` of a receipt, or ``None``.

    Reads the per-key form and the earlier whole-block form (``values`` + ``lines``),
    whose lines are exactly one `_codex_key_line` per key.
    """
    if not isinstance(record, dict) or not isinstance(record.get("table"), list):
        return None
    table = tuple(record["table"])
    header = record.get("header") if isinstance(record.get("header"), str) else ""
    keys = record.get("keys")
    if isinstance(keys, dict):
        owned = {key: dict(entry) for key, entry in keys.items()
                 if isinstance(entry, dict) and isinstance(entry.get("line"), str)
                 and "value" in entry}
    elif isinstance(record.get("values"), dict) and isinstance(record.get("lines"), str):
        owned = {key: {"value": value, "line": _codex_key_line(key, value)}
                 for key, value in record["values"].items()}
        if "".join(entry["line"] for entry in owned.values()) != record["lines"]:
            return None
    else:
        return None
    return table, header, owned


def _codex_parse(text: str):
    import tomllib

    try:
        return tomllib.loads(text) if text.strip() else {}
    except ValueError:
        return None


def _codex_table_keys(text: str, table: tuple, values: Optional[dict], previous: Optional[dict], *,
                      create_table: bool):
    """``(text, record)``: settle Hearting's keys under ``[table]`` one key at a time.

    Each key the receipt ``previous`` owns is kept while its own line still holds the
    recorded value and ``values`` still wants that value, and its line is removed
    otherwise; a key the user changed or removed is left as it is and stops being
    owned. A wanted key that is absent is added only while no wanted key is held by the
    user (a missing table is created at the end only with ``create_table``). Every
    edit is parsed and may differ from the original only by that key; anything else
    leaves the text as it is. ``values=None`` withdraws every owned key.
    """
    import copy

    values = dict(values or {})
    prior = _codex_owned_keys(previous)
    _table, header, owned = prior if prior and prior[0] == tuple(table) else (table, "", {})
    data = _codex_parse(text)
    if data is None:
        return text, None
    current = _codex_table(data, table)
    if current is False:
        return text, None
    for key, entry in list(owned.items()):
        line = entry["line"]
        if not current or current.get(key) != entry["value"] or text.count(line) != 1:
            del owned[key]  # the user's now
            continue
        if values.get(key) == entry["value"]:
            continue
        expected = copy.deepcopy(data)
        del _codex_table(expected, table)[key]
        candidate = text.replace(line, "", 1)
        if _codex_parse(candidate) != expected:
            del owned[key]
            continue
        text, data = candidate, expected
        current = _codex_table(data, table)
        del owned[key]
    missing = {key: value for key, value in values.items()
               if not (isinstance(current, dict) and key in current)}
    user_held = isinstance(current, dict) and any(key in current and key not in owned for key in values)
    if missing and not user_held:
        text, data, current, added, created = _codex_table_keys_add(
            text, data, table, missing, create_table=create_table or bool(header))
        owned.update(added)
        header = header or created
    if not owned and header:
        text = _codex_table_header_remove(text, data, table, header)
        header = ""
    if not owned:
        return text, None
    return text, {"table": list(table), "header": header, "keys": owned}


def _codex_table_keys_add(text: str, data: dict, table: tuple, values: dict, *, create_table: bool):
    """``(text, data, table data, {key: entry}, created header)`` after adding ``values``."""
    import copy

    lines = "".join(_codex_key_line(key, value) for key, value in values.items())
    expected = copy.deepcopy(data)
    node = expected
    for part in table:
        node = node.setdefault(part, {})
    node.update(values)
    added = {key: {"value": value, "line": _codex_key_line(key, value)} for key, value in values.items()}
    current = _codex_table(data, table)
    header_re = re.compile(r"(?m)^[ \t]*\[[ \t]*" + r"[ \t]*\.[ \t]*".join(
        r"(?:%s|\"%s\"|'%s')" % (re.escape(part), re.escape(part), re.escape(part)) for part in table)
        + r"[ \t]*\][ \t]*(?:#[^\n]*)?(?:\r?\n|\Z)")
    for match in header_re.finditer(text):
        lead = "" if match.group(0).endswith("\n") else "\n"
        candidate = text[:match.end()] + lead + lines + text[match.end():]
        if _codex_parse(candidate) == expected:
            return candidate, expected, _codex_table(expected, table), added, ""
    if not create_table:
        return text, data, current, {}, ""
    # A table only implied by its sub-tables can still take a header; an inline or
    # dotted one cannot, and the candidate then fails to parse.
    header = ("" if not text or text.endswith("\n") else "\n") + ("\n" if text else "")
    header += "[" + ".".join(_toml_key(part) for part in table) + "]\n"
    candidate = text + header + lines
    if _codex_parse(candidate) == expected:
        return candidate, expected, _codex_table(expected, table), added, header
    return text, data, current, {}, ""


def _codex_table_header_remove(text: str, data: dict, table: tuple, header: str) -> str:
    """Remove a header this receipt created once its table holds no key at all.

    Removing it must parse to the same data (a table implied by its sub-tables) or to
    the data without the now-empty table.
    """
    import copy

    node = _codex_table(data, table)
    if node is None or node is False:
        return text
    accepted = [data]
    if not node:
        without = copy.deepcopy(data)
        parent = without
        for part in table[:-1]:
            parent = parent[part]
        del parent[table[-1]]
        accepted.append(without)
    position = text.find(header)
    while position != -1:
        stripped = text[:position] + text[position + len(header):]
        if _codex_parse(stripped) in accepted:
            return stripped
        position = text.find(header, position + 1)
    return text


def _codex_table_keys_remove(text: str, record: Optional[dict]) -> str:
    """Remove only a receipt's own key lines that still hold their recorded values."""
    prior = _codex_owned_keys(record)
    if prior is None:
        return text
    return _codex_table_keys(text, prior[0], None, record, create_table=False)[0]


# Keys Hearting sets in Codex's config so its sessions behave as the other runtimes do,
# each only where the user has not set it. (record name, table, create a missing table)
#   subagent_default: a sub-agent spawned with no model gets the role default instead of
#     the session model (PG-13); from the activated renderer, None unless every model list
#     a session of the home uses is read and carries it.
# A receipt's record under any other name (the earlier `design_mcp_approval`, PG-23) is
# withdrawn on the next refresh the same way, one key at a time.


def _codex_managed_keys(active_root: Path, scope: str) -> List[tuple]:
    home = paths.runtime_home("codex", scope)
    return [
        ("subagent_default", ("agents",), _native_agent_default("codex", active_root, home), True),
    ]


def _merge_codex_managed_keys(text: str, active_root: Path, scope: str, previous: dict):
    """``(text, records)`` after settling `_codex_managed_keys` against ``previous``."""
    previous = previous if isinstance(previous, dict) else {}
    records = {}
    managed = _codex_managed_keys(active_root, scope)
    for name, table, values, create in managed:
        text, record = _codex_table_keys(text, table, values, previous.get(name), create_table=create)
        if record:
            records[name] = record
    names = {name for name, *_rest in managed}
    for name, prior in previous.items():
        if name not in names:
            text = _codex_table_keys_remove(text, prior)
    return text, records


def _codex_identity_fragment(active_root: Path):
    """``(block_body, set_values, excluded_keys)`` of the shipped fragment, or ``None``.

    A release that ships no fragment (an older source) simply manages nothing.
    """
    path = Path(active_root).joinpath(*CODEX_IDENTITY_FRAGMENT)
    if not path.is_file():
        return None
    import tomllib

    try:
        text = path.read_text(encoding="utf-8")
        data = tomllib.loads(text)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise ActivationError(f"invalid Codex identity fragment: {path}: {exc}") from exc
    policy = data.get("shell_environment_policy")
    policy = policy if isinstance(policy, dict) else {}
    set_values = policy.get("set") if isinstance(policy.get("set"), dict) else {}
    filters = policy.get("filters") if isinstance(policy.get("filters"), dict) else {}
    if not set_values and not filters:
        raise ActivationError(f"Codex identity fragment has no shell_environment_policy: {path}")
    body = "".join(
        line + "\n" for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")
    )
    return body, dict(set_values), sorted(key for key, action in filters.items() if action == "exclude")


def _codex_identity_block(body: str) -> str:
    return f"{CODEX_IDENTITY_BEGIN}\n{body}{CODEX_IDENTITY_END}\n"


def _codex_identity_split(text: str):
    """``(before, block, after)`` around the delimited block, ``(text, None, "")`` when absent.

    ``block`` includes both marker lines and the final newline. Unbalanced or repeated markers
    raise ``ValueError``: the block cannot be located, so it is not touched.
    """
    begins = text.count(CODEX_IDENTITY_BEGIN)
    ends = text.count(CODEX_IDENTITY_END)
    if begins == 0 and ends == 0:
        return text, None, ""
    if begins != 1 or ends != 1:
        raise ValueError("unbalanced harness identity markers")
    start = text.index(CODEX_IDENTITY_BEGIN)
    stop = text.index(CODEX_IDENTITY_END)
    if stop < start or (start and text[start - 1] != "\n"):
        raise ValueError("misplaced harness identity markers")
    end = text.find("\n", stop)
    end = len(text) if end == -1 else end + 1
    return text[:start], text[start:end], text[end:]


def _codex_identity_assess(text: str, set_values: dict, excluded: List[str]):
    """``(status, conflicts)`` of an already parsed config text without the managed block.

    ``satisfied``: the effective policy already carries the fragment's values; ``clear``: no
    policy key is in the way (the block can be added); ``conflict``: it cannot be merged safely.
    """
    import tomllib

    data = tomllib.loads(text) if text.strip() else {}
    policy = data.get("shell_environment_policy")
    if policy is None:
        return "clear", []
    if not isinstance(policy, dict):
        return "conflict", ["shell_environment_policy"]
    conflicts = [f"shell_environment_policy.{key}" for key in ("exclude", "include_only") if key in policy]
    user_set = policy.get("set")
    user_filters = policy.get("filters")
    if user_set is not None and not isinstance(user_set, dict):
        conflicts.append("shell_environment_policy.set")
    if user_filters is not None and not isinstance(user_filters, dict):
        conflicts.append("shell_environment_policy.filters")
    if conflicts:
        return "conflict", conflicts
    set_ok = all((user_set or {}).get(key) == value for key, value in set_values.items())
    filters_ok = all((user_filters or {}).get(key) == "exclude" for key in excluded)
    if set_ok and filters_ok:
        return "satisfied", []
    # A second `[shell_environment_policy.set|filters]` header beside the user's own table
    # would be a duplicate table, so a partial user table cannot take the block. Only the tables
    # the fragment itself defines can clash.
    owned = (("set", user_set, set_values), ("filters", user_filters, excluded))
    clashing = [f"shell_environment_policy.{key}" for key, table, wanted in owned
                if wanted and table is not None]
    return ("conflict", clashing) if clashing else ("clear", [])


def _codex_identity_candidate_ok(text: str, set_values: dict, excluded: List[str]) -> bool:
    import tomllib

    try:
        policy = (tomllib.loads(text).get("shell_environment_policy") or {})
    except ValueError:
        return False
    if not isinstance(policy, dict) or "exclude" in policy or "include_only" in policy:
        return False
    user_set = policy.get("set") if isinstance(policy.get("set"), dict) else {}
    filters = policy.get("filters") if isinstance(policy.get("filters"), dict) else {}
    return (
        all(user_set.get(key) == value for key, value in set_values.items())
        and all(filters.get(key) == "exclude" for key in excluded)
    )


# destructive-ok: reason=atomically publish one managed config file or discard its own temporary; boundary=the target file and one mkstemp sibling in its directory
def _atomic_text(path: Path, text: str, mode: Optional[int] = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    existing_mode = None
    try:
        existing_mode = path.stat().st_mode & 0o777
    except OSError:
        pass
    descriptor, temporary = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, existing_mode if existing_mode is not None else (mode or 0o600))
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _atomic_codex_config_text(path: Path, text: str, mode: Optional[int] = None) -> None:
    """Atomically update Codex's resolved config target without replacing its link."""
    try:
        write_path = path.resolve(strict=False) if path.is_symlink() else path
    except (OSError, RuntimeError) as exc:
        raise ActivationError(f"cannot resolve Codex config target: {path}: {exc}") from exc
    if path.is_symlink() and not write_path.parent.is_dir():
        raise FileNotFoundError(f"Codex config target directory is missing: {write_path.parent}")
    _atomic_text(write_path, text, mode)


def _merge_codex_identity_config(
    active_root: Path, previous: Optional[dict], scope: str = "global", *,
    pre_projection_exists: bool | None = None, pre_projection_bytes: bytes | None = None,
    file_created: bool | None = None,
) -> dict:
    """Merge the fragment into ``$CODEX_HOME/config.toml`` as one delimited block.

    Never refuses and never rewrites what the user owns: a policy that cannot be merged safely
    is reported in ``conflicts`` and the file stays byte-identical. Invalid TOML takes the same
    ``ActivationError`` path as the plugin conflict check that already ran.
    """
    result = {"kind": "codex-config-merged", "managed_config": None, "conflicts": []}
    fragment = _codex_identity_fragment(active_root)
    if fragment is None:
        return result
    body, set_values, excluded = fragment
    config = _config_path("codex", scope, "config.toml")
    result["path"] = str(config)
    if config.exists() and not config.is_file():
        raise ActivationError(f"invalid Codex config: {config} is not a regular file")
    original = ""
    if config.exists():
        try:
            original = config.read_text(encoding="utf-8")
            import tomllib

            tomllib.loads(original)
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            raise ActivationError(f"invalid Codex config: {config}: {exc}") from exc
    backup_original = original
    if pre_projection_exists is False:
        backup_original = ""
    elif pre_projection_exists is True and pre_projection_bytes is not None:
        try:
            backup_original = pre_projection_bytes.decode("utf-8")
            import tomllib
            tomllib.loads(backup_original)
        except (UnicodeDecodeError, ValueError) as exc:
            raise ActivationError(f"invalid Codex config preimage: {config}: {exc}") from exc
    previous_record = {}
    if previous:
        candidate = previous.get("managed_config", {}).get("codex_identity")
        if isinstance(candidate, dict):
            previous_record = candidate
    block = _codex_identity_block(body)
    try:
        before, existing, after = _codex_identity_split(original)
    except ValueError:
        result["conflicts"].append("shell_environment_policy.managed-block")
        return result
    without_block = before + after if existing is not None else original
    status, conflicts = _codex_identity_assess(without_block, set_values, excluded)
    if status == "conflict":
        result["conflicts"] = conflicts
        return result
    identity_text = original
    identity_inserted = None
    if status != "satisfied":
        if existing == block:
            recorded = previous_record.get("inserted")
            identity_inserted = recorded if isinstance(recorded, str) and block in recorded else block
        else:
            if existing is not None:
                recorded = previous_record.get("inserted")
                if isinstance(recorded, str) and recorded in original:
                    without_block = original.replace(recorded, "", 1)
                status, conflicts = _codex_identity_assess(without_block, set_values, excluded)
                if status == "conflict":
                    result["conflicts"] = conflicts
                    return result
            separator = ""
            if without_block:
                separator = ("" if without_block.endswith("\n") else "\n") + "\n"
            identity_text = without_block + separator + block
            if not _codex_identity_candidate_ok(identity_text, set_values, excluded):
                result["conflicts"] = ["shell_environment_policy"]
                return result
            identity_inserted = separator + block
    elif existing == block:
        recorded = previous_record.get("inserted")
        if isinstance(recorded, str) and recorded and original.count(recorded) == 1 and block in recorded:
            # Retain uninstall ownership when the user's policy now independently
            # satisfies the fragment but the exact activation block is unchanged.
            identity_inserted = recorded
    final_text, feature_record, feature_conflict = _codex_feature_insert(
        identity_text, previous_record.get("feature")
    )
    if feature_conflict:
        # A user-owned or unsafe `features` form stays byte-for-byte intact, while the
        # required identity block is still merged and remains removable by its receipt.
        final_text = identity_text
        feature_record = None
        result["conflicts"] = [feature_conflict]
    if final_text != original:
        if config.exists() and file_created is not True:
            backup = config.with_name(CODEX_IDENTITY_BACKUP)
            if not backup.exists():
                _atomic_text(backup, backup_original)
        _atomic_codex_config_text(config, final_text)
    if identity_inserted is not None or feature_record is not None:
        result["managed_config"] = {"inserted": identity_inserted, "feature": feature_record}
    return result


def _unmerge_codex_identity_config(
    state: dict, scope: str, dry_run: bool = False
) -> List[str]:
    """Independently unmerge the question feature line, the identity block and the
    exact-match native window key.

    The feature key line goes first (validated by parsing, so a user key is never moved), then
    the identity block as one exact span. A feature the user changed or removed is left alone.
    """
    from native_context import restore_codex_context, _publish
    managed = (state.get("managed_config") or {}) if isinstance(state, dict) else {}
    record = managed.get("codex_identity") if isinstance(managed, dict) else None
    inserted = record.get("inserted") if isinstance(record, dict) else None
    feature = record.get("feature") if isinstance(record, dict) else None
    native = managed.get("native_context") if isinstance(managed, dict) else None
    codex_native = native.get("codex", {}) if isinstance(native, dict) else {}
    keys = codex_native.get("keys", {}) if isinstance(codex_native, dict) else {}
    window_record = keys.get("model_context_window") if isinstance(keys, dict) else None
    has_native = isinstance(window_record, dict)
    baseline = window_record.get("baseline") if has_native else None
    valid_native = (
        has_native
        and type(window_record.get("projected")) is int
        and window_record["projected"] > 0
        and isinstance(baseline, dict)
        and type(baseline.get("present")) is bool
        and (not baseline["present"] or
             (type(baseline.get("value")) is int and baseline["value"] > 0))
    )
    config = _config_path("codex", scope, "config.toml")
    if not config.is_file():
        return []
    try:
        original_bytes = config.read_bytes()
        text = original_bytes.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    remaining = codex_tui_config.restore_startup_update_default_text(
        text, record.get("startup_default") if isinstance(record, dict) else None)
    remaining = _codex_feature_remove(remaining, feature)
    config_keys = record.get("config_keys") if isinstance(record, dict) else None
    for key_record in (config_keys or {}).values() if isinstance(config_keys, dict) else ():
        remaining = _codex_table_keys_remove(remaining, key_record)
    try:
        remaining = codex_tui_config.restore_status_line_text(remaining, managed.get("codex_tui"))
    except codex_tui_config.CodexTuiConfigError:
        pass
    block_removed = isinstance(inserted, str) and bool(inserted) and remaining.count(inserted) == 1
    if block_removed:
        remaining = remaining.replace(inserted, "", 1)
    try:
        restored, _ = restore_codex_context(remaining.encode("utf-8"), window_record)
        remaining = restored.decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        remaining = remaining
    trust_record = managed.get("codex_hook_trust") if isinstance(managed, dict) else None
    if trust_record:
        try:
            import codex_hook_trust
            remaining, trust_reports = codex_hook_trust.restore_trust_text(remaining, trust_record)
            for line in trust_reports:
                print(line, file=sys.stderr)
        except (ImportError, ValueError) as exc:
            print(f"Codex hook trust restore skipped: {str(exc).splitlines()[0][:180]}", file=sys.stderr)
    backup = config.with_name(CODEX_IDENTITY_BACKUP)
    if valid_native and isinstance(codex_native.get("file_created"), bool):
        created_by_activation = codex_native["file_created"]
    elif isinstance(native, dict) and "codex" in native:
        created_by_activation = False
    else:
        # Legacy records: activation backs up a config it found, so a removed block with no
        # backup means activation created this file. Without that block the file is the user's.
        created_by_activation = block_removed and not backup.exists()
    changed = remaining.encode("utf-8") != original_bytes
    removed_file = not remaining.strip() and created_by_activation
    try:
        write_path = config.resolve(strict=False) if config.is_symlink() else config
    except (OSError, RuntimeError) as exc:
        raise ActivationError(f"cannot resolve Codex config target: {config}: {exc}") from exc
    if not dry_run:
        if removed_file:
            try:
                with safe_fs.TargetLock(write_path):
                    current = safe_fs.capture_state(write_path, include_payload=True)
                    if (current.kind != "file" or current.payload != original_bytes
                            or os.lstat(write_path).st_nlink != 1):
                        return []
                    auth = safe_fs.authority(write_path, owner="runtime-deactivate:codex-config",
                                             allowed_paths=(write_path,), allow_leaf_symlink=False,
                                             expected=current)
                    safe_fs.remove_exact(auth, expected=current)
            except safe_fs.SafetyError as exc:
                raise ActivationError(str(exc)) from exc
        elif changed:
            try:
                _publish(write_path, remaining.encode("utf-8"),
                         owner="runtime-deactivate:codex-native-context", source=original_bytes)
            except ValueError as exc:
                raise ActivationError(str(exc)) from exc
    return [str(config)] if changed or removed_file else []


def _seed_opencode_tui_entry(active_root: Path, previous: Optional[dict], scope: str = "global") -> dict:
    """Absent-only TUI registration for the hearting TUI identity entry.

    Writes the registration-only ``tui.json`` into the managed OpenCode
    runtime home only when no ``tui.json``/``tui.jsonc`` exists there. An
    existing file is user-owned by definition: it stays byte-identical and
    the bare identity stays unsupported on that host (reported, never merged
    around). Existing plugins, options, and disables are preserved because
    nothing present is ever edited.
    """
    result: dict = {"kind": "opencode-tui-seeded", "managed_config": None, "status": "skipped"}
    template = active_root / "adapters" / "opencode" / "tui" / "tui.json"
    if not template.is_file():
        result["status"] = "template-missing"
        return result
    try:
        text = template.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ActivationError(f"invalid OpenCode TUI template: {template}: {exc}") from exc
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ActivationError(f"invalid OpenCode TUI template: {template}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("plugin"), list):
        raise ActivationError(
            f"invalid OpenCode TUI template: {template}: registration-only plugin list required"
        )
    home = paths.runtime_home("opencode", scope)
    target = home / "tui.json"
    override = home / "tui.jsonc"
    result["path"] = str(target)
    if override.is_symlink() or override.is_file():
        result["status"] = "user-managed"
        return result
    if override.exists():
        raise ActivationError(f"invalid OpenCode TUI config: {override} is not a regular file")
    previous_record: dict = {}
    if previous:
        candidate = previous.get("managed_config", {}).get("opencode_tui")
        if isinstance(candidate, dict):
            previous_record = candidate
    # Ownership comes only from the prior activation record, never from byte
    # equality: a user file identical to the template stays user-owned, and a
    # symlink (user successor by shape) is never claimed or followed.
    if target.is_symlink():
        result["status"] = "user-managed"
        return result
    if target.is_file():
        try:
            current = target.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ActivationError(f"invalid OpenCode TUI config: {target}: {exc}") from exc
        recorded = previous_record.get("seeded")
        if isinstance(recorded, str) and recorded and current == recorded:
            result["status"] = "present"
            result["managed_config"] = {"seeded": recorded}
            return result
        result["status"] = "user-managed"
        return result
    if target.exists():
        raise ActivationError(f"invalid OpenCode TUI config: {target} is not a regular file")
    # destructive-ok: reason=create the registration-only tui.json activation owns, only when absent; boundary=the new file alone, user files untouched
    _atomic_text(target, text)
    result["status"] = "seeded"
    result["managed_config"] = {"seeded": text}
    return result


def _unseed_opencode_tui_entry(state: dict, scope: str = "global", dry_run: bool = False) -> List[str]:
    """Remove the tui.json activation seeded, only while it is still exactly what it wrote.

    A symlink, an unrecorded file, or user-changed bytes are a successor and
    stay untouched through the normal safe-filesystem removal.
    """
    managed = (state.get("managed_config") or {}) if isinstance(state, dict) else {}
    record = managed.get("opencode_tui") if isinstance(managed, dict) else None
    seeded = record.get("seeded") if isinstance(record, dict) else None
    if not isinstance(seeded, str) or not seeded:
        return []
    target = paths.runtime_home("opencode", scope) / "tui.json"
    if target.is_symlink() or not target.is_file():
        return []
    try:
        text = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    if text != seeded:
        return []
    if not dry_run:
        try:
            _remove_path(target)
        except ActivationError:
            return []
    return [str(target)]


def _codex_identity_health(active_root: Path, scope: str = "global") -> tuple[bool, List[str]]:
    """``(missing, conflicts)`` for the Codex identity policy; a release without it is healthy."""
    try:
        fragment = _codex_identity_fragment(active_root)
    except ActivationError:
        return True, []
    if fragment is None:
        return False, []
    body, set_values, excluded = fragment
    try:
        config = _config_path("codex", scope, "config.toml")
        text = config.read_text(encoding="utf-8") if config.is_file() else ""
        before, existing, after = _codex_identity_split(text)
    except (ActivationError, OSError, UnicodeDecodeError):
        return True, []
    except ValueError:
        return False, ["shell_environment_policy.managed-block"]
    if existing is not None and existing != _codex_identity_block(body):
        return True, []
    try:
        import tomllib

        tomllib.loads(text)
        status, conflicts = _codex_identity_assess(before + after, set_values, excluded)
    except ValueError:
        return True, []
    feature = _codex_feature_state(text)
    if feature == "conflict":
        conflicts = list(conflicts) + [CODEX_QUESTION_CONFLICT]
    if status == "conflict":
        return False, conflicts
    if feature == "conflict":
        return False, conflicts
    if feature == "missing":
        return True, []
    if status == "satisfied":
        return False, []
    return existing is None, []


_HOOK_COMMAND_PATH_RE = re.compile(
    r"\$\{CLAUDE_CONFIG_DIR:-\$HOME/\.claude\}/[^\s\"']+|\$HOME/[^\s\"']+"
)


def _hook_command_files_present(hooks: dict, scope: str = "global") -> bool:
    """A registered hook whose command file is gone breaks every matching event."""
    home = os.environ.get("HOME") or str(Path.home())
    claude_home = str(paths.runtime_home("claude", scope))
    config_root = "${CLAUDE_CONFIG_DIR:-$HOME/.claude}"
    for entries in hooks.values():
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            hooks_list = entry.get("hooks")
            for hook in hooks_list if isinstance(hooks_list, list) else []:
                if not isinstance(hook, dict):
                    continue
                command = hook.get("command")
                if not isinstance(command, str):
                    continue
                for raw in _HOOK_COMMAND_PATH_RE.findall(command):
                    if raw.startswith(config_root + "/"):
                        candidate = Path(claude_home + raw[len(config_root):])
                    else:
                        candidate = Path(raw.replace("$HOME", home, 1))
                    if candidate.suffix and not candidate.exists():
                        return False
    return True


def _activation_protected_paths(runtime: str, scope: str = "global") -> List[Path]:
    """Protect user config leaves that integration migration edits additively."""
    paths_owned = [_state_path(runtime, scope)]
    if runtime == "claude":
        paths_owned.append(_config_path(runtime, scope, "settings.json"))
    elif runtime == "codex":
        paths_owned.append(paths.runtime_home(runtime, scope) / "hooks.json")
        config = _config_path(runtime, scope, "config.toml")
        paths_owned.append(config)
        if config.is_symlink():
            try:
                target = config.resolve(strict=False)
            except (OSError, RuntimeError) as exc:
                raise ActivationError(f"cannot resolve Codex config target: {config}: {exc}") from exc
            if target != config:
                paths_owned.append(target)
        paths_owned.append(_config_path(runtime, scope, CODEX_IDENTITY_BACKUP))
        paths_owned.append(paths.runtime_home(runtime, scope) / codex_override.OVERRIDE_NAME)
    elif runtime == "opencode":
        home = paths.runtime_home(runtime, scope)
        paths_owned.append(manifest._manifest_path(runtime, scope))
        paths_owned.extend(home / name for name in (
            "tui.json", "tui.jsonc", "cli.json", "cli.jsonc", "opencode.json",
        ))
    return paths_owned


def _prepare_runtime_config(
    runtime: str, active_root: Path, previous: Optional[dict], scope: str = "global", *,
    native_locked: bool = False, snapshot_locked: bool = False,
) -> List[dict]:
    from native_context import NativeContextError, project_context_window
    if runtime == "claude":
        try:
            projected = project_context_window(
                runtime, runtime=paths.runtime_home(runtime, scope), source_root=active_root,
                previous=previous, scope=scope, native_locked=native_locked,
                claude_merge=lambda **kwargs: _merge_claude_settings(active_root, previous, scope, **kwargs),
            )
        except NativeContextError as exc:
            raise ActivationError(str(exc)) from exc
        result = projected.get("merge", {})
        result.setdefault("report_lines", projected["report_lines"])
        return [result]
    if runtime == "codex":
        try:
            projected = project_context_window(runtime, runtime=paths.runtime_home(runtime, scope),
                                               source_root=active_root, previous=previous, scope=scope,
                                               native_locked=native_locked)
        except NativeContextError as exc:
            raise ActivationError(str(exc)) from exc
        native = projected.get("native_context") or {}
        codex_record = native.get("codex", {}) if isinstance(native, dict) else {}
        result = _merge_codex_identity_config(
            active_root, previous, scope,
            pre_projection_exists=projected.get("pre_projection_exists"),
            pre_projection_bytes=projected.get("pre_projection_bytes"),
            file_created=codex_record.get("file_created") if isinstance(codex_record, dict) else None,
        )
        config = _config_path("codex", scope, "config.toml")
        fragment = active_root / "adapters" / "codex" / "config" / "tui-statusline.toml"
        try:
            original = config.read_text(encoding="utf-8") if config.exists() else ""
        except (OSError, UnicodeError) as exc:
            result.setdefault("conflicts", []).extend(("tui.status_line", "check_for_update_on_startup"))
            result["tui_status_line_detail"] = str(exc)
            result["startup_default_detail"] = str(exc)
        else:
            updated = original
            prior_managed = (previous or {}).get("managed_config", {})
            prior_managed = prior_managed if isinstance(prior_managed, dict) else {}
            prior_identity = prior_managed.get("codex_identity")
            prior_identity = prior_identity if isinstance(prior_identity, dict) else {}
            try:
                statusline_updated = codex_tui_config.merge_status_line_from_fragment(updated, fragment)
                result["tui_record"] = codex_tui_config.status_line_record(
                    updated, statusline_updated, prior_managed.get("codex_tui"))
                updated = statusline_updated
                result["tui_status_line_changed"] = updated != original
            except (OSError, UnicodeError, codex_tui_config.CodexTuiConfigError) as exc:
                result.setdefault("conflicts", []).append("tui.status_line")
                result["tui_status_line_detail"] = str(exc)

            before_startup = updated
            startup_record = None
            try:
                startup_updated = codex_tui_config.merge_startup_update_default_text(before_startup)
                startup_record = codex_tui_config.startup_update_default_record(
                    before_startup, startup_updated, prior_identity.get("startup_default"))
                updated = startup_updated
                result["startup_default_changed"] = updated != before_startup
            except (UnicodeError, codex_tui_config.CodexTuiConfigError) as exc:
                result.setdefault("conflicts", []).append("check_for_update_on_startup")
                result["startup_default_detail"] = str(exc)

            if startup_record:
                managed_config = result.get("managed_config")
                managed_config = dict(managed_config) if isinstance(managed_config, dict) else {}
                managed_config["startup_default"] = startup_record
                result["managed_config"] = managed_config
            before_keys = updated
            updated, key_records = _merge_codex_managed_keys(
                updated, active_root, scope, prior_identity.get("config_keys") or {})
            result["managed_keys_changed"] = updated != before_keys
            if key_records:
                managed_config = result.get("managed_config")
                managed_config = dict(managed_config) if isinstance(managed_config, dict) else {}
                managed_config["config_keys"] = key_records
                result["managed_config"] = managed_config
            if updated != original:
                _atomic_codex_config_text(config, updated)
        result.setdefault("report_lines", []).extend(projected["report_lines"])
        result["context_projection"] = projected
        result["native_context"] = native
        herdr_hook = herdr_integration.migrate_hook_file(
            paths.runtime_home("codex", scope) / "hooks.json", "codex",
            source_root=active_root, already_locked=snapshot_locked,
        )
        # A user AGENTS.override.md hides the linked AGENTS.md from Codex.
        override = codex_override.apply(paths.runtime_home("codex", scope),
                                        active_root / "adapters/codex/AGENTS.md")
        return [result, herdr_hook, override]
    if runtime == "opencode":
        seeded = _seed_opencode_tui_entry(active_root, previous, scope)
        registration = herdr_integration.migrate_opencode_configs(
            paths.runtime_home("opencode", scope), active_root,
            previous=(previous or {}).get("managed_config", {}).get("herdr_opencode"),
        )
        if seeded.get("status") == "seeded":
            registration["managed_config"]["files"].append({
                "path": "tui.json",
                "added": [herdr_integration.OPENCODE_IDENTITY,
                          herdr_integration.OPENCODE_TUI_V1],
                "created": True,
                "seeded": seeded["managed_config"]["seeded"],
            })
        return [seeded, registration,
                herdr_integration.retire_opencode_skill_paths(
                    paths.runtime_home("opencode", scope), already_locked=snapshot_locked)]
    return []


def duplicate_sources(runtime: str, scope: str = "global") -> List[str]:
    native = _native_present(runtime, scope)
    if runtime == "codex":
        return ["native+plugin"] if native and _codex_plugin_active(scope) else []
    if runtime == "claude":
        return ["native+plugin"] if native and _claude_plugin_active(scope) else []
    home = paths.runtime_home(runtime, scope)
    generation = projector.opencode_generation()
    local_file = (home / projector.OPENCODE_GUARD_LEAVES[0]).is_file()
    local_package = generation != "v1" and (home / projector.OPENCODE_GUARD_LEAVES[1]).is_file()
    duplicates = []
    if local_file and local_package:
        duplicates.append("local-file+package" if generation == "v2"
                          else "observed-local-file+package:generation-unknown")
    if generation != "v1" and (home / projector.OPENCODE_GUARD_LEAVES[0]).is_symlink() and not local_file:
        duplicates.append("unresolved-local-file")
    if (local_file or local_package) and _opencode_npm_present(scope):
        duplicates.append("local+npm")
    return duplicates


def _remove_path(path: Path) -> None:
    current = safe_fs.capture_state(path)
    if current.kind == "missing":
        return
    try:
        auth = safe_fs.authority(
            path.expanduser().absolute(),
            owner="runtime-activation:validated-owned-destination",
            allowed_paths=(path.expanduser().absolute(),),
            expected=current,
        )
        safe_fs.remove_exact(auth, recursive=current.kind == "directory")
    except safe_fs.SafetyError as exc:
        raise ActivationError(str(exc)) from exc


_HERDR_INSTALL_HEADER = re.compile(r"^(?:#|//)\s*installed by herdr\s*$", re.M)
_HERDR_INTEGRATION_ID = re.compile(r"^(?:#|//)\s*HERDR_INTEGRATION_ID=(\S+)\s*$", re.M)


def _herdr_integration_id(path: Path) -> Optional[str]:
    """The integration id of a file carrying herdr's own install header, else None."""
    try:
        head = path.read_bytes()[:4096].decode("utf-8")
    except (OSError, UnicodeError):
        return None
    if not _HERDR_INSTALL_HEADER.search(head):
        return None
    match = _HERDR_INTEGRATION_ID.search(head)
    return match.group(1) if match else None


def _safe_existing_dest(
    dest: Path, kind: str, owned: set, allowed_link_roots: Sequence[Path],
    source: Optional[Path] = None, *, strict_unrecorded: bool = False,
) -> None:
    if not (dest.exists() or dest.is_symlink()):
        return
    if str(dest) in owned:
        return
    if strict_unrecorded and dest.is_symlink():
        raise ActivationError(f"unrecorded destination symlink: {dest} -> {os.readlink(dest)}")
    if dest.as_posix().endswith(tuple("/" + leaf for leaf in projector.OPENCODE_GUARD_LEAVES)):
        # Guard ownership is exact. A link elsewhere under the same source root
        # cannot authorize replacement or retirement of this plugin ID.
        if kind == "symlink" and dest.is_symlink() and source is not None and os.readlink(dest) == str(source):
            return
        raise ActivationError(f"foreign guard destination collision: {dest}")
    # herdr overwrites its own integration file on reinstall; hearting now ships the
    # same integration, so adopt that file (the caller snapshots it first).
    if (source is not None and kind != "copytree" and not dest.is_symlink() and dest.is_file()
            and _herdr_integration_id(source) is not None
            and _herdr_integration_id(dest) == _herdr_integration_id(source)):
        return
    if dest.is_symlink():
        target = dest.resolve(strict=False)
        for root in allowed_link_roots:
            try:
                target.relative_to(root.resolve(strict=False))
                return
            except ValueError:
                continue
        raise ActivationError(f"foreign destination symlink collision: {dest} -> {target}")
    if kind == "copytree":
        marker_names = (".codex-plugin", ".claude-plugin")
        if dest.is_dir() and any((dest / marker).is_dir() for marker in marker_names):
            return
    raise ActivationError(f"destination collision; refusing to overwrite: {dest}")


def _preservable_user_changes(
    _state: dict, _desired: List[dict], user_changed: dict
) -> dict:
    """Keep every in-scope prior-owned drift classified by ``_trusted_owned``.

    Rechecking these paths with ``_safe_existing_dest`` would reinterpret a
    changed Herdr copy as a fresh same-ID adoption and hide the ownership drift
    from both status and refresh. Same-ID adoption is only for unowned paths.
    """
    return {value: dict(prior) for value, prior in user_changed.items()}


def _snapshot_record(dest: Path, backup_root: Path, index: int) -> dict:
    record = {
        "dest": str(dest),
        "state": "missing",
        "backup": None,
        "target": None,
        "preimage": safe_fs.capture_state(dest).public(),
    }
    if dest.is_symlink():
        record.update(state="symlink", target=os.readlink(dest))
    elif dest.exists():
        backup = backup_root / str(index)
        record.update(state="moved", backup=str(backup))
    return record


def _copy_snapshot(
    dest: Path,
    backup_root: Path,
    index: int,
    preserve_names: Sequence[str] = (),
) -> dict:
    if not dest.exists() and not dest.is_symlink():
        return {
            "dest": str(dest),
            "state": "missing-copy",
            "backup": None,
            "target": None,
            "preimage": safe_fs.capture_state(dest).public(),
        }
    if dest.is_symlink():
        return {
            "dest": str(dest),
            "state": "symlink-copy",
            "backup": None,
            "target": os.readlink(dest),
            "preimage": safe_fs.capture_state(dest).public(),
        }
    backup = backup_root / f"protected-{index}"
    backup.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_dir():
        preserved = set(preserve_names)
        for name in preserved:
            candidate = dest / name
            if candidate.is_symlink() or (candidate.exists() and not candidate.is_dir()):
                raise ActivationError(
                    f"preserved runtime state must be a real directory: {candidate}"
                )

        def ignore(directory: str, names: List[str]) -> List[str]:
            if Path(directory) != dest:
                return []
            return sorted(preserved.intersection(names))

        shutil.copytree(dest, backup, symlinks=True, ignore=ignore)
    else:
        shutil.copy2(dest, backup)
    return {
        "dest": str(dest),
        "state": "copied",
        "backup": str(backup),
        "target": None,
        "preserve_names": sorted(preserved) if dest.is_dir() else [],
        "preimage": safe_fs.capture_state(
            dest, exclude_names=preserve_names
        ).public(),
    }


def _restore(records: List[dict]) -> None:
    for record in reversed(records):
        dest = Path(record["dest"])
        state = record["state"]
        if "preimage" not in record or "postimage" not in record:
            raise ActivationError(
                f"ownership-unproved: rollback record lacks exact state: {dest}"
            )
        preserve_names = set(record.get("preserve_names") or ())
        try:
            preimage = safe_fs.PathState.from_public(record["preimage"])
            postimage = safe_fs.PathState.from_public(record["postimage"])
            current = safe_fs.capture_state(dest, exclude_names=preserve_names)
        except safe_fs.SafetyError as exc:
            raise ActivationError(str(exc)) from exc
        if current == preimage:
            record["postimage"] = current.public()
            continue
        if current != postimage:
            raise ActivationError(
                f"concurrent-successor: rollback preserves changed target: {dest}"
            )
        if state == "copied" and Path(record["backup"]).is_file():
            # Keep the restoration's own identity for an enclosing invocation.
            # Re-reading dest after copying could instead adopt a successor.
            backup = Path(record["backup"])
            try:
                auth = safe_fs.authority(
                    dest, owner="runtime-activation:journal-file-restore",
                    allowed_paths=(dest,), allow_leaf_symlink=True,
                    expected=current,
                )
                restored = safe_fs.atomic_write_bytes(
                    auth, backup.read_bytes(), backup.stat().st_mode & 0o777,
                    create_parents=True,
                )
            except safe_fs.SafetyError as exc:
                raise ActivationError(str(exc)) from exc
            record["postimage"] = restored.public()
            continue
        if state == "moved" and not Path(record["backup"]).exists():
            # Journal was flushed before the move and the process died between
            # those two operations.  The original destination is still intact.
            continue
        preserve_in_place = state == "copied" and preserve_names and dest.is_dir()
        if not preserve_in_place and state not in {"symlink", "symlink-copy"}:
            _remove_path(dest)
        if state in {"symlink", "symlink-copy"}:
            try:
                auth = safe_fs.authority(
                    dest,
                    owner="runtime-activation:journal-symlink-restore",
                    allowed_paths=(dest,),
                    expected=current,
                )
                safe_fs.atomic_write_symlink(
                    auth, record["target"], create_parents=True
                )
            except safe_fs.SafetyError as exc:
                raise ActivationError(str(exc)) from exc
        elif state == "moved":
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(record["backup"], str(dest))
        elif state == "copied":
            backup = Path(record["backup"])
            if backup.is_dir() and preserve_in_place:
                for child in dest.iterdir():
                    if child.name not in preserve_names:
                        _remove_path(child)
                shutil.copytree(backup, dest, symlinks=True, dirs_exist_ok=True)
            else:
                _remove_path(dest)
                dest.parent.mkdir(parents=True, exist_ok=True)
                if backup.is_dir():
                    shutil.copytree(backup, dest, symlinks=True)
                else:
                    shutil.copy2(backup, dest)


def _write_journal(path: Path, runtime: str, status_value: str, records: List[dict]) -> None:
    _atomic_json(
        path,
        {
            "schema": SCHEMA,
            "runtime": runtime,
            "status": status_value,
            "records": records,
            "updated_at": _utc_now(),
        },
    )


def _journal_dest_allowed(runtime: str, dest: Path, scope: str) -> bool:
    home = paths.runtime_home(runtime, scope)
    if dest in set(_activation_protected_paths(runtime, scope)):
        return True
    exact = {
        "codex": {
            "hearting", "AGENTS.md", "agent-core", "agent-capabilities",
            "agent-roles", "agent-bin", "agent-hooks", "hooks.json", "agent-modes",
        },
        # Claude's activation-native names unioned with
        # `projector.claude_installer_owned_names()` (the same canonical
        # owner-name-set `_linked_entries()` unions in). A journal recording a
        # union-only name such as README.md/manifest.json/loops must stay
        # recoverable after a crash, or a partial reprojection can never be
        # repaired (docs/INSTALL_LAYOUT.md "owner-name-set reconciliation").
        "claude": (
            {
                "hearting", "CLAUDE.md", "core", "capabilities", "roles",
                "agent-modes", "bin", "tools", "utilities", "scaffolds",
                "statusline.sh",
            }
            | projector.claude_installer_owned_names()
        ),
        "opencode": {
            "hearting", "AGENTS.md", "agent-core", "agent-capabilities",
            "agent-roles",
        },
    }[runtime]
    if dest.parent == home and dest.name in exact:
        return True
    containers = {
        "codex": {"skills", "agents"},
        "claude": {"skills", "agents", "commands", "hooks"},
        "opencode": {"skills", "agents", "commands", "agent", "command"},
    }[runtime]
    try:
        relative = dest.relative_to(home)
    except ValueError:
        return False
    if len(relative.parts) == 2 and relative.parts[0] in containers:
        return True
    if runtime == "opencode":
        # The singular trees the current projection writes (agent/<group>/*.md)
        # and the root agent-* leaves older installers projected sit beside the
        # plural containers above; a journal record for either shape must stay
        # recoverable.
        if len(relative.parts) == 3 and relative.parts[0] == "agent" \
                and relative.parts[2].endswith(".md"):
            return True
        if len(relative.parts) == 1 and relative.parts[0].startswith("agent-"):
            return True
    if (
        runtime in {"codex", "claude"}
        and len(relative.parts) == 3
        and relative.parts[0] == "agent-modes"
        and relative.parts[2].endswith(".md")
    ):
        return True
    if runtime == "opencode" and relative.parts in {
        ("plugins", "hearting-guards.js"),
        ("plugins", "herdr-agent-state.js"),
        ("plugins", "hearting-tui-identity", "tui.ts"),
        ("plugins", "hearting-session-shell", "tui.js"),
        ("herdr-tui-session.js",),
        ("herdr-opencode", "tui.js"),
        ("tui", "hearting-tui-identity.ts"),
        ("tui", "hearting-route-status.tsx"),
        ("tui", "hearting-owned-tui.json"),
        ("tui", "hearting-owned-cli.json"),
    }:
        return True
    if runtime == "opencode" and relative.parts == (
        "plugins", "hearting-guards", "index.ts"
    ):
        return True
    return False


# destructive-ok: reason=remove only validated completed or recovered transaction roots; boundary=canonical transaction children below one runtime harness state directory
def _recover_transactions(runtime: str, scope: str = "global") -> None:
    tx_parent = paths.harness_state_dir(runtime, scope) / "transactions"
    if not tx_parent.is_dir():
        return
    for tx_root in sorted(tx_parent.iterdir(), key=lambda item: item.name):
        if not tx_root.is_dir() or tx_root.is_symlink():
            raise ActivationError(f"invalid activation transaction directory: {tx_root}")
        journal_path = tx_root / "journal.json"
        journal = _load_json(journal_path)
        if journal is None:
            # A process can die after mkdir and before the first atomic journal
            # replace.  An empty directory has no operation to recover; any
            # other journal-less contents remain suspicious and block.
            if not any(tx_root.iterdir()):
                tx_root.rmdir()
                continue
            raise ActivationError(f"activation transaction lacks journal: {tx_root}")
        if journal.get("runtime") != runtime or not isinstance(journal.get("records"), list):
            raise ActivationError(f"invalid activation transaction journal: {journal_path}")
        records = journal["records"]
        for record in records:
            dest = Path(record.get("dest", ""))
            _ensure_owned_destination(runtime, dest, scope)
            if not _journal_dest_allowed(runtime, dest, scope):
                raise ActivationError(f"transaction destination is not harness-owned: {dest}")
            state_value = record.get("state")
            if state_value not in {
                "missing", "symlink", "moved", "missing-copy", "symlink-copy", "copied"
            }:
                raise ActivationError(f"invalid transaction record state: {state_value}")
            if "preimage" not in record or "postimage" not in record:
                raise ActivationError(
                    f"ownership-unproved: transaction lacks exact state: {dest}"
                )
            backup = record.get("backup")
            if backup:
                try:
                    backup_root = (tx_root / "backup").resolve(strict=False)
                    resolved_backup = Path(backup).resolve(strict=False)
                    resolved_backup.relative_to(backup_root)
                except (ValueError, RuntimeError) as exc:
                    raise ActivationError(
                        f"transaction backup escapes journal root: {backup}"
                    ) from exc
                if state_value == "copied" and not resolved_backup.exists():
                    raise ActivationError(f"transaction config backup is missing: {backup}")
        if journal.get("status") != "committed":
            _restore(records)
        shutil.rmtree(tx_root)


def _trusted_owned(
    runtime: str, state: Optional[dict], desired: List[dict], scope: str, uninstall: bool = False
) -> tuple[set, dict]:
    """Treat activation.json as untrusted input before using deletion paths."""
    # Profile activation adopts only links that resolve to a canonical harness
    # manifest, and only where it projects (to replace them). Discovered links
    # with no record are notification-only (status names them): an installer-
    # made link and a user-made link to the same target cannot be told apart,
    # so neither refresh nor uninstall deletes them. Deletion authority comes
    # only from the exact record loop below — a path activation no longer
    # wants is Hearting's only when its recorded source still matches the
    # link's readlink exactly; a repointed link stays the user's.
    home = paths.runtime_home(runtime, scope)
    wanted = {item["dest"] for item in desired}
    trusted = (set() if runtime == "opencode" else {
        str(path) for path in _discovered_harness_links(runtime, scope)
        if str(path) in wanted
    })
    if not state:
        return trusted, {}
    allowed = set(wanted)
    desired_kind = {item["dest"]: item.get("kind") for item in desired}
    roots = []
    for key in ("source_root", "active_root"):
        value = state.get(key)
        if value:
            roots.append(Path(value))
    for root in roots:
        try:
            allowed.update(item["dest"] for item in _linked_entries(runtime, root, scope))
        except ActivationError:
            pass

    user_changed = {}
    for item in state.get("owned_paths", []):
        value = item.get("dest")
        if not value:
            continue
        dest = Path(value)
        _ensure_runtime_destination(runtime, dest, scope)
        if value not in allowed and not _journal_dest_allowed(runtime, dest, scope):
            trusted.discard(value)
            continue
        if not (dest.exists() or dest.is_symlink()):
            trusted.discard(value)
            continue

        matches = False
        exact_record = False
        if item.get("kind") == "symlink" and dest.is_symlink():
            try:
                current_target = os.readlink(dest)
                matches = exact_record = current_target == item.get("source")
                if (runtime != "opencode" and not matches and value in wanted
                        and _journal_dest_allowed(runtime, dest, scope)):
                    raw_target = Path(current_target)
                    target = raw_target if raw_target.is_absolute() else dest.parent / raw_target
                    matches = any(target.resolve(strict=False).is_relative_to(root.resolve(strict=False))
                                  for root in roots)
            except (OSError, RuntimeError, ValueError):
                matches = False
        elif item.get("kind") == "render" and not dest.is_symlink() and dest.is_file():
            try:
                matches = _bytes_sha256(dest) == item.get("content_sha256")
            except OSError:
                matches = False
        elif item.get("kind") == "copy" and not dest.is_symlink() and dest.is_file():
            try:
                current_digest = hashlib.sha256(dest.read_bytes()).hexdigest()
                expected = item.get("digest")
                if isinstance(expected, str):
                    matches = current_digest == expected
                else:
                    source = Path(item.get("source", ""))
                    matches = source.is_file() and not source.is_symlink() and (
                        dest.read_bytes() == source.read_bytes()
                    )
            except OSError:
                matches = False
        elif item.get("kind") == "copytree" and not dest.is_symlink() and dest.is_dir():
            try:
                expected = item.get("digest")
                if isinstance(expected, str):
                    matches = _tree_digest(dest) == expected
                else:
                    source = Path(item.get("source", ""))
                    matches = source.is_dir() and _tree_digest(dest) == _tree_digest(source)
            except (OSError, RuntimeError):
                matches = False

        # An exact record match is activation's own link, unchanged: it stays
        # trusted (and removable when unwanted) even when its root is gone and
        # `_linked_entries` above could not enumerate it into `allowed`.
        if matches and (exact_record or value in allowed
                        or _journal_dest_allowed(runtime, dest, scope)):
            trusted.add(value)
        else:
            trusted.discard(value)
            # Keep the renderer's existing collision behavior when a user-edited
            # regular definition would be replaced by a shipped symlink. A link
            # the user put in its place stays a preserved user change.
            if (item.get("kind") == "render" and desired_kind.get(value) == "symlink"
                    and not dest.is_symlink()
                    and not (runtime == "opencode" and projector.opencode_guard_leaf(dest, home))):
                continue
            user_changed[value] = item
    return trusted, user_changed


def _opencode_legacy_guard_transfer(desired: List[dict], user_changed: dict, scope: str):
    """Match the legacy receipt independently of the newer activation record."""
    home = paths.runtime_home("opencode", scope)
    path = manifest._manifest_path("opencode", scope)
    try:
        data, state = manifest.load_ownership_manifest(path, "opencode", scope)
    except ValueError:
        return None
    if data is None:
        return None
    guards = {}
    for item in desired:
        if not item.get("guard") or item["dest"] in user_changed:
            continue
        dest = Path(item["dest"])
        relative = dest.relative_to(home).as_posix()
        current = safe_fs.capture_state(dest)
        if current.kind == "file" and current.digest == data["files"].get(relative):
            guards[item["dest"]] = current
            if not item.get("preserve"):
                del data["files"][relative]
    return (path, data, state, guards) if guards else None


def _opencode_legacy_links(guards, desired, scope):
    """The legacy driver records the rendered guard, whose import pins its source root.

    Only that installer's exact link pairs can accompany a first handover.
    Never infer a target from a shared directory or from activation's new bundle.
    """
    plan = projector.plan(["opencode"], scope=scope)["opencode"]
    module = paths.agent_home() / "adapters/opencode/plugins/hearting-guards.js"
    if not any(entry.get("guard") and entry["dest"] in guards
               and entry.get("dependencies") == [str(module)]
               and entry.get("content_sha256") == guards[entry["dest"]].digest for entry in plan):
        return {}
    wanted = {entry["dest"] for entry in desired if entry["kind"] == "symlink"}
    links = {}
    for entry in plan:
        if entry["action"] != "symlink" or entry["dest"] not in wanted or entry.get("guard"):
            continue
        dest = Path(entry["dest"])
        if dest.is_symlink():
            current = safe_fs.capture_state(dest)
            if current.link_target == entry["source"]:
                links[str(dest)] = current
    return links


# destructive-ok: reason=discard the active runtime transaction after commit or exact rollback; boundary=one UUID transaction root created below runtime harness state
def _apply_transaction(
    runtime: str,
    desired: List[dict],
    previous: Optional[dict],
    mode: str,
    scope: str,
    source_roots: Sequence[Path] = (),
    protected_paths: Sequence[Path] = (),
    commit_callback=None,
    transaction_snapshot: Optional[dict] = None,
    rewrite_owned: Optional[Dict[str, str]] = None,
) -> List[dict]:
    state_dir = paths.harness_state_dir(runtime, scope)
    tx_root = state_dir / "transactions" / uuid.uuid4().hex
    backup_root = tx_root / "backup"
    owned, user_changed = _trusted_owned(runtime, previous, desired, scope)
    rewrite_owned = dict(rewrite_owned or {})
    for value in rewrite_owned:  # an edited Hearting file whose edit is already kept aside
        owned.add(value)
        user_changed.pop(value, None)
    legacy_transfer = (_opencode_legacy_guard_transfer(desired, user_changed, scope)
                       if runtime == "opencode" else None)
    legacy_links = {}
    if legacy_transfer:
        owned.update(legacy_transfer[3])
        if previous is None:
            legacy_links = _opencode_legacy_links(legacy_transfer[3], desired, scope)
            owned.update(legacy_links)
    desired_by_dest = {entry["dest"]: entry for entry in desired}
    removal = [Path(item) for item in owned if item not in desired_by_dest]
    removal.extend(Path(item) for item in user_changed if item not in desired_by_dest)

    allowed_link_roots = list(source_roots)
    if previous:
        for key in ("source_root", "active_root"):
            if previous.get(key):
                allowed_link_roots.append(Path(previous[key]))

    changed: List[dict] = []
    preserved: List[dict] = []
    snapshots: List[dict] = []
    seen = set()
    fail_after = int(os.environ.get("HARNESS_RUNTIME_FAIL_AFTER", "0") or "0")
    operation_count = 0
    journal_path = tx_root / "journal.json"
    tx_root.mkdir(parents=True, exist_ok=True)
    _write_journal(journal_path, runtime, "preparing", snapshots)

    try:
        for dest in protected_paths:
            _ensure_owned_destination(runtime, dest, scope)
            record = _copy_snapshot(dest, backup_root, len(snapshots))
            outer = next((item for item in (transaction_snapshot or {}).get("records", [])
                          if item["dest"] == str(dest) and "_postimage" in item), None)
            if outer is not None and (
                safe_fs.PathState.from_public(record["preimage"]) != outer["_postimage"]
            ):
                # A journal preimage observed after invocation capture is not
                # a mutation this invocation owns. Do not admit or hand it back.
                raise ActivationError(f"concurrent-successor: invocation target changed: {dest}")
            record["postimage"] = record["preimage"]
            snapshots.append(record)
            _write_journal(journal_path, runtime, "preparing", snapshots)
        if legacy_transfer:
            manifest_path, _, expected_manifest, _ = legacy_transfer
            record = next(item for item in snapshots if item["dest"] == str(manifest_path))
            if safe_fs.PathState.from_public(record["preimage"]) != expected_manifest:
                raise ActivationError(f"concurrent-successor: legacy manifest changed: {manifest_path}")

        # Check the receipt's guard before considering any accompanying links.
        ordered = sorted(desired, key=lambda item: not item.get("guard"))
        for dest in removal + [Path(item["dest"]) for item in ordered]:
            key = str(dest)
            if key in seen:
                continue
            seen.add(key)
            _ensure_owned_destination(runtime, dest, scope)
            prior = user_changed.get(key)
            if desired_by_dest.get(key, {}).get("preserve"):
                prior = next((item for item in (previous or {}).get("owned_paths", [])
                              if item.get("dest") == key), None)
                if prior is not None:
                    preserved.append(dict(prior))
                continue  # preserving an unowned carrier does not adopt it
            if prior is not None:
                # _trusted_owned already proved this is an in-scope recorded
                # path whose current state differs from its prior receipt.
                # Preserve it before the generic same-ID Herdr adoption path
                # can treat it as a new, unowned destination.
                preserved.append(dict(prior))
                continue
            kind = desired_by_dest.get(key, {}).get("kind", "remove")
            source = desired_by_dest.get(key, {}).get("source")
            _safe_existing_dest(dest, kind, owned, allowed_link_roots,
                                Path(source) if source else None,
                                strict_unrecorded=(runtime == "opencode"))
            record = _snapshot_record(dest, backup_root, len(snapshots))
            if key in legacy_links and safe_fs.PathState.from_public(record["preimage"]) != legacy_links[key]:
                raise ActivationError(f"concurrent-successor: legacy link changed: {dest}")
            if legacy_transfer and key in legacy_transfer[3]:
                if safe_fs.PathState.from_public(record["preimage"]) != legacy_transfer[3][key]:
                    raise ActivationError(f"concurrent-successor: legacy guard changed: {dest}")
            record["postimage"] = (
                safe_fs.PathState("missing").public()
                if record["state"] == "moved"
                else record["preimage"]
            )
            snapshots.append(record)
            _write_journal(journal_path, runtime, "preparing", snapshots)
            if record["state"] == "moved":
                Path(record["backup"]).parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(dest), record["backup"])
                if key in rewrite_owned and _bytes_sha256(Path(record["backup"])) != rewrite_owned[key]:
                    # Edited again after its earlier edit was kept aside: the backup
                    # is discarded on commit, so stop and let rollback put it back.
                    raise ActivationError(
                        f"concurrent-successor: {dest} changed while its edit was being kept; "
                        "rerun to keep the newer edit too")

        _write_journal(journal_path, runtime, "applying", snapshots)

        for dest in removal:
            if any(entry.get("dest") == str(dest) for entry in preserved):
                continue
            for record in snapshots:
                if record["dest"] == str(dest):
                    record["postimage"] = safe_fs.PathState("missing").public()
                    break
            _write_journal(journal_path, runtime, "applying", snapshots)
            _remove_path(dest)
            for record in snapshots:
                if record["dest"] == str(dest):
                    record["postimage"] = safe_fs.capture_state(dest).public()
                    break
            _write_journal(journal_path, runtime, "applying", snapshots)
            operation_count += 1
            if fail_after and operation_count >= fail_after:
                raise ActivationError(f"injected failure after operation {operation_count}")

        for item in desired:
            source = Path(item["source"])
            dest = Path(item["dest"])
            if item.get("preserve") or any(entry.get("dest") == str(dest) for entry in preserved):
                continue
            for record in snapshots:
                if record["dest"] == str(dest):
                    record["postimage"] = safe_fs.PathState("missing").public()
                    break
            _write_journal(journal_path, runtime, "applying", snapshots)
            dest.parent.mkdir(parents=True, exist_ok=True)
            if item["kind"] == "copytree":
                _remove_path(dest)
                shutil.copytree(source, dest, symlinks=False)
            elif item["kind"] == "render":
                # Rendered bytes replace a shipped link (the link itself, never
                # its target) or an earlier render of this activation.
                current = safe_fs.capture_state(dest)
                try:
                    auth = safe_fs.authority(
                        dest,
                        owner=f"runtime-activation:{runtime}:{item['surface']}:render",
                        allowed_paths=(dest,), allow_leaf_symlink=True,
                        expected=current,
                    )
                    safe_fs.atomic_write_bytes(
                        auth, item["content"].encode("utf-8"), item.get("mode", 0o644),
                        expected=current, create_parents=True,
                    )
                except (OSError, safe_fs.SafetyError) as exc:
                    raise ActivationError(str(exc)) from exc
            elif item["kind"] == "copy":
                current = safe_fs.capture_state(dest)
                try:
                    auth = safe_fs.authority(
                        dest,
                        owner=f"runtime-activation:{runtime}:{item['surface']}:copy",
                        allowed_paths=(dest,), allow_leaf_symlink=True,
                        expected=current,
                    )
                    safe_fs.atomic_write_bytes(
                        auth, source.read_bytes(), source.stat().st_mode & 0o777,
                        expected=current, create_parents=True,
                    )
                except (OSError, safe_fs.SafetyError) as exc:
                    raise ActivationError(str(exc)) from exc
            else:
                current = legacy_links.get(str(dest)) or safe_fs.capture_state(dest)
                try:
                    auth = safe_fs.authority(
                        dest,
                        owner=f"runtime-activation:{runtime}:{item['surface']}",
                        allowed_paths=(dest,),
                        expected=current,
                    )
                    safe_fs.atomic_write_symlink(
                        auth, str(source), create_parents=True
                    )
                except safe_fs.SafetyError as exc:
                    raise ActivationError(str(exc)) from exc
            for record in snapshots:
                if record["dest"] == str(dest):
                    record["postimage"] = safe_fs.capture_state(dest).public()
                    break
            _write_journal(journal_path, runtime, "applying", snapshots)
            applied = dict(item)
            applied.pop("content", None)  # rendered state keeps content_sha256 only
            if item["kind"] == "copy":
                applied["digest"] = hashlib.sha256(dest.read_bytes()).hexdigest()
            elif item["kind"] == "copytree":
                applied["digest"] = _tree_digest(dest)
            changed.append(applied)
            operation_count += 1
            if fail_after and operation_count >= fail_after:
                raise ActivationError(f"injected failure after operation {operation_count}")

        owned_entries = changed + preserved
        if legacy_transfer and any(not desired_by_dest[key].get("preserve") for key in legacy_transfer[3]):
            manifest_path, transferred, expected_manifest, _ = legacy_transfer
            auth = safe_fs.authority(
                manifest_path, owner="runtime-activation:legacy-guard-handover",
                allowed_paths=(manifest_path,), allow_leaf_symlink=False,
                expected=expected_manifest,
            )
            postimage = safe_fs.atomic_write_bytes(
                auth, json.dumps(transferred, sort_keys=True, ensure_ascii=False,
                                 indent=2).encode("utf-8"), 0o600,
            )
            record = next(item for item in snapshots if item["dest"] == str(manifest_path))
            record["postimage"] = postimage.public()
            _write_journal(journal_path, runtime, "applying", snapshots)
        if commit_callback is not None:
            try:
                commit_callback(owned_entries)
            finally:
                protected = {str(path) for path in protected_paths}
                if runtime == "opencode":
                    # This receipt has its own mutation postimage. A current
                    # successor is never the handover's rollback authority.
                    protected.discard(str(manifest._manifest_path(runtime, scope)))
                for record in snapshots:
                    if record["dest"] in protected:
                        record["postimage"] = safe_fs.capture_state(
                            Path(record["dest"]),
                            exclude_names=record.get("preserve_names") or (),
                        ).public()
                _write_journal(journal_path, runtime, "applying", snapshots)
        _write_journal(journal_path, runtime, "committed", snapshots)
    except Exception:
        for record in snapshots:
            if "postimage" not in record:
                record["postimage"] = safe_fs.capture_state(
                    Path(record["dest"]),
                    exclude_names=record.get("preserve_names") or (),
                ).public()
        _restore(snapshots)
        shutil.rmtree(tx_root, ignore_errors=True)
        raise
    finally:
        # Mutation-tracked invocation leaves consume the journal's authority,
        # including a restoration's postimage or a refused successor. Other
        # leaves retain the existing invocation sealing contract.
        for outer in (transaction_snapshot or {}).get("records", []):
            if "_postimage" not in outer:
                continue
            record = next((item for item in snapshots
                           if item["dest"] == outer["dest"]), None)
            if record is not None:
                postimage = safe_fs.PathState.from_public(record["postimage"])
                outer["_postimage"] = postimage
                outer["postimage"] = postimage.public()

    shutil.rmtree(tx_root, ignore_errors=True)
    return changed


def _projection_digest(entries: List[dict]) -> str:
    base = _digest_paths(Path(value) for item in entries
                         for value in [item["source"], *item.get("dependencies", [])])
    rendered = sorted(
        (item["dest"], item["content_sha256"]) for item in entries if item.get("kind") == "render"
    )
    if not rendered:
        return base  # an install with no rendered agent keeps its existing digest
    digest = hashlib.sha256(base.encode())
    for dest, sha in rendered:
        digest.update(f"\0render\0{dest}\0{sha}".encode())
    return digest.hexdigest()


def _activation_owned_paths(
    runtime: str, source: Optional[str] = None, scope: str = "global"
) -> List[Path]:
    """Return the closed invocation rollback set.

    The runtime-local ``.harness`` directory is a container, not an owned leaf.
    Only its activation record and installer-created namespaces are admitted;
    runtime dispatch, managed sessions, and all unknown siblings remain outside
    the set even when they sit beneath that directory.
    """
    state = _load_json(_state_path(runtime, scope))
    roots: List[Path] = []
    if source:
        roots.append(_real_source(source))
    if state:
        for key in ("source_root", "active_root"):
            value = state.get(key)
            if isinstance(value, str):
                roots.append(Path(value))
    try:
        roots.append(paths.agent_home().resolve(strict=True))
    except (OSError, RuntimeError):
        pass

    destinations: List[Path] = [
        _state_path(runtime, scope),
        *(paths.harness_state_dir(runtime, scope) / name for name in (
            "transactions", "bundles", "config-backups", "disabled-plugins"
        )),
    ]
    if runtime == "claude":
        destinations.append(_config_path(runtime, scope, "settings.json"))
    elif runtime == "codex":
        destinations.extend(_activation_protected_paths(runtime, scope)[1:])
    elif runtime == "opencode":
        destinations.append(manifest._manifest_path(runtime, scope))
        destinations.append(paths.runtime_home(runtime, scope) / "opencode.json")

    discovery: set[Path] = set()
    for root in roots:
        try:
            discovery.update(Path(item["dest"]) for item in _linked_entries(runtime, root, scope))
        except ActivationError:
            continue
    destinations.extend(sorted(discovery, key=lambda item: str(item)))

    # A previous activation may have owned a projection that the current source
    # no longer contains.  Admit only the same projection policy's exact leaves;
    # legacy plugin/quarantine records are intentionally inert.
    if state:
        for item in state.get("owned_paths", []):
            if not isinstance(item, dict) or not isinstance(item.get("dest"), str):
                continue
            candidate = Path(item["dest"])
            if _journal_dest_allowed(runtime, candidate, scope):
                destinations.append(candidate)

    result: List[Path] = []
    seen: set[str] = set()
    for destination in destinations:
        key = str(destination)
        if key in seen:
            continue
        seen.add(key)
        result.append(destination)
    return result


def _test_after_capture_handshake(runtime: str, snapshot: dict) -> None:
    """Fixture-only acknowledgement barrier for an external dispatch writer."""
    fixture_raw = os.environ.get("HEARTING_FIXTURE_ROOT")
    handshake_raw = os.environ.get("HARNESS_RUNTIME_TEST_AFTER_CAPTURE_DIR")
    selected = os.environ.get("HARNESS_RUNTIME_TEST_AFTER_CAPTURE_RUNTIME")
    if not handshake_raw and not selected:
        return
    if selected != runtime:
        return
    if not fixture_raw or not handshake_raw:
        raise ActivationError("invalid after-capture fixture handshake configuration")

    fixture = Path(fixture_raw).expanduser().absolute().resolve(strict=False)
    directory = Path(handshake_raw).expanduser()
    if not directory.is_absolute():
        raise ActivationError("after-capture handshake directory must be absolute")
    directory = directory.resolve(strict=False)
    try:
        directory.relative_to(fixture)
    except ValueError as exc:
        raise ActivationError(
            f"after-capture handshake directory escapes fixture root: {directory}"
        ) from exc
    directory.mkdir(parents=True, exist_ok=True)

    canonical_raw = os.environ.get("AGENT_DISPATCH_JOBS")
    if not canonical_raw:
        raise ActivationError("after-capture fixture requires AGENT_DISPATCH_JOBS")
    canonical_path = Path(canonical_raw).expanduser()
    if not canonical_path.is_absolute():
        raise ActivationError("AGENT_DISPATCH_JOBS must be absolute for fixture handshake")
    canonical_jobs = canonical_path.resolve(strict=False)
    try:
        selection = dispatch_contract.resolve_global_registry(
            paths.agent_home(),
            str(canonical_path),
            1,
            "start",
            environ=os.environ,
        )
    except Exception as exc:
        raise ActivationError(f"after-capture canonical dispatch resolution failed: {exc}") from exc
    if selection.path != canonical_jobs:
        raise ActivationError(
            "after-capture canonical dispatch mismatch: "
            f"exported={canonical_jobs} resolved={selection.path}"
        )

    snapshot_root = Path(snapshot["root"]).resolve(strict=False)
    try:
        snapshot_root.relative_to(fixture)
    except ValueError as exc:
        raise ActivationError(
            f"after-capture snapshot root escapes fixture root: {snapshot_root}"
        ) from exc

    ready = directory / "ready.json"
    ack = directory / "ack.json"
    for path in (ready, ack):
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ActivationError(f"after-capture handshake path is not a regular file: {path}")
        if path.exists():
            # destructive-ok: reason=replace one stale fixture handshake file; boundary=ready.json or ack.json below the contained test directory
            path.unlink()

    nonce = uuid.uuid4().hex
    ready_payload = {
        "schema": 1,
        "phase": "after-capture-before-activate",
        "runtime": runtime,
        "nonce": nonce,
        "canonical_jobs": str(canonical_jobs),
        "snapshot_root": str(snapshot_root),
    }
    temporary = directory / f".ready-{nonce}.tmp"
    try:
        temporary.write_text(
            json.dumps(ready_payload, sort_keys=True, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )
        with temporary.open("rb") as handle:
            os.fsync(handle.fileno())
        # destructive-ok: reason=atomically publish the exact fixture ready signal; boundary=ready.json below the contained test directory
        os.replace(temporary, ready)
        try:
            directory_fd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError:
            pass

        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            if ack.is_file() and not ack.is_symlink():
                try:
                    data = json.loads(ack.read_text(encoding="utf-8"))
                except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise ActivationError(f"invalid after-capture acknowledgement: {ack}: {exc}") from exc
                expected = {
                    "schema", "phase", "runtime", "nonce", "canonical_jobs",
                    "appended_sha256", "created_entries",
                }
                if set(data) != expected:
                    raise ActivationError(f"after-capture acknowledgement shape mismatch: {ack}")
                if (
                    data.get("schema") != 1
                    or data.get("phase") != "writer-complete"
                    or data.get("runtime") != runtime
                    or data.get("nonce") != nonce
                    or data.get("canonical_jobs") != str(canonical_jobs)
                    or not isinstance(data.get("appended_sha256"), str)
                    or not re.fullmatch(r"[0-9a-fA-F]{64}", data["appended_sha256"])
                    or not isinstance(data.get("created_entries"), list)
                    or not all(isinstance(item, str) and item for item in data["created_entries"])
                ):
                    raise ActivationError(f"after-capture acknowledgement identity mismatch: {ack}")
                return
            time.sleep(0.01)
    finally:
        if temporary.exists() or temporary.is_symlink():
            # destructive-ok: reason=remove one bounded fixture handshake temporary; boundary=one temporary file below the contained test directory
            temporary.unlink()
    raise ActivationError(f"after-capture acknowledgement timed out: {ack}")


# destructive-ok: reason=discard a failed invocation snapshot; boundary=one mkdtemp rollback root created by this capture
def capture_runtime_state(
    runtime: str, source: Optional[str] = None, scope: str = "global"
) -> dict:
    """Capture the bounded activation surface for invocation-level rollback."""
    if runtime not in RUNTIMES:
        raise ActivationError(f"unsupported runtime: {runtime}")
    _validate_scope(runtime, scope)
    _validate_state_dir(runtime, scope)
    full_copy_paths = _activation_owned_paths(runtime, source, scope)
    candidate_paths = list(full_copy_paths)
    locks = safe_fs.TargetLocks(candidate_paths)
    try:
        locks.__enter__()
    except safe_fs.SafetyError as exc:
        raise ActivationError(str(exc)) from exc
    try:
        # A journal seen only under the invocation locks belongs to no live activation.
        _recover_transactions(runtime, scope)
        full_copy_paths = _activation_owned_paths(runtime, source, scope)
    except BaseException:
        locks.__exit__(None, None, None)
        raise
    snapshot_root = Path(tempfile.mkdtemp(prefix=f"harness-{runtime}-rollback-"))
    backup_root = snapshot_root / "backup"
    records: List[dict] = []
    seen = set()
    try:
        for dest in full_copy_paths:
            key = str(dest)
            if key in seen:
                continue
            seen.add(key)
            _ensure_owned_destination(runtime, dest, scope)
            record = _copy_snapshot(
                dest, backup_root, len(records))
            record["_preimage"] = safe_fs.capture_state(
                dest
            )
            if runtime == "opencode" and dest == manifest._manifest_path(runtime, scope):
                # Only the handover journal may advance this receipt's state.
                # In particular, failure sealing must not adopt live user bytes.
                record["_postimage"] = record["_preimage"]
                record["postimage"] = record["_preimage"].public()
            records.append(record)
        for dest in full_copy_paths:
            key = str(dest)
            if key in seen:
                continue
            seen.add(key)
            _ensure_runtime_destination(runtime, dest, scope)
            if dest.exists() and not dest.is_symlink():
                # A regular foreign destination makes activation block before
                # mutation, so it does not need a potentially unbounded copy.
                continue
            record = _copy_snapshot(dest, backup_root, len(records))
            record["_preimage"] = safe_fs.capture_state(dest)
            records.append(record)
    except Exception:
        shutil.rmtree(snapshot_root, ignore_errors=True)
        locks.__exit__(None, None, None)
        raise
    snapshot = {
        "runtime": runtime,
        "scope": scope,
        "root": str(snapshot_root),
        "records": records,
        "_locks": locks,
        "_sealed": False,
    }
    try:
        _test_after_capture_handshake(runtime, snapshot)
    except Exception:
        discard_runtime_state(snapshot)
        raise
    return snapshot


def seal_runtime_state(snapshot: dict) -> None:
    """Seal untracked leaves under invocation locks; retain mutation postimages."""

    if snapshot.get("_sealed"):
        return
    for record in snapshot["records"]:
        if "_postimage" in record:
            continue
        postimage = safe_fs.capture_state(
            Path(record["dest"]),
            exclude_names=record.get("preserve_names") or (),
        )
        record["_postimage"] = postimage
        # `_restore()` is also used for crash-journal recovery and therefore
        # consumes the redacted/public form.  Seal both representations from
        # the same observation while the canonical target locks are held.
        record["postimage"] = postimage.public()
    snapshot["_sealed"] = True


def restore_runtime_state(snapshot: dict) -> None:
    runtime = snapshot["runtime"]
    scope = snapshot["scope"]
    if not snapshot.get("_sealed"):
        raise ActivationError("ownership-unproved: runtime snapshot postimage is not sealed")
    restore_records = []
    successors = []
    try:
        for record in snapshot["records"]:
            dest = Path(record["dest"])
            _ensure_owned_destination(runtime, dest, scope)
            current = safe_fs.capture_state(
                dest, exclude_names=record.get("preserve_names") or ()
            )
            preimage = record.get("_preimage")
            postimage = record.get("_postimage")
            if not isinstance(preimage, safe_fs.PathState) or not isinstance(
                postimage, safe_fs.PathState
            ):
                raise ActivationError(
                    f"ownership-unproved: runtime snapshot state is incomplete: {dest}"
                )
            if current == preimage:
                continue
            if current != postimage:
                successors.append(str(dest))
                continue
            restore_records.append(record)
        # A changed leaf remains untouched without stranding independently
        # proved rollback records, including the invocation's transaction tree.
        _restore(restore_records)
        if successors:
            raise ActivationError(
                "concurrent-successor: runtime rollback preserves changed target: "
                + "; ".join(successors)
            )
    finally:
        locks = snapshot.get("_locks")
        if isinstance(locks, safe_fs.TargetLocks):
            locks.__exit__(None, None, None)
            snapshot["_locks"] = None


# destructive-ok: reason=discard a consumed invocation snapshot; boundary=exact mkdtemp rollback root carried by the snapshot object
def discard_runtime_state(snapshot: dict) -> None:
    locks = snapshot.get("_locks")
    if isinstance(locks, safe_fs.TargetLocks):
        locks.__exit__(None, None, None)
        snapshot["_locks"] = None
    shutil.rmtree(snapshot["root"], ignore_errors=True)


def _entries_healthy(entries: List[dict]) -> tuple[bool, bool]:
    missing = False
    stale = False
    for item in entries:
        source = Path(item["source"])
        dest = Path(item["dest"])
        if any(not Path(value).is_file() for value in item.get("dependencies", [])):
            missing = True
        if item.get("preserve"):
            continue
        if not source.exists():
            missing = True
        if not (dest.exists() or dest.is_symlink()):
            missing = True
            continue
        if item.get("kind") == "copytree":
            if _tree_digest(dest) != _tree_digest(source):
                stale = True
        elif item.get("kind") == "render":
            try:
                if dest.is_symlink() or not dest.is_file() or dest.read_bytes() != item["content"].encode("utf-8"):
                    stale = True
            except OSError:
                stale = True
        elif item.get("kind") == "copy":
            try:
                if (
                    dest.is_symlink()
                    or not dest.is_file()
                    or dest.read_bytes() != source.read_bytes()
                    or (dest.stat().st_mode & 0o777) != (source.stat().st_mode & 0o777)
                ):
                    stale = True
            except OSError:
                stale = True
        elif not dest.is_symlink() or dest.resolve(strict=False) != source.resolve(strict=False):
            stale = True
    return missing, stale


def _bundle_checksum(active_root: Path) -> Optional[str]:
    metadata_path = active_root.parent / "bundle.json"
    if not metadata_path.is_file() or not active_root.is_dir():
        return None
    metadata = _load_json(metadata_path) or {}
    expected = metadata.get("checksum")
    if not isinstance(expected, str):
        return None
    if metadata.get("source_link"):
        # A linked bundle asserts two things and both must hold: the link still
        # names the release it recorded, AND that release still hashes to what was
        # sealed. Verifying only the link would make `bundle_stale` unfalsifiable
        # (status compares this value against the one it just came from), and a
        # release replaced in place under the same version tag would read as fresh.
        recorded = metadata.get("source_root")
        if not isinstance(recorded, str) or not active_root.is_symlink():
            return None
        if not _same_tree(active_root, Path(recorded)):
            return None
    return expected if _tree_digest(active_root) == expected else None


def _capture_replaced_installer_targets(
    previous: Optional[dict], desired: List[dict]
) -> dict:
    """Durable, write-once-per-dest record of what a dest pointed at before
    activation first took it over (docs/INSTALL_LAYOUT.md "owner-name-set
    reconciliation"). Must run before `_apply_transaction` mutates any dest.

    Carries every prior entry forward byte-for-byte -- a refresh or
    re-activation never overwrites an already-recorded original target, only
    adds an entry the first time a *new* dest becomes activation-owned (e.g. a
    future owner-name-set union growing).
    """
    carried: dict = dict((previous or {}).get("replaced_installer_symlink_targets") or {})
    previously_owned_dests = {
        item.get("dest") for item in (previous or {}).get("owned_paths", []) if item.get("dest")
    }
    for item in desired:
        dest_str = item["dest"]
        if dest_str in carried or dest_str in previously_owned_dests:
            continue
        dest = Path(dest_str)
        if not dest.is_symlink():
            continue
        try:
            carried[dest_str] = os.readlink(dest)
        except OSError:
            continue
    return carried


def activate(
    runtime: str,
    mode: str,
    source: Optional[str] = None,
    scope: str = "global",
    *,
    transaction_snapshot: Optional[dict] = None,
) -> dict:
    if runtime not in RUNTIMES:
        raise ActivationError(f"unsupported runtime: {runtime}")
    if mode not in MODES:
        raise ActivationError(f"unsupported activation mode: {mode}")

    _validate_scope(runtime, scope)
    _validate_external_plugin_conflicts(runtime, scope)
    _validate_state_dir(runtime, scope)
    _recover_transactions(runtime, scope)
    source_root = _real_source(source)
    _validate_source_symlinks(source_root)
    revision = source_revision(source_root)
    previous_path = _state_path(runtime, scope)
    previous = _load_json(previous_path)

    active_root = source_root
    if mode == "packaged":
        active_root = _build_bundle(runtime, source_root, revision, scope)

    # This is an independent user preference seed, not an activation-owned
    # projection. A later refresh, rollback, or uninstall must not remove it.
    try:
        model_config_action = user_model_config.seed_model_config(
            runtime,
            active_root / "adapters" / runtime / "config" / "models.conf",
            paths.runtime_home(runtime, scope),
        )
    except user_model_config.UserModelConfigError as exc:
        raise ActivationError(str(exc)) from exc
    # The table is settled before the default agent definitions are drawn from it, so one
    # refresh leaves the table and the definitions agreeing. Never fails the activation.
    model_follow_lines = _follow_models(runtime, active_root, scope)

    desired = _desired_entries(runtime, mode, source_root, active_root, revision, scope)
    agent_report_lines = _native_agent_entries(
        runtime, active_root, paths.runtime_home(runtime, scope))[1]
    agent_report_lines.extend(dict.fromkeys(item["detail"] for item in desired
                                            if item.get("guard") and item.get("detail")))
    agent_report_lines.extend(_edited_render_lines(runtime, previous, desired))
    rewrite_owned: Dict[str, str] = {}
    kept_lines: List[str] = []
    skipped_rules: List[str] = []
    if runtime == "opencode":
        if user_rules.carry_enabled():
            skipped_rules = user_rules.collect(paths.runtime_home("claude"))[1]
        edited, kept_lines = _keep_edited_opencode_bootstrap(previous, scope)
        rewrite_owned.update(edited)
    digest = _projection_digest(desired)
    packaged_checksum = _bundle_checksum(active_root) if mode == "packaged" else None
    if mode == "packaged" and packaged_checksum is None:
        raise ActivationError(f"packaged bundle checksum mismatch: {active_root}")
    # Must run before _apply_transaction touches any dest below -- this is
    # the only point where "what did the installer leave here" is still
    # observable for a dest activation is about to adopt for the first time.
    replaced_installer_symlink_targets = _capture_replaced_installer_targets(previous, desired)
    context_report_lines: List[str] = []

    def commit_state(owned):
        local_hook_trust_record = None
        config_changes = _prepare_runtime_config(runtime, active_root, previous, scope,
                                                 native_locked=True,
                                                 # the whole command's snapshot keeps its files locked
                                                 snapshot_locked=bool((transaction_snapshot or {}).get("_locks")))
        for change in config_changes:
            context_report_lines.extend(change.get("report_lines", []))
        previous_managed = (previous or {}).get("managed_config", {})
        if runtime == "codex" and scope == "global":
            try:
                import codex_hook_trust
                prior_trust = previous_managed.get("codex_hook_trust") if isinstance(previous_managed, dict) else None
                hooks_file = active_root / "adapters/codex/hooks/hooks.json"
                trust_result = codex_hook_trust.record_managed_trust(
                    paths.runtime_home("codex", scope), hooks_file, prior_trust
                )
                local_hook_trust_record = trust_result.get("record")
                context_report_lines.extend(trust_result.get("report_lines", []))
            except Exception as exc:
                context_report_lines.append(
                    f"Codex hook trust skipped: {str(exc).splitlines()[0][:180]}"
                )
        previous_native = previous_managed.get("native_context", {}) if isinstance(previous_managed, dict) else {}
        native_context = dict(previous_native) if isinstance(previous_native, dict) else {}
        projected_native = next((change.get("native_context") for change in config_changes
                                 if isinstance(change.get("native_context"), dict)), None)
        if projected_native:
            for adapter_name, adapter_record in projected_native.items():
                old_adapter = native_context.get(adapter_name, {})
                old_adapter = dict(old_adapter) if isinstance(old_adapter, dict) else {}
                new_adapter = dict(adapter_record) if isinstance(adapter_record, dict) else {}
                old_keys = old_adapter.get("keys", {})
                new_keys = new_adapter.get("keys", {})
                merged_keys = dict(old_keys) if isinstance(old_keys, dict) else {}
                if isinstance(new_keys, dict):
                    merged_keys.update(new_keys)
                old_adapter.update(new_adapter)
                old_adapter["keys"] = merged_keys
                native_context[adapter_name] = old_adapter
        state = {
            "schema": SCHEMA,
            "runtime": runtime,
            "mode": mode,
            "scope": scope,
            "source_root": str(source_root),
            "source_revision": revision,
            "active_root": str(active_root),
            "active_revision": revision,
            "bundle_checksum": packaged_checksum,
            "activated_projection_digest": digest,
            "owned_paths": owned,
            "discovery_paths": [item["dest"] for item in owned],
            "session_action": SESSION_ACTIONS[runtime],
            "external_dependencies": [],
            "managed_config": {
                "native_context": native_context,
                "claude_hooks": next(
                    (
                        change["managed_hooks"]
                        for change in config_changes
                        if change.get("kind") == "claude-settings-merged"
                    ),
                    {},
                ),
                "claude_values": next(
                    (
                        change["managed_values"]
                        for change in config_changes
                        if change.get("kind") == "claude-settings-merged"
                    ),
                    {},
                ),
                "claude_conflicts": next(
                    (
                        change["conflicts"]
                        for change in config_changes
                        if change.get("kind") == "claude-settings-merged"
                    ),
                    [],
                ),
                "codex_identity": next(
                    (
                        change.get("managed_config")
                        for change in config_changes
                        if change.get("kind") == "codex-config-merged"
                        and change.get("managed_config")
                    ),
                    None,
                ),
                "codex_tui": next(
                    (change["tui_record"] for change in config_changes if "tui_record" in change),
                    (previous.get("managed_config") or {}).get("codex_tui") if previous else None,
                ),
                "opencode_tui": next(
                    (
                        change.get("managed_config")
                        for change in config_changes
                        if change.get("kind") == "opencode-tui-seeded"
                        and change.get("managed_config")
                    ),
                    None,
                ),
                "codex_herdr_hook": next(
                    (change.get("managed_config") for change in config_changes
                     if change.get("action") == "herdr-codex-session-hook"
                     and change.get("managed_config")),
                    previous_managed.get("codex_herdr_hook") if isinstance(previous_managed, dict) else None,
                ),
                "herdr_opencode": next(
                    (change.get("managed_config") for change in config_changes
                     if change.get("kind") == "herdr-opencode-registration"),
                    previous_managed.get("herdr_opencode") if isinstance(previous_managed, dict) else None,
                ),
                "codex_conflicts": next(
                    (
                        change["conflicts"]
                        for change in config_changes
                        if change.get("kind") == "codex-config-merged"
                    ),
                    [],
                ),
                "model_config": model_config_action,
                "codex_hook_trust": local_hook_trust_record or (
                    previous_managed.get("codex_hook_trust") if isinstance(previous_managed, dict) else None
                ),
                # Rule files already named in a notice; a later run names only new ones.
                "opencode_user_rules_skipped": skipped_rules,
            },
            "replaced_installer_symlink_targets": replaced_installer_symlink_targets,
            "activated_at": _utc_now(),
        }
        _atomic_json(previous_path, state)

    _apply_transaction(
        runtime,
        desired,
        previous,
        mode,
        scope,
        source_roots=(source_root, active_root),
        protected_paths=_activation_protected_paths(runtime, scope),
        commit_callback=commit_state,
        transaction_snapshot=transaction_snapshot,
        rewrite_owned=rewrite_owned,
    )
    retired_memory_state.retire()  # distiller-era state files, once; silent
    # Notices reach the person on every path, including release install/update.
    notices = list(kept_lines)
    if runtime == "opencode":
        notices.extend(_opencode_carry_notices(previous, scope, skipped_rules))
    report = status(runtime, scope)
    report["preserved"] = list(report.get("user_changed", []))
    report["report_lines"] = (list(context_report_lines) + list(agent_report_lines) + notices
                              + list(report.get("report_lines", [])))
    # What was done to the model table is also a notice: a release that reads an activation
    # report from a newer one carries over only `preserved` and `notices`, and would say
    # nothing of the first edit to the person's table. This release takes the same line once.
    report["notices"] = [*notices, *model_follow_lines]
    report["model_follow_lines"] = model_follow_lines
    return report


# What this process's activations did to a model table so far. The report of an activation that
# fails after its table was edited is not built, so the caller reads the lines here.
MODEL_FOLLOW_LINES: List[str] = []


def _follow_models(runtime: str, active_root: Path, scope: str) -> List[str]:
    """Let the cells of this runtime's models.conf follow the newer models its list shows.

    Result lines for the person; any failure is one line and changes nothing here. The
    table's lock is waited for a short time only (the activation holds locks of its own).
    """
    try:
        import model_follow
        found = model_follow.apply_lines(
            [runtime], source_root=active_root, runtime=paths.runtime_home(runtime, scope))
    except Exception as exc:  # noqa: BLE001 - activation never fails on this
        found = [f"model follow: {runtime} table not updated ({type(exc).__name__})"]
    MODEL_FOLLOW_LINES.extend(line for line in found if line not in MODEL_FOLLOW_LINES)
    return found


def _edited_render_lines(runtime: str, previous: Optional[dict], desired: List[dict]) -> List[str]:
    """Report rendered agent files the user edited and this refresh leaves alone."""
    wanted = {item["dest"] for item in desired}
    lines = []
    for item in (previous or {}).get("owned_paths", []):
        dest = Path(item.get("dest", ""))
        if (
            item.get("kind") == "render"
            and item["dest"] not in wanted
            and dest.is_file()
            and not dest.is_symlink()
            and _bytes_sha256(dest) != item.get("content_sha256")
        ):
            lines.append(f"{runtime} native agent file {dest.name} was edited after it was rendered; kept. "
                         "`runtime status` lists it as user-changed until you remove it (or put back the "
                         "rendered text, which the next refresh removes)")
    return lines


def _status_missing(runtime: str, scope: str) -> dict:
    config_path = paths.runtime_home(runtime, scope) / "agent-config" / "models.conf"
    named = []
    if runtime == "opencode":
        home = paths.runtime_home(runtime, scope)
        patterns = ("skills/*", "agents/*.md", "commands/*.md", "agent/*/*.md",
                    "agent/*.md", "command/*.md", "agent-*", "agent-*/*.md")
        candidates = {path for pattern in patterns for path in home.glob(pattern)
                      if path.is_symlink()}
        named = [str(path.relative_to(home)) for path in sorted(candidates)]
    elif runtime == "claude":
        try:
            config = _read_json_object(_config_path("claude", scope, "settings.json"), "Claude settings")
            hooks = config.get("hooks", {})
            for event, groups in hooks.items() if isinstance(hooks, dict) else ():
                for group in groups if isinstance(groups, list) else ():
                    for hook in group.get("hooks", []) if isinstance(group, dict) else ():
                        command = hook.get("command") if isinstance(hook, dict) else None
                        if isinstance(command, str) and "/hooks/" in command:
                            named.append(f"settings.json:hooks.{event}: {command}")
        except (ActivationError, OSError, TypeError):
            pass
    next_action = ("review unrecorded items (" + ", ".join(named)
                   + "); not removed automatically without a Hearting record") if named else (
                       f"harness runtime activate --runtime {runtime}")
    return {
        "runtime": runtime,
        "mode": None,
        "source_root": None,
        "source_revision": None,
        "active_revision": None,
        "projection_digest": None,
        "discovery_paths": [],
        "duplicate_sources": duplicate_sources(runtime, scope),
        "user_changed": [],
        "preserved": [],
        "report_lines": [],
        "config_conflicts": [],
        "model_config_path": str(config_path),
        "model_config_present": config_path.is_file() and not config_path.is_symlink(),
        "model_config_source": None,
        "model_config_reason": "activation-missing",
        "freshness": "missing",
        "session_action": SESSION_ACTIONS[runtime],
        "external_dependencies": [],
        "session_consistency": "not-active",
        "next_action": next_action,
    }


def status(runtime: str, scope: str = "global") -> dict:
    if runtime not in RUNTIMES:
        raise ActivationError(f"unsupported runtime: {runtime}")
    _validate_scope(runtime, scope)
    state = _load_json(_state_path(runtime, scope))
    if state is None:
        return _status_missing(runtime, scope)

    source_root = Path(state["source_root"])
    active_root = Path(state.get("active_root") or state["source_root"])
    source_rev = source_revision(source_root) if source_root.exists() else "missing"
    changed_owned_items = {}
    user_changed_items = {}
    try:
        entries = _desired_entries(
            runtime,
            state["mode"],
            source_root,
            active_root,
            state["active_revision"],
            scope,
        )
        digest = _projection_digest(entries)
        missing, stale = _entries_healthy(entries)
        unexpected = _unexpected_harness_links(
            runtime, entries, scope,
            recorded={item.get("dest") for item in state.get("owned_paths", [])})
        trusted, changed_owned_items = _trusted_owned(runtime, state, entries, scope)
        if runtime == "opencode":
            unexpected = sorted(set(unexpected) | {
                Path(item["dest"]) for item in entries
                if Path(item["dest"]).is_symlink() and item["dest"] not in trusted
            }, key=str)
        user_changed_items = _preservable_user_changes(
            state, entries, changed_owned_items
        )
        desired_destinations = {item["dest"] for item in entries}
        for item in state.get("owned_paths", []):
            dest = Path(item.get("dest", ""))
            if (str(dest) in desired_destinations or str(dest) in changed_owned_items
                    or not _journal_dest_allowed(runtime, dest, scope)):
                continue
            if item.get("kind") == "symlink" and dest.is_symlink():
                missing = True
            elif (
                item.get("kind") == "render"
                and dest.is_file()
                and not dest.is_symlink()
                and _bytes_sha256(dest) == item.get("content_sha256")
            ):
                missing = True  # a rendered file the selected config no longer wants
    except ActivationError:
        entries, digest, missing, stale, unexpected = [], None, True, False, []
        changed_owned_items = {}
        user_changed_items = {}

    config_conflicts: List[str] = []
    guard_lines = []
    if runtime == "opencode":
        layout = projector.opencode_guard_layout(active_root, paths.runtime_home(runtime, scope), scope)
        guard_lines = [layout["detail"], *layout["issues"]]
        if projector.opencode_guard_health(layout):
            missing = True
    if runtime == "claude":
        config_missing, config_conflicts = _claude_settings_health(active_root, scope)
        if config_missing:
            missing = True
    elif runtime == "codex":
        config_missing, config_conflicts = _codex_identity_health(active_root, scope)
        if config_missing:
            missing = True
    model_config_path = paths.runtime_home(runtime, scope) / "agent-config" / "models.conf"
    model_config_present = model_config_path.is_file() and not model_config_path.is_symlink()
    try:
        _, model_receipt = model_config.resolve_config(
            runtime,
            runtime=paths.runtime_home(runtime, scope),
            source_root=active_root,
        )
        model_config_source = model_receipt.source
        model_config_reason = model_receipt.reason
    except model_config.ModelConfigError as exc:
        model_config_source = "unavailable"
        model_config_reason = f"shipped-unusable:{exc}"
        missing = True
    bundle_stale = False
    if state.get("mode") == "packaged":
        current_bundle_checksum = _bundle_checksum(active_root)
        bundle_stale = (
            current_bundle_checksum is None
            or current_bundle_checksum != state.get("bundle_checksum")
        )

    user_changed = sorted(user_changed_items)
    duplicates = duplicate_sources(runtime, scope)
    runtime_home = paths.runtime_home(runtime, scope)
    duplicates.extend(
        f"user-changed:{Path(value).relative_to(runtime_home).as_posix()}"
        for value in user_changed
    )
    duplicates.extend(
        f"unmanaged-extra:{path.relative_to(paths.runtime_home(runtime, scope))}"
        for path in unexpected
    )
    duplicates.extend(f"config-conflict:{item}" for item in config_conflicts)
    if duplicates:
        freshness = "duplicate"
        unrecorded_hooks = [item for item in config_conflicts if item.startswith("hooks.")]
        if unexpected or (runtime == "claude" and unrecorded_hooks):
            named = [str(path.relative_to(runtime_home)) for path in unexpected]
            named.extend(f"settings.json:{item}" for item in unrecorded_hooks)
            next_action = ("review unrecorded items (" + ", ".join(named)
                           + "); not removed automatically without a Hearting record")
        elif config_conflicts and user_changed:
            label = "Claude settings" if runtime == "claude" else f"{runtime.capitalize()} config"
            conflict_paths = ",".join(config_conflicts)
            next_action = (
                f"resolve {label} conflicts ({conflict_paths}) and review preserved "
                f"user-changed paths ({', '.join(user_changed)}), then "
                f"harness runtime refresh --runtime {runtime}"
            )
        elif user_changed:
            next_action = (
                f"review preserved user-changed paths ({', '.join(user_changed)}); restore or remove "
                f"them before harness runtime refresh --runtime {runtime}"
            )
        elif config_conflicts:
            label = "Claude settings" if runtime == "claude" else f"{runtime.capitalize()} config"
            if runtime == "claude" and all(
                    item.startswith("hooks.") for item in config_conflicts):
                named = ", ".join(f"settings.json:{item}" for item in config_conflicts)
                next_action = (
                    f"review unrecorded hook registrations ({named}); "
                    "not removed automatically without a Hearting record"
                )
            else:
                next_action = (
                    f"resolve {label} conflicts ({','.join(config_conflicts)}), "
                    f"then harness runtime refresh --runtime {runtime}"
                )
        elif unexpected and len(duplicates) == len(unexpected):
            next_action = (  # activation removes only what it recorded, so it leaves these in place
                "review unrecorded links ("
                f"{', '.join(str(path.relative_to(runtime_home)) for path in unexpected)}); "
                "not removed automatically without a Hearting record"
            )
        else:
            next_action = (
                f"harness runtime activate --runtime {runtime} --mode {state['mode']} "
                f"--source {source_root}"
            )
    elif missing:
        freshness = "missing"
        next_action = f"harness runtime refresh --runtime {runtime}"
    elif stale or bundle_stale:
        freshness = "cache-stale"
        next_action = f"harness runtime refresh --runtime {runtime}"
    elif state["mode"] == "packaged" and source_rev != state["active_revision"]:
        freshness = "source-ahead"
        next_action = f"harness runtime refresh --runtime {runtime}"
    elif digest != state.get("activated_projection_digest"):
        freshness = "session-reload-needed"
        action_values = list(SESSION_ACTIONS[runtime].values())
        next_action = "restart-required" if "restart-required" in action_values else "new-session"
    else:
        freshness = "fresh"
        next_action = "none"

    return {
        "runtime": runtime,
        "mode": state["mode"],
        "source_root": str(source_root),
        "source_revision": source_rev,
        "active_revision": state["active_revision"] if state["mode"] == "packaged" else source_rev,
        "active_root": str(active_root),
        "bundle_checksum": state.get("bundle_checksum"),
        "projection_digest": digest,
        "discovery_paths": [item["dest"] for item in entries],
        "duplicate_sources": duplicates,
        "user_changed": user_changed,
        "preserved": user_changed,
        "report_lines": guard_lines + [f"preserved user-changed: {value}" for value in user_changed],
        "config_conflicts": config_conflicts,
        "model_config_path": str(model_config_path),
        "model_config_present": model_config_present,
        "model_config_source": model_config_source,
        "model_config_reason": model_config_reason,
        "freshness": freshness,
        "session_action": SESSION_ACTIONS[runtime],
        "external_dependencies": [],
        "session_consistency": (
            "pinned-immutable-root"
            if state["mode"] == "packaged"
            else "mutable-linked-debug"
        ),
        "next_action": next_action,
        "executable_ingress": _executable_ingress_report(runtime),
    }


def _executable_ingress_report(runtime: str) -> dict:
    """Both interactive CLIs remain vendor-owned after launcher retirement."""
    return {"owner": "vendor", "hearting_ingress": "none"}


def reconnect_peer_obligations(active_root: str | Path) -> bool:
    """Reuse the existing reconnect callback after a successful activation."""
    root = Path(active_root).resolve()
    utility = root / "utilities" / "peer-steward.py"
    if not utility.is_file():
        return False
    env = os.environ.copy()
    env["AGENT_HOME"] = str(root)
    try:
        end_with_test(subprocess.Popen(
            [sys.executable, str(utility), "__ensure-obligations",
             "--lifecycle-root", str(root)], env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            close_fds=True, start_new_session=True,
        ))
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def reconnect_resource_observers(active_root: str | Path) -> bool:
    """Adopt pre-update observations after activation commits, on every harness."""
    root = Path(active_root).resolve()
    utility = root / "utilities" / "resource-observers.py"
    if not utility.is_file():
        return False
    try:
        end_with_test(subprocess.Popen([sys.executable, str(utility)],
            env={**os.environ, "AGENT_HOME": str(root), "PYTHONDONTWRITEBYTECODE": "1"},
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            close_fds=True, start_new_session=True))
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def refresh(
    runtime: str, scope: str = "global", *, transaction_snapshot: Optional[dict] = None
) -> dict:
    _validate_scope(runtime, scope)
    state = _load_json(_state_path(runtime, scope))
    if state is None:
        raise ActivationError(f"{runtime} has no activation state")
    return activate(runtime, state["mode"], state["source_root"], scope,
                    transaction_snapshot=transaction_snapshot)


def _unmerge_claude_settings(
    state: dict, scope: str, dry_run: bool = False, *, config_path: Path | None = None
) -> List[str]:
    """Remove the settings.json entries and the global-config default Hearting still owns."""
    restored = _unmerge_claude_settings_file(state, scope, dry_run, config_path=config_path)
    managed_config = state.get("managed_config", {})
    values = managed_config.get("claude_values", {}) if isinstance(managed_config, dict) else {}
    import claude_settings_config
    if (config_path is None and isinstance(values, dict)
            and values.get(claude_settings_config.LEFT_ARROW_KEY) is False):
        target = _claude_global_config_path()
        if claude_settings_config.release_left_arrow_default(target, dry_run=dry_run):
            restored = [*restored, str(target)]
    return restored


def _unmerge_claude_settings_file_once(
    state: dict, scope: str, dry_run: bool = False, *, config_path: Path | None = None
):
    """Remove what the activation record still proves it owns.

    Hooks match by matcher and command, so a copy the user tuned leaves with
    the hooks it runs; statusLine and env values must still match exactly.
    """
    managed_config = state.get("managed_config", {})
    if not isinstance(managed_config, dict):
        return []
    managed_hooks = managed_config.get("claude_hooks", {})
    managed_values = managed_config.get("claude_values", {})
    native_context = managed_config.get("native_context", {})
    if not isinstance(managed_hooks, dict):
        managed_hooks = {}
    if not isinstance(managed_values, dict):
        managed_values = {}
    if not managed_hooks and not managed_values and not native_context:
        return []
    config = config_path or _config_path("claude", scope, "settings.json")
    raw, sealed = _read_settings_once(config)
    if raw is None:
        return []
    try:
        data = _json_object_from_bytes(raw, config, "Claude settings")
    except ActivationError:
        return []
    changed = False
    hooks = data.get("hooks")
    if isinstance(hooks, dict):
        for event, entries in managed_hooks.items():
            current = hooks.get(event)
            if not isinstance(current, list) or not isinstance(entries, list):
                continue
            recorded = _recorded_hook_keys(entries)
            kept = []
            for group in current:
                if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                    kept.append(group)
                    continue
                selected = [hook for hook in group["hooks"] if not (
                    isinstance(hook, dict)
                    and (group.get("matcher"), hook.get("command")) in recorded)]
                if len(selected) == len(group["hooks"]):
                    kept.append(group)
                elif selected:
                    kept.append(dict(group, hooks=selected))
            if kept != current:
                changed = True
                if kept:
                    hooks[event] = kept
                else:
                    hooks.pop(event)

    managed_statusline = managed_values.get("statusLine")
    if managed_statusline is not None and data.get("statusLine") == managed_statusline:
        data.pop("statusLine")
        changed = True
    if "attribution" in managed_values and data.get("attribution") == managed_values["attribution"]:
        data.pop("attribution", None)
        changed = True
    managed_env = managed_values.get("env", {})
    current_env = data.get("env")
    if isinstance(managed_env, dict) and isinstance(current_env, dict):
        for key, value in managed_env.items():
            if key == "CLAUDE_CODE_AUTO_COMPACT_WINDOW":
                continue
            if current_env.get(key) == value:
                current_env.pop(key)
                changed = True
        if not current_env:
            data.pop("env")
    claude_native = native_context.get("claude", {}) if isinstance(native_context, dict) else {}
    native_keys = claude_native.get("keys", {}) if isinstance(claude_native, dict) else {}
    from native_context import _native_restore_action
    idle_record = native_keys.get("idleCompaction") if isinstance(native_keys, dict) else None
    idle_action, idle_baseline = _native_restore_action(
        idle_record, "idleCompaction" in data, data.get("idleCompaction"),
        adapter="claude", key="idleCompaction")
    if idle_action == "restore":
        data["idleCompaction"] = idle_baseline
        changed = True
    elif idle_action == "delete":
        data.pop("idleCompaction", None)
        changed = True
    window_record = native_keys.get("env.CLAUDE_CODE_AUTO_COMPACT_WINDOW") if isinstance(native_keys, dict) else None
    current_env = data.get("env")
    if isinstance(current_env, dict):
        key = "CLAUDE_CODE_AUTO_COMPACT_WINDOW"
        from native_context import _native_restore_action
        action, baseline = _native_restore_action(
            window_record, key in current_env, current_env.get(key), adapter="claude")
        if action == "restore":
            current_env[key] = baseline
            changed = True
        elif action == "delete":
            current_env.pop(key)
            changed = True
            if not current_env and isinstance(window_record, dict) and window_record.get("env_present") is False:
                data.pop("env", None)
    if changed and not dry_run:
        return config, data, sealed
    return [str(config)] if changed else []


def _unmerge_claude_settings_file(
    state: dict, scope: str, dry_run: bool = False, *, config_path: Path | None = None
) -> List[str]:
    """Rollback sealed to the bytes it read: a file that changed meanwhile is
    unmerged again from its new contents instead of being overwritten."""
    config = None
    for _attempt in range(3):
        try:
            outcome = _unmerge_claude_settings_file_once(state, scope, dry_run, config_path=config_path)
            if not isinstance(outcome, tuple):
                return outcome
            config, data, sealed = outcome
            _atomic_json(config, data, expected=sealed)
        except SettingsChangedError:
            continue
        return [str(config)]
    raise _settings_never_settled(
        config or config_path or _config_path("claude", scope, "settings.json"), "rollback")


def deactivate(runtime: str, scope: str = "global", dry_run: bool = False) -> dict:
    """Remove activation-owned projections so uninstall leaves no harness surface.

    Only paths the activation state provably owns are touched; user-owned files
    and foreign links survive via the same trust gate refresh uses.
    """
    if runtime not in RUNTIMES:
        raise ActivationError(f"unsupported runtime: {runtime}")
    _validate_scope(runtime, scope)
    state_file = _state_path(runtime, scope)
    state = _load_json(state_file)
    if state is None:
        return {"runtime": runtime, "status": "not-active", "removed": [],
                "preserved": [], "restored_configs": [], "report_lines": []}
    desired: List[dict] = []
    try:
        source_root = Path(state["source_root"])
        active_root = Path(state.get("active_root") or state["source_root"])
        desired = _desired_entries(
            runtime,
            state["mode"],
            source_root,
            active_root,
            state["active_revision"],
            scope,
        )
    except ActivationError:
        desired = []
    trusted, user_changed_items = _trusted_owned(runtime, state, desired, scope, uninstall=True)
    preserved = sorted(user_changed_items)
    desired_by_dest = {item["dest"]: item for item in desired}
    replaced_installer_symlink_targets = state.get("replaced_installer_symlink_targets") or {}
    removed = []
    restored_installer_links = []
    for value in sorted(trusted):
        dest = Path(value)
        if not dest.is_symlink() and not dest.exists():
            continue
        original_target = replaced_installer_symlink_targets.get(value)
        restore_here = False
        if original_target is not None and dest.is_symlink():
            # Restore the installer's exact prior target only when the link
            # activation put there is still exactly what activation put
            # there -- a user who repointed it after activation keeps their
            # change untouched (docs/INSTALL_LAYOUT.md owner-name-set
            # reconciliation, deactivate/uninstall restore condition).
            desired_entry = desired_by_dest.get(value)
            try:
                current_raw_target = os.readlink(dest)
            except OSError:
                current_raw_target = None
            if (
                desired_entry is not None
                and current_raw_target is not None
                and current_raw_target == desired_entry["source"]
            ):
                restore_here = True
        if not dry_run:
            _remove_path(dest)
            if restore_here:
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.symlink_to(original_target)
        if restore_here:
            restored_installer_links.append(value)
        else:
            removed.append(value)
    restored = []
    if runtime == "claude":
        restored = _unmerge_claude_settings(state, scope, dry_run=dry_run)
    elif runtime == "codex":
        restored = _unmerge_codex_identity_config(state, scope, dry_run=dry_run)
        managed_hook = (state.get("managed_config") or {}).get("codex_herdr_hook")
        hook_path = paths.runtime_home("codex", scope) / "hooks.json"
        if herdr_integration.remove_managed_hook_file(hook_path, managed_hook, dry_run=dry_run):
            restored.append(str(hook_path))
        override = codex_override.remove(paths.runtime_home("codex", scope), dry_run=dry_run)
        if override["changed"]:
            restored.append(override["path"])
    elif runtime == "opencode":
        restored = _unseed_opencode_tui_entry(state, scope, dry_run=dry_run)
        managed_registration = (state.get("managed_config") or {}).get("herdr_opencode")
        restored.extend(herdr_integration.remove_opencode_configs(
            paths.runtime_home("opencode", scope), managed_registration or {}, dry_run=dry_run
        ))
    if not dry_run:
        bundles = paths.harness_state_dir(runtime, scope) / "bundles"
        if bundles.is_dir() and not bundles.is_symlink():
            _remove_path(bundles)
        _remove_path(state_file)
    return {
        "runtime": runtime,
        "status": "planned" if dry_run else "deactivated",
        "removed": removed,
        "preserved": preserved,
        "report_lines": [f"preserved user-changed: {value}" for value in preserved],
        "restored_installer_links": restored_installer_links,
        "restored_configs": restored,
    }


# The subtrees every install surface ships identically at a given version. A whole-tree
# digest cannot be compared across surface KINDS — a packaged runtime bundle is built from
# a checkout while the managed release is an extracted archive, so they differ in files
# that carry no behavior (`.hearting-release.json`, VCS metadata). These seven are the
# portable contract plus the executable trees, and they are byte-identical between a
# bundle and a release cut from the same revision (verified 2026-08-19 against v2.54.0).
SHARED_SURFACE_SUBTREES = (
    "adapters", "capabilities", "core", "hooks", "roles", "tools", "utilities",
)


def _surface_ephemeral(path: Path) -> bool:
    """Runtime output that lives inside the source tree and must not read as skew.

    `.gitignore` declares `loops/*.log` and `adapters/*/loops/*.log` ephemeral — loop runs
    write them where they run. A packaged bundle is COPIED from a checkout and carries
    whatever the working tree happened to hold; a release archive is built from tracked
    content and never does. Digesting them made `adapters` differ permanently with no code
    difference at all (observed 2026-08-19: oncall.log and study.log, months old). A
    standing false alarm is worse than no check, so they are excluded here.

    Scoped to a `loops` parent rather than the `.log` suffix, because the repository also
    tracks real `.log` fixtures under `tests/fixtures/route/` whose content IS source.
    """
    return path.suffix == ".log" and path.parent.name == "loops"


def _surface_digests(root: Path) -> Dict[str, str]:
    return {
        name: _tree_digest(root / name, skip=_surface_ephemeral)
        for name in SHARED_SURFACE_SUBTREES
    }


def surface_skew(release_root: Optional[Path] = None, scope: str = "global") -> dict:
    """Compare every install surface against the others, by content.

    The runtime surfaces (`~/.claude`, `~/.codex`, `~/.config/opencode`) and the managed
    release tree are updated by DIFFERENT commands — `harness runtime activate|refresh`
    versus `harness update` — so they drift apart silently. `status`/`doctor` only ever
    asked "is this runtime fresh against its source", which cannot see that the tree the
    CLI launchers run from is a different version: `~/.local/bin/{fleet,mem,harness}` all
    resolve into the managed release, and that surface appeared in no diagnostic at all.
    On 2026-08-19 a runtime activation left the release tree behind and `fleet` kept
    running the old renderer with every existing check reporting success.

    Identity is a per-subtree content digest rather than a revision string because the two
    surface kinds label themselves differently (a git SHA versus a semver tag) and neither
    records the other's label. Comparing content also names WHICH subtree diverged, which
    is the actionable part — `tools` diverging is exactly the failure above.

    A surface that is not installed is reported absent and never counts as skew.
    """
    surfaces: List[dict] = []
    for runtime in RUNTIMES:
        state = _load_json(_state_path(runtime, scope))
        root = Path(state["active_root"]) if state and state.get("active_root") else None
        present = bool(root and root.is_dir())
        surfaces.append({
            "name": runtime,
            "kind": "runtime",
            "root": str(root) if root else None,
            "label": (state or {}).get("active_revision"),
            "present": present,
            "digests": _surface_digests(root) if present else {},
        })
    if release_root is not None:
        root = Path(release_root)
        present = root.is_dir()
        marker = _load_json(root / ".hearting-release.json") if present else None
        surfaces.append({
            "name": "release",
            "kind": "managed-release",
            "root": str(root),
            "label": (marker or {}).get("version"),
            "present": present,
            "digests": _surface_digests(root) if present else {},
        })
    live = [surface for surface in surfaces if surface["present"]]
    skewed = []
    for name in SHARED_SURFACE_SUBTREES:
        seen = {surface["digests"][name] for surface in live}
        if len(seen) > 1:
            skewed.append({
                "subtree": name,
                "groups": sorted(
                    {
                        digest: sorted(
                            s["name"] for s in live if s["digests"][name] == digest
                        )
                        for digest in seen
                    }.values()
                ),
            })
    return {
        "surfaces": surfaces,
        "skewed": skewed,
        "ok": not skewed,
        "compared": [surface["name"] for surface in live],
    }


BUNDLE_STATE_DIR_NAMES = (".agent_reports", ".claude_reports")
BUNDLE_STATE_MAX_FINDINGS = 8


def _bundle_source_is_link(active_root: Path) -> bool:
    """True when this bundle addresses its source by symlink rather than copying it."""
    return Path(active_root).is_symlink()


def bundle_runtime_state(active_root: Path) -> List[str]:
    """Return runtime-state directories written inside an immutable release bundle.

    ``<runtime-home>/.harness/bundles/<id>/source`` is replaced wholesale on
    update, so anything written under it is silently lost and breaks the bundle's
    byte-identity with the release it was built from.  Only the ACTIVE bundle is
    scanned: retired bundles are inert, and reporting them would pin every later
    install to a historical mistake.

    ``utilities/artifact-root.sh`` refuses to select such a root, so a finding
    here is either residue from before that refusal or a writer that does not
    resolve through it.  The walk runs on the ``doctor`` path only, never in
    ``status`` -- the latter is on the statusline and verify hot paths.
    """

    parts = active_root.parts
    if ".harness" not in parts or "bundles" not in parts:
        return []
    if _bundle_source_is_link(active_root):
        # A linked bundle owns no tree: walking it would descend into the managed
        # release and report the release's own contents as bundle residue. The
        # docstring's premise ("replaced wholesale on update, so writes are lost")
        # is true of a copy and false of a link -- a release is versioned by path
        # and its cleanliness is the release's invariant, not this bundle's.
        return []
    found: List[str] = []
    for current, dirnames, _files in os.walk(active_root):
        dirnames[:] = [name for name in dirnames if name != ".git"]
        for name in BUNDLE_STATE_DIR_NAMES:
            if name in dirnames:
                found.append(str(Path(current) / name))
                dirnames.remove(name)
        if len(found) >= BUNDLE_STATE_MAX_FINDINGS:
            break
    return sorted(found)


def doctor(runtime: str, strict: bool = False, scope: str = "global") -> dict:
    report = status(runtime, scope)
    hard = {"missing", "cache-stale", "duplicate", "unsupported"}
    if strict:
        hard.add("source-ahead")
    ok = report["freshness"] not in hard
    active_root = report.get("active_root")
    state_in_bundle = bundle_runtime_state(Path(active_root)) if active_root else []
    # Advisory by default, a failure under --strict, mirroring how `source-ahead`
    # is promoted above: the projection links can be perfectly healthy while the
    # immutable tree behind them is being written to.
    if strict and state_in_bundle:
        ok = False
    return {
        "runtime": runtime,
        "ok": ok,
        "strict": strict,
        "freshness": report["freshness"],
        "duplicate_sources": report["duplicate_sources"],
        "config_conflicts": report.get("config_conflicts", []),
        "bundle_runtime_state": state_in_bundle,
        "next_action": report["next_action"],
        "status": report,
    }
