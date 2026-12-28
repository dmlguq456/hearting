"""Find an installed Node for Hearting's session shell and local commands."""

import os
from pathlib import Path
import shutil
import subprocess


MIN_NODE = (20, 9, 0)  # the installer's floor (tools/install/node_runtime.py)


def _below_minimum(node, *, env=None, timeout=5):
    try:
        text = subprocess.check_output([node, "--version"], timeout=timeout, text=True, env=env)
        return tuple(int(part) for part in text.strip().lstrip("v").split("-")[0].split(".")) < MIN_NODE
    except (OSError, ValueError, subprocess.SubprocessError):
        return True


def _data_home():
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")


def node_record():
    """Where the install keeps the Node the panel's assets were last built with."""
    return _data_home() / "hearting" / "session-shell" / "node"


def _recorded_node():
    """Read the recorded path when it still names a file."""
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


def find_node(probe=True, *, probe_env=None, probe_timeout=5):
    """Use the recorded Node, PATH, the managed copy, user bin, then nvm.

    Asset preparation, status and window launch use the same Node for the panel
    ABI. With ``probe=False``, the recorded and fallback nodes are used without
    a version check. If a managed copy exists, PATH's Node is still checked so
    an older one does not take precedence. A PATH Node below the floor remains
    the last resort.
    """
    def usable(node):
        return bool(node) and os.access(node, os.X_OK) and not (
            probe and _below_minimum(node, env=probe_env, timeout=probe_timeout))

    recorded = _recorded_node()
    if usable(recorded):
        return recorded
    on_path = shutil.which("node")
    if on_path and not ((probe or _managed_node().is_file())
                        and _below_minimum(on_path, env=probe_env, timeout=probe_timeout)):
        return on_path
    return next((str(node) for node in _installed_nodes() if usable(node)), on_path)
