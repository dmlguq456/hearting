#!/usr/bin/env python3
"""Write an OpenCode session's steward end receipt when its TUI process exits.

The TUI identity plugin's dispose (``done`` in
``adapters/opencode/tui/hearting-tui-identity.ts``) also runs for plugin
deactivation and hot reload (managed install/update, ``/plugins`` toggles)
while the TUI process lives on, so dispose alone must never write the
receipt: ``steward_session_end_proof`` reads a receipt bound to the still
living process as ``ended``. Instead dispose spawns this detached watcher
once per selected session (a held lock dedupes repeats): it sleeps on the
proven TUI process (``pidfd``; a ``/proc`` start-time poll where pidfd is
unavailable) and, only after that exact ``(pid, start)`` is gone, sends the
existing hook SessionEnd payload (``hooks/fleet-interaction-state.py`` ->
``peer_message.observe_steward_end``). If another live TUI record now owns
the session (``current != owner``, the Codex watcher rule in
``utilities/codex_tui_exit.py``) the session resumed elsewhere and this
watcher cancels silently. An unproven process starts nothing. Silent and
fail-open, like the Codex watcher.
"""
from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import re
import select
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
_SAFE_SID = re.compile(r"^[A-Za-z0-9_.-]+$")
_POLL_SECONDS = 1.0


def _state_dir(env) -> Path:
    base = env.get("XDG_STATE_HOME") or os.path.join(
        env.get("HOME") or os.path.expanduser("~"), ".local", "state")
    return Path(base) / "hearting" / "opencode-tui-exit"


def _record_dir(env) -> Path:
    # Same dir the TUI identity plugin writes (RECORD_SUBDIR in
    # hearting-tui-identity.ts): one "<pid>-<start>.json" per TUI process.
    base = env.get("XDG_STATE_HOME") or os.path.join(
        env.get("HOME") or os.path.expanduser("~"), ".local", "state")
    return Path(base) / "hearting" / "tui-identity"


def _tools_path() -> None:
    tools = str(ROOT / "tools")
    if tools not in sys.path:
        sys.path.insert(0, tools)


def _live_owner(other_than, sid: str, env):
    """A live identity record owning ``sid`` from a process other than the watched one."""
    _tools_path()
    from fleet.collectors import procscan
    try:
        records = list(_record_dir(env).glob("*.json"))
    except OSError:
        return None
    for record in records:
        try:
            body = json.loads(record.read_text(encoding="utf8"))
        except Exception:  # noqa: BLE001 -- a torn record proves nothing
            continue
        if not isinstance(body, dict) or body.get("sessionID") != sid:
            continue
        pid, start = body.get("pid"), body.get("start")
        if not isinstance(pid, int) or pid <= 1 or not str(start or "").isdigit():
            continue
        if (pid, str(start)) == other_than:
            continue
        if procscan.read_proc_start(pid) == str(start):
            return (pid, str(start))
    return None


def _wait_gone(pid: int, start: str) -> None:
    _tools_path()
    from fleet.collectors import procscan
    fd = None
    try:
        fd = os.pidfd_open(pid)
    except (OSError, AttributeError):
        fd = None
    if fd is not None:
        try:
            if procscan.read_proc_start(pid) == start:
                select.select([fd], [], [])  # sleeps until the proven TUI process ends
        finally:
            os.close(fd)
        return
    while procscan.read_proc_start(pid) == start:
        time.sleep(_POLL_SECONDS)


def watch(session_id: str, pid: int, start: str) -> int:
    if not isinstance(session_id, str) or not _SAFE_SID.match(session_id):
        return 0
    if not isinstance(pid, int) or pid <= 1 or not str(start or "").isdigit():
        return 0
    start = str(start)
    lock = _state_dir(os.environ) / f"{session_id}.lock"
    try:
        lock.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        handle = open(lock, "a")
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return 0  # another watcher already holds this session
    _wait_gone(pid, start)
    _tools_path()
    from fleet.collectors import procscan
    if procscan.read_proc_start(pid) == start:
        return 0  # the watched process still lives; never receipt a live TUI
    if _live_owner((pid, start), session_id, os.environ):
        return 0  # resumed in another TUI while this watcher unwound
    hook = ROOT / "hooks" / "fleet-interaction-state.py"
    try:
        subprocess.run(
            [sys.executable, str(hook), "clear", "--harness", "opencode"],
            input=json.dumps({"session_id": session_id, "scope": "session",
                              "hook_event_name": "SessionEnd", "reason": "tui-exited"}),
            text=True, capture_output=True, timeout=30, env=dict(os.environ))
    except Exception:  # noqa: BLE001 -- silent and fail-open
        pass
    try:
        lock.unlink()
    except OSError:
        pass
    return 0


def main(argv) -> int:
    if len(argv) == 4 and argv[0] == "watch":
        try:
            return watch(argv[1], int(argv[2]), argv[3])
        except Exception:  # noqa: BLE001
            return 0
    return 64


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
