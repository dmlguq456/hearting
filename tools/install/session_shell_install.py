"""Create-once PATH attachment; native executables and user config stay intact.

Only our private launcher directory and one exact block per shell startup file are owned here.
First global installs seed the default; updates preserve an absent policy.
"""
from __future__ import annotations
import contextlib
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time

import paths
import safe_fs

START = b"# >>> hearting session shell >>>"
END = b"# <<< hearting session shell <<<"
NO_FINAL_LF = START + b" no-final-lf"
MARKER = "# hearting-session-shell "
HARNESSES = ("claude", "codex", "opencode")


def _source():
    return paths.agent_home() / "utilities" / "session-shell"


def _client():
    utilities = str(paths.agent_home() / "utilities")
    if utilities not in sys.path:
        sys.path.insert(0, utilities)
    import session_shell
    return session_shell


def _bin():
    return paths.xdg_data_home() / "hearting" / "session-shell" / "bin"


def _write(path, payload, mode=0o600, *, expected=None, allow_leaf_symlink=True):
    current = expected or safe_fs.capture_state(path)
    auth = safe_fs.authority(path, owner="session-shell:exact-owned-leaf", allowed_paths=(path,),
                             expected=current, allow_leaf_symlink=allow_leaf_symlink)
    return safe_fs.atomic_write_bytes(auth, payload, mode, create_parents=True)


def _enabled_policy(enabled):
    client = _client()
    before = safe_fs.capture_state(client.policy_path(), include_payload=True)
    try:
        value = client._private_json(client.policy_path(), client.MAX_RECORD_BYTES)
        if not isinstance(value, dict):
            value = {}
    except (OSError, ValueError, TypeError):
        value = {}
    value["enabled"] = enabled
    _write(client.policy_path(), (json.dumps(value, separators=(",", ":")) + "\n").encode(), expected=before)


def _wrapper(harness, native):
    metadata = json.dumps({"harness": harness, "native": native}, separators=(",", ":"))
    entry = paths.runtime_home(harness) / "hearting/utilities/session-shell/entry.py"
    return ("#!/bin/sh\n" + MARKER + metadata + "\n"
            + f"if [ -f {shlex.quote(str(entry))} ]; then\n"
            + f"  exec python3 {shlex.quote(str(entry))} {harness} {shlex.quote(native)} \"$@\"\nfi\n"
            + f"exec {shlex.quote(native)} \"$@\"\n").encode()


def _original(harness, launcher):
    if launcher.exists() or launcher.is_symlink():
        if launcher.is_symlink() or not launcher.is_file() or launcher.stat().st_size > 8192:
            raise ValueError("foreign session shell launcher preserved")
        lines = launcher.read_text().splitlines()
        if len(lines) < 2 or not lines[1].startswith(MARKER):
            raise ValueError("foreign session shell launcher preserved")
        record = json.loads(lines[1][len(MARKER):])
        native = record.get("native")
        if record.get("harness") != harness or not isinstance(native, str) or not os.path.isabs(native):
            raise ValueError("invalid session shell launcher preserved")
        # A changed owned block is user data. Never repair it by overwriting.
        if launcher.read_bytes() != _wrapper(harness, native):
            raise ValueError("changed session shell launcher preserved")
        return native
    search = os.pathsep.join(p for p in os.get_exec_path() if Path(p).absolute() != _bin().absolute())
    return shutil.which(harness, path=search)


def _home():
    raw = os.environ.get("HOME")
    return Path(raw).expanduser() if raw else Path.home()


def _profile_path():
    """The one startup file edited for the current shell; None for a shell we do not know."""
    shell = Path(os.environ.get("SHELL", "")).name.lower()
    if shell in ("bash", "sh"):
        return _home() / ".bashrc"
    if shell == "zsh":
        return Path(os.environ.get("ZDOTDIR", str(_home()))) / ".zshrc"
    if shell == "fish":
        return paths.xdg_config_home() / "fish/conf.d/hearting-session-shell.fish"
    return None


