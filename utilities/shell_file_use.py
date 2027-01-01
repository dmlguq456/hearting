#!/usr/bin/env python3
"""A finished shell command, seen as the Read and Edit hooks see their own tools.

- It printed the project's current spec: `hooks/spec-read-marker.sh` records the read.
- It changed files it names: `hooks/spec-sync-nudge.sh` says its notes for them, each once per session.

What was printed decides a read; git and the file's change time decide an edit. The command's text only
says which names to look up, and no shell syntax is interpreted. Nothing here blocks or writes by itself.
Each harness calls `observe` from a hook that already runs after a command; `main` is OpenCode's way in.
"""
from __future__ import annotations

from itertools import islice
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "utilities"))
import route_presence_gate as gate  # noqa: E402

BLOCK = 5                    # lines of the spec in a row that are reading it; fewer are search hits
SLACK = 5.0                  # between a command's end and this look, on a busy machine
UNTIMED = 600.0              # how far back a change counts where the harness gives no duration (Codex)
DATA_BYTES = 1_000_000       # a larger file is data, not source
LISTED = 5000                # names of a folder looked at in one listing
# A command that may write a file. OpenCode's plugin asks the same before it starts Python, with the same text.
WRITES = re.compile(r"(?<![-=])>(?![&=]|>?\s*/dev/null)|\bsed\b[^|;\n]*\s(?:-\w*i|--in-place)|--(?:write|fix)\b|\bgit\b[^|;\n]*\s(?:apply|am|checkout|restore)\b|\b(?:tee|patch|cp|mv|install|rsync|dd|truncate|sponge|python[\d.]*|perl|ruby|node|deno|bun|php|black|ruff|prettier|gofmt|rustfmt)\b")
NUMBERED = re.compile(r"^\s*(?:[^\s:]+[:-])?\s*\d+(?:\t|[:|\u2192\u2502-])")   # `12\t`, `12:`, `prd.md:12:`


def _text(value) -> str:
    if isinstance(value, dict):
        value = [value.get(key) for key in ("stdout", "output", "aggregated_output", "content", "text", "stderr")]
    if isinstance(value, list):
        return "\n".join(filter(None, map(_text, value)))
    return value if isinstance(value, str) else ""


def _words(command: str) -> list[str]:
    """What may be a path in the command: quoted strings whole, and every word. A leading variable or
    substitution is dropped, since the folder it stands for is mostly named elsewhere in the command."""
    command = re.sub(r"\$\{?\w+\}?/|\)/", " ", command)
    quoted = [one or two for one, two in re.findall(r"'([^'\n]+)'|\"([^\"\n]+)\"", command)]
    return list(dict.fromkeys(filter(None, quoted + re.split(r"[\s'\"`<>|;&(){}\[\],=:]+", command))))


# ---------------------------------------------------------------------- read


def _as_spec_lines(printed: str) -> set[str]:
    """What a printed line may be as a line of the spec: as it is, or without the number, path or `+`
    a tool put before it. Empty for a blank line."""
    numbered = NUMBERED.match(printed)
    if numbered and not printed[numbered.end():].strip():
        return set()
    forms = {printed, NUMBERED.sub("", printed, count=1), re.sub(r"^[^\s:]+\.md[:-]|^\+", "", printed)}
    return {form.strip() for form in forms} - {""}


def prints(spec: str, output: str) -> bool:
    """BLOCK or more lines of the spec one after another, blank lines aside (all of a shorter spec)."""
    places: dict[str, list[int]] = {}
    rows = [line.strip() for line in spec.splitlines() if line.strip()]
    for at, row in enumerate(rows):
        places.setdefault(row, []).append(at)
    runs: dict[int, int] = {}            # spec row the last printed line may be -> rows in a row up to it
    for line in output.splitlines():
        forms = _as_spec_lines(line)
        if forms:
            runs = {at: runs.get(at - 1, 0) + 1 for form in forms for at in places.get(form, ())}
            if runs and max(runs.values()) >= min(BLOCK, len(rows)):
                return True
    return False


def _artifact_root(folder: Path, env):
    if env.get("AGENT_ARTIFACT_ROOT"):
        return Path(env["AGENT_ARTIFACT_ROOT"])
    top = gate._work_tree(folder)
    if top is not None:
        made = [root for root in ((gate._primary(top) or top) / name for name in gate._ARTIFACT_DIRS) if root.is_dir()]
        return Path(gate.artifact_root(top, env) or os.devnull) if len(made) > 1 else next(iter(made), None)
    return next((at / name for at in (folder, *folder.parents) for name in gate._ARTIFACT_DIRS if (at / name).is_dir()), None)


def _specs(root: Path, mentions: str) -> list[Path]:
    """The current spec's prd.md files. A shared layout takes a third of a second to resolve, so it is
    asked only when the command or its folder mentions one at all; the read hook checks each file again."""
    if (root / "shared" / "spec").is_dir():
        if not re.search(r"prd|spec/", mentions, re.I):
            return []
        from artifact_cutover import prd_candidates
        return [Path(path) for path in prd_candidates(root)]
    return [path for path in (root / "spec" / "prd.md", *(root / "spec").glob("*/prd.md")) if path.is_file()]


