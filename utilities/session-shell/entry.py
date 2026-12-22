#!/usr/bin/env python3
"""Opt-in, single-start ingress; the original argv and permission ingress survive."""
from __future__ import annotations
import contextlib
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


MIN_NODE = (20, 9, 0)  # the installer's floor (tools/install/node_runtime.py)


def _below_minimum(node):
    import subprocess
    try:
        text = subprocess.check_output([node, "--version"], timeout=5, text=True)
        return tuple(int(part) for part in text.strip().lstrip("v").split("-")[0].split(".")) < MIN_NODE
    except (OSError, ValueError, subprocess.SubprocessError):
        return True


def _data_home():
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")


def node_record():
    """Where the install keeps the Node the panel's assets were last built with."""
    return _data_home() / "hearting" / "session-shell" / "node"


def _recorded_node():
    """The recorded path while it names a file: a damaged record never stops a window."""
    try:
        node = node_record().read_text().strip()
    except (OSError, ValueError):
        return ""
    return node if os.path.isabs(node) and os.path.isfile(node) else ""


def _nvm_version(node):
    try:
        return tuple(int(part) for part in node.parents[1].name.lstrip("v").split("."))
    except ValueError:
        return ()


def _managed_node():
    return _data_home() / "hearting" / "node" / "current" / "bin" / "node"


def _installed_nodes():
    """The installer's own copy, then the usual per-user places."""
    yield _managed_node()
    yield Path(os.environ.get("HARNESS_BIN_DIR") or Path.home() / ".local" / "bin") / "node"
    yield from sorted((Path.home() / ".nvm" / "versions" / "node").glob("*/bin/node"),
                      key=_nvm_version, reverse=True)


def find_node(probe=True):
    """The Node the panel is built and run with, whatever PATH the caller has.

    A caller's PATH is not the window's (`ssh host 'hearting verify'` misses
    `~/.local/bin`), so the Node the assets were built with comes first, then
    PATH's, then one already installed on this host. Asset preparation, status
    and window launch share this answer, so all use one ABI. A PATH Node below
    the floor is returned only when there is no other.

    A window opens with ``probe=False``: no Node is started just to read its
    version, and the record only ever holds one that met the floor. Only while
    there is no record and the installer's copy exists is PATH's version read,
    so an old PATH Node does not take the panel from that copy.
    """
    def usable(node):
        return bool(node) and os.access(node, os.X_OK) and not (probe and _below_minimum(str(node)))

    recorded = _recorded_node()
    if usable(recorded):
        return recorded
    on_path = shutil.which("node")
    if on_path and not ((probe or _managed_node().is_file()) and _below_minimum(on_path)):
        return on_path
    return next((str(node) for node in _installed_nodes() if usable(node)), on_path)


def real_node(node):
    """``node`` past its links and version-manager shims, for the record."""
    import subprocess
    try:
        real = subprocess.check_output([node, "-p", "process.execPath"], timeout=5, text=True).strip()
    except (OSError, ValueError, subprocess.SubprocessError):
        return node
    return real if os.path.isabs(real) and os.access(real, os.X_OK) else node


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


def native_environment(harness, environment):
    """OpenCode's official CLI-config merge hides its own sidebar in this window.

    The HEARTING panel takes that right side, as it does for Claude and Codex;
    OpenCode then shows Context in its footer. An explicit choice wins.
    """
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


# Set in this process's environment once the route takeover has been detached,
# so the Herdr re-exec below (same pid, same argv) does not detach it twice.
# Popped before the native CLI execs, on every path, so it never reaches it.
ROUTE_RESUME_SPAWNED = "HEARTING_ROUTE_RESUME_SPAWNED"


def _spawn_route_resume(harness, native_args):
    """A reopening command detaches its route takeover here, before any exec.

    This entry is the one place every harness's window passes through, at the
    moment the window opens: no hook timeout and no first-turn delay can lose
    it. The child does the lookup and the once-mark; a failure here is
    swallowed and the session still opens normally.
    """
    if os.environ.get(ROUTE_RESUME_SPAWNED):
        return
    with contextlib.suppress(Exception):
        import session_route_resume
        if session_route_resume.spawn_from_entry(harness, native_args, env=os.environ,
                                                 parent_pid=os.getpid()):
            os.environ[ROUTE_RESUME_SPAWNED] = "1"


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) < 2 or args[0] not in session_shell.HARNESSES:
        raise SystemExit("internal session shell ingress requires a native executable")
    harness, executable, *native_args = args
    command = [executable, *native_args]
    _spawn_route_resume(harness, native_args)
    def original():
        os.environ.pop(ROUTE_RESUME_SPAWNED, None)
        try:
            os.execvpe(executable, command, os.environ)
        except OSError as exc:
            # The CLI file itself cannot run (gone in an update, not executable): one line, and
            # 127 as a shell ends a command it could not start.
            sys.stderr.write(f"hearting: cannot run {executable}: {exc.strerror or exc}\n")
            raise SystemExit(127) from None
    if (os.environ.get("HEARTING_SHELL_SOCKET") or not sys.stdin.isatty() or not sys.stdout.isatty()
            or not session_shell.policy()[0] or not interactive(harness, native_args)):
        original()
    node = find_node(probe=False)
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
    os.environ.pop(ROUTE_RESUME_SPAWNED, None)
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
        if not shutil.which("node"):
            # Last on PATH: what the window already finds stays first.
            env["PATH"] = os.pathsep.join(p for p in (env.get("PATH"), os.path.dirname(node)) if p)
        try:
            return pty_owner.run(harness, command, wrapped_command(harness, command), node,
                                 Path(__file__).with_name("host.cjs"), env, directory)
        except pty_owner.BeforeStartError:
            # No native CLI ran (before the fork, or its child failed before exec): the original CLI
            # takes the window. Its exec skips this block's own removal, so the session directory goes first.
            shutil.rmtree(directory, ignore_errors=True)
            original()


if __name__ == "__main__":
    raise SystemExit(main())
