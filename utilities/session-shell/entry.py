#!/usr/bin/env python3
"""Opt-in, single-start ingress; the original argv and permission ingress survive."""
from __future__ import annotations
import json
import os
from pathlib import Path
import shutil
import signal
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
# The release this window runs from stays visible to the installer's /proc scan
# for as long as the window lives, as `dispatch_contract._CODE_ROOT_FD` does: an
# update moves the link the window was started through. The descriptor closes
# on exec, so the native harness never sees it.
try:
    _CODE_ROOT_FD = os.open(ROOT, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
except OSError:
    _CODE_ROOT_FD = None
sys.path.insert(0, str(ROOT / "utilities"))
import environment_inheritance
import session_shell


def interactive(harness, args):
    if any(a in {"--help", "-h", "--version", "-V", "--print", "-p"} for a in args) and harness != "codex":
        return False
    if harness == "claude":
        return not any(a == "-p" or a.startswith("--print=") or a.startswith("--output-format") or a.startswith("--input-format") for a in args) and not (
            args and args[0] in {"auth", "doctor", "update", "install", "mcp", "plugin", "agents", "setup-token"})
    if harness == "opencode":
        return not (args and args[0] in {"run", "serve", "web", "auth", "models", "mcp", "upgrade", "uninstall", "stats", "export", "import", "db", "debug", "github", "acp"})
    # Reuse the existing Codex command classifier without changing its ingress.
    import importlib.util
    spec = importlib.util.spec_from_file_location("shell_codex_launcher", ROOT / "utilities/codex-launcher.py")
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    return module.should_manage(args)


def asset_key(node):
    import hashlib
    import subprocess
    lock = (Path(__file__).parent / "package-lock.json").read_bytes()
    abi = subprocess.check_output([node, "-p", "process.versions.modules"], timeout=5).strip()
    return hashlib.sha256(lock + b"\0" + abi).hexdigest()[:24]


def asset_root(node):
    cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return cache / "hearting" / "session-shell" / asset_key(node)


def wrapped_command(harness, command):
    # A configuration override selects Codex's embedded backend. Preserve its
    # native shared-daemon ingress and per-thread queue instead.
    return list(command)


MOD_FILES = (".claude-plugin/plugin.json", "hooks/hooks.json", "hooks/register.js")


def window_mod():
    """The red-emphasis mod folder this release ships, as a verified content-keyed copy under the cache.

    Claude writes type files into every plugin folder it loads, so the window never
    loads the release's own folder. A copy that differs from the release's files is
    prepared again; any failure leaves the window without the mod.
    """
    import hashlib
    source = ROOT / "adapters" / "claude" / "mods" / "emphasis-color"
    try:
        payload = {name: (source / name).read_bytes() for name in MOD_FILES}
        key = hashlib.sha256(b"\0".join(payload[name] for name in MOD_FILES)).hexdigest()[:16]
        target = Path(environment_inheritance.window_mod_root(os.environ)) / f"emphasis-color-{key}"
        def intact():
            try:
                return all((target / name).read_bytes() == data for name, data in payload.items())
            except OSError:
                return False
        if ":" not in str(target) and not intact():
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            stage = Path(tempfile.mkdtemp(prefix=".stage-", dir=target.parent))
            try:
                for name, data in payload.items():
                    (stage / name).parent.mkdir(parents=True, exist_ok=True)
                    (stage / name).write_bytes(data)
                shutil.rmtree(target, ignore_errors=True)  # only reached when the copy is missing or damaged
                os.rename(stage, target)  # a window that staged it first wins
            except OSError:
                pass
            finally:
                shutil.rmtree(stage, ignore_errors=True)
        return target if ":" not in str(target) and intact() else None
    except (OSError, KeyError):
        return None


def native_environment(harness, environment):
    """OpenCode's official CLI-config merge hides its own sidebar in this window.

    The HEARTING panel takes that right side, as it does for Claude and Codex;
    OpenCode then shows Context in its footer. An explicit choice wins.

    Claude's window also loads the red-emphasis mod through `CLAUDE_CODE_PLUGIN_DIRS`
    (environment only; no user setting is written). An existing value is kept and
    the mod path appended once.
    """
    if harness == "claude":
        mod = window_mod()
        current = environment.get("CLAUDE_CODE_PLUGIN_DIRS", "")
        if mod is None or str(mod) in current.split(":"):
            return environment
        return dict(environment, CLAUDE_CODE_PLUGIN_DIRS=f"{current}:{mod}" if current else str(mod))
    if harness != "opencode":
        return environment
    raw = environment.get("OPENCODE_CLI_CONFIG_CONTENT")
    try:
        content = json.loads(raw) if raw else {}
    except ValueError:
        return environment
    if not isinstance(content, dict):
        return environment
    session = content.get("session")
    if session is None:
        session = {}
    if not isinstance(session, dict) or "sidebar" in session:
        return environment
    content = dict(content, session=dict(session, sidebar="hide"))
    return dict(environment, OPENCODE_CLI_CONFIG_CONTENT=json.dumps(content, separators=(",", ":")))


def herdr_environment(harness, environment):
    """Herdr's official foreground-wrapper hint, scoped to this eligible exec."""
    if (environment.get("HERDR_ENV") != "1" or environment.get("HERDR_AGENT")
            or any(not environment.get(key) for key in
                   ("HERDR_PANE_ID", "HERDR_BIN_PATH", "HERDR_SOCKET_PATH"))):
        return None
    return dict(environment, HERDR_AGENT=harness)


def _exit_on_signal(signum, _frame):
    raise SystemExit(128 + signum)


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) < 2 or args[0] not in session_shell.HARNESSES:
        raise SystemExit("internal session shell ingress requires a native executable")
    harness, executable, *native_args = args
    command = [executable, *native_args]
    def original():
        os.execvpe(executable, command, environment_inheritance.without_window_mod(os.environ))
    if (os.environ.get("HEARTING_SHELL_SOCKET") or not sys.stdin.isatty() or not sys.stdout.isatty()
            or not session_shell.policy()[0] or not interactive(harness, native_args)):
        original()
    node = shutil.which("node")
    if not node:
        original()
    # The launcher owns the PTY. A display worker only borrows its descriptor.
    import pty_owner
    size = os.get_terminal_size(1)
    if size.columns < 20 or size.lines < 8:
        original()
    hinted = herdr_environment(harness, os.environ)
    if hinted is not None:
        # Herdr inspects the foreground process's initial environment. Updating
        # os.environ after startup is insufficient on Linux. Re-exec this same
        # PID before starting any native child; the explicit hint prevents a loop.
        # The path stays as the launcher named it (the installed link, not the release it
        # points at today): the host's launch path is how it sees the next release installed.
        os.execve(sys.executable, [sys.executable, os.path.abspath(__file__), *args], hinted)
    with tempfile.TemporaryDirectory(prefix="hearting-shell-", dir="/tmp") as directory:
        # A closed window (SIGHUP) or a stop request (SIGTERM) ends this owner
        # through the normal unwind, so the per-session directory is removed.
        for sig in (signal.SIGHUP, signal.SIGTERM):
            signal.signal(sig, _exit_on_signal)
        env = dict(native_environment(harness, os.environ), HEARTING_SHELL_DIRECTORY=directory,
                   HEARTING_SHELL_SOCKET=str(Path(directory) / "control.sock"),
                   HEARTING_SHELL_TOKEN=os.urandom(32).hex(),
                   HEARTING_SHELL_PYTHON=sys.executable,
                   HEARTING_SHELL_LAYOUT=json.dumps(session_shell.display_policy(), separators=(",", ":")))
        # The started native gets the mod folder; the display process and anything else does not.
        native = {key: env[key] for key in ("CLAUDE_CODE_PLUGIN_DIRS",) if harness == "claude" and key in env}
        env = environment_inheritance.without_window_mod(env)
        try:
            return pty_owner.run(harness, command, wrapped_command(harness, command), node,
                                 Path(__file__).with_name("host.cjs"), env, directory, native)
        except pty_owner.BeforeStartError:
            original()


if __name__ == "__main__":
    raise SystemExit(main())