def record_read(command: str, output: str, cwd: Path, session: str, env) -> None:
    elsewhere = [gate._real(os.path.expanduser(word), cwd) for word in _words(command) if word.startswith(("/", "~/", "../"))][:6]
    for root in dict.fromkeys(_artifact_root(folder, env) for folder in (cwd, *elsewhere)):
        for spec in _specs(root, f"{command} {cwd}/") if root else ():
            if prints(spec.read_text(encoding="utf-8", errors="replace"), output):
                subprocess.run([str(ROOT / "hooks" / "spec-read-marker.sh"), "--file", str(spec), "--session", session],
                               capture_output=True, timeout=5, check=False, env=env)


# ---------------------------------------------------------------------- edit


def _changed_since(command: str, cwd: Path, since: float) -> dict[Path, list[str]]:
    """Work tree -> files the command names that changed since then. A word is looked up in the current
    folder and in each folder named before it (`cd src && …`, `Path("src") / "cli.py"`)."""
    folders: dict[str, set[str] | None] = {}        # None: too many names to list, so each word is asked for
    trees: dict[Path, list[str]] = {}

    def enter(folder: str) -> None:
        if folder not in folders and len(folders) < 8:
            try:
                with os.scandir(folder) as entries:
                    names = {entry.name for entry in islice(entries, LISTED)}
                folders[folder] = names if len(names) < LISTED else None
            except OSError:
                pass

    enter(str(cwd))
    for word in _words(command):
        first = word.split("/")[0]
        for path in ([os.path.expanduser(word)] if first in ("", "~") else
                     [os.path.join(folder, word) for folder, names in folders.items() if names is None or first in names or first in (".", "..")]):
            try:
                info, path = os.stat(path), os.path.realpath(path)
            except (OSError, ValueError):
                continue
            if stat.S_ISDIR(info.st_mode):
                enter(path)
            # The change time: a moved or copied file keeps its old modification time.
            elif stat.S_ISREG(info.st_mode) and info.st_ctime >= since and info.st_size <= DATA_BYTES:
                top = gate._work_tree(Path(path))
                if top is not None and ".git" not in Path(path).relative_to(top).parts and path not in trees.setdefault(top, []):
                    trees[top].append(path)
    return trees


def _as_patch(top: Path, paths: list[str], command: str, since: float, env) -> list[str]:
    """What git says changed in those files, as the apply_patch text the edit hook already reads."""
    def git(*args: str) -> str:
        done = subprocess.run(["git", "--literal-pathspecs", "-c", "core.quotePath=false", "-C", str(top), *args],
                              capture_output=True, text=True, errors="replace", timeout=3, check=False,
                              env={**env, "GIT_OPTIONAL_LOCKS": "0", "LC_ALL": "C"})
        return done.stdout if done.returncode == 0 else ""

    base = "HEAD"
    if re.search(r"\bcommit\b", command):    # the command may have committed its own change: compare with the commit before it
        entries = [line.split() for line in git("log", "-g", "-n", "20", "--format=%ct %H", "HEAD").splitlines()]
        base = next((sha for at, sha in entries if int(at) < int(since)), entries[-1][1] if entries else base)
    patch = [f"*** Update File: {top / name}" for name in
             git("ls-files", "-z", "--others", "--exclude-standard", "--", *paths).split("\0") if name]
    heading = False
    for line in git("diff", "-U0", "--no-color", "--no-ext-diff", "--no-textconv", "--no-renames", "--src-prefix=a/",
                    "--dst-prefix=b/", base, "--", *paths).split("\n"):
        if line.startswith("diff --git "):
            heading = True
        elif heading and line.startswith("+++ b/"):
            patch.append(f"*** Update File: {top / line[6:].rstrip(chr(9))}")
        elif line.startswith("@@"):
            heading = False
        elif not heading and line[:1] in ("+", "-"):
            patch.append(line)
    return patch


def edit_notes(command: str, cwd: Path, session: str, agent: str, since: float, env) -> str:
    patch = [line for top, paths in _changed_since(command, cwd, since).items()
             for line in _as_patch(top, paths, command, since, env)]
    if not patch:
        return ""
    payload = {"hook_event_name": "PostToolUse", "session_id": session, "agent_id": agent, "cwd": str(cwd), "tool_name": "apply_patch",
               "tool_input": {"patch": "\n".join(["*** Begin Patch", *patch, "*** End Patch"])}, "told_once": True}
    done = subprocess.run(["bash", str(ROOT / "hooks" / "spec-sync-nudge.sh"), "--format", "text"], input=json.dumps(payload),
                          capture_output=True, text=True, timeout=7, check=False, env=env)
    return done.stdout.strip() if done.returncode == 0 else ""


def observe(command, output, cwd, session="", agent="", duration_ms=None) -> str:
    """Record the read, and return the notes for the edit ("" for none). `agent` names a worker or
    subagent working under `session`; it gets what it gets for an edit made with a tool."""
    if not isinstance(command, str) or not command:
        return ""
    now, env, printed = time.time(), dict(os.environ), _text(output)
    timed = isinstance(duration_ms, (int, float))
    try:
        folder = gate._real(cwd or os.getcwd(), Path(os.getcwd()))
        if printed.strip():
            record_read(command, printed, folder, session or "nosession", env)
    except Exception:  # noqa: BLE001 -- a finished command never depends on its observation
        pass
    try:
        if WRITES.search(command):
            return edit_notes(command, folder, session, agent, now - (duration_ms / 1000 + SLACK if timed else UNTIMED), env)
    except Exception:  # noqa: BLE001
        pass
    return ""


def main() -> int:
    """stdin: one JSON object with `observe`'s arguments. stdout: the notes."""
    try:
        text = observe(**json.load(sys.stdin))
    except (TypeError, ValueError):
        return 0
    if text:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
