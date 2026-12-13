#!/usr/bin/env python3
"""Report Codex app-server health without changing the host runtime."""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path


def version(value):
    if isinstance(value, str) and re.fullmatch(r"[0-9A-Za-z.+-]+", value):
        return value
    return "unknown"


def read_object(path):
    value = json.loads(path.read_text())
    if not isinstance(value, dict):
        raise ValueError("expected a JSON object")
    return value


def updater_state(home, managed, proc=Path("/proc")):
    if not proc.is_dir():
        return "unobservable"
    state = home / "app-server-daemon"
    try:
        settings = read_object(state / "settings.json")
    except FileNotFoundError:
        settings = {}
    except (OSError, ValueError):
        return "unobservable"
    updater_settings = settings.get("updater", {})
    if not isinstance(updater_settings, dict):
        return "unobservable"
    if updater_settings.get("autoUpdateEnabled") is False:
        return "disabled"
    if not isinstance(managed, str):
        return "unobservable"
    binary = Path(managed)
    if not binary.is_absolute() or len(binary.parents) < 3:
        return "unobservable"
    package_root = binary.parents[2]
    try:
        selected = (package_root / "current").resolve(strict=True)
        release = (package_root / "auto-update-version").read_text().strip()
    except FileNotFoundError:
        return "unconfigured"
    except (OSError, RuntimeError):
        return "unobservable"
    if release != selected.name:
        return "unconfigured"

    name = "app-server-updater.pid" if package_root.name == "standalone" else "daemon-updater.pid"
    try:
        pid = read_object(state / name).get("pid")
        if type(pid) is not int or pid <= 0:
            return "unobservable"
        args = (proc / str(pid) / "cmdline").read_bytes().split(b"\0")
    except FileNotFoundError:
        return "missing"
    except (OSError, ValueError):
        return "unobservable"
    command = [b"app-server", b"daemon", b"pid-update-loop"]
    return "running" if args[1:4] == command else "missing"


def report(data, home, proc=Path("/proc")):
    cli = version(data.get("cliVersion"))
    managed = version(data.get("managedCodexVersion"))
    running = version(data.get("appServerVersion"))
    if data.get("status") == "notRunning":
        return f"codex_app_server status=stopped cli={cli} managed={managed}"
    if data.get("status") != "running":
        return "codex_app_server status=unavailable reason=unexpected-daemon-status"
    updater = updater_state(home, data.get("managedCodexPath"), proc)
    issues = []
    if cli != "unknown" and running != "unknown" and cli != running:
        issues.append("cli-server-version-mismatch")
    if managed != "unknown" and running != "unknown" and managed != running:
        issues.append("managed-server-version-mismatch")
    if updater == "missing":
        issues.append("updater-missing")
    uncertain = "unknown" in (cli, running) or updater == "unobservable"
    status = "warning" if issues else "unknown" if uncertain else "ok"
    details = f" reason={','.join(issues)}" if issues else ""
    return (
        f"codex_app_server status={status} cli={cli} managed={managed} "
        f"running={running} updater={updater}{details}"
    )


def main():
    codex = shutil.which("codex")
    if codex is None:
        print("codex_app_server status=unavailable reason=codex-not-on-path")
        return
    try:
        result = subprocess.run(
            [codex, "app-server", "daemon", "version"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
            check=True, timeout=5,
        )
        data = json.loads(result.stdout)
        if not isinstance(data, dict):
            raise ValueError("expected a JSON object")
    except (OSError, ValueError, subprocess.SubprocessError):
        print("codex_app_server status=unavailable reason=daemon-version-probe-failed")
        return
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    print(report(data, home))


if __name__ == "__main__":
    main()