def _validate_profile_path(path: Path) -> None:
    """Fail closed before touching a startup file or any of its parents."""
    if path.is_symlink():
        raise ValueError(
            f"unsafe shell profile: {path} is a link to {os.path.realpath(path)}, and only a regular file is edited; "
            f"put a file there that reads the linked one (. {shlex.quote(os.path.realpath(path))}), then run this again")
    if path.exists() and not path.is_file():
        raise ValueError(f"unsafe shell profile: {path}")
    current = path.parent
    creation_anchor_checked = False
    while True:
        if current.is_symlink():
            raise ValueError(f"unsafe shell profile parent: {current}")
        if current.exists():
            info = current.stat()
            shared_temp = stat.S_ISDIR(info.st_mode) and bool(info.st_mode & stat.S_ISVTX) and os.access(current, os.W_OK)
            system_root = current == current.parent
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError(f"shell profile parent is not owner-writable: {current}")
            if not creation_anchor_checked:
                # The nearest existing ancestor is where mkdir/write starts.
                # It must be writable by this user and either user-owned or a
                # sticky shared-temp directory.  Higher immutable system
                # ancestors such as /home and /var are trusted boundaries,
                # not profile-owned directories.
                if not os.access(current, os.W_OK) or (
                    info.st_uid != os.geteuid() and not shared_temp
                ):
                    raise ValueError(f"shell profile parent is not owner-writable: {current}")
                creation_anchor_checked = True
            elif (
                not system_root
                and info.st_uid != os.geteuid()
                and not shared_temp
                and os.access(current, os.W_OK)
            ):
                raise ValueError(f"shell profile parent is not owner-writable: {current}")
        if current.parent == current:
            break
        current = current.parent
    if path.exists():
        info = path.stat()
        if info.st_uid != os.geteuid():
            raise ValueError(f"shell profile is not owner-controlled: {path}")
        if stat.S_IMODE(info.st_mode) & 0o022:
            raise ValueError(f"shell profile is not owner-controlled: {path} can be written by others; "
                             f"run chmod go-w {shlex.quote(str(path))}, then run this again")


def _login_profiles(enabled, skipped):
    """The files a bash login shell (ssh, a tmux pane) reads in place of ``~/.bashrc``.

    Bash reads only the first that exists. The usual ``~/.profile`` reads ``~/.bashrc`` and then
    puts ``~/.local/bin`` before everything, so there the native CLI is found ahead of our launcher.
    None is created, and one we may not edit is left out: other terminals keep the panel.
    Turning the panel off looks at all three, because the first one can have changed since.
    """
    if Path(os.environ.get("SHELL", "")).name.lower() != "bash":
        return []
    home = _home()
    editable = []
    for name in (".bash_profile", ".bash_login", ".profile"):
        path = home / name
        try:
            linked = path.is_symlink()
            if linked:
                skipped[path] = "symlink"
            if not path.exists():
                continue
            if not linked:
                _validate_profile_path(path)
                before = safe_fs.capture_state(path, include_payload=True)
                if before.kind == "file":
                    editable.append((path, before))
                else:
                    skipped[path] = "symlink" if before.kind == "symlink" else "changed"
        except ValueError:
            skipped[path] = "unsafe"
        except FileNotFoundError:
            skipped[path] = "changed"
        except OSError:
            skipped.setdefault(path, "unreadable")
        except safe_fs.SafetyError as exc:
            # For a regular file, capture_state refuses ownership if the payload exceeds its limit.
            skipped[path] = "too_large" if exc.code == "ownership-unproved" and exc.path == str(path) else "changed"
        if enabled:
            break
    return editable


def _profile(enabled, *, dry_run=False):
    fish = Path(os.environ.get("SHELL", "")).name.lower() == "fish"
    path = _profile_path()
    if path is None:
        raise ValueError("cannot identify one supported shell profile")
    _validate_profile_path(path)
    before = safe_fs.capture_state(path, include_payload=True)
    if before.kind not in ("file", "missing"):
        raise ValueError(f"unsafe shell profile: {path}")
    # Check all blocks before writing. Use the same file state for the actual writes.
    skipped = {}
    files = [(path, before), *_login_profiles(enabled, skipped)]
    edits = [(each, state, _profile_payload(state.payload or b"", enabled, fish=fish)) for each, state in files]
    changed = False
    login = []
    for each, state, after in edits:
        if each != path and len(after) > safe_fs.STATE_PAYLOAD_LIMIT:
            # Disable must still be able to read the bytes after adding the block.
            skipped[each] = "too_large"
            continue
        edited = after != (state.payload or b"")
        if edited and not dry_run:
            mode = state.mode if state.mode is not None else 0o600
            try:
                _write(each, after, mode, expected=state, allow_leaf_symlink=False)
            except (PermissionError, FileNotFoundError) as exc:
                if each == path:
                    raise
                skipped[each] = "changed" if isinstance(exc, FileNotFoundError) else "unsafe"
                continue
            except safe_fs.SafetyError as exc:
                if each == path or exc.code not in ("ownership-unproved", "expected-state-mismatch"):
                    raise
                skipped[each] = "symlink" if exc.code == "ownership-unproved" else "changed"
                continue
        changed |= edited
        if each != path:
            login.append(str(each))
    result = {"path": str(path), "changed": changed, "login": login}
    if skipped:
        result["skipped_login"] = [
            {"path": str(each), "reason": reason, "block_may_remain": not enabled}
            for each, reason in skipped.items()
        ]
    return result


