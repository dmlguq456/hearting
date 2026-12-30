#!/usr/bin/env python3
"""The launch receipt states the parent's next action (one model-visible contract).

Completion delivery has several runtime realizations -- an interactive Claude
parent's `asyncRewake` carrier, a native Codex per-thread queue, a
registered owner's session supervisor, the legacy Codex Stop hook, and the
disclosed `poll-fallback`. Which one applies is a *runtime* selection made from
the parent runtime (`resolve_parent_completion_delivery` in each adapter
wrapper), and the parent reading the receipt cannot change it.

So the parent does not need to carry that taxonomy in its own instructions. The
receipt answers the only question the parent actually has -- "what do I do
now?" -- with two typed values:

    parent_next=end-turn        a runtime carrier owns this attempt; yield.
    parent_next=bounded-wait    no carrier owns it; run `parent_next_command`.

`parent_next_reason` names which realization decided it (diagnostics, not a
branch the parent takes), and `parent_next_command` carries the exact command
for the `bounded-wait` case only -- an `end-turn` receipt deliberately hands the
parent no wait command, because a model-owned wait there is exactly what the
carrier contract forbids.

Fail-closed rule: an unrecognized delivery value yields `bounded-wait`, never
`end-turn`. Ending the turn on an unproven carrier loses the completion; a
bounded wait only costs time.
"""
from __future__ import annotations

import os
import re
import shlex
import sys
from pathlib import Path

NEXT_END_TURN = "end-turn"
NEXT_BOUNDED_WAIT = "bounded-wait"

NEXT_VALUES = frozenset({NEXT_END_TURN, NEXT_BOUNDED_WAIT})

# Every value the three adapter wrappers' `resolve_parent_completion_delivery`
# returns, plus the two legacy recipient kinds older rows still carry.
CARRIER_DELIVERIES = {
    "codex-native-queue": "carrier-codex-native-queue",
    "claude-parent-runtime": "carrier-claude-async-rewake",
    "codex-managed-gateway": "carrier-codex-managed-gateway",
    "codex-stop-hook": "carrier-codex-stop-hook",
    "opencode-turn": "carrier-opencode-turn",
    "parent-runtime-supervised": "carrier-session-supervisor",
}
WAIT_DELIVERIES = {
    "poll-fallback": "explicit-poll-fallback",
}

# Set by runtime code that runs `start` itself and reads the receipt: the parent
# session never sees that output, so it is no read of the parent's.
RUNTIME_READER_ENV = "AGENT_START_READ_BY_RUNTIME"

# The disclosed finite fallback (`core/DESIGN_PRINCIPLES.md`, OPERATIONS §5.10).
# Bounded on purpose: an unbounded wait is not a fallback, it is a hang.
WAIT_MAX_SECONDS = 600

def command_home(agent_home) -> str:
    """The harness root a printed command names, or "" when the root is unknown.

    A printed command outlives the process that printed it: it sits in a
    receipt, reaches a successor session, or runs hours later after a capacity
    wait. A managed release (`<data>/hearting/releases/<v>`, also when reached
    through a runtime projection such as `~/.codex/hearting`) is therefore
    printed as its `<data>/hearting/current` pointer, so the command runs the
    release installed when it runs, not the one that happened to print it. A
    session's own pin (OPERATIONS §5.9a) is its exported `AGENT_HOME` and each
    row's sealed launch home, never a printed path. Any other root -- a
    checkout, a test tree -- is printed as given.
    """
    root = str(agent_home or "").strip().rstrip("/")
    if not root:
        return ""
    releases = os.path.dirname(os.path.realpath(root))
    if os.path.basename(releases) == "releases":
        pointer = os.path.join(os.path.dirname(releases), "current")
        if os.path.isfile(os.path.join(pointer, "core", "CORE.md")):
            return pointer
    return root


