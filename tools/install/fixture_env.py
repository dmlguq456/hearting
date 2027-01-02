#!/usr/bin/env python3
"""One hermetic environment contract for every installer fixture entrypoint."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import os
from pathlib import Path
import shlex
import sys
from typing import Iterator, Mapping
from unittest import mock


_SCRUB = {
    "HOME",
    "ZDOTDIR",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_STATE_HOME",
    "XDG_CACHE_HOME",
    "XDG_RUNTIME_DIR",
    "CODEX_HOME",
    "CODEX_HOOK_TRUST_APP_SERVER_COMMAND",
    "CLAUDE_CONFIG_DIR",
    "AGENT_HOME",
    "TMPDIR",
    "TMP",
    "TEMP",
    "HARNESS_BIN_DIR",
    "HARNESS_STATE_ROOT",
    "AGENT_DISPATCH_JOBS",
    "AGENT_ARTIFACT_ROOT",
    "AGENT_NOTES_ROOT",
    "REPORT_BUNDLE_ROOT",
    "MEM_STORE",
    "MEM_RECALL_RECEIPTS",
    "HEARTING_SAFE_LOCK_ROOT",
    "HEARTING_FIXTURE_ROOT",
    # A dispatched worker points this at the real runtime home; fixtures must not inherit it.
    "HEARTING_MODEL_CONFIG_HOME",
    # Launcher-pinned config locations. build_worker_home pins the operator's
    # dispatch-defaults and compute-hosts files (and the Claude secure-storage
    # dir) so a worker whose HOME/XDG are masked still reads them; left in a
    # fixture env they override the fixture's own XDG paths and point writes
    # at the real user files (2026-12-17: DISPATCH_DEFAULTS_CONFIG, then the
    # name of that pin, clobbered ~/.config/hearting/dispatch-defaults.yaml).
    # Removing each lets its reader fall back under the fixture's XDG/HOME above.
    "DISPATCH_DEFAULTS_CONFIG",
    "HEARTING_USER_DISPATCH_DEFAULTS",
    "COMPUTE_HOSTS_CONFIG",
    "CLAUDE_SECURESTORAGE_CONFIG_DIR",
    # Harness homes and OpenCode/Codex data locations the launcher or the
    # operator environment can pin at the real homes; readers fall back to
    # the fixture-rebound HOME/XDG/CLAUDE_CONFIG_DIR/CODEX_HOME above.
    "CLAUDE_HOME",
    "OPENCODE_CONFIG_DIR",
    "OPENCODE_CONFIG",
    "OPENCODE_DB",
    "OPENCODE_AUTH",
    "OPENCODE_DATA_DIR",
    "OPENCODE_DATA_HOME",
    "OPENCODE_MODELS_PATH",
    "OPENCODE_EXPORT_FILE",
    "HEARTING_OPENCODE_MODELS_CACHE",
    "CODEX_SQLITE_HOME",
    # Marks a dispatched worker's private home; a fixture is not a worker
    # home, and inheriting the marker makes state resolution follow the
    # real worker home instead of the fixture.
    "HEARTING_WORKER_HOME",
    # Real dispatch/artifact state roots and cycle outputs the launcher
    # binds for its attempt. Fixture readers derive theirs from the
    # rebound AGENT_ARTIFACT_ROOT/AGENT_DISPATCH_JOBS, or treat absence as
    # unbound, so none of these may survive into a fixture.
    "AGENT_MODEL_GOVERNOR_ROOT",
    "AGENT_RUNTIME_DIR",
    "AGENT_RAW_DATA_DIR",
    "AGENT_ARTIFACT_CYCLE_DIR",
    "AGENT_ARTIFACT_OUTPUT_DIR",
    "AGENT_ARTIFACT_PARENT_OUTPUT_DIR",
    "AGENT_ROUTE_FILE",
    "AGENT_ROUTE_ID",
    "AGENT_ROUTE_NODE",
    "AGENT_OWNER_ROUTE_FILE",
    "AGENT_OWNER_ROUTE_ID",
    "AGENT_OWNER_ROUTE_HASH",
    "AGENT_OWNER_RUNTIME_PERMISSION_CONTEXT",
    "AGENT_DISPATCH_WORKTREE",
    "AGENT_DISPATCH_PARENT_CWD",
    "AGENT_REVIEW_OUTPUT",
    "AGENT_REVIEW_CYCLE_ID",
    "AGENT_REVIEW_PRODUCER_ID",
    "AGENT_PEER_LEDGER_ROOT",
    "AGENT_PEER_STATE_ROOT_IDENTITY",
    "AGENT_WORKFLOW_ROOT",
    "AGENT_WORKER_STATE_LEDGER",
    "AGENT_WORKER_PHASE_BRIEF",
    # Per-attempt lifecycle files the adapter launchers bind beside the
    # registry; a fixture process must never write the real attempt's
    # completion state, supervisor lease, or consume its access grant.
    "AGENT_DISPATCH_COMPLETION_STATE_FILE",
    "AGENT_DISPATCH_SUPERVISOR_LEASE_FILE",
    "AGENT_DISPATCH_EXECUTION_ACCESS_FILE",
    # Other state-file roots harness code honors over its XDG defaults.
    # Each falls back under the fixture's XDG_STATE_HOME/XDG_DATA_HOME or
    # the rebound MEM_STORE/AGENT_DISPATCH_JOBS when absent.
    "HARNESS_DATA_ROOT",
    "MEM_SYNC_DIR",
    "MEM_EMBEDDING_MODEL_DIR",
    "FLEET_USAGE_STATE_DIR",
    "FLEET_TITLE_STATE_DIR",
    "FLEET_SESSION_REGISTRY_DIR",
    "FLEET_ROUTE_CHAIN_DIR",
    "FLEET_ACTION_STATE_DIR",
    "FLEET_INTERACTION_STATE_DIR",
    "FLEET_CAPABILITY_GROUNDING_DIR",
    # Live herdr server locations: a fixture must not reach the operator's
    # pane server or read its real config through an inherited path.
    "HERDR_SOCKET_PATH",
    "HERDR_CONFIG_PATH",
    # Bytecode cache prefix the launcher pins under the real state root.
    # PYTHONDONTWRITEBYTECODE below already suppresses writes; dropping
    # the inherited pin keeps the env from naming real state at all.
    "PYTHONPYCACHEPREFIX",
    # Temp-dir aliases rebound with TMPDIR/TMP/TEMP in values below.
    "CLAUDE_CODE_TMPDIR",
    "TMUX_TMPDIR",
}
_GIT_CONFIG_KEYS = {"GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0"}


def build_environment(
    fixture_root: Path | str,
    agent_home: Path | str,
    *,
    base: Mapping[str, str] | None = None,
) -> dict[str, str]:
    if not str(fixture_root).strip() or not Path(fixture_root).expanduser().is_absolute():
        # An empty root is a failed `mktemp -d`; resolving it would make the current
        # checkout the fixture root, and the caller's `rm -rf "$TMP"` trap would
        # delete it (2026-11-12: a direct run with a missing TMPDIR did).
        raise ValueError(f"fixture root must be an absolute path, got {str(fixture_root)!r}")
    root = Path(fixture_root).expanduser().resolve()
    source = Path(agent_home).expanduser().resolve()
    env = dict(os.environ if base is None else base)
    for key in _SCRUB:
        env.pop(key, None)
    for key in tuple(env):
        if key == "GIT_CONFIG_COUNT" or key.startswith(
            ("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")
        ):
            env.pop(key, None)

    home = root / "home"
    config = home / ".config"
    data = home / ".local" / "share"
    state = home / ".local" / "state"
    cache = home / ".cache"
    runtime = root / "runtime"
    # Keep TMP equal to the caller's mktemp root.  Shell fixtures conventionally
    # retain that value in a variable named TMP, so exporting a nested path would
    # silently redirect their cleanup and assertions halfway through setup.
    temp = root
    codex_home = home / ".codex"
    values = {
        "HOME": str(home),
        "ZDOTDIR": str(home),
        "XDG_CONFIG_HOME": str(config),
        "XDG_DATA_HOME": str(data),
        "XDG_STATE_HOME": str(state),
        "XDG_CACHE_HOME": str(cache),
        "XDG_RUNTIME_DIR": str(runtime),
        "CODEX_HOME": str(codex_home),
        # A missing in-fixture executable: activation's best-effort hook trust
        # skips instead of starting the host's real Codex App Server.
        "CODEX_HOOK_TRUST_APP_SERVER_COMMAND": str(root / "no-codex-app-server"),
        "CLAUDE_CONFIG_DIR": str(home / ".claude"),
        "AGENT_HOME": str(source),
        "TMPDIR": str(temp),
        "TMP": str(temp),
        "TEMP": str(temp),
        "CLAUDE_CODE_TMPDIR": str(temp),
        "TMUX_TMPDIR": str(temp),
        "HARNESS_BIN_DIR": str(codex_home / ".harness" / "bin"),
        # A fixture activation never downloads Node from the network.
        "HARNESS_NO_NODE_INSTALL": "1",
        "HARNESS_STATE_ROOT": str(state / "hearting"),
        "AGENT_DISPATCH_JOBS": str(state / "hearting" / "dispatch" / "jobs.log"),
        "AGENT_ARTIFACT_ROOT": str(root / "artifacts"),
        "AGENT_NOTES_ROOT": str(root / "agent-notes"),
        "REPORT_BUNDLE_ROOT": str(root / "report-bundles"),
        "MEM_STORE": str(state / "agent-memory"),
        "MEM_RECALL_RECEIPTS": str(state / "agent-memory" / "recall-opportunities"),
        "HEARTING_FIXTURE_ROOT": str(root),
        # A private HOME intentionally cannot borrow the operator's global Git
        # safe.directory list.  Trust only the explicit read-only source root
        # selected for this fixture, including NAS/worktree ownership setups.
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "safe.directory",
        "GIT_CONFIG_VALUE_0": str(source),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    env.update(values)
    return env


def python_folder(root: Path | str) -> Path:
    """A folder under `root` with `python3`, the Python that runs the tests, and nothing else.

    For a child that gets a PATH of its own: `/usr/bin:/bin` alone can hold a Python older
    than Hearting needs (Ubuntu 20.04: 3.8), and the folder of `sys.executable` can hold real
    programs beside it (`~/.local/bin/codex`).
    """
    folder = Path(root) / "test-python"
    folder.mkdir(exist_ok=True)
    (folder / "python3").symlink_to(sys.executable)
    return folder


def prepare_environment(env: Mapping[str, str]) -> None:
    for key in (
        "HOME",
        "XDG_RUNTIME_DIR",
        "TMPDIR",
    ):
        path = Path(env[key])
        path.mkdir(parents=True, exist_ok=True)
    Path(env["XDG_RUNTIME_DIR"]).chmod(0o700)


def shell_exports(env: Mapping[str, str]) -> str:
    keys = sorted(_SCRUB | _GIT_CONFIG_KEYS | {"PYTHONDONTWRITEBYTECODE", "HARNESS_NO_NODE_INSTALL"})
    # A scrubbed key the fixture does not set must also leave the calling shell.
    return "\n".join(
        f"export {key}={shlex.quote(env[key])}" if key in env else f"unset {key}"
        for key in keys
    )


@contextmanager
def patched_environment(
    fixture_root: Path | str,
    agent_home: Path | str,
    *,
    base: Mapping[str, str] | None = None,
) -> Iterator[dict[str, str]]:
    env = build_environment(fixture_root, agent_home, base=base)
    prepare_environment(env)
    with mock.patch.dict(os.environ, env, clear=True):
        yield env


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("shell", "json"))
    parser.add_argument("fixture_root")
    parser.add_argument("agent_home")
    args = parser.parse_args(argv)
    try:
        env = build_environment(args.fixture_root, args.agent_home)
    except ValueError as exc:
        print(f"fixture_env: {exc}; nothing was exported", file=__import__("sys").stderr)
        return 2
    prepare_environment(env)
    if args.command == "shell":
        print(shell_exports(env))
    else:
        import json

        print(json.dumps(env, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
