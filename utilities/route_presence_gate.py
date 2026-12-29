#!/usr/bin/env python3
"""Route presence for other-worktree edits/commits and long-running launches.

Ordinary main-session edits and commits in the current Git worktree pass;
existing turn hooks record their changes. This gate does not classify size.
Other-worktree work and plain long-run commands retain the route-existence
check, worker/runtime/artifact/CI exemptions and fail-open behavior (except an
unloadable root-selection module, which exits 1 where a choice needs it). Actual
Git projects under the temp directory retain the historical gate exemption;
the recorder includes them independently.
Independent installed/shared-checkout guards and native permissions remain.

Modes: --claude (exit 2), --codex (block JSON), --opencode (exit 1).
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SWITCH = "HEARTING_ROUTE_GATE"
_OFF = {"off", "0", "false", "no"}
_ARTIFACT_DIRS = (".agent_reports", ".claude_reports")
_EDIT_TOOLS = {"Write", "write", "Edit", "edit", "MultiEdit", "multi_edit", "multiedit",
               "NotebookEdit"}
_PATCH_TOOLS = {"apply_patch", "functions.apply_patch", "ApplyPatch", "patch"}
_SHELL_TOOLS = {"Bash", "bash", "Shell", "shell", "exec_command", "functions.exec_command"}
_PATCH_FILE = re.compile(r"^\*\*\* (?:Add|Update|Delete) File: (.+)$|^\*\*\* Move to: (.+)$",
                         re.MULTILINE)
_OPERATORS = set(";&|<>()\n")
_GIT_VALUE_OPTIONS = {"-C", "-c"}
_GIT_FLAG_OPTIONS = {"--no-pager", "-P", "--paginate", "--no-optional-locks", "--bare",
                     "--literal-pathspecs", "--no-replace-objects"}
_GIT_ASSIGN_OPTIONS = ("--git-dir=", "--work-tree=", "--namespace=")
_PREFIX_WORDS = {"env", "command", "time"}
_COMPUTE_HOSTS = {"compute-hosts", "compute-hosts.py"}
_DETACHERS = {"nohup", "setsid"}
_PYTHON = re.compile(r"^python[0-9.]*$")
_TRAIN = re.compile(r"(?:^|[/.])train[\w-]*(?:\.py)?$|(?:^|/)run\.py$")
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_LEDGER_MAX_BYTES = 16 * 1024 * 1024


# ---------------------------------------------------------------- environment


def _truthy(value) -> bool:
    return str(value or "").strip().lower() not in ("", *_OFF)


def exempt_session(env) -> bool:
    """A registered owner or worker, or CI: no route is asked of this session."""
    try:
        if int(env.get("AGENT_DISPATCH_DEPTH") or 0) > 0:
            return True
    except (TypeError, ValueError):
        pass
    return (str(env.get("AGENT_SESSION_ROLE", "")).lower() == "worker"
            or env.get("AGENT_DISPATCH_CHILD") == "1"
            or env.get("AGENT_DISPATCH_REGISTERED_WORKER") == "1"
            or bool(env.get("OPENCODE_DISPATCH_SLUG"))
            or _truthy(env.get("CI")))


def _exempt(env) -> bool:
    return str(env.get(SWITCH, "")).strip().lower() in _OFF or exempt_session(env)


def _real(raw, base: Path) -> Path:
    path = Path(str(raw)).expanduser()
    return Path(os.path.realpath(path if path.is_absolute() else base / path))


def _within(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _excluded(path: Path, env, *, git_project=False) -> bool:
    if ".git" in path.parts:
        return True
    home = Path(env.get("HOME") or Path.home())
    data = Path(env.get("XDG_DATA_HOME") or home / ".local" / "share")
    roots = ([] if git_project else [Path(tempfile.gettempdir())]) + [home / ".claude", home / ".codex",
             home / ".config" / "opencode", data / "hearting"]
    return any(_within(path, Path(os.path.realpath(root))) for root in roots)


# ------------------------------------------------------------------- git layout


def _artifact_path(path: Path, top: Path, root: str = "") -> bool:
    """``path`` lies in the canonical root or in the work tree's own top-level root dirs."""
    roots = [top / name for name in _ARTIFACT_DIRS] + ([Path(root)] if root else [])
    return any(_within(path, Path(os.path.realpath(candidate))) for candidate in roots)


