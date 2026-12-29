#!/usr/bin/env python3
"""Which harness state a dispatched launch writes, decided once for every harness.

Besides its own scope, a registered attempt writes harness state: progress
files, the spec-read marker, an owner's route-chain ledger, and -- when it
closes its own registry row -- the dispatch state root. A committing
linked-worktree run also writes Git metadata (`commit_policy`). None of it lives
in the release tree (`agent_home`), which is read-only and replaced on install
while a route may still be running.

Whether a launch needs each of these is a rule about the launch, not about a
harness. It lived in the Codex wrapper because Codex is the adapter whose OS
sandbox must open these directories (audit §4 #8, A7). An adapter whose
declared access enforcement confines writes (`harness_capabilities` `access`)
projects the answer into its sandbox; one that does not confine a worker's
shell writes has nothing to open.
"""
from __future__ import annotations

import os
from pathlib import Path
import sys

from dispatch_contract import dispatch_state_root, state_root


def spec_grounding_dir(args, environ=None) -> Path:
    """The release-independent spec-read marker directory shared by every adapter."""
    return state_root(os.environ if environ is None else environ) / "spec-grounding"


def spec_read_marker_required(args) -> bool:
    """The portable worker kernel requires a witnessed governing-PRD read before
    spec-backed output, including workers without a route binding. Registration
    carries that obligation; a review persona or network grant does not."""
    return bool(
        getattr(args, "route_id", None)
        or getattr(args, "nested_headless_network", False)
        or (
            getattr(args, "execution_surface", None) == "registered-headless"
            and getattr(args, "registered_worker", 0) == 1
        )
    )


def route_bound_worker_writable_dirs(args) -> tuple[Path, ...]:
    """The route-chain ledger, for an owner that dispatches children from inside
    its own sandbox. A plain route-bound worker needs none: its spec-read marker
    and registry row have their own rules above and below."""
    if not getattr(args, "nested_headless_network", False):
        return ()
    # Owners that publish continuations append their parent session's route
    # chain. Use the ledger's own path resolver, including overrides.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
    from fleet.route_chain import state_root
    return (Path(state_root()).resolve(),)


def nested_opencode_store_writable_dirs(args, environ=None) -> tuple[Path, ...]:
    """Open only OpenCode's native V2 store to a child-spawning Codex owner."""
    eligible = getattr(
        args, "nested_headless_network_eligible",
        getattr(args, "nested_headless_network", False),
    )
    if not eligible or getattr(args, "worker_type", None) != "owner":
        return ()
    import os
    env = os.environ if environ is None else environ
    home = Path(env.get("HOME") or Path.home())
    roots = (
        Path(env.get("XDG_DATA_HOME") or home / ".local/share") / "opencode",
        Path(env.get("XDG_STATE_HOME") or home / ".local/state") / "opencode",
        Path(env.get("XDG_CACHE_HOME") or home / ".cache") / "opencode",
    )
    config = (Path(env.get("XDG_CONFIG_HOME") or home / ".config") / "opencode")
    config_paths = [config]
    for name in ("OPENCODE_CONFIG_DIR", "OPENCODE_CONFIG"):
        if env.get(name):
            config_paths.append(Path(env[name]))
    protected = []
    for path in config_paths:
        selected = path.parent.expanduser().resolve(strict=False) / path.name
        protected.extend((selected, selected.resolve(strict=False)))
    native_home = home.expanduser().resolve(strict=False)
    result = []
    for path in roots:
        # Resolve the selected XDG base, but keep the final app directory as
        # a path component. Resolving it would follow an `opencode` symlink
        # into a broader target such as ~/.config or another user directory.
        base = path.parent.expanduser().resolve(strict=False)
        candidate = base / path.name
        overlaps_config = any(candidate.is_relative_to(path) or path.is_relative_to(candidate)
                              for path in protected)
        if (not candidate.is_symlink() and not overlaps_config
                and not native_home.is_relative_to(candidate)):
            result.append(candidate)
    return tuple(result)


def progress_writable_dirs(args) -> tuple[Path, ...]:
    """The two dispatch-state subdirectories an attempt writes progress into.

    Only `heartbeats/` and `watchdog/`, not the state root: recording progress
    does not need the registry, logs, or supervisor state.
    """
    if not getattr(args, "jobs_path", None):
        return ()
    root = dispatch_state_root(args.jobs_path)
    return (root / "heartbeats", root / "watchdog")


def registry_writable_launch(args) -> bool:
    """Whether the launch needs the whole dispatch state root (registry,
    `jobs.log`, `completion/<route_id>`): any route-bound attempt that closes
    its own row, at any depth, or an owner that registers its children."""
    return bool(
        getattr(args, "nested_headless_network", False)
        or (getattr(args, "route_id", None) and getattr(args, "command_attempt_id", None))
    )
