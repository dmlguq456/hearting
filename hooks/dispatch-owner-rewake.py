#!/usr/bin/env python3
"""Wake an interactive Claude parent once when its exact headless owner finishes."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
import fcntl
import gc
import json
import os
from pathlib import Path
import re
import select
import shlex
import signal
import stat
import subprocess
import sys
import time
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "utilities"))
from dispatch_contract import (  # noqa: E402
    DispatchContractError,
    _runtime_ancestry_proc_stat as _proc_stat,
    process_namespace_identity,
    process_observation,
    resolve_agent_home as _resolve_agent_home,
    runtime_ancestry_binding,
)
from dispatch_completion_join import (  # noqa: E402
    CurrentDeliveryState,
    JoinContractError,
    RECORD_WAIT_BACKOFF_CAP_SECONDS,
    current_attempt_row,
    current_children,
    current_delivery_state,
    blocked_owner_followup,
    completion_harvest_command,
    unit_leg_report_line,
    delivery_classification,
    delivery_required_action,
    ensure_completion_record,
    unstarted_replacement,
)
import dispatch_pending_delivery as pending_delivery  # noqa: E402
import dispatch_registry_cache  # noqa: E402
from dispatch_receipt_identity import TERMINAL_CLASSIFICATIONS  # noqa: E402
import peer_obligations  # noqa: E402
import shared_readiness  # noqa: E402
from frame_interview import PENDING_ANSWER_RULE  # noqa: E402
import dispatch_seat_handover as seat_handover  # noqa: E402
from parent_next_directive import entrypoint, resume_command, wait_command  # noqa: E402
from peer_read_context import PeerReadContext  # noqa: E402
from dispatch_session_sweep import (  # noqa: E402
    HUMAN_GATE_PREFIX,
    _bounded_receipt_text,
    is_human_gate_record,
)
# The record this carrier claims is created by the close's first call or, when
# that did not make it (the owner closed itself while its process was still
# draining), by this carrier through `ensure_completion_record`, the one shared
# creator whose settlement and admission checks keep an unapproved result from
# becoming a record.


ATTEMPT = re.compile(r"att-[A-Za-z0-9._-]{1,240}\Z")
DEFAULT_INTERVAL_SECONDS = 5  # one readiness probe costs ~0.1s; 20s dominated the wake tail (2026-08-27)
DEFAULT_MAX_SECONDS = 21_600
# A wait for the network ends this much before the window does: the settings.json `timeout` of this
# hook is the same 21600 s, and the failure still has to be handed over before the hook is ended.
NETWORK_HANDOVER_SECONDS = 120
NETWORK_LOOK_SECONDS = 30   # each look reads the registry again, and one outage ends many workers at once
DEFAULT_ARM_WINDOW_SECONDS = 600
MAXIMUM_CLOCK_SKEW_SECONDS = 60
# Depth-1 workers that may wake the interactive parent through this hook.
DEPTH1_WORKER_TYPES = frozenset({"owner", "frame", "review"})
# A `support` worker wakes it only as the one leg of a unit route (a lookup, `general/explore`): its row names
# the route and node. A route-free support row (a tidy worker) never does. A `stage` unit (`analysis/analyze`)
# is at depth 1 only as that same leg.
ROUTE_BOUND_DEPTH1_WORKER_TYPES = frozenset({"support", "stage"})
REGISTRY_DEPTH1_START = {
    "dispatch_depth": "1",
    "parent_completion_delivery": "claude-parent-runtime",
    "launch_claimed": "1",
    "launch_started": "1",
}
SUCCESS_NOTIFICATION = "\x1b]9;Hearting dispatch completed\x07"
CLAIM_LEASE_SECONDS = 30.0
HOLD_MAX_SECONDS = 60.0  # longest wait between checks while a sibling batch is incomplete


def _row_is_depth1_waited(metadata: dict) -> bool:
    """A registry row's worker type may wake the parent: a depth-1 type, or a support leg of a route."""
    worker_type = metadata.get("worker_type")
    return _worker_type_is_depth1(worker_type) or (
        worker_type in ROUTE_BOUND_DEPTH1_WORKER_TYPES
        and bool(metadata.get("route_id")) and bool(metadata.get("route_node")))


def _worker_type_is_depth1(candidate: object) -> bool:
    """True when `candidate` names an allowed depth-1 waited worker type.

    `candidate` is either a single string (the registry row's scalar
    `metadata.get("worker_type")`) or an iterable of strings (the stdout
    fast path's `fields.get("worker_type", [])`, which can repeat if a
    filtered command echoed the same key twice) -- both shapes are answered
    by this one function so a future widening of `DEPTH1_WORKER_TYPES` only
    has to change one place. The bug this guards against: turning
    `DEPTH1_WORKER_TYPES` into a collection but leaving a caller compare a
    scalar to it with `==` would silently never match anything -- every
    caller here goes through membership (`in`/`isdisjoint`), never equality
    against the set itself.
    """
    if isinstance(candidate, str):
        return candidate in DEPTH1_WORKER_TYPES
    return not DEPTH1_WORKER_TYPES.isdisjoint(candidate or ())


@dataclass(frozen=True)
class Launch:
    attempt_id: str
    jobs: Path
    session_id: str
    armed: str = "stdout"


def _stdout(response: object) -> str:
    if not isinstance(response, dict):
        return ""
    value = response.get("stdout")
    return value if isinstance(value, str) else ""


def _fields(output: str) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    for line in output.splitlines():
        key, separator, value = line.partition("=")
        if not separator or not re.fullmatch(r"[a-z][a-z0-9_.-]*", key):
            continue
        result.setdefault(key, []).append(value)
    return result


def _single(fields: dict[str, list[str]], key: str) -> str | None:
    values = fields.get(key, [])
    return values[0] if len(values) == 1 else None


def _payload_session(payload: dict[str, Any]) -> str | None:
    value = payload.get("session_id")
    return value if isinstance(value, str) and value else None


def _validated_jobs(raw: str | None) -> Path | None:
    """Apply the one registry-path security boundary to every arming route."""

    if not raw:
        return None
    jobs = Path(raw)
    if not jobs.is_absolute() or jobs.is_symlink() or not jobs.is_file():
        return None
    return jobs


# ---------------------------------------------------------------------------
# Attempt identity (2026-09-09). This hook never reads the Bash command text.
# Six consecutive reviews of the previous cycle (codex R3/R5/R6/R7, Fable,
# OpenCode) each found a new hole in the shell parsing that decided which
# owner a command had started -- `echo … --start`, repeated flags, `arg;`
# without whitespace, `2>&1`, `$( )`, `time`/`nohup`/`bash -c` prefixes.
# Parsing shell is re-implementing shell. What the launch actually did is
# on disk: the wrapper appends a claimed-and-started depth-1 owner row bound
# to this session (`parent_sid`) before `dispatch-owner --start` returns, and
# the start receipt names the same `attempt_id`. The hook identifies the
# owner from those two, and an *arm ledger* -- one file per attempt under
# the registry's state root -- makes arming exactly-once: a second hook
# process (a later Bash call, a parallel tool call, a foreign command that
# merely mentions the utility) finds the claim held and arms nothing.
# ---------------------------------------------------------------------------

ARM_DIRECTORY = "rewake-arms"
ARM_LIMIT = 8  # Bounds rapid re-arms; the next real prompt retains sweep recovery.
ARM_SCHEMA = 1
ARM_STATES = frozenset({"waiting", "gate-wake-sent", "lapsed", "ended"})


@dataclass(frozen=True)
class ArmClaim:
    """The arm-ledger record this hook process holds for one attempt."""

    path: Path
    attempt_id: str
    session_id: str
    arms: int
    holder: tuple[str, str, str]
    predecessors: tuple[ArmClaim, ...] = ()
    rearmed: bool = False


@dataclass(frozen=True)
class ArmRefusal:
    """Why `claim_arm` did not take the claim. `watched` reasons mean the
    attempt's wake is already someone's job (a live holder, or a gate wake
    spent on a record that is still open); every other reason means nothing
    is watching -- the caller says so (review R1 M2)."""

    reason: str

    WATCHED = frozenset({"held-live", "gate-open", "ended"})

    @property
    def watched(self) -> bool:
        return self.reason in self.WATCHED


ARM_RETENTION_ENDED_SECONDS = 7 * 86_400
ARM_RETENTION_ANY_SECONDS = 30 * 86_400
ARM_PRUNE_SCAN_LIMIT = 256
ARM_PRUNE_CURSOR = ".prune-cursor"


def _bash_call(payload: object) -> tuple[dict[str, Any], str] | None:
    """`(payload, session_id)` for a PostToolUse Bash call of a real session."""

    if not isinstance(payload, dict):
        return None
    if payload.get("hook_event_name") != "PostToolUse" or payload.get("tool_name") != "Bash":
        return None
    if not isinstance(payload.get("tool_input"), dict):
        return None
    session = _payload_session(payload)
    if session is None:
        return None
    return payload, session


def parse_launch(payload: object) -> Launch | None:
    """The receipt fast path: a successful depth-1 owner-or-frame start whose
    stdout names the attempt, the registry, and this session as the parent."""

    gate = _bash_call(payload)
    if gate is None:
        return None
    payload, payload_session = gate
    fields = _fields(_stdout(payload.get("tool_response")))
    required_memberships = {
        "check": "ok",
        "status": "start",
        "dispatch_depth": "1",
        "parent_completion_delivery": "claude-parent-runtime",
        "registered": "1",
        "started": "1",
    }
    if any(expected not in fields.get(key, []) for key, expected in required_memberships.items()):
        return None
    # Deliberately not `_row_is_depth1_waited`: a support leg counts only with its route and node, which the start
    # output does not name, so the registry sweep (`_session_owner_rows`) arms it; this shortcut only saves latency.
    if not _worker_type_is_depth1(fields.get("worker_type", [])):
        return None
    attempt_id = _single(fields, "attempt_id")
    parent_session = _single(fields, "parent_session_id")
    if parent_session != payload_session or attempt_id is None or ATTEMPT.fullmatch(attempt_id) is None:
        return None
    if _single(fields, "job_registry") is None:
        return None
    jobs = _resolved_jobs(payload)  # the receipt may name the trusted registry, never replace it
    if jobs is None:
        return None
    return Launch(attempt_id=attempt_id, jobs=jobs, session_id=payload_session, armed="stdout")


def receipt_row_age(launch: Launch) -> float | None:
    """The registry's own proof for a receipt-named attempt: its age when the
    row exists, is bound to this session, and carries the owner-start stamps
    (`open`, or `done` for an owner that finished before the hook ran); None
    otherwise. Review R1 B1: without this, any Bash output shaped like a
    start receipt could arm a foreign, depth-2, unstarted, or invented
    attempt -- the command-surface check that used to stand in front of the
    receipt is gone, so the row has to."""

    for attempt_id, age in _session_owner_rows(
        launch.jobs, launch.session_id, statuses=RECEIPT_ROW_STATUSES
    ):
        if attempt_id == launch.attempt_id:
            return age
    return None


def _registry_metadata(pipe: str) -> dict[str, str]:
    """Tolerantly read the six-column registry pipe in comma or space dual form."""

    def pairs(parts: list[str]) -> dict[str, str]:
        result: dict[str, str] = {}
        for part in parts:
            key, separator, value = part.strip().partition("=")
            if separator and key:
                result[key] = value
        return result

    comma = pairs(pipe.split(","))
    return comma if "attempt_id" in comma else pairs(pipe.replace(",", " ").split())


def _row_age(stamp: str, now: float) -> float | None:
    try:
        moment = datetime.fromisoformat(stamp.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return now - moment.timestamp()


def _canonical_jobs() -> str | None:
    """The installed harness's own registry — the path every wrapper writes by default.

    The hook's own environment may carry no `AGENT_DISPATCH_JOBS` and a filtered
    stdout names no `job_registry`; both left a real, session-bound owner row
    unarmed (observed 2026-08-26, two owner attempts in a row). The canonical root
    is deterministic from the agent home, so it is the last resort before giving
    up — the row match itself stays exact."""
    try:
        from dispatch_contract import resolve_dispatch_state_root  # noqa: WPS433

        return str(resolve_dispatch_state_root(_resolve_agent_home(), None) / "jobs.log")
    except Exception:  # noqa: BLE001 — absence beats misattribution
        return None


def _trusted_jobs() -> Path | None:
    """The one registry this session trusts: the inherited `AGENT_DISPATCH_JOBS`
    (immutable for the session, OPERATIONS §5.10) when the variable is set --
    an unusable value (symlink, missing, not a regular file) trusts nothing,
    never the canonical registry in its place (review R3 B1) -- and the
    installed harness's canonical registry only when the variable is absent.
    Nothing a Bash call prints can replace it."""

    inherited = os.environ.get("AGENT_DISPATCH_JOBS")
    if inherited is not None:
        return _validated_jobs(inherited)
    return _validated_jobs(_canonical_jobs())


def _resolved_jobs(payload: dict[str, Any]) -> Path | None:
    """The registry this call is bound to: the trusted registry, and only it.

    A receipt's `job_registry` is accepted when it names that same file
    (review R2 B1: a receipt that pointed at any writable regular file made
    that file's self-described rows the identity proof, so receipt and row
    were one attacker-controlled input); a receipt naming another file binds
    nothing. A `--jobs` literal in the command is deliberately not read."""

    trusted = _trusted_jobs()
    raw = _single(_fields(_stdout(payload.get("tool_response"))), "job_registry")
    if raw is not None:
        named = _validated_jobs(raw)
        if named is None or trusted is None or named.resolve(strict=False) != trusted.resolve(strict=False):
            return None
    return trusted


ARM_ROW_STATUSES = frozenset({"open"})
RECEIPT_ROW_STATUSES = frozenset({"open", "done"})


def _read_registry_lines(jobs: Path) -> list[str] | None:
    """Read the trusted registry without following a symlink placed at its
    path after validation (top review N1): the descriptor is opened with
    O_NOFOLLOW and must be a regular file, so a swapped-in link is refused
    at read time rather than followed."""

    try:
        fd = os.open(jobs, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0))
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as handle:
            fd = -1
            return handle.read().splitlines()
    except OSError:
        return None
    finally:
        if fd >= 0:
            os.close(fd)