def _work_tree(path: Path):
    """The directory holding ``.git`` for ``path`` (which may not exist yet), or None."""
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    if probe.is_file():
        probe = probe.parent
    for directory in (probe, *probe.parents):
        marker = directory / ".git"
        if (marker / "HEAD").is_file():
            return directory
        if marker.is_file():
            try:
                if marker.read_text(encoding="utf-8", errors="replace").startswith("gitdir:"):
                    return directory
            except OSError:
                return None
    return None


def _primary(top: Path):
    """The main worktree of ``top`` when the layout is the standard one, else None."""
    marker = top / ".git"
    if marker.is_dir():
        return Path(os.path.realpath(top))
    try:
        text = marker.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    if not text.startswith("gitdir:"):
        return None
    gitdir = _real(text.partition(":")[2].strip(), top)
    if gitdir.parent.name != "worktrees" or gitdir.parent.parent.name != ".git":
        return None
    return Path(os.path.realpath(gitdir.parent.parent.parent))


class SelectionUnavailable(ImportError):
    """``artifact_root_selection`` cannot be loaded. ``judge`` lets this one through, so the
    hook exits 1 as it did when the module was imported at start-up."""


def _sibling_modules() -> None:
    """Put this file's folder on ``sys.path`` for the lazy sibling imports: run as a script
    under ``PYTHONSAFEPATH=1``, Python leaves it out."""
    utilities = str(Path(__file__).resolve().parent)
    if utilities not in sys.path:
        sys.path.insert(0, utilities)


def _select_artifact_root():
    _sibling_modules()
    try:
        from artifact_root_selection import select_artifact_root
    except Exception as error:  # noqa: BLE001 -- missing or broken file alike
        raise SelectionUnavailable(f"artifact_root_selection: {error}") from error
    return select_artifact_root


# The refusals ``artifact-root.sh`` states itself, for which no choice is missing. Any other
# failure without a path (python3's 1 or 2, exit 0 with no answer, a signal) may come from a
# choice that failed on the selection module, so that module is probed once.
# Premise: ``artifact_root_selection.py``'s ``__main__`` never exits 64, 66 or 67, so those codes
# passed on by the shell are the shell's own; a Python start-up hook exiting so is out of scope.
_SHELL_REFUSALS = (
    64,  # AGENT_ARTIFACT_ROOT is not an absolute path
    66,  # a path the shell needs is missing (override parent, start folder, resolver link)
    67,  # an installed source tree, refused by ``emit`` alone or after python3 chose it
)


def artifact_root(top: Path, env) -> str:
    """Canonical artifact root for the work tree ``top``.

    Computed in-process only where that is exactly what ``artifact-root.sh`` answers (no
    ``AGENT_ARTIFACT_ROOT``, standard ``.git`` layout); otherwise the resolver runs.
    Raises ``SelectionUnavailable`` when the choice needs a selection module that cannot load.
    """
    if not env.get("AGENT_ARTIFACT_ROOT"):
        primary = _primary(top)
        if primary is not None:
            root = _select_artifact_root()(primary)
            return os.path.realpath(root) if root.is_dir() else str(root)
    result = subprocess.run(["sh", str(ROOT / "utilities" / "artifact-root.sh"), str(top)],
                            capture_output=True, text=True, timeout=20, check=False,
                            env=dict(env))
    lines = (result.stdout or "").strip().splitlines()
    if result.returncode != 0 or not lines:
        if result.returncode not in _SHELL_REFUSALS:
            _select_artifact_root()  # the resolver's choice may have failed on the same module
        return ""
    return os.path.realpath(lines[-1])


def _has_source_change(top: Path, root: str, env) -> bool:
    result = subprocess.run(["git", "-C", str(top), "status", "--porcelain", "-z"],
                            capture_output=True, text=True, timeout=20, check=False,
                            env={**env, "GIT_OPTIONAL_LOCKS": "0"})
    if result.returncode != 0:
        return False
    entries = [entry for entry in result.stdout.split("\0") if entry]
    for entry in entries:
        if len(entry) < 4 or entry[2] != " ":
            continue  # rename source half of a -z pair
        path = _real(entry[3:], top)
        if _excluded(path, env) or _artifact_path(path, top, root):
            continue
        return True
    return False


# --------------------------------------------------------------------- payload