def _profile_payload(data, enabled, *, fish):
    """Return the profile bytes with the owned block added or removed."""
    line = ("set -gx PATH " + shlex.quote(str(_bin())) + " $PATH\n") if fish else (
        "export PATH=" + shlex.quote(str(_bin())) + ':"$PATH"\n')
    starts, ends = data.count(START), data.count(END)
    if starts != ends or starts > 1:
        raise ValueError("changed session shell profile block preserved")
    if starts:
        a = data.index(START); b = data.index(END, a) + len(END)
        joined = data[a:].startswith(NO_FINAL_LF + b"\n")
        block = (NO_FINAL_LF if joined else START) + b"\n" + line.encode() + END
        if ((a and data[a-1:a] != b"\n") or data[a:b] != block
                or (b < len(data) and not data.startswith((b"\n", b"\r\n"), b))):
            raise ValueError("changed session shell profile block preserved")
        if data.startswith(b"\r\n", b):
            b += 2
        elif data.startswith(b"\n", b):
            b += 1
        # The owned marker records only the separator this block introduced.
        cut = a-1 if joined and a and b == len(data) else a
        return data if enabled else data[:cut] + data[b:]
    if not enabled:
        return data
    joined = bool(data and not data.endswith(b"\n"))
    block = (NO_FINAL_LF if joined else START) + b"\n" + line.encode() + END + b"\n"
    return data + (b"\n" if joined else b"") + block


class RuntimeUnavailable(ValueError):
    """Node or npm is missing, so the panel cannot be prepared on this host yet."""


def _entry(directory=None):
    spec = importlib.util.spec_from_file_location("hearting_shell_entry", (directory or _source()) / "entry.py")
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    return module


def _finder():
    """This installer's own ``entry.py``, to find and record Node.

    ``AGENT_HOME`` can still name an older release (a session opened before an
    update). Its ``entry.py`` keys the assets but may know nothing of this.
    """
    return _entry(Path(__file__).resolve().parents[2] / "utilities" / "session-shell")


def _runtime(finder):
    """``(node, npm, env)`` for the asset build; ``env`` is None when PATH already has that Node."""
    node = finder.find_node()
    if not node or node == shutil.which("node"):
        return node, shutil.which("npm"), None
    # The installer's copy: npm is its neighbour and finds its own node through PATH.
    directory = os.path.dirname(node)
    path = os.pathsep.join(p for p in (directory, os.environ.get("PATH")) if p)
    return node, shutil.which("npm", path=path), dict(os.environ, PATH=path)


def installed_node():
    """A Node already on this host that can build the panel (usable, with npm), else None."""
    finder = _finder()
    node, npm, _env = _runtime(finder)
    return node if node and npm and not finder._below_minimum(node) else None


def _record_node():
    """Keep the Node the assets were just built with: a later caller's PATH may miss it."""
    finder = _finder()
    node = finder.find_node()
    if not node or finder._below_minimum(node):
        return
    path, payload = finder.node_record(), (finder.real_node(node) + "\n").encode()
    before = safe_fs.capture_state(path, include_payload=True)
    if before.kind != "file" or before.payload != payload:
        _write(path, payload, expected=before)


def _ready(target):
    try:
        return json.loads((target / "ready.json").read_text()) == {"key": target.name}
    except (OSError, ValueError):
        return False