def _session_owner_rows(
    jobs: Path, session: str, *, statuses: frozenset[str] = ARM_ROW_STATUSES
) -> list[tuple[str, float]]:
    """`_session_owner_states` without the status column."""

    return [(attempt_id, age) for attempt_id, age, _status
            in _session_owner_states_in_child(jobs, session, statuses)]


def _session_owner_states(
    jobs: Path, session: str, statuses: frozenset[str]
) -> list[tuple[str, float, str]]:
    """Every claimed-and-started depth-1 owner/frame/review row bound to `session`
    whose latest status is in `statuses`, as ``(attempt_id, age_seconds, status)``,
    oldest first. Empty on any refusal. This is the one identity check both
    arming paths share (review R1 B1): a receipt on stdout only *names* a
    candidate; the row proves it -- exists, `parent_sid` is this session,
    every `REGISTRY_DEPTH1_START` key matches, and `worker_type` is a member
    of `DEPTH1_WORKER_TYPES` (checked by `_worker_type_is_depth1`, not folded
    into the equality dict -- see its module-level comment). A receipt may
    name a row that already ran to `done` (a short owner finishing before the
    hook ran). The registry path takes a *new* claim only on an open row; a
    row that ran to `done` while this session already held its claim is still
    re-armable, because the wake it owes was never delivered (top review M1)."""

    lines = _read_registry_lines(jobs)
    if lines is None:
        return []
    latest: dict[str, tuple[str, str, dict[str, str]]] = {}
    for line in lines:
        columns = line.split("\t")
        if len(columns) != 6:
            continue
        metadata = _registry_metadata(columns[5])
        attempt_id = metadata.get("attempt_id", "")
        if ATTEMPT.fullmatch(attempt_id) is None:
            continue
        latest[attempt_id] = (columns[0], columns[1], metadata)
    now = time.time()
    # One read context for the whole scan, and the row's own fields before
    # the lineage: `owns` otherwise re-read every handover snapshot and seat
    # ledger per row, ~20ms each, so a 1,994-row registry cost every Bash
    # call ~40s of CPU (2026-10-28). The scan is read-only, so it also resolves
    # every row against one observation of the lineage directory, as the sweep
    # does: without the pin each `owns` listed and stat'ed every session ledger
    # again, ~1,600 rows x ~660 ledgers = ~8s of CPU per Bash call (2026-11-03).
    # Ownership reads relation rows only, so the scan uses the runner-published
    # compact rows for unchanged ledgers, as the sweep's discovery does, instead
    # of reading every handover snapshot and ledger on each Bash call and Stop.
    read_context = PeerReadContext(compact_lineage=True)
    rows: list[tuple[str, float, str]] = []
    with read_context.pinned_lineage():
        for attempt_id, (stamp, status, metadata) in latest.items():
            if status not in statuses:
                continue
            if any(metadata.get(key) != value for key, value in REGISTRY_DEPTH1_START.items()):
                continue
            if not _row_is_depth1_waited(metadata):
                continue
            # Unknown (an unreadable lineage) is not this session's row yet: the next call looks again.
            if seat_handover.owns(metadata, session, jobs, read_context=read_context) is not True:
                continue
            age = _row_age(stamp, now)
            if age is None or age < -MAXIMUM_CLOCK_SKEW_SECONDS:
                continue
            rows.append((attempt_id, age, status))
    rows.sort(key=lambda row: -row[1])
    return rows


def _session_owner_states_in_child(
    jobs: Path, session: str, statuses: frozenset[str]
) -> list[tuple[str, float, str]]:
    """`_session_owner_states`, run by a forked child that hands back only its rows.

    The scan unfolds the whole registry (text, lines, a dict per attempt), and
    the freed heap stayed with a process that then waits for hours: ~350MB per
    awaited attempt on a 54MB registry (2026-12-22). The child takes that memory
    with it. Anything but a complete answer -- no pipe, no fork, a child that
    raised, died, or is still silent after `HOLD_MAX_SECONDS` -- is scanned here
    instead, so the caller gets the same rows or the same error either way."""

    try:
        reader, writer = os.pipe()
    except OSError:
        return _session_owner_states(jobs, session, statuses)
    try:
        child = os.fork()
    except OSError:
        os.close(reader)
        os.close(writer)
        return _session_owner_states(jobs, session, statuses)
    if child == 0:
        try:
            os.close(reader)
            with os.fdopen(writer, "w", encoding="utf-8") as answer:
                json.dump(_session_owner_states(jobs, session, statuses), answer)
        finally:
            os._exit(0)  # an incomplete answer does not parse; no traceback, no inherited exit handler
    os.close(writer)
    answered = False
    try:
        deadline = time.monotonic() + HOLD_MAX_SECONDS
        parts: list[bytes] = []
        while select.select([reader], [], [], max(0.0, deadline - time.monotonic()))[0]:
            part = os.read(reader, 65_536)
            if not part:
                answered = True
                break
            parts.append(part)
        rows = [(attempt_id, age, status) for attempt_id, age, status in json.loads(b"".join(parts))]
    except (OSError, ValueError):
        rows = None
    finally:
        os.close(reader)
        try:
            if not answered:
                os.kill(child, signal.SIGKILL)
            os.waitpid(child, 0)
        except OSError:
            pass  # already reaped
    return _session_owner_states(jobs, session, statuses) if rows is None else rows


def _arm_window() -> int:
    return _bounded_number(
        "AGENT_CLAUDE_REWAKE_ARM_WINDOW_SECONDS", DEFAULT_ARM_WINDOW_SECONDS, 30, 86_400
    )


def registry_launch(payload: object) -> tuple[Launch, ArmClaim] | ArmRefusal | None:
    """Arm from the wrapper-written registry: the first open depth-1 owner row
    bound to this session whose arm claim this hook process can take.

    A wave of same-session owner starts is legitimate: each Bash call's hook
    takes one unclaimed row (oldest first), so five starts in five calls arm
    five waiters, and a start whose stdout was filtered away is armed by its
    own call or the next one. A row older than the arm window is a first-time
    refusal (the next-prompt sweep owns stale completions); a row whose claim
    lapsed -- its holder died with the session, or its gate wake was spent and
    the gate has since closed -- is re-armed regardless of age. A turn end
    (`Stop`) or a session start (`SessionStart`, e.g. a resumed conversation)
    is a boundary: `boundary_launch` watches every such row at once."""

    if _boundary_session(payload) is not None:
        return boundary_launch(payload)
    gate = _bash_call(payload)
    if gate is None:
        return None
    payload, session = gate
    if os.environ.get("AGENT_DISPATCH_CHILD") == "1":
        # A registered worker session never holds a depth-1 claude-parent-runtime
        # row: that carrier is chosen only outside a child
        # (dispatch_parent_completion._direct_registered_parent). The scan below
        # would read the whole registry on every call to find nothing.
        return None
    jobs = _resolved_jobs(payload)
    if jobs is None:
        return None
    window = _arm_window()
    named = _single(_fields(_stdout(payload.get("tool_response"))), "attempt_id")
    refusal: ArmRefusal | None = None
    rows = _session_owner_states_in_child(jobs, session, RECEIPT_ROW_STATUSES)
    open_rows = {attempt_id for attempt_id, _age, status in rows if status in ARM_ROW_STATUSES}
    # A row that already ran to `done` is never a *new* claim (its completion
    # is the sweep's), but one whose claim this session already holds -- a
    # spent gate wake, a dead holder, a lapse -- is still owed its wake and
    # may have finished between the release and this call (top review M1).
    for attempt_id, age, _status in rows:
        fresh = attempt_id in open_rows and age <= window
        path = arm_path(jobs, attempt_id)
        if attempt_id not in open_rows and not path.exists():
            continue
        # A settled record refuses without the ledger lock or any lineage read: under the
        # lock every one of a long session's ended arms re-read the registry row and
        # re-observed the lineage, ~40ms each, so one Bash call held the shared lock
        # ~700 times for ~23s of CPU and the session's hooks queued behind it (2026-11-17).
        claim = _settled_arm(path) or claim_arm(jobs, attempt_id, session, fresh=fresh)
        if isinstance(claim, ArmRefusal):
            # Keep the receipt-named attempt's reason above any other's
            # (review R2 M2): the notice must say why *that* start did not arm.
            if refusal is None or attempt_id == named:
                refusal = claim
            continue
        armed = "registry-rearm" if claim.rearmed else "registry"
        return Launch(attempt_id=attempt_id, jobs=jobs, session_id=session, armed=armed), claim
    return refusal


# A turn end, and a session start (a resumed or cleared conversation in a new
# Claude process, whose earlier hook processes died with the old one).
BOUNDARY_EVENTS = frozenset({"Stop", "SessionStart"})


def _boundary_session(payload: object) -> str | None:
    if not isinstance(payload, dict) or payload.get("hook_event_name") not in BOUNDARY_EVENTS:
        return None
    return _payload_session(payload)


def boundary_launch(payload: object) -> tuple[Launch, ArmClaim] | ArmRefusal | None:
    """At a turn end or session start, watch every attempt of this session that
    no live hook process watches, and wake for whichever is due first.

    The candidates are the rows `registry_launch` could arm from a Bash call
    (a fresh open row with no arm yet, or a row whose arm lapsed or lost its
    holder), so a launch registered after its own tool call returned is armed
    at the turn end, and a conversation reopened in a new Claude process --
    which took its earlier waiters down with the old process -- is watched
    again before anyone types. One hook process holds them all because Claude
    wakes a resting session once per hook exit; the woken turn re-arms the
    rest (`_first_due`)."""

    session = _boundary_session(payload)
    if session is None or os.environ.get("AGENT_DISPATCH_CHILD") == "1":
        return None
    jobs = _resolved_jobs(payload)
    if jobs is None:
        return None
    window = _arm_window()
    claims: list[tuple[Launch, ArmClaim]] = []
    refusal: ArmRefusal | None = None
    for attempt_id, age, status in _session_owner_states_in_child(jobs, session, RECEIPT_ROW_STATUSES):
        fresh = status in ARM_ROW_STATUSES and age <= window
        path = arm_path(jobs, attempt_id)
        if not fresh and not path.exists():
            continue
        claim = _settled_arm(path) or claim_arm(jobs, attempt_id, session, fresh=fresh)  # see `registry_launch`
        if isinstance(claim, ArmRefusal):
            refusal = refusal or claim
            continue
        armed = "registry-rearm" if claim.rearmed else "registry"
        claims.append((Launch(attempt_id=attempt_id, jobs=jobs, session_id=session, armed=armed),
                       claim))
    if not claims:
        return refusal
    if len(claims) == 1:
        return claims[0]
    return _first_due(claims) or refusal


_TERMINAL_WAIT_STATUSES = frozenset({"", "open", "running"})


def _completion_due(launch: Launch) -> str:
    """For a finished row held by `_first_due`, what its wait does with it:
    `due` when this wait's carrier could claim the completion now, `ended` when
    the completion was carried elsewhere, `lapsed` when it is still open but not
    this carrier's to carry, `left` when its record is the retained duty's to make
    (`_ask_for_record`), `wait` while it may still become due.

    Only a delivery-owing completion is claim-gated (`_delivery_owing_row`);
    any other end notice goes out as before. The owed record is judged the way
    the carrier's claim would take it, without claiming: `pending`, or an
    expired lease the batch claim reclaims, and not held for its siblings. A
    closed record was delivered by another carrier (the woken turn's sweep, a
    sibling's batch claim). A singleton lease another carrier let expire is
    never re-sent by this carrier (`_carrier_one_claim`); its arm is released
    for the courier that owns it. A missing record is asked for here, because
    nobody else makes it while this hook holds the arm. A live lease or a batch
    hold may still become due."""

    owing = _delivery_owing_row(launch)
    if owing is None:
        return "due"
    delivery_id, recipient_key = owing.get("delivery_id", ""), owing.get("parent_sid", "")
    if not delivery_id or not recipient_key:
        return "ended"
    root = launch.jobs.resolve(strict=False).parent
    try:
        record = pending_delivery.read(root, recipient_key, delivery_id)
        if record is None:
            made, left = _ask_for_record(launch)
            if made.path is None:
                return "left" if left else "wait" if made.wait else "ended"
            record = pending_delivery.read(root, recipient_key, delivery_id)
    except pending_delivery.PendingDeliveryError:
        return "wait"
    if record is None:
        return "wait"
    state = record.get("state")
    if state not in pending_delivery.OPEN_STATES:
        # A replaced execution's wait goes on with its successor (`follow_replacement`).
        return ("due" if record.get("expiry_reason") == pending_delivery.REPLACEMENT_LAUNCHED
                else "ended")
    if state != "pending" and pending_delivery.claim_is_live(record):
        return "wait"
    try:
        from dispatch_notice_state import resolve_delivery_batch
        batch = resolve_delivery_batch(launch.jobs, record, recipient_key=recipient_key,
                                       delivery_root=root)
    except Exception:
        batch = None
    if batch and batch.get("held"):
        return "wait"
    if state != "pending" and not (batch and len(batch.get("delivery_ids") or ()) > 1):
        return "lapsed"
    return "due"