def release_moved(agent_home) -> bool:
    """Whether a command printed now would run another release than `agent_home`.

    The same rule as `command_home`, asked by a long-lived helper about itself:
    once the installer's `current` pointer names another release, work that
    starts now runs there, and a helper still running older code hands its work
    over at its own safe point (`peer_obligations.follow_installed_release`,
    which makes the validated decision). Read-only and cheap enough for every
    idle pass; checkouts and other roots never move.
    """
    root = os.path.realpath(str(agent_home or "")) if agent_home else ""
    pointer = command_home(root) if root else ""
    return bool(pointer) and pointer != root and os.path.realpath(pointer) != root


def entrypoint(agent_home, relative: str) -> str:
    """Absolute path to a checked entry point, or "" when the root is unknown.

    A bare `dispatch-wait` is not on any PATH here; printing one would hand the
    parent a command that fails with command-not-found exactly when it is the
    only thing standing between the work and a lost completion.
    """
    root = command_home(agent_home)
    return f"{root}/{relative}" if root else ""


def worker_utility(agent_home, name: str, command: str = "") -> str:
    """A checked utility as a registered Claude worker's allow rules name it (`dispatch-headless.py`
    `_allowlist_rules`, on its launch release), so a command built on it is one those rules let it run; given a
    printed `<python> <root>/utilities/<name> …` command, that command on it (one string wherever it is printed)."""
    utility = shlex.join(["python3", str(Path(str(agent_home)) / "utilities" / name)])
    return f"{utility} {shlex.join(shlex.split(command)[2:])}" if command else utility


def registry_args(jobs) -> list[str]:
    """`--jobs <registry>` unless it is the stable default a bare call uses here and in a new session.

    A bare `start` reads `AGENT_DISPATCH_JOBS` first, so the registry is left
    out only when that variable is unset or names this same registry.
    """
    if not jobs:
        return []
    try:
        from dispatch_contract import stable_state_root
        named = Path(jobs).resolve()
        inherited = os.environ.get("AGENT_DISPATCH_JOBS")
        if (named == (stable_state_root(os.environ) / "jobs.log").resolve()
                and (not inherited or Path(inherited).resolve() == named)):
            return []
    except (ImportError, OSError, ValueError, RuntimeError):
        pass
    return ["--jobs", str(jobs)]


def route_reference(route_file) -> str:
    """A canonical route record (`.runtime/routes/rt-<16 hex>.json`) by its ID, any other by its path.

    `start --route <id>` finds the record again from the route's checkout, the registry or the
    session's route-chain ledger (`capability-route.resolve_route_argument`)."""
    path = Path(route_file)
    if (re.fullmatch(r"rt-[0-9a-f]{16}\.json", path.name) and path.parent.name == "routes"
            and path.parent.parent.name == ".runtime"):
        return path.stem
    return str(route_file)


def resume_command(route_file, jobs=None, *, agent_home) -> str:
    """The command that continues one sealed route; the route is its whole handle."""
    return shlex.join([sys.executable, entrypoint(agent_home, "utilities/capability-route.py"),
                       "start", "--route", route_reference(route_file), *registry_args(jobs)])


def correction_command(attempt_id, jobs=None, *, agent_home) -> str:
    """The command that answers or corrects one existing owner, by its attempt id."""
    return shlex.join([sys.executable, entrypoint(agent_home, "utilities/capability-route.py"),
                       "correct", *registry_args(jobs), "--attempt-id", str(attempt_id)])