def _mapping(payload: dict, *keys: str) -> dict:
    for key in keys:
        value = payload.get(key)
        if isinstance(value, dict):
            return value
    return {}


def _string(payload: dict, *keys: str) -> str:
    for key in keys:
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def _tool(payload: dict) -> str:
    tool = _string(payload, "tool_name", "toolName")
    if not tool and isinstance(payload.get("tool"), dict):
        tool = _string(payload["tool"], "name")
    elif not tool:
        tool = _string(payload, "tool")
    return tool


def _args(payload: dict) -> dict:
    return _mapping(payload, "tool_input", "toolInput", "input", "arguments", "args", "params")


def _session_id(payload: dict) -> str:
    sid = _string(payload, "session_id", "sessionID", "sessionId", "thread_id", "threadID")
    if not sid:
        sid = _string(_mapping(payload, "session"), "id")
    return sid


def _patch_text(payload) -> str:
    pending = [payload]
    while pending:
        value = pending.pop()
        if isinstance(value, str) and "*** Begin Patch" in value:
            return value
        if isinstance(value, dict):
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
    return ""


def _edit_targets(tool: str, args: dict, payload: dict) -> list[str]:
    if tool in _EDIT_TOOLS:
        raw = _string(args, "file_path", "filePath", "notebook_path", "path")
        return [raw] if raw else []
    if tool in _PATCH_TOOLS or "apply_patch" in tool:
        return [(match.group(1) or match.group(2) or "").strip()
                for match in _PATCH_FILE.finditer(_patch_text(payload))]
    return []


def write_targets(tool: str, args):
    """The paths one native file-write tool call names, as given (``[]`` when it names none);
    None for any other tool. Shell commands are never read for paths."""
    if not isinstance(tool, str) or not (tool in _EDIT_TOOLS or tool in _PATCH_TOOLS or "apply_patch" in tool):
        return None
    return [target for target in _edit_targets(tool, args if isinstance(args, dict) else {}, args) if target]


# ----------------------------------------------------------------------- shell