def _first_due(claims: list[tuple[Launch, ArmClaim]]) -> tuple[Launch, ArmClaim] | None:
    """Hold several arms and return the first whose row ended with a completion
    this wait can still carry (`_completion_due`), or whose owner's gate waits
    for a carrier. A finished row with nothing left for this wait is settled and
    dropped, and the wait goes on for the rest (a row left to its retained duty
    only after the gate scan, so its open notice is announced first); every other
    arm not returned is left `lapsed` for the woken turn's next Bash call or Stop
    to re-arm, even while this process still lives."""

    interval = _bounded_number("AGENT_CLAUDE_REWAKE_INTERVAL_SECONDS", DEFAULT_INTERVAL_SECONDS, 1, 300)
    maximum = _bounded_number("AGENT_CLAUDE_REWAKE_MAX_SECONDS", DEFAULT_MAX_SECONDS, interval, 86_400)
    deadline = time.monotonic() + maximum
    for launch, claim in claims:
        _retain_completion(launch, claim)
    pending = list(claims)
    released: list[ArmClaim] = []
    gate_scans: dict[str, tuple[float, int]] = {}
    chosen = None
    while chosen is None:
        pending = [(launch, claim) for launch, claim in pending if _holds_arm(claim)]
        if not pending:
            break
        left: list[ArmClaim] = []
        for launch, claim in pending:
            if _owner_status(launch) in _TERMINAL_WAIT_STATUSES:
                continue
            due = _completion_due(launch)
            if due == "due":
                chosen = (launch, claim)
                break
            if due == "left":
                left.append(claim)
            elif due != "wait" and settle_arm(claim, due):
                released.append(claim)
        pending = [(launch, claim) for launch, claim in pending if claim not in released]
        if chosen is None and pending:
            gated = _gate_due_attempt([launch for launch, _claim in pending], gate_scans)
            chosen = next(((launch, claim) for launch, claim in pending
                           if launch.attempt_id == gated), None)
        if chosen is None:
            released.extend(claim for claim in left if settle_arm(claim, "ended"))
            pending = [(launch, claim) for launch, claim in pending if claim not in released]
            if not pending or time.monotonic() >= deadline:
                break
            time.sleep(min(interval, max(0.0, deadline - time.monotonic())))
    for _launch, claim in claims:
        if claim not in released and (chosen is None or claim is not chosen[1]):
            settle_arm(claim, "lapsed")
    return chosen


def _gate_due_attempt(launches: list[Launch], scans: dict[str, tuple[float, int]]) -> str | None:
    """The first of `launches` whose gate record waits for a carrier, as
    `_open_gate_pending` judges one attempt; a recipient directory is read
    again only when it changed or a lease it held has expired."""

    now = time.monotonic_ns()
    by_directory: dict[str, list[Launch]] = {}
    root = launches[0].jobs.resolve(strict=False).parent if launches else None
    for launch in launches:
        recipient_key = _recipient_key(launch)
        if not recipient_key or root is None:
            continue
        try:
            directory = pending_delivery.record_directory(root, recipient_key)
        except pending_delivery.PendingDeliveryError:
            continue
        by_directory.setdefault(str(directory), []).append(launch)
    for directory, members in by_directory.items():
        try:
            mtime = Path(directory).stat().st_mtime
        except OSError:
            continue
        seen = scans.get(directory)
        if seen is not None and seen[0] == mtime and now < seen[1]:
            continue
        attempts = {launch.attempt_id for launch in members}
        next_deadline = 2 ** 63
        due = None
        for _root, _key, _delivery_id, record in _recipient_gate_records(members[0]):
            mine = attempts.intersection(record.get("attempt_ids") or [])
            if not mine:
                continue
            state = record.get("state")
            if state == "pending" or (state in {"claimed", "sent-ambiguous"}
                                      and not pending_delivery.claim_is_live(record, now)):
                due = due or (None if _told(root, _key, record, members[0].jobs) else sorted(mine)[0])
            elif state in {"claimed", "sent-ambiguous"}:
                next_deadline = min(next_deadline, record["claim_deadline_ns"])
        scans[directory] = (mtime, next_deadline)
        if due:
            return due
    return None


def _process_identity(pid: int) -> tuple[str, str, str] | None:
    """`(pid, start_ticks, pid_ns)` of one live process, or None."""

    found = _proc_stat(pid)
    namespace = process_namespace_identity(pid)
    if found is None or not namespace:
        return None
    return (str(pid), str(found["start"]), namespace)


def _holder_alive(holder: object) -> bool:
    """Whether the recorded holder triple still names a live process.

    Dead means *provably* gone: the pid no longer exists, or it exists with a
    different start time or pid namespace (pid reuse). A record that cannot
    be parsed, or a live pid whose identity cannot be read right now
    (a transient /proc failure -- review R1 M1), counts as alive: a duplicate
    waiter is the failure mode arming exists to prevent, a missed re-arm is
    what the next-prompt sweep exists to cover."""

    if not isinstance(holder, list) or len(holder) != 3 or not all(isinstance(v, str) and v for v in holder):
        return True
    try:
        pid = int(holder[0])
    except ValueError:
        return True
    if holder[2] != process_namespace_identity(os.getpid()):
        # The pid is a coordinate in the holder's own PID namespace; from
        # another one the same number names someone else and its absence
        # proves nothing (top review M3) -- unobservable counts as alive.
        return True
    if process_observation(pid)[0] == "missing":
        return False
    observed = _process_identity(pid)
    if observed is None:
        return True
    return list(observed) == holder


def arm_directory(jobs: Path) -> Path:
    return jobs.resolve(strict=False).parent / ARM_DIRECTORY


def arm_path(jobs: Path, attempt_id: str) -> Path:
    return arm_directory(jobs) / f"{attempt_id}.json"


def _read_arm(path: Path) -> dict[str, Any] | None:
    try:
        text = path.read_text(encoding="utf-8")
        if not text.strip("\0"):
            # `_write_arm` renames a whole file into place, so only a machine that stopped before
            # the bytes reached the disk leaves a blank one: who held it is lost, and gone.
            return {"state": "blank", "attempt_id": path.stem, "arms": 0}
        value = json.loads(text)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {"state": "unreadable"}
    return value if isinstance(value, dict) else {"state": "unreadable"}