def panel_gap():
    """Why an enabled panel would not open in a new window: None, ``node``, ``npm`` or ``not_ready``."""
    if not _client().policy()[0]:
        return None
    finder = _finder()
    node, npm, _env = _runtime(finder)
    if not node:
        return "node"
    try:
        ready = _ready(_entry().asset_root(node))
    except (OSError, subprocess.SubprocessError):
        ready = False
    if ready and any((_bin() / harness).is_file() for harness in HARNESSES):
        return None
    if finder._below_minimum(node):
        return "node"
    return "not_ready" if npm else "npm"


def native_here():
    """The agents that would open without the panel if typed in the caller's own terminal.

    A terminal opened before the panel was turned on keeps its old ``PATH``.
    The caller checks whether it has a terminal.
    """
    if not _client().policy()[0]:
        return []
    launcher_bin = _bin()
    native = []
    for harness in HARNESSES:
        launcher = launcher_bin / harness
        if not launcher.is_file():
            continue
        found = shutil.which(harness)
        if found is None:
            continue
        try:
            if not launcher.samefile(found):
                native.append(harness)
        except OSError:
            # A file can disappear between PATH lookup and comparison.
            continue
    return native


class BuildFailed(ValueError):
    """A package build that ended wrong; ``output`` is what its failed step printed."""

    def __init__(self, message, output):
        super().__init__(message)
        self.output = output


# Outlives the installer. Each line it reads is the process group of the step under way, or empty
# once that step is over. When the pipe closes, however its holder ended, it ends a step still
# under way (its download runs in a child, so the whole group) and removes the folder.
# destructive-ok: reason=remove one preparation's private folder; boundary=the folder private_folder made for this process
KEEPER = """trap '' HUP INT TERM
group=
while read -r line; do group=$line; done
if [ "$group" ]; then kill -TERM "-$group"; sleep 1; kill -KILL "-$group"; fi
rm -rf -- "$1"
"""


@contextlib.contextmanager
def private_folder(parent=None):
    """``(folder, run)``: a folder for one preparation and what runs its steps.

    Neither outlives the block: not after an error or a deadline, and not after Ctrl-C, a
    closed terminal or a kill, which can leave this process no time to clean up itself.
    ``run`` gives a step's ``(exit code, output)``.
    """
    folder = tempfile.mkdtemp(prefix=".prepare-", dir=parent)
    keeper = subprocess.Popen(["sh", "-c", KEEPER, "sh", folder], stdin=subprocess.PIPE, text=True,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)

    def run(argv, *, cwd, env=None, timeout=None):
        with tempfile.TemporaryFile() as said:
            step = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=said,
                                    stderr=subprocess.STDOUT, start_new_session=True)
            print(step.pid, file=keeper.stdin, flush=True)
            code = step.wait(timeout=timeout)
            print(file=keeper.stdin, flush=True)
            said.seek(0)
            return code, said.read().decode("utf-8", "replace")

    try:
        yield Path(folder), run
    finally:
        keeper.communicate()


def build_packages(source, target, *, node, npm, env, probe, failed, whole, timeout=None, ready=None):
    """Install ``source``'s lock file and publish it as ``target`` once ``node <probe>`` loads it.

    Build away from the published cache. A failed build cannot replace a
    working runtime and there is no build/network operation in the launcher.
    ``timeout`` is for the whole build. ``whole(target)`` tells a set another
    preparation published first, which is used as it is, from an emptied folder.
    """
    end = None if timeout is None else time.monotonic() + timeout
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with private_folder(target.parent) as (folder, run):
        stage = folder / "new"
        stage.mkdir(mode=0o700)
        for name in ("package.json", "package-lock.json"):
            shutil.copyfile(source / name, stage / name)
        for step in ([npm, "ci", "--omit=dev", "--no-audit", "--no-fund"], [node, *probe]):
            left = None if end is None else max(0, end - time.monotonic())
            code, output = run(step, cwd=stage, env=env, timeout=left)
            if code:
                raise BuildFailed(failed, output)
        if ready is not None:
            (stage / "ready.json").write_text(json.dumps(ready))
        # destructive-ok: reason=publish the prepared runtime assets; boundary=one private staging directory and its content-keyed cache destination
        try:
            os.rename(stage, target)
        except OSError:
            if whole(target):
                return
            # destructive-ok: reason=replace an emptied asset folder; boundary=its content-keyed cache destination, moved into the private folder
            os.rename(target, folder / "old")
            os.rename(stage, target)