def _segments(command: str) -> list[list[str]]:
    """Simple command word lists; stops at a here-doc, returns [] when unparsable."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|<>()\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        return []
    segments, current = [], []
    for token in tokens:
        if token and set(token) <= _OPERATORS:
            if token.startswith("<<"):
                break
            if current:
                segments.append(current)
            current = []
            continue
        current.append(token)
    if current:
        segments.append(current)
    return segments


def _strip_prefix(words: list[str]) -> list[str]:
    index = 0
    while index < len(words) and (_ASSIGNMENT.match(words[index])
                                  or words[index] in _PREFIX_WORDS):
        index += 1
    return words[index:]


def _commit_dir(words: list[str], cwd: Path):
    """The directory of a plain ``git [global options] commit``, else None."""
    if not words or Path(words[0]).name != "git":
        return None
    index, directory = 1, cwd
    while index < len(words):
        word = words[index]
        if word in _GIT_VALUE_OPTIONS and index + 1 < len(words):
            if word == "-C":
                directory = _real(words[index + 1], directory)
            index += 2
        elif word in _GIT_FLAG_OPTIONS or word.startswith(_GIT_ASSIGN_OPTIONS):
            index += 1
        else:
            return directory if word == "commit" else None
    return None


def _long_run(words: list[str]) -> bool:
    if not words:
        return False
    head = Path(words[0]).name
    if head in _DETACHERS:
        rest = words[1:]
        for index, word in enumerate(rest):
            if _PYTHON.match(Path(word).name):
                return any(_TRAIN.search(later) for later in rest[index + 1:])
        return False
    names = [Path(word).name for word in words[:2]]
    for index, name in enumerate(names):
        if name in _COMPUTE_HOSTS and (index == 0 or _PYTHON.match(names[0])):
            return "run" in words[index + 1:]
    return False


def shell_triggers(command: str, cwd: Path) -> list[tuple[str, Path]]:
    """``[(kind, directory)]`` for each plain commit or long-run segment."""
    found, directory = [], cwd
    for raw in _segments(command):
        words = _strip_prefix(raw)
        if not words:
            continue
        if words[0] == "cd" and len(words) == 2:
            directory = _real(words[1], directory)
            continue
        commit = _commit_dir(words, directory)
        if commit is not None:
            found.append(("commit", commit))
        elif _long_run(words):
            found.append(("run", directory))
    return found


# ---------------------------------------------------------------------- ledger


def _route_chain():
    tools = str(ROOT / "tools")
    if tools not in sys.path:
        sys.path.insert(0, tools)
    from fleet import route_chain  # noqa: WPS433 -- lazy, like capability-route.py

    return route_chain


def _ledger_routes(chain, identities, own_only: bool = False) -> dict[str, set[str]]:
    """Canonical artifact root -> the route ids the ledgers name for it; ``own_only`` leaves
    out lines marked ``automatic`` (an automatic change record, not the session's own route)."""
    routes: dict[str, set[str]] = {}
    for harness, session_id in identities:
        try:
            path = chain.ledger_path(harness, session_id)
        except ValueError:
            continue
        try:
            with open(path, "rb") as handle:
                data = handle.read(_LEDGER_MAX_BYTES)
        except FileNotFoundError:
            continue
        for line in data.splitlines():
            try:
                record = json.loads(line)
            except ValueError:
                continue
            root = record.get("artifact_root") if isinstance(record, dict) else None
            if own_only and record.get("automatic"):
                continue
            if isinstance(root, str) and root:
                route_id = record.get("route_id")
                routes.setdefault(os.path.realpath(root), set()).update(
                    [route_id] if isinstance(route_id, str) and route_id else [])
    return routes


def _ledger_roots(chain, identities) -> set[str]:
    return set(_ledger_routes(chain, identities))


def _identities(chain, harness: str, session_id: str, env) -> list[tuple[str, str]]:
    found = [(harness, session_id)] if session_id else []
    writer = chain.writer_identity(env)
    if writer and tuple(writer) not in found:
        found.append(tuple(writer))
    return found


def held_routes(harness: str, session_id: str, env, own_only: bool = False):
    """Canonical artifact root -> route ids this session's route-chain ledger names, or
    None when the session has no identity to look up."""
    chain = _route_chain()
    identities = _identities(chain, harness, session_id, env)
    if not identities:
        return None
    return _ledger_routes(chain, identities, own_only)


def held_roots(harness: str, session_id: str, env):
    """The canonical artifact roots this session's route-chain ledger names, or None
    when the session has no identity to look up."""
    routes = held_routes(harness, session_id, env)
    return None if routes is None else set(routes)


def _dev_activation(top: Path, env) -> bool:
    target = _primary(top)
    for candidate in (env.get("AGENT_HOME"), str(ROOT)):
        if not candidate:
            continue
        home = Path(os.path.realpath(candidate))
        if not (home / ".git").exists():
            continue
        if home == Path(os.path.realpath(top)) or (target and _primary(home) == target):
            return True
    return False


def folder_root(top: Path, env) -> str:
    """The canonical artifact root the gate asks about for work tree ``top``; ``""`` under
    dev activation or when the root cannot be resolved."""
    if _dev_activation(top, env):
        return ""
    return artifact_root(top, env) or ""


def unrouted_root(top: Path, roots, env) -> str:
    """The canonical artifact root of work tree ``top`` when the session holds no route
    for it (``roots`` from ``held_roots``); ``""`` under dev activation, when the root
    cannot be resolved, or when a route exists there."""
    root = folder_root(top, env)
    return "" if not root or root in roots else root


# ---------------------------------------------------------------------- refusal


def _slug_word(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40] or "work"


def _agent_home(env) -> Path:
    home = env.get("AGENT_HOME")
    if home and (Path(home) / "utilities" / "capability-route.py").is_file():
        return Path(home)
    data = Path(env.get("XDG_DATA_HOME") or Path(env.get("HOME") or Path.home()) / ".local" / "share")
    current = data / "hearting" / "current"
    if (current / "utilities" / "capability-route.py").is_file():
        return current
    return ROOT


def refusal(root: str, top: Path, kind: str, target: str, env) -> str:
    # The cycle folder already carries the date, so the slug is the name alone; a
    # managed release is printed as its `current` pointer like every other printed command.
    _sibling_modules()
    from capability_route_scope import compose_campaign_default
    from parent_next_directive import entrypoint

    stem = Path(target).stem if kind == "edit" and target else kind
    command_parts = [
        "python3", shlex.quote(entrypoint(_agent_home(env), "utilities/capability-route.py")),
        "compose"]
    if kind == "edit":
        command_parts.extend(["--start", "--shape", "direct", "--prompt-file", shlex.quote("<task>")])
    else:
        command_parts.extend(["--shape", "direct"])
    command_parts.extend(["--field", shlex.quote("<field>")])
    # If ordinary compose would need a campaign choice, the small recovery command
    # can still start its standalone work without selecting another stream.
    if compose_campaign_default(root, top).source is None:
        command_parts.append("--unassigned")
    command_parts.extend(["--slug", shlex.quote(_slug_word(stem)), "--cwd", shlex.quote(str(top))])
    command = " ".join(command_parts)
    task_guidance = ("It prepares an isolated worktree; make the edit in the worktree it prints."
                     if kind == "edit" else "It records the route for changes already made in place.")
    return (f"hearting: this session has no route for {root} yet (core/WORKFLOW.md §0.4). "
            f"For one atomic, reversible inline change, run this once, then retry:\n{command}\n"
            f"{task_guidance} Replace <field> with the work's field, e.g. code or docs "
            "(compose names the others; other also needs --capability). "
            "For other new work, open --shape solo --capability <kind>, one per goal, when the direction is clear; otherwise omit --shape "
            "and use compose --start --prompt-file <task>, and the frame decides the route. "
            "Follow an already-decided frame or person-specified route under core/WORKFLOW.md §0.2.1. "
            "To continue a route you already have: capability-route.py start --route <route-file>.")


# ---------------------------------------------------------------------- judge


def _triggers(payload: dict, env) -> list[tuple[str, Path, str]]:
    tool = _tool(payload)
    args = _args(payload)
    cwd = _real(_string(payload, "cwd", "working_directory", "workingDirectory") or os.getcwd(),
                Path("/"))
    found = []
    for raw in _edit_targets(tool, args, payload):
        path = _real(raw, cwd)
        if _excluded(path, env):
            continue
        top = _work_tree(path)
        if top is not None and not _artifact_path(path, top):
            found.append(("edit", top, str(path)))
    if tool in _SHELL_TOOLS or tool.endswith(".exec_command"):
        command = _string(args, "command", "cmd", "script") or _string(payload, "command", "cmd")
        workdir = _string(args, "workdir", "workDir", "cwd")
        base = _real(workdir, cwd) if workdir else cwd
        for kind, directory in shell_triggers(command, base) if command else []:
            if _excluded(directory, env):
                continue
            top = _work_tree(directory)
            if top is not None:
                found.append((kind, top, ""))
    return found


def judge(harness: str, payload: dict, env=None) -> str:
    """The one-time refusal for this payload, or ``""`` (pass). Raises only
    ``SelectionUnavailable``: a choice that needs an unloadable selection module."""
    env = os.environ if env is None else env
    try:
        if _exempt(env) or not isinstance(payload, dict):
            return ""
        triggers = _triggers(payload, env)
        if not triggers:
            return ""
        roots = held_roots(harness, _session_id(payload), env)
        if roots is None:
            return ""
        current = _work_tree(_real(_string(payload, "cwd", "working_directory") or os.getcwd(), Path.cwd()))
        for kind, top, target in triggers:
            if kind in ("edit", "commit") and current == top:
                continue  # ordinary current-worktree work is recorded at turn end
            root = unrouted_root(top, roots, env)
            if not root:
                continue
            if target and _artifact_path(Path(target), top, root):
                continue
            if kind == "commit" and not _has_source_change(top, root, env):
                continue
            return refusal(root, top, kind, target, env)
    except SelectionUnavailable:
        raise
    except Exception:  # noqa: BLE001 -- any other judgement failure passes
        return ""
    return ""


def main(argv: list[str]) -> int:
    mode = argv[0] if argv else "--claude"
    try:
        payload = json.load(sys.stdin)
    except Exception:  # noqa: BLE001
        return 0
    if mode == "--opencode":
        if not isinstance(payload, dict):
            return 0
        payload = {"tool_name": payload.get("tool") or "", "tool_input": payload.get("args") or {},
                   "session_id": payload.get("sessionID") or "", "cwd": payload.get("cwd") or ""}
        reason = judge("opencode", payload)
        if reason:
            print(reason)
            return 1
        return 0
    harness = "codex" if mode == "--codex" else "claude"
    reason = judge(harness, payload)
    if not reason:
        return 0
    if harness == "codex":
        print(json.dumps({"decision": "block", "reason": reason}))
        return 0
    print(reason, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