def _write_arm(path: Path, record: dict[str, Any]) -> None:
    temporary = path.with_name(path.name + f".tmp-{os.getpid()}")
    temporary.write_text(json.dumps(record, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    os.replace(temporary, path)


def _gate_record_open(jobs: Path, session: str, delivery_id: object) -> bool:
    """Whether the gate record a spent wake announced is still open and not in the session's conversation.

    Only a record that was read and carries a closed state, or that conversation holds (`_told`), counts as closed.
    An unnamed, unreadable, or *missing* record counts as open (review R1 B2:
    `pending_delivery.read` returns None for a missing file, and treating
    that as closed re-armed a waiter with no closing evidence)."""

    if not isinstance(delivery_id, str) or not delivery_id:
        return True
    root = jobs.resolve(strict=False).parent
    try:
        record = pending_delivery.read(root, session, delivery_id)
    except pending_delivery.PendingDeliveryError:
        return True
    if not isinstance(record, dict):
        return True
    return record.get("state") in pending_delivery.OPEN_STATES and not _told(root, session, record, jobs)


def _told(root: Path, recipient_key: str, record: dict, jobs: Path) -> bool:
    """Whether the recipient's conversation holds this gate or notice already, answered or not yet.

    It then waits for no carrier: a model reply closes it, and neither it nor a turn that died before one keeps the
    completion from being waited for."""

    if not int(record.get("attempts") or 0):
        return False
    from peer_steward_native import received_by_a_holder
    return received_by_a_holder(root, recipient_key, record, jobs)


def _row_metadata(jobs: Path, attempt_id: object) -> dict[str, str] | None:
    if not isinstance(attempt_id, str) or ATTEMPT.fullmatch(attempt_id) is None:
        return None
    try:
        row = current_attempt_row(jobs, attempt_id)
    except (JoinContractError, OSError):
        return None
    return row.metadata if row is not None else None


def _handed_to(jobs: Path, attempt_id: object, session: str) -> bool | None:
    """Whether the registry row of `attempt_id` now belongs to `session` by a same-seat handover.

    ``None`` when the seat lineage cannot be read: unknown, not another session."""
    metadata = _row_metadata(jobs, attempt_id)
    if not metadata or metadata.get("parent_sid") == session:
        return False
    return seat_handover.owns(metadata, session, jobs)


class LineageMoved(RuntimeError):
    """A confirmed different holder or lost arm suppresses this carrier."""


class LineageUnavailable(RuntimeError):
    """Keep the same arm/controller waiting; this is not a claim refusal."""


def _recipient_decision(launch):
    metadata = _row_metadata(launch.jobs, launch.attempt_id)
    if not metadata:
        raise LineageUnavailable("attempt-row-unreadable")
    result = seat_handover.resolve_recipient("job-holder", metadata=metadata, jobs=launch.jobs)
    if not result.session_id and result.state != "unreadable":
        raise LineageUnavailable("recipient-unavailable")
    choice = seat_handover.recipient_continuation(result, launch.session_id)
    if choice.state == "wait":
        raise LineageUnavailable(choice.reason)
    return choice


def _handed_away(launch: Launch) -> bool:
    """Only a confirmed other holder is handed away; unavailable reads stay distinct."""
    return not _recipient_decision(launch).allowed


def _holds_arm(claim: "ArmClaim") -> bool:
    held = _read_arm(claim.path)
    return bool(held) and held.get("holder") == list(claim.holder) and held.get("session_id") == claim.session_id


# Refusals the claim loops can decide from the ledger alone, without the
# lock or a registry/lineage read (2026-11-17).
SETTLED_ARM_REASONS = frozenset({"ended", "exhausted"})


def _next_arm_count(existing: dict[str, Any], now: float) -> int:
    """A wait at least as long as the default arm window starts a new budget."""

    next_count = int(existing["arms"]) + 1
    armed_at = existing.get("armed_at")
    elapsed = _row_age(armed_at, now) if isinstance(armed_at, str) else None
    if elapsed is None:
        return next_count
    if existing.get("state") != "waiting":
        # A settled arm stopped waiting at this timestamp, even if its hook
        # still lives. An interrupted waiter has no settlement timestamp, so
        # use its age at reclaim; holder and lineage checks still apply.
        settled_at = existing.get("settled_at")
        settled_age = _row_age(settled_at, now) if isinstance(settled_at, str) else None
        if settled_age is None or settled_age < 0:
            return next_count
        elapsed -= settled_age
    return 1 if elapsed >= DEFAULT_ARM_WINDOW_SECONDS else next_count


def _record_refusal(existing: dict[str, Any], now: float) -> str | None:
    """The refusal the record alone decides, before any registry or lineage read."""

    if existing.get("state") == "unreadable" or existing.get("schema") != ARM_SCHEMA:
        return "unreadable"
    arms = existing.get("arms")
    if not isinstance(arms, int):
        return "unreadable"
    state = existing.get("state")
    if state == "ended":
        return "ended"
    if not isinstance(state, str) or state not in ARM_STATES:
        return "unreadable"
    if arms >= ARM_LIMIT and _next_arm_count(existing, now) > ARM_LIMIT:
        return "exhausted"
    return None


def _settled_arm(path: Path) -> ArmRefusal | None:
    """The claim refusal for a record the unlocked read can decide.

    Only `SETTLED_ARM_REASONS` count: a missing, unreadable, or unknown record
    goes through `claim_arm`, so a transient read failure never costs an arm."""

    existing = _read_arm(path)
    reason = None if existing is None else _record_refusal(existing, time.time())
    return ArmRefusal(reason) if reason in SETTLED_ARM_REASONS else None


def _reclaim_refusal(existing: dict[str, Any], jobs: Path, session: str, *, now: float | None = None) -> str | None:
    """None when the existing record may be re-taken, else the typed reason.

    The record's own refusals come first; the registry and lineage are read
    only for a record that may still be claimable."""

    if existing.get("state") == "blank":
        # Re-taken like any wait whose holder died; the registry row alone says whose it is.
        metadata = _row_metadata(jobs, existing.get("attempt_id"))
        owned = None if metadata is None else seat_handover.owns(metadata, session, jobs)
        return None if owned else "handover-unreadable" if owned is None else "foreign-session"
    refusal = _record_refusal(existing, time.time() if now is None else now)
    if refusal is not None:
        return refusal
    # The session that armed it may have been cleared; its same-seat successor takes the wait over.
    handed = existing.get("session_id") != session and _handed_to(jobs, existing.get("attempt_id"), session)
    if handed is None:
        return "handover-unreadable"   # unknown, not another session: the next call looks again
    if existing.get("session_id") != session and not handed:
        return "foreign-session"
    metadata = _row_metadata(jobs, existing.get("attempt_id"))
    owned = None if metadata is None else seat_handover.owns(metadata, session, jobs)
    if owned is False:
        return "foreign-session"       # the arming session handed the owner on and no longer answers for it
    if metadata is not None and owned is None:
        return "handover-unreadable"   # unknown, not another session: the next call looks again
    state = existing.get("state")
    # A `lapsed` arm is one its holder stopped waiting on (a timeout, or a row a
    # boundary wait holding several did not wake for); that holder may still
    # live while it carries another row's wake (`_first_due`).
    if state != "lapsed" and _holder_alive(existing.get("holder")) and not handed:
        return "held-live"
    if state == "gate-wake-sent" and _gate_record_open(
            jobs, (metadata or {}).get("parent_sid") or existing.get("session_id") or session,
            existing.get("gate_delivery_id")):
        return "gate-open"      # the gate record lives under the owner row's recipient key, not the arming session's
    return None  # waiting with a dead holder, lapsed, or a gate that has closed


def _reclaimable(existing: dict[str, Any], jobs: Path, session: str) -> bool:
    return _reclaim_refusal(existing, jobs, session) is None


def _prune_arm_directory(directory: Path, now: float) -> None:
    """Bounded retention for the ledger (review R1 M3), run under the ledger
    lock by a process that just took a claim. An `ended` record older than
    seven days is deleted; a record older than thirty days is deleted only
    when it is `lapsed`, unreadable, or held by a provably dead process -- a
    `waiting`/`gate-wake-sent` record whose holder is alive or unobservable
    is never touched, however old (review R2 M1: the lock serialises file
    access, it does not prove a holder dead). At most `ARM_PRUNE_SCAN_LIMIT`
    entries are examined per claim; the lock file itself is never removed."""

    try:
        names = sorted(entry.name for entry in directory.glob("att-*.json"))
    except OSError:
        return
    if not names:
        return
    # A rotating cursor (review R3 M2): a run scans the window that follows
    # the last scanned name and records where it stopped, so a prefix of
    # preserved live-holder records cannot starve the expired records behind
    # it. The cursor file is best-effort; a missing or stale one restarts at
    # the beginning, never skips deletion of anything.
    cursor = directory / ARM_PRUNE_CURSOR
    try:
        last = cursor.read_text(encoding="utf-8").strip()
    except OSError:
        last = ""
    start = next((index for index, name in enumerate(names) if name > last), 0)
    window = (names[start:] + names[:start])[:ARM_PRUNE_SCAN_LIMIT]
    try:
        cursor.write_text(window[-1], encoding="utf-8")
    except OSError:
        pass
    for entry in (directory / name for name in window):
        try:
            age = now - entry.stat().st_mtime
            if age < ARM_RETENTION_ENDED_SECONDS:
                continue
            record = _read_arm(entry) or {}
            state = record.get("state")
            if state == "ended":
                entry.unlink()
            elif age >= ARM_RETENTION_ANY_SECONDS and (
                state in {"lapsed", "unreadable", "blank"} or not _holder_alive(record.get("holder"))
            ):
                entry.unlink()
        except OSError:
            continue


def claim_arm(jobs: Path, attempt_id: str, session: str, *, fresh: bool) -> ArmClaim | ArmRefusal:
    """Take the arm claim for `attempt_id` under the ledger lock.

    A missing record is created only for a `fresh` row (started inside the arm
    window); an existing record is re-taken only when `_reclaim_refusal` finds
    no reason. Returns an `ArmRefusal` naming the reason otherwise -- another
    hook process holds the wait, the wake was spent and its gate is still
    open, the attempt ended, the budget is spent, or the ledger could not be
    read or written -- and never raises."""

    identity = _process_identity(os.getpid())
    if identity is None:
        return ArmRefusal("identity-unavailable")
    path = arm_path(jobs, attempt_id)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        lock = os.open(path.parent / ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        return ArmRefusal("io-error")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            existing = _read_arm(path)
            now = time.time()
            if existing is None:
                if not fresh:
                    return ArmRefusal("not-fresh")
                arms = 1
            else:
                refusal = _reclaim_refusal(existing, jobs, session, now=now)
                if refusal is not None:
                    return ArmRefusal(refusal)
                arms = _next_arm_count(existing, now)
            runtime = runtime_ancestry_binding(os.getpid())
            record = {
                "schema": ARM_SCHEMA,
                "attempt_id": attempt_id,
                "session_id": session,
                "holder": list(identity),
                # The Claude process this hook process wakes. After a resume it is
                # not the row's launch-time runtime, and the shared runner's
                # retained wake defers to a live holder only while this one lives.
                "runtime": list(runtime) if runtime else None,
                "state": "waiting",
                "arms": arms,
                "gate_delivery_id": None,
                "armed_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            }
            _write_arm(path, record)
            _prune_arm_directory(path.parent, time.time())
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
    except OSError:
        return ArmRefusal("io-error")
    finally:
        os.close(lock)
    return ArmClaim(path=path, attempt_id=attempt_id, session_id=session, arms=arms,
                    holder=identity, rearmed=existing is not None)


def _mark_arm(claim: ArmClaim, **fields: Any) -> bool:
    """Change fields of this hook process's arm record, if it still holds the claim. None removes `wait`."""

    try:
        lock = os.open(claim.path.parent / ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        return False
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            existing = _read_arm(claim.path)
            if existing is None or existing.get("holder") != list(claim.holder):
                return False
            existing.update(fields)
            if existing.get("wait") is None:
                existing.pop("wait", None)
            _write_arm(claim.path, existing)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
    except OSError:
        return False
    finally:
        os.close(lock)
    return True


def settle_arm(claim: ArmClaim, state: str, *, gate_delivery_id: str | None = None) -> bool:
    """Record how this hook process's wait ended, if it still holds the claim.

    `ended` is permanent (a terminal receipt was emitted); `gate-wake-sent`
    names the gate record whose closing lets a later Bash call re-arm;
    `lapsed` (timeout, bridge error) lets the next call re-arm at once."""

    if state not in ARM_STATES or not _mark_arm(
            claim, state=state, gate_delivery_id=gate_delivery_id, wait=None,
            settled_at=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")):
        return False
    for predecessor in claim.predecessors:
        settle_arm(predecessor, state, gate_delivery_id=gate_delivery_id)
    return True


def agent_home() -> Path:
    return _resolve_agent_home()


def _bounded_number(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(os.environ.get(name, str(default)))
    except ValueError:
        return default
    return min(maximum, max(minimum, value))


def _release_read_caches() -> None:
    """Hold no registry view or seat lineage through a wait that reads neither.

    Arming read both, and an open row's wait looks at neither again until the run
    closes, hours later. Each is checked against the current files on every use, so
    the next read gives the same answer; meanwhile the memory, and the replaced
    `jobs.log` the view keeps open, go back to the system."""

    if not (dispatch_registry_cache.metrics_snapshot()["cache_entries"] or seat_handover._LINEAGE_GRAPH_CACHE):
        return
    dispatch_registry_cache.clear_cache()
    seat_handover._LINEAGE_GRAPH_CACHE.clear()
    gc.collect()  # also empties the interpreter's free lists, which pin otherwise empty arenas
    peer_obligations.release_freed_memory()


_RECORD_MEMOS: dict[tuple[str, str], dict] = {}


def _ask_for_record(launch: Launch) -> tuple[Any, bool]:
    """Ask the shared creator for a closed run's record: its answer, and whether asking on is
    the retained duty's work rather than this hook's.

    The creator backs off while it is refused. Once it has backed off to its longest step the
    refusal is not one that passes by itself, and the duty this hook retained with the runner
    keeps asking and delivers what it gets, so the hook leaves the attempt to it as soon as no
    open notice is left to announce. One memo per attempt for the whole process: a wait that
    starts over (an unreadable lineage) does not start the backoff over."""

    memo = _RECORD_MEMOS.setdefault((str(launch.jobs), launch.attempt_id), {})
    made = ensure_completion_record(launch.jobs, launch.attempt_id, memo, interval=float(_bounded_number(
        "AGENT_CLAUDE_REWAKE_INTERVAL_SECONDS", DEFAULT_INTERVAL_SECONDS, 1, 300)))
    return made, (made.path is None and memo.get("backoff", 0.0) >= RECORD_WAIT_BACKOFF_CAP_SECONDS
                  and _retain_completion(launch))


def _wait_for_shared_attempt(launch: Launch, *, gate_probe=None,
                             deadline: float | None = None) -> tuple[str, str]:
    interval = _bounded_number(
        "AGENT_CLAUDE_REWAKE_INTERVAL_SECONDS", DEFAULT_INTERVAL_SECONDS, 1, 300
    )
    maximum = _bounded_number(
        "AGENT_CLAUDE_REWAKE_MAX_SECONDS", DEFAULT_MAX_SECONDS, interval, 86_400
    )
    if deadline is None:
        deadline = time.monotonic() + maximum
    process_identity = _process_identity(os.getpid())
    if process_identity is None:
        return "bridge-error", "consumer-identity-unavailable"
    identity = shared_readiness.attempt_identity(
        launch.jobs, launch.attempt_id, consumer_pid=os.getpid(),
        consumer_start=process_identity[1], request_token=os.urandom(12).hex())
    duty_id = shared_readiness.duty_id(identity)
    store = peer_obligations.ObligationStore(launch.jobs.parent)
    try:
        store.create(
            duty_id, shared_readiness.DUTY_KIND, identity,
            {"jobs": identity["jobs"], "attempt_id": launch.attempt_id,
             "parent": "", "slug": ""},
        )
        shared_readiness.wake_runner(store.root)
        if not peer_obligations.ensure_normal_runner(launch.jobs.parent):
            store.update(duty_id, state="complete", result="runner-unavailable",
                         cleanup="complete")
            return "bridge-error", "readiness-runner-unavailable"
    except (OSError, ValueError, RuntimeError, peer_obligations.ObligationError):
        return "bridge-error", "readiness-runner-unavailable"

    try:
        while True:
            try:
                duty = store.get(duty_id)
            except (OSError, ValueError, RuntimeError):
                return "bridge-error", "readiness-observation-unreadable"
            result = shared_readiness.current_result(duty, identity)
            closed = left = False
            if result is not None:
                state = result.get("state")
                if state == "ready":
                    return "ready", "terminal-quiescent"
                if state == "terminal":
                    return "attention", "terminal-failure-or-unclosed"
                if state == "contract-error":
                    return "bridge-error", "readiness-contract-error"
                closed = any(child.get("status") == "done" for child in result.get("children") or ())
                if closed:
                    # The run is closed but not settled. The runner only observes, and the
                    # settlement `ready` needs is made by the call that makes the record, so
                    # this carrier calls it here: after `ready` would wait for itself.
                    _made, left = _ask_for_record(launch)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return "timeout", f"owner-not-quiescent-after-{maximum}s"
            if gate_probe is not None and gate_probe():
                return "gate", "human-gate-open"
            if left:
                return "left", "record-left-to-retained-duty"
            if not closed:
                _release_read_caches()
            time.sleep(min(interval, remaining))
    finally:
        try:
            store.update(duty_id, state="complete", result="consumer-finished",
                         cleanup="complete")
        except (OSError, ValueError, RuntimeError):
            pass


def wait_for_attempt(
    launch: Launch, readiness: Path, *, gate_probe: Any = None, deadline: float | None = None
) -> tuple[str, str]:
    """Poll the exact attempt to terminal quiescence.

    `gate_probe` (SD-129) is consulted once per interval while the attempt is
    still open: when it reports an open human gate addressed to this attempt,
    the wait ends with `("gate", "human-gate-open")` so the caller can wake the
    session NOW instead of at the owner's terminal. Before this cycle the gate
    rode only the terminal wake, so an owner that stayed alive at its gate --
    the correct behaviour -- reached the person only through the next-prompt
    sweep (measured 2026-09-04, rt-da62cded: 3.5 minutes, and only because the
    user happened to type).
    """
    canonical_readiness = agent_home() / "utilities" / "dispatch-attempt-ready.py"
    shared_runner_available = ((canonical_readiness.parent / "shared_readiness.py").is_file()
                               and (canonical_readiness.parent / "peer-steward.py").is_file())
    if (shared_runner_available
            and Path(readiness).resolve(strict=False) == canonical_readiness.resolve(strict=False)):
        return _wait_for_shared_attempt(launch, gate_probe=gate_probe, deadline=deadline)
    interval = _bounded_number(
        "AGENT_CLAUDE_REWAKE_INTERVAL_SECONDS", DEFAULT_INTERVAL_SECONDS, 1, 300
    )
    maximum = _bounded_number(
        "AGENT_CLAUDE_REWAKE_MAX_SECONDS", DEFAULT_MAX_SECONDS, interval, 86_400
    )
    # The deadline is the caller's when it re-enters after a gate probe (review
    # round 1, B3): recomputing it here on every re-entry made the bound
    # unreachable.
    if deadline is None:
        deadline = time.monotonic() + maximum
    command = [
        sys.executable,
        str(readiness),
        "--jobs",
        str(launch.jobs),
        "--attempt-id",
        launch.attempt_id,
    ]
    while True:
        try:
            result = subprocess.run(
                command,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=30,
                check=False,
            )
        except subprocess.TimeoutExpired:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return "bridge-error", "TimeoutExpired"
            # A slow registry/filesystem read is not the awaited owner's end.
            # Keep this same carrier armed within its original finite window.
            time.sleep(min(interval, remaining))
            continue
        except OSError as exc:
            return "bridge-error", type(exc).__name__
        if result.returncode == 0:
            return "ready", "terminal-quiescent"
        if result.returncode == 3:
            return "attention", "terminal-failure-or-unclosed"
        if result.returncode != 2:
            return "bridge-error", f"readiness-exit-{result.returncode}"
        if time.monotonic() >= deadline:
            return "timeout", f"owner-not-quiescent-after-{maximum}s"
        if gate_probe is not None and gate_probe():
            return "gate", "human-gate-open"
        time.sleep(interval)



def replacement_authority(launch: Launch, claim: ArmClaim, jobs: Path, aid: str, metadata: dict) -> bool:
    """The native incarnation and held arm grant this carrier its exact scope."""
    trusted = _trusted_jobs()
    held = _read_arm(claim.path)
    if not (trusted is not None and Path(jobs).resolve() == trusted.resolve() == launch.jobs.resolve()
            and aid == launch.attempt_id == claim.attempt_id
            and claim.session_id == launch.session_id):
        return False
    owned = seat_handover.owns(metadata, launch.session_id, jobs)
    if owned is None:
        # Unknown is neither this carrier's authority nor a refusal: the replacement
        # waits for the same command once the lineage reads (LOOP §4).
        from route_authority import require_known
        require_known(owned, metadata, jobs)
    return bool(
        owned
        and held and held.get("holder") == list(claim.holder)
        and held.get("state") == "waiting" and held.get("attempt_id") == aid
        and held.get("session_id") == launch.session_id
        and _process_identity(os.getpid()) == claim.holder
        and all(metadata.get(key) == value for key, value in REGISTRY_DEPTH1_START.items())
        and _row_is_depth1_waited(metadata)
        and _incarnation_binding_matches(metadata)
    )


@dataclass(frozen=True)
class ReplacementPending:
    attempt_id: str
    network: bool = False   # nothing launched: the API host does not answer yet
    unanswered: bool = False   # a look known to be passing failed; it ends no wait for the network
    refused: str = ""   # any other refusal, by name


def follow_replacement(launch: Launch, claim: ArmClaim) -> tuple[Launch, ArmClaim] | ArmRefusal | ReplacementPending | None:
    """Resume the same durable replacement after a carrier restart or lost reply."""
    from dispatch_replacement import advance_batch, network_held
    selected, edges, attention = advance_batch(
        launch.jobs, {launch.attempt_id},
        authority_check=lambda jobs, aid, metadata: replacement_authority(launch, claim, jobs, aid, metadata),
    )
    if selected == {launch.attempt_id}:
        if network_held(attention):
            return ReplacementPending(launch.attempt_id, network=True)
        if network_held(attention, selected):
            return ReplacementPending(launch.attempt_id, unanswered=True)
        reason = next((str(item.get("reason") or "") for item in attention), "")
        return ReplacementPending(launch.attempt_id, refused=reason) if reason else None
    if len(selected) != 1 or len(edges) != 1 or edges[0].get("original_attempt_id") != launch.attempt_id:
        raise DispatchContractError("replacement-receipt-lineage-mismatch")
    target = next(iter(selected))
    if target != edges[0].get("replacement_attempt_id"):
        raise DispatchContractError("replacement-receipt-attempt-mismatch")
    row = current_attempt_row(launch.jobs, target)
    if row is None or (row.status in {"open", "running"} and row.metadata.get("launch_claimed") != "1"):
        # Registration is not a launch. Keep the original arm so a lost
        # launcher reply can resume the same claim under its original authority.
        return ReplacementPending(target)
    successor = claim_arm(launch.jobs, target, launch.session_id, fresh=True)
    if isinstance(successor, ArmRefusal):
        return successor
    return (replace(launch, attempt_id=target, armed="automatic-replacement"),
            replace(successor, predecessors=(claim,)))


def _completion_evidence_current(state: CurrentDeliveryState) -> bool:
    """Consume the marker identity already verified inside the jobs lock."""

    marker = state.marker
    return bool(
        isinstance(marker, dict)
        and re.fullmatch(r"[0-9a-f]{64}", state.marker_digest)
        and marker.get("route_id")
        and marker.get("route_hash")
        and marker.get("node_id")
        and marker.get("attempt_id")
    )


def _owner_status(launch: Launch) -> str:
    """The exact owner row's status in the current delivery snapshot, read the
    way `classified_receipt` reads it; "" when the snapshot is unavailable."""

    try:
        return current_delivery_state(
            launch.jobs, launch.attempt_id, parent_attempt_id=launch.attempt_id
        ).status
    except (DispatchContractError, JoinContractError, OSError):
        return ""


def _sealed_summary(row, attempt_id: str) -> str:
    """The runtime's completion summary for this owner (shared with Codex/OpenCode delivery)."""
    if row is None:
        return ""
    try:
        import work_intent
    except ImportError:
        return ""
    return work_intent.sealed_summary(row.metadata, attempt_id)


def classified_receipt(
    launch: Launch, state: str, reason: str, root: Path
) -> tuple[str, str]:
    row = None
    delivery = None
    transaction_error = ""
    try:
        if state in {"ready", "attention"}:
            try:
                delivery = current_delivery_state(
                    launch.jobs,
                    launch.attempt_id,
                    parent_attempt_id=launch.attempt_id,
                )
            except (DispatchContractError, JoinContractError, OSError) as exc:
                transaction_error = (
                    exc.reason
                    if isinstance(exc, DispatchContractError)
                    else str(exc) or type(exc).__name__
                )
        # Rendering the sealed launch-home path is deliberately separate from
        # classification. The transaction above is the only current-row
        # decision authority.
        row = current_attempt_row(launch.jobs, launch.attempt_id)
    except (JoinContractError, OSError):
        row = None
    # The row's sealed launch_home (SD-49) is the checkout the attempt actually
    # ran under; `root` (agent_home(), preferring env AGENT_HOME) may point at a
    # mutable primary checkout instead when this hook inherits that env var --
    # a release or resume command built from `root` can then be rejected by a
    # parent guard that expects the sealed path. Prefer the sealed value and fall
    # back to `root` only when it is missing or no longer names a harness root.
    # Harvest and inspection lines name their own shared entry point
    # (`completion_harvest_command`).
    sealed = row.metadata.get("launch_home") if row is not None else None
    home = Path(sealed) if sealed else root
    if not (home / "core" / "CORE.md").is_file():
        home = root
    status = delivery.status if delivery is not None else ""
    marker_current = bool(delivery and _completion_evidence_current(delivery))
    if delivery is not None:
        owned_children = delivery.owned_children
    elif transaction_error:
        try:
            owned_children = sum(
                child.status in {"open", "running"}
                and child.metadata.get("registered_worker") == "1"
                and child.metadata.get("execution_surface") == "registered-headless"
                for child in current_children(launch.jobs, launch.attempt_id)
            )
        except (JoinContractError, OSError):
            owned_children = 0
    else:
        owned_children = 0
    quiescent = bool(delivery and delivery.quiescent)
    if (
        state in {"ready", "attention"}
        and delivery is not None
        and delivery.status in {"open", "running", "done"}
    ):
        required_action = delivery_required_action(delivery)
        snapshot_state = state
        state = delivery_classification(delivery)
        if state == "success":
            reason = (
                "row-advanced"
                if delivery.advanced or snapshot_state == "attention"
                else "terminal-complete"
            )
        elif state == "cancelled":
            reason = "cancelled-by-parent"
        else:
            reason = "terminal-failure-or-unclosed"
        parked = None
        if state != "success" and required_action == "inspect-done-failure":
            try:
                import dispatch_replacement
                parked = dispatch_replacement.owner_parked_gate(launch.jobs, launch.attempt_id)
            except (ImportError, OSError, ValueError):  # the optional explanation never blocks a wake
                parked = None
        if state == "success":
            # The shared runtime-v1 follow-up line (Codex and OpenCode carry the same one);
            # the close contract itself is the adapter bootstrap's (§0.5).
            from dispatch_completion_join import runtime_v1_followup_prefix
            summary = _sealed_summary(row, launch.attempt_id)
            head = kept = ""
            if row is not None and row.metadata.get("capability") == "unit":
                try:   # a continued unit turn names its turn; a request kept for the route names its start
                    import unit_continue
                    head, kept = unit_continue.notice_lines(str(launch.jobs), row.metadata, agent_home=home)
                except Exception:  # noqa: BLE001 -- the extra lines never block a wake
                    head = kept = ""
            instruction = (runtime_v1_followup_prefix(bool(summary))
                           + ("\n" + (head + "\n" if head else "") + summary if summary else "")
                           + ("\n" + kept if kept else ""))
        elif state == "cancelled":
            # The settled parent close every carrier renders the same way.
            from dispatch_completion_join import completion_followup_text
            instruction = completion_followup_text({"children": [{
                "attempt_id": launch.attempt_id, "reason": reason,
                "required_action": required_action}]}, jobs=str(launch.jobs))
        elif parked and parked["status"] == "blocked":
            gate = parked["gate"]
            required_action = HUMAN_GATE_PREFIX + gate
            reason = "owner-parked-at-human-gate"
            release = shlex.join([
                sys.executable, entrypoint(home, "utilities/workflow-supervisor.py"), "release",
                "--route", parked["route_file"], "--jobs", str(launch.jobs), "--gate", gate,
                "--decision", "proceed"])
            instruction = (
                f"The owner paused at human gate {gate} and exited; this is not a failure. "
                f"Read {parked.get('artifact') or 'the gate artifact'}, ask the person, then record "
                f"the answer with:\n{release}\n(replace proceed with revise or stop when chosen). "
                "A proceed starts the continuation owner. " + PENDING_ANSWER_RULE
            )
        elif parked and parked["status"] == "proceed":
            reason = "owner-parked-gate-released"
            instruction = (
                f"Human gate {parked['gate']} is already released. Continue the work with:\n"
                + resume_command(parked["route_file"], launch.jobs, agent_home=home)
            )
        elif not parked and required_action == "inspect-done-failure" and (
                blocked := blocked_owner_followup(row, jobs=launch.jobs, agent_home=home)):
            instruction = blocked
        elif required_action in {"complete-open", "inspect-done-failure"}:
            instruction = (
                "Exact completion bookkeeping command:\n"
                + completion_harvest_command(launch.attempt_id, required_action,
                    jobs=str(launch.jobs))
            )
            if required_action == "inspect-done-failure":
                # A unit route's review that failed and was not read as finished work: name its report.
                report = unit_leg_report_line(row.metadata if row is not None else {})
                instruction += ("\n" + report) if report else ""
        elif required_action == "advance-completed":
            instruction = "No harvest command is required; advance or finish the route."
        elif required_action.startswith(HUMAN_GATE_PREFIX):
            instruction = (
                "A human gate is open; it is answered, not harvested. Read the artifact named "
                "in the gate record, then record the answer with "
                "workflow-supervisor.py release --route <route file> --gate "
                f"{shlex.quote(required_action[len(HUMAN_GATE_PREFIX):] or '-')} "
                "--decision proceed|revise|stop."
            )
        else:
            instruction = (
                "Inspect the exact current row and completion marker with:\n"
                + completion_harvest_command(launch.attempt_id, "inspect-done-failure",
                    jobs=str(launch.jobs))
            )
    elif transaction_error:
        state = "attention"
        reason = f"delivery-transaction-failed-{transaction_error}"
        required_action = "complete-open" if owned_children else "inspect-bridge"
        instruction = (
            "A real owned child remains open; inspect only the sealed registry."
            if owned_children
            else "The delivery transaction needs attention; no open child was observed, so do not block this Stop."
        )
    else:
        required_action = "inspect-bridge"
        instruction = "Inspect the typed bridge state; do not harvest or re-arm it."
    title = (
        "Hearting dispatch completed"
        if state == "success"
        else "Hearting dispatch closed by its parent"
        if state == "cancelled"
        else "Hearting dispatch requires attention"
    )
    # Only what the model acts on: the row revision and digest are the runtime's own
    # record (the delivery record keeps them), and waiting, polling and recaps are the
    # adapter bootstrap's rules already.
    message = (
        f"{title}. Runtime owner completion receipt "
        f"schema=2 state={state} attempt_id={launch.attempt_id} armed={launch.armed} "
        f"status={status or '-'} marker_current={int(marker_current)} "
        f"quiescent={int(quiescent)} owned_children={owned_children} "
        f"advanced={int(bool(delivery and delivery.advanced))} "
        f"reason={reason} required_action={required_action}. "
        f"{instruction}"
    )
    if state == "attention" and row is not None and status == "done":
        from dispatch_completion_join import network_cause_line
        if cause := network_cause_line(row.metadata):
            message += "\n" + cause
    return state, message


def receipt(launch: Launch, state: str, reason: str, root: Path) -> str:
    """Compatibility text view used by tests and non-hook callers."""

    return classified_receipt(launch, state, reason, root)[1]


# The shared vocabulary: a settled parent close (`cancelled`) is a terminal wake too.
TERMINAL_STATES = TERMINAL_CLASSIFICATIONS


def emit_receipt(state: str, message: str, *, block: bool | None = None) -> int:
    """Render the receipt and choose the exit code that actually wakes Claude.

    Claude Code delivers an `asyncRewake` hook's exit-0 output only "on the
    next conversation turn" -- an idle session stays asleep until the user
    types -- and wakes the session immediately only on exit code 2, showing
    stderr (or stdout when stderr is empty) as a system reminder
    (code.claude.com/docs/en/hooks, "Run hooks in the background"). Until
    2026-08-29 a completed owner exited 0 here, so every successful
    completion waited for the next user prompt and looked like a lost wake
    (five observed "gap 4" incidents). Every terminal receipt -- success or
    attention -- now exits 2 with the receipt on stderr; the structured
    stdout payload is kept for success and non-blocking attention so a
    transcript reader sees the same notice as before. Non-terminal bridge
    states (timeout, bridge-error) keep exit 0 and print nothing: there is
    nothing to wake for, and exit-0 output is still delivered as context on
    the next turn, so printing it taxed every ordinary Bash call in the
    parent session (measured 238 such payloads in one supervisor transcript).
    """

    if block is None:
        block = state != "success"
    if state == "success" or not block:
        if state in TERMINAL_STATES:
            payload = {"systemMessage": message}
            if state == "success":
                payload["terminalSequence"] = SUCCESS_NOTIFICATION
            print(
                json.dumps(
                    payload,
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
            )
            print(message, file=sys.stderr)
            return 2
        return 0
    print(message, file=sys.stderr)
    return 2


def _owner_closed(message: str) -> bool:
    """True when the receipt's own snapshot saw the owner row past open/running;
    a missing or unreadable snapshot (`status=-`) is never terminal evidence."""

    match = re.search(r"\bstatus=(\S+)", message)
    return bool(match and match.group(1) not in {"-", "open", "running"})


def _attention_has_open_child(message: str) -> bool:
    match = re.search(r"\bowned_children=([0-9]+)\b", message)
    return bool(match and int(match.group(1)) > 0)


def _incarnation_binding_matches(metadata: dict[str, str]) -> bool:
    """SD-111 P2 round 2 C-3: the recorded launch-time triple must match this
    hook process's own walk exactly on all three fields. Absence, a partial
    recording, or any mismatch is a fail-closed no (§3.2.1's fork) -- except
    when the recorded Claude process is provably gone: the same session id
    reopened in a new process is the same conversation (stage-dispatch
    §13.34.1, a resumed Claude session is a later delivery, not a misdelivery),
    and without this a conversation reopened to pick up a new release could
    never be woken for work it started. A live or unreadable recorded process
    still refuses, so two live processes on one session never both claim."""

    recorded = (
        metadata.get("parent_runtime_pid", ""),
        metadata.get("parent_runtime_pid_start", ""),
        metadata.get("parent_runtime_ns", ""),
    )
    if not all(recorded):
        return False
    observed = runtime_ancestry_binding(os.getpid())
    if observed is None:
        return False
    return recorded == observed or not _holder_alive(list(recorded))


@dataclass(frozen=True)
class ClaimWin:
    claim_owner: str
    recipient_key: str
    delivery_id: str
    root: Path
    # Every member this claim still owns (a ready success batch is claimed as
    # one unit); empty for the legacy single-record win.
    members: tuple[tuple[str, dict], ...] = ()


@dataclass(frozen=True)
class ClaimHeld:
    """The sibling batch is not complete yet. Nothing was claimed or settled:
    the record stays pending and this carrier keeps waiting."""


@dataclass(frozen=True)
class ClaimDeferred:
    """The delivery is deferred behind an accepted replacement claim
    (``replacement-defer``). Nothing was claimed, acked or expired: the record
    stays pending, and the caller decides whether the deferral is already
    visible through a launched successor or must be announced."""


def _reserved_successor_launched(launch: Launch, metadata: dict[str, str]) -> bool | None:
    """Whether the accepted claim behind a deferred delivery already launched.

    The source row's own binding names the exact reserved successor; only a
    registered row past the launch fence counts as a launch. ``None`` means the
    binding or the successor row could not be read: the caller still announces
    (it never assumes a launch), but does not state that nothing launched."""
    try:
        from dispatch_replacement import source_binding

        binding = source_binding(launch.jobs, metadata)
        if not binding or not binding[1]:
            return False
        row = current_attempt_row(launch.jobs, binding[1])
    except (DispatchContractError, JoinContractError, OSError, ValueError,
            KeyError, TypeError):
        return None
    return bool(row is not None and row.metadata.get("launch_claimed") == "1")


def _delivery_owing_row(launch: Launch) -> dict[str, str] | None:
    """Return the row's metadata only when it is a genuine delivery-owing
    terminal completion (`done` + `delivery_intent` stamped, §4.3.1) -- the
    claim gate governs exactly this population. A still-open/running row
    (e.g. `wait_for_attempt` timed out or hit a bridge error) has taken no
    terminal edge yet and carries no intent; gating *that* notice behind
    claim would silence a live diagnostic forever, which is the opposite of
    what SD-111 exists to prevent, so it is deliberately left ungated."""

    try:
        row = current_attempt_row(launch.jobs, launch.attempt_id)
    except (JoinContractError, OSError):
        return None
    if row is None or row.status != "done" or row.metadata.get("delivery_intent") != "1":
        return None
    return row.metadata


def _carrier_one_claim(launch: Launch, metadata: dict[str, str], *, arm=None) -> ClaimWin | ClaimHeld | ClaimDeferred | None:
    """P3 claim gate. Never creates a record itself (the wait loop in
    `_run_carrier_once` makes it through `ensure_completion_record` first); returns the winning claim, a
    ``ClaimHeld`` while the record's sibling success batch is incomplete, a
    ``ClaimDeferred`` when an accepted replacement claim defers the delivery,
    or ``None`` on any other refusal -- claim lost, record already acked/claimed,
    record not yet materialized, or the incarnation binding does not match.
    Every ``None`` path is a silent, zero-notice exit-0 per SD-97 (no
    re-delivery). A ready batch is claimed whole, so one carrier wakes the
    parent for all of its members."""

    with seat_handover.lineage_effect_lock(metadata, launch.jobs, launch.session_id) as owner:
        choice = _recipient_decision(launch)
        if not choice.allowed or (arm is not None and not _holds_arm(arm)):
            return None
        if not owner:
            raise LineageUnavailable("lineage-effect-unavailable")
        return _carrier_one_claim_locked(launch, metadata)


def _carrier_one_claim_locked(launch, metadata):
    if not _incarnation_binding_matches(metadata):
        return None
    delivery_id = metadata.get("delivery_id", "")
    recipient_key = metadata.get("parent_sid", "")
    if not delivery_id or not recipient_key:
        return None
    root = launch.jobs.resolve(strict=False).parent
    claim_owner = f"claude-async-rewake:{os.getpid()}:{time.monotonic_ns()}"
    try:
        records = pending_delivery.claim_ready_batch(
            root,
            recipient_key,
            delivery_id,
            claim_owner=claim_owner,
            lease_seconds=CLAIM_LEASE_SECONDS,
            jobs=launch.jobs,
            require_generation_proof=False,
        )
    except pending_delivery.PendingDeliveryError as exc:
        if exc.detail == "batch-hold" or exc.reason == "pending-delivery-retry-deferred":
            return ClaimHeld()
        if exc.detail == "replacement-defer":
            return ClaimDeferred()
        return None
    from dispatch_notice_state import keep_claim
    kept = [
        (record["delivery_id"], record) for record in records
        if keep_claim(root, recipient_key, record["delivery_id"], record, claim_owner, jobs=launch.jobs)
    ]
    kept_ids = {delivery_id for delivery_id, _record in kept}
    if any(record["delivery_id"] not in kept_ids and
            (pending_delivery.read(root, recipient_key, record["delivery_id"]) or {}).get("state")
                not in {"acked", "rejected", "expired"} for record in records):
        from dispatch_recipient_receipt import release_unsubmitted_claim
        for record in records:
            release_unsubmitted_claim(root, recipient_key, record, claim_owner, launch.session_id)
        return None
    if not kept:
        return None
    return ClaimWin(claim_owner, recipient_key, kept[0][0], root, tuple(kept))


def _record_missing(launch: Launch, metadata: dict[str, str]) -> bool:
    """True only while the owed record does not exist yet -- never for a
    record another carrier claimed or acked (that stays a silent exit)."""

    delivery_id = metadata.get("delivery_id", "")
    recipient_key = metadata.get("parent_sid", "")
    if not delivery_id or not recipient_key:
        return False
    root = launch.jobs.resolve(strict=False).parent
    try:
        return pending_delivery.read(root, recipient_key, delivery_id) is None
    except pending_delivery.PendingDeliveryError:
        return False


_RECIPIENT_KEY_CACHE: dict[tuple[str, str], str] = {}


def _recipient_key(launch: Launch) -> str:
    """The owner row's `parent_sid`, read from the registry once per hook
    process: the row's recipient never changes, and re-reading `jobs.log` every
    interval for the owner's whole life was the per-interval cost review round
    1 (minor 9) measured."""

    key = (str(launch.jobs), launch.attempt_id)
    cached = _RECIPIENT_KEY_CACHE.get(key)
    if cached:
        return cached
    try:
        row = current_attempt_row(launch.jobs, launch.attempt_id)
    except (JoinContractError, OSError):
        return ""
    recipient_key = row.metadata.get("parent_sid", "") if row is not None else ""
    if recipient_key:
        _RECIPIENT_KEY_CACHE[key] = recipient_key
    return recipient_key


def _resource_notice_for_launch(launch: Launch, recipient_key: str, record: dict) -> bool:
    """A notice that wakes a resting session (an experiment's attention or failure) and is
    addressed to this owner's supervising session: its own attempt-parent lineage, or a
    provenance notice any owner of that session may announce (one claim decides which).
    A notice whose storage or lineage does not check out is not this hook's to wake."""

    try:
        import session_notice
        if record.get("receipt", {}).get("kind") != "notice" or not session_notice.wakes_resting_recipient(record):
            return False
        _jobs, lineage = session_notice.pending_lineage(record, "claude", recipient_key, launch.jobs)
    except (ValueError, TypeError, KeyError, OSError, RuntimeError):
        return False
    return lineage.get("kind") == "provenance" or lineage.get("attempt_id") == launch.attempt_id


def _recipient_gate_records(launch: Launch, *, notices: bool = False) -> list[tuple[Path, str, str, dict]]:
    """Every open gate record addressed to this launch's depth-0 session:
    `(root, recipient_key, delivery_id, record)`; empty on any refusal.
    `notices` also lists the resource notices `_resource_notice_for_launch` accepts."""

    recipient_key = _recipient_key(launch)
    if not recipient_key:
        return []
    root = launch.jobs.resolve(strict=False).parent
    try:
        directory = pending_delivery.record_directory(root, recipient_key)
        entries = sorted(p for p in directory.glob("delivery-*.json") if p.is_file())
    except (pending_delivery.PendingDeliveryError, OSError):
        return []
    found: list[tuple[Path, str, str, dict]] = []
    for entry in entries:
        delivery_id = entry.stem
        try:
            record = pending_delivery.read(root, recipient_key, delivery_id)
        except pending_delivery.PendingDeliveryError:
            continue
        if record is None or record.get("state") not in pending_delivery.OPEN_STATES:
            continue
        if (not is_human_gate_record(record) and record.get("receipt", {}).get("kind") != "supervision"
                and not (notices and _resource_notice_for_launch(launch, recipient_key, record))):
            continue
        found.append((root, recipient_key, delivery_id, record))
    return found


_PROBE_DIRECTORY_MTIME: dict[str, float] = {}
_PROBE_NEXT_DEADLINE_NS: dict[str, int] = {}


def _open_gate_pending(launch: Launch) -> bool:
    """SD-129 probe for `wait_for_attempt`: is a gate record for THIS attempt
    waiting for a carrier? `pending`, or a lease another carrier let expire.
    The hook's interval and one-wake boundary govern its work; earlier failed
    claims do not cancel delivery responsibility.
    A live claim by the sweep is left alone -- it acks within its own turn. One the
    session's conversation holds already waits for the model, not for a carrier.

    The recipient directory is only scanned when its mtime moved since the
    last probe -- a record being created, claimed or acked rewrites a file in
    it -- or when the earliest live lease seen at the last scan has now expired
    (a lease expiring is a clock event with no write; review round 2, N1).
    """

    recipient_key = _recipient_key(launch)
    if not recipient_key:
        return False
    root = launch.jobs.resolve(strict=False).parent
    try:
        directory = pending_delivery.record_directory(root, recipient_key)
        mtime = directory.stat().st_mtime
    except (pending_delivery.PendingDeliveryError, OSError):
        return False
    key = str(directory)
    now = time.monotonic_ns()
    next_deadline = _PROBE_NEXT_DEADLINE_NS.get(key)
    if _PROBE_DIRECTORY_MTIME.get(key) == mtime and (next_deadline is None or now < next_deadline):
        return False
    _PROBE_DIRECTORY_MTIME[key] = mtime
    _PROBE_NEXT_DEADLINE_NS.pop(key, None)
    for _root, _key, _delivery_id, record in _recipient_gate_records(launch, notices=True):
        if (record.get("receipt", {}).get("kind") != "notice"
                and launch.attempt_id not in (record.get("attempt_ids") or [])):
            continue
        state = record.get("state")
        if state != "pending" and pending_delivery.claim_is_live(record, now):
            deadline = record["claim_deadline_ns"]
            _PROBE_NEXT_DEADLINE_NS[key] = min(_PROBE_NEXT_DEADLINE_NS.get(key, deadline), deadline)
        elif not _told(root, recipient_key, record, launch.jobs):
            return True
    return False


def _gate_notices(
    launch: Launch, *, attempt_only: bool = False, settle: str = "sent-ambiguous",
    announced: list[str] | None = None,
    supervision_claims: list[tuple[Path, str, str, str]] | None = None,
    announced_records: list[dict] | None = None,
) -> list[str]:
    """SD-123 (8)(b) carrier 1: fold every open gate record for this recipient
    into the wake this hook is about to emit.

    Two call sites since SD-129. The terminal wake still folds in every open
    gate for the recipient (contract (c): a gate outlives its owner). The
    in-wait wake (`wait_for_attempt` returned `gate`) passes `attempt_only` so
    it announces only the gate this owner raised -- a parallel owner's gate is
    that owner's hook's wake, and spending this process's single wake on it
    would lose this attempt's completion notice.

    `settle` remains a call-site compatibility argument. Hook output and exit
    do not prove receipt, so every announced record stays recoverable until
    the shared native-transcript path confirms its exact binding. A gate
    folded into a terminal receipt carries its own delivery binding and can
    settle independently from the completion receipt.
    """

    notices: list[str] = []
    for root, recipient_key, delivery_id, record in _recipient_gate_records(launch, notices=attempt_only):
        if (attempt_only and record.get("receipt", {}).get("kind") != "notice"
                and launch.attempt_id not in (record.get("attempt_ids") or [])):
            continue
        claim_owner = f"claude-async-rewake-gate:{os.getpid()}:{time.monotonic_ns()}"
        try:
            if record.get("state") in {"claimed", "sent-ambiguous"}:
                # `now_ns` is keyword-only and required. Omitting it raised
                # TypeError, which the `except PendingDeliveryError` below does
                # NOT catch — so the whole rewake hook died and the parent lost
                # its completion receipt entirely, not just the gate. Reachable
                # whenever a sweep claimed the record first, an ack failed, two
                # parallel-group rewakes raced, or after `mark_sent_ambiguous`.
                # The sibling call in `dispatch_session_sweep.sweep_deliver`
                # always passed it; this one never did, and no test covered it.
                # `monotonic_ns`, not `time_ns`: `reclaim` compares `now_ns`
                # against `claim_deadline_ns`, which `claim` stamps from
                # `time.monotonic_ns()`. An epoch-clock value is astronomically
                # larger, so every deadline would look passed and a live lease
                # would be reclaimed out from under its holder. The sweep sibling
                # passes `time.monotonic_ns()` for the same reason.
                pending_delivery.reclaim(
                    root, recipient_key, delivery_id, now_ns=time.monotonic_ns()
                )
            record = {**record, "attempts": pending_delivery.claim(
                root, recipient_key, delivery_id, claim_owner=claim_owner,
                lease_seconds=CLAIM_LEASE_SECONDS, require_generation_proof=False,
            )["attempts"]}
        except pending_delivery.PendingDeliveryError:
            continue
        from dispatch_notice_state import keep_claim
        if not keep_claim(root, recipient_key, delivery_id, record, claim_owner, jobs=launch.jobs):
            continue
        from dispatch_supervision import CONTINUED_KEY, continue_for_parent
        continued = continue_for_parent(record, session_id=launch.session_id,
                                        recipient_kind="claude-parent-runtime")
        rendered = _bounded_receipt_text({**record, CONTINUED_KEY: continued} if continued else record)
        try:
            from dispatch_recipient_receipt import receipt_marker
            rendered += "\n" + receipt_marker(record, recipient_key)
        except (KeyError, TypeError, ValueError, pending_delivery.PendingDeliveryError):
            pass
        notices.append(rendered)
        if announced_records is not None:
            announced_records.append(record)
        if announced is not None:
            announced.append(delivery_id)
        if supervision_claims is not None and record.get("receipt", {}).get("kind") in {"supervision", "notice"}:
            supervision_claims.append((root, recipient_key, delivery_id, claim_owner))
        try:
            # Hook output/exit is ambiguous delivery. The native recipient
            # transcript owns receipt confirmation and shared ack_received.
            pending_delivery.mark_sent_ambiguous(
                root, recipient_key, delivery_id, claim_owner=claim_owner
            )
        except pending_delivery.PendingDeliveryError:
            pass
    return notices


def gate_wake_message(launch: Launch, notices: list[str], *, human_gate: bool,
                      resource_notice: bool = False) -> str:
    """The in-wait gate wake: bounded, typed, and explicit that the gate is
    answered, not harvested; the owner may still be waiting or may have paused
    at the gate."""

    import notice_text
    if not human_gate:
        return ((notice_text.text(
            "notice.resource_while_running",
            "Hearting resource notice while owner attempt_id={attempt_id} is still running; "
            "this is not the owner's completion, and its own completion will still wake this session. ",
            attempt_id=launch.attempt_id) if resource_notice else "") + " ".join(notices))
    return (notice_text.text(
        "notice.gate_wake",
        "Hearting human gate awaiting your decision (SD-123/129). Runtime gate receipt {receipt} "
        "The owner is waiting on `workflow-supervisor.py await-release` or has paused at the "
        "gate; either way it is answered, not harvested, and a release continues the work. Read the artifact named below (an interview file or frame summary) and show "
        "the [방향 확인] card in your reply. The gate's questions are already on the Hearting "
        "question board (the panel, Fleet and `hearting run questions`), where the person "
        "answers them; do not ask them again through another tool. An answer the person gives in "
        "conversation is recorded with "
        "`workflow-supervisor.py release --route <route file> --gate <name> --decision "
        "proceed|revise|stop [--answers <answers.json>]`. A release re-arms this "
        "hook for the owner's completion. Do not start or re-arm Background Bash, Monitor, "
        "liveness, or dispatch-wait, and do not emit a periodic progress recap. ",
        receipt=(f"schema=2 state=attention attempt_id={launch.attempt_id} armed={launch.armed} "
                 "owner=waiting-or-parked required_action=human-gate."))
        + " ".join(notices))


def no_arm_notice(payload: object, *, reason: str | None = None) -> int:
    """One typed notice when a start receipt proves `started=1` for this
    session but no hook process holds the attempt's arm claim.

    Arming stays fail-closed -- absence beats misattribution -- but the *loss*
    must be loud (fix candidate ③ of the 2026-08-24 quick-gap record): tell
    the launching session immediately that completion will not wake it. A
    start whose own stdout already reports failure keeps telling that story
    itself, and a filtered stdout that names no attempt cannot be judged
    here -- its row is armed by this or the next Bash call from the registry."""

    gate = _bash_call(payload)
    if gate is None:
        return 0
    inner, session = gate
    fields = _fields(_stdout(inner.get("tool_response")))
    started = "start" in fields.get("status", []) and "1" in fields.get("started", [])
    attempt_id = _single(fields, "attempt_id")
    if not started or attempt_id is None or _single(fields, "parent_session_id") != session:
        return 0
    if reason is None:
        jobs = _resolved_jobs(inner)
        if jobs is None:
            reason = "no-registry"
        else:
            existing = _read_arm(arm_path(jobs, attempt_id))
            if existing is None:
                reason = "unclaimed"
            else:
                refusal = _reclaim_refusal(existing, jobs, session)
                reason = refusal or "reclaimable"
    if reason in ArmRefusal.WATCHED:
        return 0
    message = (
        f"[dispatch-owner-rewake] schema=2 state=not-armed attempt_id={attempt_id} "
        f"reason={reason} — this owner start reported started=1 but the asyncRewake bridge "
        "did NOT arm, so its completion will not wake this session and no bridge is "
        "watching it. Watch this exact attempt once with: "
        f"{wait_command(attempt_id, agent_home=agent_home())} "
        "— do not wait for a wake that cannot arrive."
    )
    print(json.dumps({"systemMessage": message}, ensure_ascii=False, separators=(",", ":")))
    print(message, file=sys.stderr)
    return 2


def _record_carrier_exit(claim: ArmClaim, observation: dict[str, Any]) -> None:
    """Append diagnostics only; never replace an arm or affect its decision."""
    pending = [claim]
    while pending:
        held = pending.pop()
        pending.extend(held.predecessors)
        fd = -1
        try:
            row = {"schema": "carrier-exit/v1", "ended_at": datetime.now(timezone.utc).isoformat(),
                   "attempt_id": held.attempt_id, "session_id": held.session_id,
                   "arms": held.arms, "holder": list(held.holder), **observation}
            raw = (json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
            fd = os.open(held.path.with_suffix(".exits.jsonl"),
                         os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            if stat.S_ISREG(os.fstat(fd).st_mode):
                os.write(fd, raw)
        except (OSError, ValueError, TypeError):
            pass
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass


def _observe_carrier(launch: Launch, claim: ArmClaim, payload: Any) -> int:
    _retain_completion(launch, claim)
    observation: dict[str, Any] = {"wait_state": "starting", "reason": "carrier-return",
                                   "exit_code": 1, "exit_kind": "exception", "exit_text": ""}
    holder = {"launch": launch, "claim": claim}
    handlers = {}

    def terminated(signum, _frame):
        observation.update(reason=f"signal:{signal.Signals(signum).name}",
                           exit_code=-signum, exit_kind="signal", exit_text=str(signum))
        _record_carrier_exit(holder["claim"], observation)
        # Retain native signal termination and its raw subprocess return code.
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)

    for signum in (signal.SIGTERM, signal.SIGHUP):
        try:
            if signal.getsignal(signum) == signal.SIG_DFL:
                handlers[signum] = signal.signal(signum, terminated)
        except (OSError, ValueError):
            pass
    try:
        code = _run_carrier(launch, claim, payload, observation, holder)
        observation.update(exit_code=code, exit_kind="return", exit_text=str(code))
        return code
    except BaseException as exc:
        observation.update(reason=f"exception:{type(exc).__name__}", exit_text=str(exc)[:2048])
        if isinstance(exc, SystemExit):
            observation["exit_code"] = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
        elif isinstance(exc, KeyboardInterrupt):
            observation["exit_code"] = 130
        raise
    finally:
        _record_carrier_exit(holder["claim"], observation)
        for signum, handler in handlers.items():
            try:
                signal.signal(signum, handler)
            except (OSError, ValueError):
                pass


def _retain_completion(launch: Launch, claim: ArmClaim | None = None) -> bool:
    """The existing outer task runner retains the wake if this native hook ends first.
    False when it could not: native delivery then still owns this attempt."""
    try:
        return bool(peer_obligations.retain_registered_completion(
            launch.jobs, launch.attempt_id, launch.session_id, "claude-parent-runtime",
            holder=claim.holder if claim else None))
    except (OSError, ValueError, JoinContractError):
        return False


def main() -> int:
    try:
        payload: Any = json.load(sys.stdin)
    except (OSError, json.JSONDecodeError):
        return 0
    launch = parse_launch(payload)
    if launch is not None:
        # The receipt names a candidate; the registry row proves it (R1 B1).
        age = receipt_row_age(launch)
        if age is None:
            return no_arm_notice(payload, reason="row-identity-mismatch")
        claim = claim_arm(launch.jobs, launch.attempt_id, launch.session_id, fresh=age <= _arm_window())
        if isinstance(claim, ArmRefusal):
            # A watched attempt (live holder, spent gate wake, ended) is
            # someone else's wake; anything else is a loss and says so.
            return 0 if claim.watched else no_arm_notice(payload, reason=claim.reason)
    else:
        resolved = registry_launch(payload)
        if isinstance(resolved, ArmRefusal):
            return 0 if resolved.watched else no_arm_notice(payload, reason=resolved.reason)
        if resolved is None:
            return no_arm_notice(payload)
        launch, claim = resolved
    return _observe_carrier(launch, claim, payload)


def _announce_gate(launch: Launch, claim: ArmClaim, observation: dict[str, Any]) -> int | None:
    """Spend this process's one wake on the gate this owner raised; ``None``
    when another carrier beat us to every gate record."""

    import session_notice
    announced: list[str] = []
    supervision_claims: list[tuple[Path, str, str, str]] = []
    announced_records: list[dict] = []
    metadata = _row_metadata(launch.jobs, launch.attempt_id)
    if not metadata:
        return None
    with seat_handover.lineage_effect_lock(
            metadata, launch.jobs, launch.session_id) as current_owner:
        choice = _recipient_decision(launch)
        fresh_metadata = _row_metadata(launch.jobs, launch.attempt_id)
        if (not choice.allowed or not current_owner or not _holds_arm(claim) or not fresh_metadata
                or fresh_metadata.get("parent_sid") != metadata.get("parent_sid")):
            return None
        notices = _gate_notices(
            launch, attempt_only=True, settle="sent-ambiguous", announced=announced,
            supervision_claims=supervision_claims,
            announced_records=announced_records,
        )
        if not notices:
            return None
        observation.update(wait_state="gate", reason="human-gate-open")
        code = emit_receipt("attention", gate_wake_message(
            launch, notices, human_gate=any(is_human_gate_record(record)
                                          for record in announced_records),
            resource_notice=any(record.get("receipt", {}).get("kind") == "notice"
                                for record in announced_records) and not all(
                session_notice.capacity_live_notice(record.get("receipt"), "capacity resume: report live process", "report-to-user")
                for record in announced_records)), block=False)
        settle_arm(claim, "gate-wake-sent", gate_delivery_id=announced[0])
    # The native wake immediately runs UserPromptSubmit. Keeping
    # this exited carrier's 30s lease prevents that synchronous
    # sweep from consuming the warning, so every Bash call in a
    # short attention turn refuses to re-arm as `gate-open`.
    # Return only our supervision claims; the sweep owns the ACK.
    for state_root, recipient, delivery_id, claim_owner in supervision_claims:
        try:
            pending_delivery.release_claim(
                state_root, recipient, delivery_id, claim_owner=claim_owner
            )
        except (pending_delivery.PendingDeliveryError, OSError):
            pass
    return code


def _run_carrier(launch, claim, payload, observation, holder) -> int:
    interval = _bounded_number("AGENT_CLAUDE_REWAKE_INTERVAL_SECONDS", DEFAULT_INTERVAL_SECONDS, 1, 300)
    maximum = _bounded_number("AGENT_CLAUDE_REWAKE_MAX_SECONDS", DEFAULT_MAX_SECONDS, interval, 86_400)
    deadline = time.monotonic() + maximum
    holder.update(launch=launch, claim=claim)
    while True:
        launch, claim = holder["launch"], holder["claim"]
        try:
            _recipient_decision(launch)
            return _run_carrier_once(launch, claim, payload, observation, holder, deadline)
        except LineageMoved:
            observation.update(reason="arm-not-held-or-handed-away")
            return 0
        except LineageUnavailable as exc:
            launch, claim = holder["launch"], holder["claim"]
            observation.update(wait_state="unknown", reason=str(exc))
            if not _holds_arm(claim):
                return 0
            if time.monotonic() >= deadline:
                settle_arm(claim, "lapsed")
                return 0
            time.sleep(min(interval, max(0.0, deadline - time.monotonic())))


def _hold_for_network(launch, claim, interval, until):
    """Look again each interval until the ended attempt's replacement launches or `until` passes.

    Nothing but the network is awaited. A look known to be passing (`network_held`) is repeated
    too, unless another carrier took this wait over; any other refusal ends the hold by its name.
    None hands the failure to the parent as it stands."""
    _mark_arm(claim, wait="replacement-network-wait")
    try:
        while (remaining := until - time.monotonic()) > 0:
            _release_read_caches()
            time.sleep(min(max(interval, NETWORK_LOOK_SECONDS), remaining))
            try:
                successor = follow_replacement(launch, claim)
            except (DispatchContractError, OSError, ValueError) as exc:
                from dispatch_replacement import read_failed
                name = "" if read_failed(exc) else getattr(exc, "reason", type(exc).__name__)
                successor = ReplacementPending(launch.attempt_id, unanswered=not name, refused=name)
            if not isinstance(successor, ReplacementPending) or not (successor.network or successor.unanswered):
                return successor
            holder = (_read_arm(claim.path) or {}).get("holder")
            if holder not in (None, list(claim.holder)):
                return None
        return None
    finally:
        _mark_arm(claim, wait=None)


def _run_carrier_once(launch, claim, payload, observation, holder, deadline) -> int:
    root = agent_home()
    readiness = root / "utilities" / "dispatch-attempt-ready.py"
    if not readiness.is_file():
        # A helper missing from *this* call's agent home (release rotation, a
        # wrong AGENT_HOME) is a lapse, not an end: the next Bash call may
        # see a whole home again (review R1 B3).
        settle_arm(claim, "lapsed")
        wait_state = "bridge-error"
        observation.update(wait_state=wait_state, reason="readiness-helper-missing")
        state, message = classified_receipt(
            launch, wait_state, "readiness-helper-missing", root
        )
    else:
        interval = _bounded_number(
            "AGENT_CLAUDE_REWAKE_INTERVAL_SECONDS", DEFAULT_INTERVAL_SECONDS, 1, 300
        )
        maximum = _bounded_number(
            "AGENT_CLAUDE_REWAKE_MAX_SECONDS", DEFAULT_MAX_SECONDS, interval, 86_400
        )
        refused = ""
        while True:
            wait_state, wait_reason = wait_for_attempt(
                launch, readiness, gate_probe=lambda: _open_gate_pending(launch),
                deadline=deadline,
            )
            observation.update(wait_state=wait_state, reason=wait_reason)
            if wait_state in {"ready", "attention"}:
                try:
                    successor = follow_replacement(launch, claim)
                except (DispatchContractError, OSError, ValueError):
                    successor = None  # Preserve the exact original failure on refusal.
                if isinstance(successor, ReplacementPending) and successor.network:
                    observation["reason"] = "replacement-network-wait"
                    successor = _hold_for_network(launch, claim, interval,
                                                  deadline - min(NETWORK_HANDOVER_SECONDS, maximum // 10))
                    refused = getattr(successor, "refused", "")
                if isinstance(successor, ReplacementPending) and (successor.unanswered or successor.refused):
                    successor = None
                if isinstance(successor, ReplacementPending):
                    if time.monotonic() >= deadline:
                        wait_state, wait_reason = "timeout", "replacement-launch-pending"
                        break
                    time.sleep(min(interval, max(0.0, deadline - time.monotonic())))
                    continue
                if isinstance(successor, ArmRefusal):
                    observation["reason"] = successor.reason
                    settle_arm(claim, "ended" if successor.watched else "lapsed")
                    return 0 if successor.watched else no_arm_notice(payload, reason=successor.reason)
                if successor is not None:
                    launch, claim = successor
                    holder.update(launch=launch, claim=claim)
                    _retain_completion(launch, claim)
                    continue  # Same deadline; one registry-bound successor only.
                if _owner_status(launch) in {"open", "running"}:
                    # A transient attention (or a ready readout the current
                    # snapshot already contradicts) is not the owner's end: the
                    # row has taken no terminal edge, so this process's one
                    # wake must wait for the real completion. Same absolute
                    # deadline and interval as every other re-wait.
                    if time.monotonic() >= deadline:
                        wait_state, wait_reason = "timeout", f"owner-not-quiescent-after-{maximum}s"
                        break
                    if _open_gate_pending(launch):
                        wait_state, wait_reason = "gate", "human-gate-open"
                    else:
                        time.sleep(min(interval, max(0.0, deadline - time.monotonic())))
                        continue
            if wait_state not in {"gate", "left"}:
                break
            if not _holds_arm(claim) or _handed_away(launch):
                # A successor now owns this wait. Leave its gate untouched for
                # that session's next prompt or tool.
                observation["reason"] = "arm-not-held-or-handed-away"
                return 0
            if wait_state == "left":
                return _ended(claim, 0, terminal=True)
            # SD-129: the owner is alive at its gate. Wake the person now with
            # this process's one wake and record which gate record it spent
            # it on: once that record closes (the release retires it, or the
            # next-prompt sweep acks it) the next Bash call in this session
            # re-arms the wait (`registry_launch` -> `_reclaimable`). A probe
            # that another carrier beat to the record (nothing left to
            # announce) sleeps one interval and resumes waiting -- never a
            # tight loop (review round 1, B3).
            code = _announce_gate(launch, claim, observation)
            if code is not None:
                return code
            time.sleep(interval)
        if wait_state not in {"ready", "attention"}:
            settle_arm(claim, "lapsed")
        observation.update(wait_state=wait_state, reason=wait_reason)
        state, message = classified_receipt(launch, wait_state, wait_reason, root)
        if state == "attention":
            message += unstarted_replacement(refused)
            try:
                row = current_attempt_row(launch.jobs, launch.attempt_id)
                if row and row.metadata.get("replacement_original_attempt_id"):
                    node = re.sub(r"[^A-Za-z0-9_.:/-]", "?", row.metadata.get("route_node") or "owner")[:120]
                    message += f" Automatic replacement exhausted: {node} failed again; parent attention is required."
            except (JoinContractError, OSError):
                pass
    # `ended` is sealed only once the receipt has actually gone out (review
    # R2 B2), or once another carrier owns the completion: a crash between
    # classification and emission leaves the claim `waiting` under a dead
    # holder, so the next Bash call re-arms and the wake is delivered at
    # least once instead of never.
    #
    # Open gates ride the wake this process actually emits (SD-123 (8)(b))
    # and force the attention state. They are folded in *after* the
    # decision to emit (top review B1: a hook that lost the completion claim
    # used to claim-and-ack every gate for the recipient on its way to a
    # silent exit, so the gate was never announced by anyone), left
    # `sent-ambiguous` while the receipt goes out, and acked only after it
    # did (A59-3: a gate folded into a delivered terminal receipt is not
    # re-announced; one that was not delivered still is).
    if not _holds_arm(claim) or _handed_away(launch):
        # The window was cleared: the successor session re-armed this wait (or will receive the
        # durable record on its next prompt). This stale carrier must not speak into the new
        # conversation, and it leaves the record unclaimed for the session that now owns it.
        observation["reason"] = "arm-not-held-or-handed-away"
        return 0
    block = _attention_has_open_child(message)
    if block:
        # A live owned child is still open -- no delivery-owing terminal
        # transition has happened yet (§4.3.1 stamps intent only at
        # open|running -> done), so there is nothing to claim. This keeps
        # Claude from stopping prematurely; SD-111's claim gate does not
        # apply to it.
        return _emit_with_gates(launch, claim, state, message, block=True, owner_closed=wait_state == "ready")
    owing = _delivery_owing_row(launch)
    if owing is None:
        # Not (yet) a delivery-owing terminal completion -- still open/
        # running (timeout, bridge error) or a non-SD-111 row. Emit exactly
        # as before the claim gate existed; only a genuine delivery-owing
        # terminal notice is claim-gated.
        return _emit_with_gates(launch, claim, state, message, block=False, owner_closed=wait_state == "ready")
    win = _carrier_one_claim(launch, owing, arm=claim)
    hold_wait = 0.0
    record_step = float(_bounded_number(
        "AGENT_CLAUDE_REWAKE_INTERVAL_SECONDS", DEFAULT_INTERVAL_SECONDS, 1, 300))
    while win is None or isinstance(win, ClaimHeld):
        left = False
        if isinstance(win, ClaimHeld):
            # The sibling batch is incomplete: keep the arm and the record, wait
            # with a growing interval inside the overall cap, and keep the gate
            # probe alive. A hold never claims, acks, or expires anything.
            timeout_reason = "batch-hold-timeout"
            hold_wait = min(HOLD_MAX_SECONDS, max(hold_wait * 2, record_step))
            pause = hold_wait
        else:
            if not _record_missing(launch, owing):
                break
            # No record yet: the close's first call did not make one (the owner
            # closed itself while its process was still draining, or the result
            # is not yet approved). This carrier makes it, through the shared
            # creator that keeps an unapproved result from becoming a record, and
            # waits for the reason it names until the retained duty takes it over.
            made, left = _ask_for_record(launch)
            if made.path is not None:
                win = _carrier_one_claim(launch, owing, arm=claim)
                continue
            observation["reason"] = f"record-waiting:{made.reason}"
            if not made.wait:
                break
            timeout_reason = f"record-wait-timeout:{made.reason}"
            pause = record_step
        if time.monotonic() >= deadline:
            observation["reason"] = timeout_reason
            settle_arm(claim, "lapsed")
            return 0
        if not _holds_arm(claim) or _handed_away(launch):
            observation["reason"] = "arm-not-held-or-handed-away"
            return 0
        if _open_gate_pending(launch):
            code = _announce_gate(launch, claim, observation)
            if code is not None:
                return code
        if left:
            observation["reason"] = "record-left-to-retained-duty"
            return _ended(claim, 0, terminal=True)
        time.sleep(min(pause, max(0.0, deadline - time.monotonic())))
        win = _carrier_one_claim(launch, owing, arm=claim)
    if isinstance(win, ClaimDeferred):
        # The accepted claim defers this delivery, and this carrier is the only
        # bound wake the owner has. A reserved successor that never launched must
        # not leave the seat with no notice at all; the deferred record itself is
        # left pending (never claimed, acked or expired). A successor already past
        # the launch fence keeps the ordinary silent exit: the follow path owns
        # its completion.
        observation["reason"] = "completion-claim-unavailable"
        launched = _reserved_successor_launched(launch, owing)
        from dispatch_replacement import unchanged_failure_continuation
        if launched:
            return _ended(claim, 0, terminal=True)
        if unchanged_failure_continuation(launch.jobs, source_attempt_id=launch.attempt_id):
            # The end was seen before the continuation notice: this wake carries that notice instead.
            code = _announce_gate(launch, claim, observation) if _open_gate_pending(launch) else None
            return _ended(claim, 0, terminal=True) if code is None else code
        message += (
            " Runtime fact: a replacement is reserved for this owner and was not launched;"
            " `start` on the route continues it." if launched is False else
            " Runtime fact: a replacement is reserved for this owner; whether it launched"
            " could not be read. `start` on the route continues it if it did not."
        )
        return _emit_with_gates(launch, claim, state, message, block=False,
                                owner_closed=wait_state == "ready")
    if not isinstance(win, ClaimWin):
        # Another carrier holds (or already acked) the durable record: the
        # completion is delivered by it, so this attempt is finished here --
        # and the recipient's gates are that carrier's (or the sweep's) too.
        observation["reason"] = "completion-claim-unavailable"
        return _ended(claim, 0, terminal=True)
    binding = None
    if win.members:
        message = _batch_message(launch, win, message)
    else:
        try:
            record = pending_delivery.read(win.root, win.recipient_key, win.delivery_id)
            if record and record.get("claim_owner") == win.claim_owner:
                from dispatch_recipient_receipt import receipt_marker
                binding = receipt_marker(record, win.recipient_key)
        except (OSError, ValueError, TypeError, pending_delivery.PendingDeliveryError):
            binding = None
    emitted = False
    def before_emit():
        nonlocal emitted
        from dispatch_recipient_receipt import claimed_send_current, release_unsubmitted_claim
        members = win.members
        if not members or not all(claimed_send_current(win.root, win.recipient_key, record,
                win.claim_owner, "claude", launch.session_id, jobs=launch.jobs)
                for _delivery_id, record in members):
            for _delivery_id, record in members:
                release_unsubmitted_claim(win.root, win.recipient_key, record,
                                          win.claim_owner, launch.session_id)
            return False
        emitted = True
        return True
    try:
        exit_code = _emit_with_gates(launch, claim, state, message, block=False,
                                     owner_closed=True, receipt_binding=binding, before_emit=before_emit)
    except (LineageUnavailable, LineageMoved):
        from dispatch_recipient_receipt import release_unsubmitted_claim
        for _delivery_id, record in win.members:
            release_unsubmitted_claim(win.root, win.recipient_key, record,
                                      win.claim_owner, launch.session_id)
        raise
    if not emitted:
        return exit_code
    for delivery_id in (member_id for member_id, _record in win.members) if win.members else (win.delivery_id,):
        try:
            pending_delivery.mark_sent_ambiguous(
                win.root, win.recipient_key, delivery_id, claim_owner=win.claim_owner,
            )
        except pending_delivery.PendingDeliveryError:
            pass
    return exit_code


def _batch_message(launch: Launch, win: ClaimWin, message: str) -> str:
    """One wake for a whole ready batch: each kept member's own completion
    receipt line plus its binding marker. The caller's `message` is the
    receipt of this launch's own attempt."""

    from dispatch_recipient_receipt import receipt_marker
    root = agent_home()
    lines: list[str] = []
    for _delivery_id, record in win.members:
        attempts = record.get("attempt_ids") or []
        text = message if launch.attempt_id in attempts else ""
        if not text and len(attempts) == 1:
            try:
                text = classified_receipt(replace(launch, attempt_id=attempts[0]), "ready", "batch-member", root)[1]
            except (DispatchContractError, JoinContractError, OSError, ValueError):
                text = ""
        if not text:
            text = _bounded_receipt_text(record)
        try:
            text += "\n" + receipt_marker(record, win.recipient_key)
        except (KeyError, TypeError, ValueError, pending_delivery.PendingDeliveryError):
            pass
        lines.append(text)
    return "\n".join(lines)


def _emit_with_gates(
    launch: Launch, claim: ArmClaim, state: str, message: str, *, block: bool,
    owner_closed: bool = False, receipt_binding: str | None = None, before_emit=None,
) -> int:
    """Fold the recipient's open gates into a bound receipt and emit it.

    The arm is sealed after output, while delivery remains recoverable until
    exact native recipient evidence settles it through the shared CAS.
    """

    metadata = _row_metadata(launch.jobs, launch.attempt_id)
    if not metadata:
        raise LineageUnavailable("attempt-row-unreadable")
    with seat_handover.lineage_effect_lock(metadata, launch.jobs, launch.session_id) as owner:
        choice = _recipient_decision(launch)
        if not choice.allowed or not _holds_arm(claim):
            raise LineageMoved()
        if not owner:
            raise LineageUnavailable("lineage-effect-unavailable")
        return _emit_with_gates_locked(launch, claim, state, message, block=block,
                                      owner_closed=owner_closed, receipt_binding=receipt_binding,
                                      before_emit=before_emit)


def _emit_with_gates_locked(launch, claim, state, message, *, block, owner_closed=False,
                            receipt_binding=None, before_emit=None):
    # The owner's own outcome, read before any gate is folded in (top review
    # R2-M1): a gate belongs to whoever raised it and only changes what this
    # receipt *displays*. Letting it also decide this claim sealed a timed-out
    # or helper-less wait as `ended`, so the owner -- still open -- could never
    # be re-armed and its completion never woke the session again.
    # `attention` is a display class, not proof the owner ended: only a
    # receipt whose snapshot read the owner row past open/running, or a
    # readiness helper that proved terminal quiescence, seals `ended`.
    terminal = state in TERMINAL_STATES and (owner_closed or _owner_closed(message))
    gates = _gate_notices(launch, settle="sent-ambiguous")
    if gates:
        state = "attention"
        message = (
            message
            + " Current runtime notices: "
            + " ".join(gates)
        )
    if receipt_binding:
        message += "\n" + receipt_binding
    if before_emit is not None and not before_emit():
        return _ended(claim, 0, terminal=False)
    exit_code = emit_receipt(state, message, block=block)
    return _ended(claim, exit_code, terminal=terminal)


def _ended(claim: ArmClaim, exit_code: int, *, terminal: bool) -> int:
    """Seal the claim after the receipt is out: `ended` for a terminal wake,
    `lapsed` for a non-terminal bridge state a later call may retry."""

    settle_arm(claim, "ended" if terminal else "lapsed")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