def _builds_for_node(compiler):
    """Whether ``compiler`` takes the C++ version Node 24's headers ask for, under the name they use."""
    try:
        return not subprocess.run([compiler, "-std=gnu++20", "-x", "c++", "-fsyntax-only", "-"],
                                  input=b"#include <string>\n", capture_output=True, timeout=10).returncode
    except (OSError, subprocess.SubprocessError):
        return False


def _newer_compiler():
    """The newest versioned ``g++`` that can build the panel where the plain one is too old, else None.

    GCC knows ``-std=gnu++20`` from 10 on. Ubuntu 20.04's ``g++`` is 9, often with ``g++-10`` beside it.
    """
    if not sys.platform.startswith("linux") or os.environ.get("CXX") or _builds_for_node("g++"):
        return None
    versioned = (shutil.which(f"g++-{version}") for version in range(30, 9, -1))
    return next((path for path in versioned if path and _builds_for_node(path)), None)


def prepare_assets(*, dry_run=False, timeout=None):
    node, npm, env = _runtime(_finder())
    if not node or not npm:
        raise RuntimeUnavailable("session shell runtime unavailable; native launchers remain in use")
    target = _entry().asset_root(node)
    if not _ready(target) and not dry_run:
        compiler = _newer_compiler()
        if compiler:
            env = dict(env or os.environ, CXX=compiler)
        try:
            build_packages(_source(), target, node=node, npm=npm, env=env, timeout=timeout, ready={"key": target.name},
                           whole=_ready, probe=["-e", "require('node-pty');require('@xterm/headless');require('@xterm/addon-unicode11')"],
                           failed="session shell asset build failed; native launchers remain in use")
        except BuildFailed as exc:
            if "-std=gnu++" not in exc.output:  # only a compiler that refuses it prints the option
                raise
            raise BuildFailed(f"{exc}; the C++ compiler is too old for this Node: install GCC 10 or later, "
                              "or set CXX to one", exc.output) from exc
    return target


def ensure(*, dry_run=False, enabled=None, default_enabled=False, timeout=None):
    client = _client()
    # Presence is a user choice, even if invalid or unreadable. Seed only the
    # exact absent leaf observed before preparing assets and launchers.
    policy_before = safe_fs.capture_state(client.policy_path())
    seed_default = default_enabled and policy_before.kind == "missing" and enabled is None
    selected = (True if seed_default else client.policy()[0]) if enabled is None else enabled
    if not selected:
        return {"status": "disabled", "changed": False}
    # Validate every owned surface before publishing any launcher or policy.
    planned = []
    for harness in HARNESSES:
        launcher = _bin() / harness
        native = _original(harness, launcher)
        if native:
            planned.append((launcher, _wrapper(harness, native), safe_fs.capture_state(launcher)))
    if not planned:
        raise ValueError("no native interactive CLI found")
    profile = _profile(True, dry_run=True)
    try:
        assets = prepare_assets(dry_run=dry_run, timeout=timeout)
    except RuntimeUnavailable:
        # The new-install default still stands: status says why the panel is off,
        # and the next install or update prepares it once Node is there.
        if seed_default and not dry_run:
            _write(client.policy_path(), b'{"enabled":true}\n', expected=policy_before)
        raise
    if not dry_run:
        for launcher, data, before in planned:
            if before.kind != "file" or launcher.read_bytes() != data:
                _write(launcher, data, 0o755, expected=before)
        profile = _profile(True)
        _record_node()
        if seed_default:
            _write(client.policy_path(), b'{"enabled":true}\n', expected=policy_before)
    return {"status": "planned" if dry_run else "enabled", "changed": profile["changed"],
            "assets": str(assets), "profile": profile, "launchers": [str(row[0]) for row in planned]}


def set_enabled(enabled, *, dry_run=False):
    client = _client()
    if enabled:
        result = ensure(dry_run=dry_run, enabled=True)
        if not dry_run:
            _enabled_policy(True)
        return result
    # Disabling the policy first makes every retained wrapper transparent even
    # if a user-edited profile prevents removal of its former PATH block.
    if not dry_run:
        _enabled_policy(False)
    profile = _profile(False, dry_run=dry_run)
    return {"status": "disabled", "changed": profile["changed"], "profile": profile}