def new_role_route(route, node_id=None, unit=None, *, agent_home) -> str:
    """The line that says how another role continues a sealed team route (OPERATIONS §5.10 corrections).

    An open route keeps its sealed roles, so another unit for its role node (`node_id`, else the first
    node declaring `unit_choices`) runs in a new route from that node on, its inputs found in this
    route's cycle. Shown only: the parent session runs it after confirming the user's approval. `unit`
    comes from a command argument, never from text; without it the slot lists the other choices. ""
    for a solo or unit route, a route without such a node, or a `unit` outside its choices."""
    from route_form import one_shot_owner
    nodes = [] if one_shot_owner(route) else route.get("nodes") or []
    at = next((i for i, n in enumerate(nodes) if (n.get("id") == node_id if node_id else n.get("unit_choices"))), None)
    choices = (nodes[at].get("unit_choices") or []) if at is not None else []
    others = [choice for choice in choices if choice != nodes[at].get("unit")]
    if not others or (unit and unit not in choices) or not all(route.get(k) for k in ("capability", "capability_mode", "cwd")):
        return ""
    slot = unit or "<" + "|".join(others) + ">"
    compose = (route.get("composed_recipe") or {}).get("compose") or {}
    alias = {key.replace(":", "-"): key for key in compose.get("graph") or () if ":" in key}
    graph = [f"{alias.get(nodes[at]['id'], nodes[at]['id'])}:{slot}"] + [
        alias.get(n["id"], n["id"]) for n in nodes[at + 1:] if n.get("parallel_group") in (None, n["id"])]
    try:
        import artifact_producer
        cycle = artifact_producer.route_cycle_for(Path(route["artifact_root"]), route)["cycle_id"]
    except Exception:  # no cycle found yet: the parent names it
        cycle = "<cycle>"
    command = shlex.join([sys.executable, entrypoint(agent_home, "utilities/capability-route.py"), "compose",
                          "--start", "--shape", "team", "--capability", route["capability"],
                          "--capability-mode", route["capability_mode"], "--graph", ",".join(graph),
                          "--parent-cycle", cycle, "--cwd", str(route["cwd"]), "--prompt-file", "<brief>"])
    return (f"{nodes[at]['id']}={nodes[at].get('unit')} is sealed and this route has no slot for another role; "
            "after this route ends, the parent session runs this once it has confirmed the user's approval "
            f"(an owner hands it up as BLOCKED; the brief quotes the approval): {command}")


def wait_command(attempt_id: str, *, agent_home=None) -> str:
    """The exact bounded wait a `bounded-wait` receipt authorizes."""
    entry = entrypoint(agent_home, "utilities/dispatch-wait.sh")
    if not entry:
        return ""
    return f"{entry} --attempt-id {attempt_id} --max {WAIT_MAX_SECONDS}"


def parent_next(
    delivery: str, attempt_id: str | None, *, agent_home=None
) -> tuple[str, str, str]:
    """Return `(next, reason, command)` for one launch receipt.

    `command` is the empty string whenever the parent must not, or cannot, run
    one -- and an empty command never converts a wait into `end-turn`.
    """
    delivery = (delivery or "").strip()
    if delivery in CARRIER_DELIVERIES:
        return NEXT_END_TURN, CARRIER_DELIVERIES[delivery], ""
    reason = WAIT_DELIVERIES.get(delivery, "delivery-unrecognized")
    if not attempt_id or attempt_id == "-":
        # Nothing to wait on by id: say so rather than print a command that
        # cannot run. The parent still does not end the turn on this branch.
        return NEXT_BOUNDED_WAIT, f"{reason}-attempt-unknown", ""
    command = wait_command(attempt_id, agent_home=agent_home)
    if not command:
        return NEXT_BOUNDED_WAIT, f"{reason}-entrypoint-unknown", ""
    return NEXT_BOUNDED_WAIT, reason, command


def _lines(triple: tuple[str, str, str]) -> list[str]:
    next_action, reason, command = triple
    return [
        f"parent_next={next_action}",
        f"parent_next_reason={reason}",
        f"parent_next_command={command or '-'}",
    ]


def receipt_lines(
    delivery: str, attempt_id: str | None, *, agent_home=None
) -> list[str]:
    """The three receipt lines, in the order every adapter prints them."""
    return _lines(parent_next(delivery, attempt_id, agent_home=agent_home))


