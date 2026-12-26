"""Normalized cross-harness schema + shared helpers (zero-dep, stdlib only).

`Session` / `DispatchJob` are the harness-agnostic rows the render layer consumes.
Collectors fill them; no harness-specific logic lives here. Any field a harness
cannot provide stays `None` and renders as `—` (an explicit "not available",
never blank, per the PRD missing-cell rule).
"""
import hashlib
import json
import math
import os
import re
import tempfile
import time
from dataclasses import dataclass, field, asdict, fields, is_dataclass
from typing import Optional, TypedDict

from . import gitinfo


# --- shared time helpers (ps etime parsing + human format) ---
def etime_to_min(et):
    """ps etime ([[DD-]HH:]MM:SS) → whole minutes (int)."""
    et = (et or "").strip()
    if not et:
        return 0
    days = 0
    if "-" in et:
        d, et = et.split("-", 1)
        try:
            days = int(d)
        except ValueError:
            days = 0
    try:
        nums = [int(p) for p in et.split(":")]
    except ValueError:
        return 0
    while len(nums) < 3:
        nums.insert(0, 0)
    hh, mm = nums[-3], nums[-2]
    return days * 1440 + hh * 60 + mm


def fmt_min(m):
    """minutes → '20m' / '5h 20m' / '19d 4h' (rolls over to days past 24h); None/invalid → '—'.

    F-76 (user 2026-08-14 "시간 분 초 사이에 한칸 띄우자"): the units are separated by a
    space. This carries real weight now that the elapsed value lost its `⏳` prefix — the
    space is what still reads the value as a DURATION rather than a bare identifier, so it
    is part of the same change, not cosmetics.
    """
    if m is None:
        return "—"
    try:
        m = int(m)
    except (TypeError, ValueError):
        return "—"
    if m < 0:
        return "—"
    if m < 60:
        return f"{m}m"
    h, mm = divmod(m, 60)
    if h < 24:
        return f"{h}h {mm:02d}m"
    d, hh = divmod(h, 24)
    return f"{d}d {hh}h"


def dash(v, fmt=None):
    """Render helper: None/'' → '—', else fmt(v) or str(v)."""
    if v is None or v == "":
        return "—"
    return fmt(v) if fmt else str(v)


# 4-state herdr vocabulary (+ stale/dead/unused) — single source for render coloring.
LIVENESS_STATES = ("working", "idle", "unused", "blocked", "done", "stale", "dead", "unknown")
INTERACTION_KINDS = ("decision", "approval", "permission", "elicitation")

# Fleet's existing completed dispatch-row afterglow, shared with native shell
# task rows so readers and consumers use the same display lifetime.
DONE_AFTERGLOW_MIN = 15
CURRENT_SHELL_EVIDENCE_MAX_AGE_S = 120


def display_shell_jobs(jobs, *, now=None):
    """Select visible shell rows without mutating the native reader's cache.

    Only completed tasks with a valid, known completion age can age out. Live,
    pending, unknown, or untimed terminal work stays visible because elapsed
    observation time is not completion evidence.
    """
    now = time.time() if now is None else now
    if (not isinstance(now, (int, float)) or isinstance(now, bool)
            or not math.isfinite(now) or now < 0):
        now = time.time()
    keep = []
    max_age = DONE_AFTERGLOW_MIN * 60
    for job in jobs or ():
        if not isinstance(job, dict) or job.get("lifecycle_state") != "completed":
            keep.append(job)
            continue
        state = job.get("completion_time_state")
        completed = job.get("completed_at")
        if (state not in (None, "valid")
                or not isinstance(completed, (int, float)) or isinstance(completed, bool)
                or not math.isfinite(completed) or completed < 0 or completed > now):
            keep.append(job)
            continue
        started = job.get("started_at")
        if (isinstance(started, (int, float)) and not isinstance(started, bool)
                and math.isfinite(started) and completed < started):
            keep.append(job)
            continue
        if now - completed <= max_age:
            keep.append(job)
    def display_rank(job):
        if not isinstance(job, dict):
            return 1
        state = job.get("lifecycle_state")
        if state == "running":
            return 0
        if state == "completed":
            return 2
        return 1

    # Keep each semantic group's source order stable while ensuring retained
    # unknown-time history cannot push current or unresolved work below it.
    return [job for _index, job in sorted(
        enumerate(keep), key=lambda pair: (display_rank(pair[1]), pair[0]))]


def current_background_shell_jobs(jobs, *, now=None):
    """Select exact, currently evidenced background jobs without changing history.

    The 120-second window applies to native-event evidence, not task age. Exact
    process and native-query evidence is stamped when observed and therefore
    remains usable for quiet long-running tasks while observations continue.
    """
    def finite_epoch(value):
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            return None
        try:
            value = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return value if math.isfinite(value) and value >= 0 else None

    now = finite_epoch(time.time() if now is None else now)
    if now is None:
        return []

    terminal_statuses = {
        "completed", "complete", "exited", "failed", "error", "cancelled",
        "canceled", "stopped", "timed_out", "timeout",
    }
    grouped = {}
    terminal_ids = set()
    for job in jobs or ():
        if not isinstance(job, dict):
            continue
        harness = job.get("harness")
        session_id = job.get("session_id")
        source_generation = job.get("source_generation")
        source_locator = job.get("source_locator")
        native_id = job.get("native_id")
        attempt_id = job.get("attempt_id")
        native_id_kind = job.get("native_id_kind")
        if not all(isinstance(value, str) and value for value in (
                harness, session_id, source_generation, source_locator, native_id)):
            continue
        if ((attempt_id is not None and not isinstance(attempt_id, str))
                or (native_id_kind is not None and not isinstance(native_id_kind, str))):
            continue
        identity = (harness, session_id, attempt_id or "",
                    source_generation, source_locator,
                    native_id_kind or "", native_id)
        status = str(job.get("native_status") or "unknown").lower()
        terminal = (job.get("lifecycle_state") == "completed"
                    or status in terminal_statuses
                    or job.get("completed_at") is not None
                    or (isinstance(job.get("exit_code"), int)
                        and not isinstance(job.get("exit_code"), bool)))
        if terminal:
            terminal_ids.add(identity)
            continue
        if (job.get("background_state") != "confirmed"
                or not isinstance(job.get("background_source"), str)
                or not job.get("background_source")
                or job.get("current_generation_valid") is not True
                or job.get("current_execution_state") != "running"
                or job.get("process_state") == "dead"):
            continue
        source = job.get("current_execution_source")
        evidence_at = finite_epoch(job.get("current_execution_at"))
        if not isinstance(source, str) or not source:
            continue
        if (evidence_at is None or evidence_at > now
                or now - evidence_at > CURRENT_SHELL_EVIDENCE_MAX_AGE_S):
            continue
        candidate = dict(job)
        started = finite_epoch(candidate.get("started_at"))
        if started is not None and started <= now:
            candidate["elapsed_s"] = max(0, int(now - started))
            rank_time = float(started)
        else:
            candidate["elapsed_s"] = None
            rank_time = float(evidence_at)
        candidate["current_execution_at"] = float(evidence_at)
        previous = grouped.get(identity)
        if previous is None or candidate["current_execution_at"] > previous[0]:
            grouped[identity] = (candidate["current_execution_at"], rank_time, candidate)

    eligible = [entry for identity, entry in grouped.items() if identity not in terminal_ids]
    eligible.sort(key=lambda entry: (-entry[1], tuple(str(part) for part in (
        entry[2].get("harness"), entry[2].get("session_id"),
        entry[2].get("attempt_id") or "", entry[2].get("source_generation"),
        entry[2].get("source_locator"), entry[2].get("native_id_kind") or "",
        entry[2].get("native_id")))))
    return [entry[2] for entry in eligible]

# Stable public name consumed by Fleet, the progress watchdog, liveness and
# registry reconciliation.  Keeping the exact-attempt verdict here prevents
# each surface from growing a subtly different PID/start-time classifier.
ATTEMPT_CLASSIFIER_SOURCE = "tools.fleet.model.classify_attempt_evidence"
PROGRESS_PHASES = ("launch", "analysis", "tool", "file-write", "test", "artifact", "terminal")


class ShellJob(TypedDict, total=False):
    """Additive, evidence-separated projection of one native background shell task."""
    harness: str
    session_id: str
    attempt_id: Optional[str]
    source_generation: str
    source_locator: str
    native_id: str
    native_id_kind: Optional[str]
    native_record_kind: Optional[str]
    native_record_kinds: list[str]
    background_state: Optional[str]
    background_source: Optional[str]
    background_reason: Optional[str]
    identity_link_state: Optional[str]
    native_call_id: Optional[str]
    native_task_id: Optional[str]
    native_run_id: Optional[str]
    native_task_type: Optional[str]
    continuation_handle: Optional[str]
    command: Optional[str]
    command_display: Optional[str]
    command_display_source: Optional[str]
    command_source: Optional[str]
    command_reason: Optional[str]
    description: Optional[str]          # Claude Bash ``description``, redacted as the command is
    cell_id: Optional[str]              # Codex 0.171 ``exec`` cell, and when it answered running
    cell_yield_at: Optional[float]
    cell_exit_code: Optional[int]       # its named command's code, separate from the cell's lifecycle
    started_at: Optional[float]
    start_source: Optional[str]
    native_event_at: Optional[float]
    observed_at: Optional[float]
    current_execution_state: Optional[str]
    current_execution_source: Optional[str]
    current_execution_reason: Optional[str]
    current_execution_at: Optional[float]
    current_generation_valid: Optional[bool]
    completed_at: Optional[float]
    completion_time_source: Optional[str]
    completion_time_state: Optional[str]
    completion_time_reason: Optional[str]
    exit_code: Optional[int]
    exit_code_source: Optional[str]
    native_status: str
    lifecycle_state: str
    process_state: str
    process_reason: Optional[str]
    process_identity: Optional[dict]
    output_path: Optional[str]
    output_size: Optional[int]
    output_tail: list[str]              # the output file's last lines, read when its size changed
    output_identity: Optional[dict]
    native_output_observed: Optional[bool]
    native_output_cursor: Optional[int]
    native_output_size: Optional[int]
    native_output_truncated: Optional[bool]
    native_status_source: Optional[str]
    output_coverage: str
    output_reason: Optional[str]
    last_output_at: Optional[float]
    last_output_observed_at: Optional[float]
    quiet_since: Optional[float]
    quiet_suspected: bool
    observation_state: Optional[str]
    observation_reason: Optional[str]


def _public_value(value):
    """Serialize additive Fleet values without exposing private evidence caches."""
    if is_dataclass(value):
        payload = {}
        for f in fields(value):
            if f.name.startswith("_"):
                continue
            item = getattr(value, f.name)
            if f.name == "shell_jobs":
                item = display_shell_jobs(item)
            payload[f.name] = _public_value(item)
        if value.__class__.__name__ == "WorkProjection":
            ambiguity = payload.get("ambiguity")
            payload["ambiguity"] = [] if ambiguity is None else (
                ambiguity if isinstance(ambiguity, list) else [ambiguity]
            )
        return payload
    if isinstance(value, dict):
        return {key: _public_value(item) for key, item in value.items()
                if not str(key).startswith("_")}
    if isinstance(value, (list, tuple)):
        return [_public_value(item) for item in value]
    return value


@dataclass(frozen=True)
class ContextProjection:
    """Public, display-only context telemetry.

    Shape is intentionally fixed to ``used_pct``, ``band`` and ``source``.  The
    private evidence used to validate freshness and ordering never crosses this
    boundary.
    """
    used_pct: Optional[int] = None
    band: str = "unknown"
    source: str = "unknown"

    def to_dict(self):
        payload = _public_value(self)
        if payload.get("degradation") is None:
            payload.pop("degradation", None)
        return payload


@dataclass(frozen=True)
class ContextEvidence:
    """Private context sample used by the source-agnostic resolver."""
    used_pct: Optional[int] = None
    source: str = "unknown"
    sequence: Optional[tuple] = None
    source_head_sequence: Optional[tuple] = None
    observed_at: Optional[float] = None
    fresh_until: Optional[float] = None
    invalid_reason: Optional[str] = None


@dataclass(frozen=True)
class ProgressProjection:
    """Stable public progress shape: completed and total node counts."""
    done: int = 0
    total: int = 0

    def to_dict(self):
        return _public_value(self)


@dataclass(frozen=True)
class ActiveNodeProjection:
    """Stable public shape for one active route node."""
    id: str
    depends_on: tuple = ()
    level: Optional[int] = None
    unit: Optional[str] = None
    unit_choices: tuple = ()
    gate: Optional[str] = None
    write_scope: Optional[str] = None
    state: Optional[str] = None
    progress: Optional[dict] = None
    parallel_group: Optional[str] = None
    replica_group: Optional[str] = None  # one-window route compatibility alias
    model_profile: Optional[str] = None
    perspective: Optional[str] = None
    degradation: Optional[dict] = None

    def to_dict(self):
        payload = _public_value(self)
        if payload.get("degradation") is None:
            payload.pop("degradation", None)
        return payload


@dataclass(frozen=True)
class WorkProjection:
    """One fail-closed orchestration projection shared by every Fleet surface."""
    source: str = "none"
    route_id: Optional[str] = None
    route_hash: Optional[str] = None
    route_node: Optional[str] = None
    attempt_id: Optional[str] = None
    assigned_contract: Optional[str] = None
    unit: Optional[str] = None
    stage_label: Optional[str] = None
    node_state: Optional[str] = None
    active_nodes: tuple = ()
    progress: Optional[ProgressProjection] = None
    # None retains a legacy/full-route projection; () means no assigned nodes.
    # The complete route remains in _route_view for the independent overview.
    scope_node_ids: Optional[tuple] = None
    ambiguity: Optional[str] = None
    _route_view: Optional[dict] = field(default=None, repr=False, compare=False)
    report_verification: Optional[dict] = field(default=None, compare=False)
    result: Optional[dict] = None  # recorded task result and event time; never file mtime
    # The first fast pass left this row's route details for the detail pass: an
    # absent _route_view then means "not read yet", never "no route record".
    _details_deferred: bool = field(default=False, repr=False, compare=False)
    # A detail pass tried this row and did not bring its route (an error, a timeout or a
    # part of the rows): still unknown, but no longer "to come" (_details_deferred is off).
    _details_unread: bool = field(default=False, repr=False, compare=False)

    def to_dict(self):
        payload = _public_value(self)
        if payload.get("report_verification") is None:
            payload.pop("report_verification", None)
        if payload.get("result") is None:
            payload.pop("result", None)
        # Public v16 shape is an array so future resolver diagnostics can be
        # additive without changing the JSON type.  Keep the scalar internal
        # storage compatible with existing constructors and comparisons.
        value = payload.get("ambiguity")
        payload["ambiguity"] = [] if value is None else (
            value if isinstance(value, list) else [value]
        )
        return payload


def project_of(cwd):
    """Grouping key for the render v2 cwd-project groups — one group per parent repo.

    Git's common directory identifies the parent repository regardless of where
    a linked worktree lives (including `<repo>/.worktrees/<name>`). Git metadata
    is read by the same resolver as the branch/location telemetry; no subprocess.
    Temporary drill repositories retain their `drill:<case>` display label.

    When Git metadata is unavailable, path rules remain two-pass, outermost-first:
    `-wt` outranks `_worktrees`, then `.worktrees` names its enclosing folder,
    else use the basename with a trailing `.broken*` marker stripped.
    """
    if not cwd:
        return "(unknown)"
    cwd = os.fspath(cwd)
    try:
        _linked, common = gitinfo.resolve_gitdir(cwd)
    except (OSError, ValueError):
        common = None
    repo = os.path.dirname(common) if common and os.path.basename(common) == ".git" else None
    grouping_cwd = repo or cwd
    parts = [p for p in grouping_cwd.rstrip("/").split("/") if p]
    # Group each temporary drill repository and its worktrees as one drill:<case> card.
    temp_root = os.path.realpath(tempfile.gettempdir()).rstrip("/") + "/"
    if grouping_cwd.startswith(("/tmp/", temp_root)):
        for comp in parts:
            m = re.match(r"^drill-(.+)-[^-/]+$", comp)
            if m:
                return "drill:" + m.group(1)
    if repo:
        return os.path.basename(repo) or "(root)"
    # pass 1 (outermost-first): `-wt` suffix — takes precedence over `_worktrees`.
    for comp in parts:
        if len(comp) > 3 and comp.endswith("-wt"):
            return comp[: -len("-wt")]
    # pass 2 (outermost-first): `_worktrees` suffix.
    for comp in parts:
        if len(comp) > len("_worktrees") and comp.endswith("_worktrees"):
            return comp[: -len("_worktrees")]
    for index, comp in enumerate(parts):
        if comp == ".worktrees" and index:
            return parts[index - 1]
    # fallback: basename, with a trailing `.broken*` marker stripped.
    base = parts[-1] if parts else ""
    base = re.sub(r"\.broken.*$", "", base)
    return base or "(root)"


@dataclass
class Session:
    """One live harness session (backbone = one per matched process)."""
    harness: str                       # claude | codex | opencode
    pid: int
    cwd: str = ""
    orphan: bool = False               # /proc/<pid>/cwd had ' (deleted)' (worktree gone)
    app_server: bool = False           # codex app-server companion (procscan-detected — see collectors/procscan.py)
    managed_dir: Optional[str] = None  # managed-codex session state dir parsed from argv (join key
                                       # between a `--remote` TUI client and its `app-server` peer)
    is_child: bool = False             # worker/headless child marker — shown as a dispatch row under its parent, not as a top-level session
    detached: bool = False             # running in a tmux session with no client attached (backgrounded) — distinct from idle
    elapsed_min: int = 0               # ps etime
    # --- enrichment (None = harness doesn't expose it → render '—') ---
    session_id: Optional[str] = None
    process_role: str = "unknown"       # common observation: conversation | registered-worker | session-backend | service
    session_identity_evidence: Optional[dict] = None
    slug: Optional[str] = None
    title: Optional[str] = None        # last successful Fleet subject title; native titles are not fallbacks
    title_ts: Optional[float] = None   # exact sidecar title event time, independent of activity
    model: Optional[str] = None
    effort: Optional[str] = None
    # The runtime DID report an effort token, but it was the uninformative
    # "default"/"inherit" kind (`_EMPTY_EFFORT`) — so `effort` stays None and this
    # says "the runtime chose its own default" rather than "we know nothing".
    # Distinguishes the two honest blanks the effort cell otherwise renders alike.
    effort_default: bool = False
    ctx_pct: Optional[int] = None      # context window used %
    rl_5h: Optional[int] = None        # legacy fixed 5h slot (Claude + old Codex payloads)
    rl_7d: Optional[int] = None        # legacy fixed 7d slot (Claude + old Codex payloads)
    rl_ms: Optional[list] = None       # model-scoped buckets [[label, pct], ...]
    rl_rs: Optional[tuple] = None      # (reset_epoch_5h, reset_epoch_7d) — ↻ countdown in the meters
    rl_windows: Optional[list] = None  # dynamic account windows [[label, pct, reset_epoch], ...]; preferred over rl_5h/rl_7d when present
    cost: Optional[float] = None
    tokens: Optional[int] = None
    # Token-budget telemetry is explicit because legacy ``tokens`` is not
    # cross-harness comparable (Codex=current context; Claude/OpenCode=cumulative).
    active_context_tokens: Optional[int] = None
    context_window_tokens: Optional[int] = None
    context_display_window_tokens: Optional[int] = None
    context_policy: Optional[dict] = None
    compaction_pressure: Optional[dict] = None
    session_input_tokens: Optional[int] = None
    session_cached_input_tokens: Optional[int] = None
    session_output_tokens: Optional[int] = None
    session_reasoning_output_tokens: Optional[int] = None
    session_total_tokens: Optional[int] = None
    status: Optional[str] = None        # raw harness status (claude idle/shell/busy)
    _resume_attention: Optional[str] = field(default=None, repr=False)
    task_lifecycle: Optional[str] = None  # exact Codex task_started/task_complete/turn_aborted
    # F-47 (v30) — owned exec evidence, additive. `exec_child` = what this session's
    # long-lived tool call is doing ({'pid','comm','kind','etime_s','leaf_etime_s',
    # 'child_pid'}, collectors/procscan.py — `etime_s` is the CALL's elapsed);
    # `exec_tool` = a Codex rollout tool_call with no matching output yet ({'name','command'}).
    # Both are None when there is no evidence — never a guess (prd.md:263).
    exec_child: Optional[dict] = None
    exec_tool: Optional[dict] = None
    # Per-call background shell observations are independent of parent liveness.
    # Empty means no exact native task was found; unknown process/output facts
    # remain explicit on each task instead of falling back to the legacy badge.
    shell_jobs: list[ShellJob] = field(default_factory=list)
    shell_job_observation: Optional[dict] = None
    # Exact privacy-minimal decision/approval evidence. Content is impossible
    # in the sidecar schema; only kind/source/time reach this public projection.
    interaction_state: Optional[dict] = None
    # Additional privacy-minimal waits from independent exact evidence sources.
    interaction_observations: list = field(default_factory=list)
    mtime: Optional[float] = None       # newest transcript/db mtime (epoch sec) for liveness
    liveness: str = "unknown"
    # --- F-25/F-26 registry first-class fields (all Optional → absent harness = None) ---
    proc_start: Optional[str] = None       # ACTUAL /proc/<pid>/stat field 22 (clock ticks, str)
    registry_proc_start: Optional[str] = None  # registry's procStart CLAIM — mismatch vs
                                           # proc_start = the pid was recycled (PID-reuse guard)
    started_at: Optional[float] = None     # registry startedAt (epoch sec)
    updated_at: Optional[float] = None     # registry updatedAt (epoch sec)
    registry_name: Optional[str] = None    # registry `name` — explicit name chain link (slug also carries it)
    runtime_name: Optional[str] = None     # F-99a ①②-tier canonical name (session_handle.resolve_display_inputs)
    kind: Optional[str] = None             # registry `kind` (interactive/...)
    provenance: Optional[str] = None       # best-effort launcher lineage: herdr|terminal|vscode|worker
    # F-100a — the 2-hex suffix of the harness's derived `<cwd basename>-<xx>` name
    # (`hearting-46` → `46`), snapshot on first sight so a later user rename keeps it.
    # None = the harness mints no such name (Codex/OpenCode today) → blank chip cells.
    session_tag: Optional[str] = None
    # F-100b — herdr attachment: True = listed by `herdr agent list` right now; False =
    # herdr answered and this (id-verified) session is not in its list; None = no
    # evidence either way (herdr absent/unreachable, or an unverified-id harness).
    herdr_attached: Optional[bool] = None
    # aedd50 — where this session's pane sits, display only: Herdr
    # `<workspace>:<tab>·<pane>` or tmux `<session>:<window>.<pane>`, and which
    # multiplexer that is. `pane_corner` is set on a `⚑` pane alone: whether it is
    # its tab's top-left pane (what `hearting run pane tidy` arranges); None = unread.
    pane_location: Optional[str] = None
    multiplexer: Optional[str] = None
    pane_corner: Optional[bool] = None
    # The tmux pane id (``%12``) and the tmux server socket it was read on ("" = tmux's
    # default server): Fleet's open-pane press moves that pane on that server only.
    tmux_pane: Optional[str] = None
    tmux_server: Optional[str] = None
    # F-100c — steward flag (depth −1 role): True when this session's marker (under the
    # dispatch state root's `peer-steward/`) holds role evidence — `steward on`
    # (source=explicit), a `wait`/`watch` that observed a real target (source=watch) or a
    # `start` that launched the target (source=start). No send is evidence, not even a
    # SendMessage with `notify_when_idle` (which the ledger records as `kind=watch`).
    # `steward_targets` = the evidence entries only, [{harness, session_id, name, kind,
    # ts, source}].
    steward: bool = False
    steward_targets: Optional[list] = None
    state_evidence: Optional[dict] = None  # F-25 classifier verdict + inputs (additive; --json via asdict)
    branch: Optional[str] = None        # git branch override — demo fixtures; None = compute from cwd
    branch_ahead: Optional[int] = None  # additive background git telemetry
    branch_behind: Optional[int] = None
    worktree_count: int = 0             # snapshot-owned; render never scans .git/worktrees
    peer_sent_1h: int = 0                 # F-98a snapshot-owned; render never reads the ledger
    peer_recv_1h: int = 0
    peer_last_recv: Optional[dict] = None # {from_name, from_session_id, from_harness, kind, age_min} — NO summary, NO body
    # Symmetric send side of the same projection: the receive strip alone made the board
    # say who talked to you but never who you talked to. Same shape, `to_*` keys.
    peer_last_sent: Optional[dict] = None # {to_name, to_session_id, to_harness, kind, age_min}
    peer_obligations: Optional[list] = None # body-free pending watch/message/delay/retire status
    # Private bounded display facts; excluded from public JSON/export and repr.
    _prompt_display: Optional[dict] = field(default=None, repr=False)
    # Prior session ids this same live process still answers to after a resume/fork
    # (`session_registry.session_aliases`). DISPLAY JOIN ONLY — never a ledger address,
    # a `report-agent-session` value, or a completion/wake recipient.
    session_aliases: Optional[list] = None
    # Shell-host upgrade fact for the overview (display only): this window's
    # host runs an older release than its launch path names.
    old_shell: bool = False
    shell_upgrade_reason: Optional[str] = None
    claimed_tag: Optional[str] = None
    # Reverse of `steward_targets`: the sessions whose steward marker names THIS session.
    # Derived from the same read-only markers, so a target can finally show who watches it.
    steward_parents: Optional[list] = None
    # The goals this session is in the team of (a supervisor declared it: `goals` on a marker's target, not ended):
    # [{goal, stewards: [{harness, session_id}], members: [...]}], each team whole.
    goal_teams: Optional[list] = None
    mem_worker: bool = False   # Memory worker or title refresher; summarized and hidden by default.
    # F-29 (v9, prd.md:290-295) — enrichment ONLY, never a session-existence signal (prd.md:291).
    # None = source absent/unconfirmed (honest gap, prd.md:292's "no guessing"); [] = source
    # checked, no sub-agents running.
    subagents: Optional[list] = None
    # F-16/F-17 merge (사용자 2026-07-19): live one-sentence status from the same haiku call
    # that produces the title — None = no fresh sidecar summary (render stays silent, F-13).
    summary: Optional[str] = None
    # F-63: sidecar write time of `summary` — render appends an aged `⏳<elapsed>` tag
    # past the live window. None with a summary = age unknown, no tag (additive).
    summary_ts: Optional[float] = None
    # v16 additive evidence and projections.  Underscored values are private caches.
    route_file: Optional[str] = None
    route_id: Optional[str] = None
    route_hash: Optional[str] = None
    route_node: Optional[str] = None
    attempt_id: Optional[str] = None
    assigned_contract: Optional[str] = None
    unit: Optional[str] = None
    worker_type: Optional[str] = None
    owner: Optional[str] = None
    model_role: Optional[str] = None
    context: Optional[ContextProjection] = None
    work_projection: Optional[WorkProjection] = None
    cap_grounding: Optional[dict] = None   # {capability, mode?, intensity?} for an inline entry
                                            # session (capability-grounding marker); None otherwise.
    route_chain: Optional[dict] = None     # F-<next> assembled session route chain (route_chain.py
                                            # assemble()'s return shape); None outside its writer harnesses.
    association_ambiguity: Optional[str] = None
    _context_evidence: Optional[ContextEvidence] = field(default=None, repr=False, compare=False)
    _refresh_source: Optional[dict] = field(default=None, repr=False, compare=False)
    # In-progress tidy stage sentence for this exact window (display only):
    # set by the collectors pass from session_tidy.stage_notice_display when
    # no finished tidy result is waiting; "" everywhere else.
    tidy_stage: str = ""

    def to_dict(self):
        payload = _public_value(self)
        if not self.tidy_stage:
            payload.pop("tidy_stage", None)
        return payload


@dataclass
class SubAgent:
    """F-29 (v9) — one sub-agent/child-session row observed under a parent Session.

    additive-only: this dataclass plus `Session.subagents` and
    `DispatchJob.subagents` are the entire F-29 surface; existing field shapes remain
    unchanged (prd.md:294 zero-regression contract).
    """
    agent_type: Optional[str] = None    # harness-reported sub-agent/type label; None = unknown
    active: bool = True                 # False = completed (dim, hidden unless `a` toggled)
    started_at: Optional[float] = None  # epoch sec, when available
    source: Optional[str] = None        # opencode-db | claude-sidechain | codex-state-db
    # Execution-budget observation (사용자 2026-07-29): which tier this sub-agent
    # actually runs on. None = source exposes no model/effort (honest gap,
    # prd.md:292 "no guessing") — currently only claude-sidechain fills these,
    # via the subagents/*.meta.json toolUseId join.
    model: Optional[str] = None         # resolved model id (or requested alias fallback)
    effort: Optional[str] = None        # reasoning effort level observed in the transcript
    # When a completed sub-agent actually FINISHED (사용자 2026-07-29: '언제
    # 끝났는지' — total runtime and time-asleep are different questions).
    # Claude: tool_result/task-notification timestamp, else the sub-agent
    # transcript's mtime; Codex: the thread's updated_at. None for active
    # entries and sources without a completion signal (honest gap).
    ended_at: Optional[float] = None    # epoch sec of completion, when observable

    def to_dict(self):
        return asdict(self)


@dataclass
class DispatchJob:
    """One headless dispatch job (autopilot-*/loops process, or jobs.log row)."""
    key: str                            # pipe key: autopilot-code / oncall / ...
    interaction_observations: list = field(default_factory=list)
    stage: Optional[str] = None         # plan | exec | test | done (live_stage)
    residue_pids: Optional[list] = None  # tagged pids a finished worker left running (display only)
    mode: Optional[str] = None          # legacy overloaded --mode value (read-only)
    capability_mode: Optional[str] = None  # entry capability behavior (dev/debug/...)
    worker_mode: Optional[str] = None   # non-owner family/mode compatibility projection
    mode_axis_conflict: bool = False    # owner/stage or canonical/legacy contradiction
    qa: Optional[str] = None            # --qa value
    pid: Optional[int] = None           # observer-authoritative dispatch pid; None when a registry pid
                                        # belongs to another namespace without a verified mapping
    proc_start: Optional[str] = None    # authoritative /proc/<pid>/stat field 22 — the other half of the pid's
                                        # identity. F-27 refuses to signal without it, so a job row
                                        # is only a kill target when this is filled alongside pid.
    pid_scope: Optional[str] = None     # namespace-local for dispatch-depth-2 launches whose recorded PID
                                        # is only meaningful inside the capability-owner namespace.
    pid_local: Optional[int] = None     # raw registry pid= value; display/audit only when not authoritative
    pid_local_start: Optional[str] = None  # raw registry pid_start= paired with pid_local
    pid_host: Optional[int] = None      # NSpid[0] candidate, usable only with bound proof+namespace
    pid_host_start: Optional[str] = None
    pid_host_ns: Optional[str] = None
    pid_ns: Optional[str] = None
    pid_observer_ns: Optional[str] = None
    pid_host_proof: Optional[str] = None
    pgid: Optional[int] = None
    pid_identity_source: Optional[str] = None  # local | host | None (unverifiable)
    model: Optional[str] = None         # dispatch runtime model (own statusline if resolvable; else parent's, filled at render)
    resolved_model: Optional[str] = None  # first concrete runtime model reported by this attempt
    elapsed_min: Optional[int] = None
    slug: str = ""
    cwd: str = ""
    parent_sid: Optional[str] = None    # spawning parent session id (CLAUDE_CODE_SESSION_ID from environ)
    parent_cwd: Optional[str] = None    # fallback parent cwd when runtime session id is unavailable/mismatched
    caller_sid: Optional[str] = None   # observation only; no dispatch/delivery authority
    caller_harness: Optional[str] = None
    caller_pane: Optional[str] = None
    caller_cwd: Optional[str] = None
    parent_managed_dir: Optional[str] = None  # exact managed Codex state dir derived from
                                             # registered managed_sidecar_log (F-68)
    is_child: bool = False              # portable/adapter worker marker
    harness: Optional[str] = None       # claude | codex | opencode — dispatch runtime (None = unknown / jobs.log-only)
    qa_source: Optional[str] = None     # provenance of effective qa: argv | jobslog | plan | default
    source: str = "proc"                # proc | jobs | plugin-queue
    # F-73: collector/storage compatibility may still use DispatchJob, but this
    # semantic surface is rendered as an agent rather than registered dispatch.
    surface_kind: Optional[str] = None   # plugin-agent | None (registered/legacy job)
    status: Optional[str] = None        # raw jobs.log status (open/running/...)
    afterglow: bool = False             # F-46 (v29): a `done` registry row still inside the
                                        # 15-min afterglow window. Display-only and additive —
                                        # `status` stays the verbatim registry word, the row is
                                        # dim/blinkless, and it counts in no working/idle/job
                                        # census.
    row_terminal_mismatch: bool = False  # F-64: the registry word is terminal but the row's own
                                         # authoritative pid identity is still alive — the row
                                         # survives collection and classification falls through
                                         # to exact attempt evidence (process truth outranks the
                                         # registry word; observed 2026-08-14: a supervisor closed
                                         # a multi-turn codex attempt at its first turn.completed
                                         # and the still-running dispatch vanished from Fleet).
    liveness: str = "unknown"
    profile: Optional[str] = None       # dispatch profile name (masked config home) — None = main home
    artifact_root: Optional[str] = None  # registry artifact_root meta — a source-only worktree
                                         # (OPERATIONS §5.10) writes plans/ THERE, not under cwd
    branch: Optional[str] = None        # git branch override — demo fixtures; None = compute from cwd
    branch_ahead: Optional[int] = None  # live snapshot Git telemetry
    branch_behind: Optional[int] = None
    worktree_count: int = 0             # snapshot-owned; render never scans .git/worktrees
    location_kind: Optional[str] = None   # F-97a: primary | isolated-wt | foreign-repo | unknown
    location_repo: Optional[str] = None   # foreign-repo only — project_of(job.cwd)
    location_wt: Optional[str] = None     # isolated-wt only — basename(job.cwd)
    campaign_label: Optional[str] = None  # F-97c: producer cycle title, bounded 24
    depth: int = 1                      # display compatibility alias; derived from dispatch_depth on current rows
    dispatch_depth: Optional[int] = None  # portable route topology: 0 main, 1 owner, 2 bounded node
    transport: Optional[str] = None
    execution_surface: Optional[str] = None
    registered_worker: Optional[bool] = None
    fallback_hop: Optional[str] = None
    attempt_schema_version: Optional[int] = None
    legacy_read_only: bool = False
    attempt_contract_status: Optional[str] = None
    parent_slug: Optional[str] = None   # parent dispatch slug for dispatch-depth-2 rows
    caller_attempt_id: Optional[str] = None  # the worker that started this unit leg (a called unit; not an owner link)
    intensity: Optional[str] = None     # direct|quick|standard|strong|thorough|adversarial
    worker_type: Optional[str] = None   # owner | stage | review | support bootstrap overlay
    assigned_contract: Optional[str] = None  # exact portable Skill/contract assigned to worker
    unit: Optional[str] = None          # selected portable unit-catalog entry; independent of Skill/type
    worker_role: Optional[str] = None   # legacy compatibility metadata; never canonical identity
    capability_owner: Optional[str] = None  # owning capability slug/name for sub-workers
    effort: Optional[str] = None        # dispatch runtime effort (pipe `effort=`; None = parent-inherit)
    model_role: Optional[str] = None    # Portable model role from pipe model_role=.
    model_profile: Optional[str] = None  # route-sealed portable execution profile
    model_tier: Optional[str] = None     # adapter-resolved concrete tier
    profile_granularity: Optional[str] = None  # full | collapsed-mini | legacy (free text; no adapter emits collapsed-balanced-deep any more)
    profile_selection_source: Optional[str] = None
    profile_resolver_version: Optional[str] = None
    profile_demand_digest: Optional[str] = None
    profile_selection_digest: Optional[str] = None
    profile_judgment_floor: Optional[str] = None
    parallel_group: Optional[str] = None
    replica_group: Optional[str] = None  # one-window registry compatibility alias
    perspective: Optional[str] = None
    parallel_leg_index: Optional[int] = None
    parallel_leg_count: Optional[int] = None
    state_evidence: Optional[dict] = None  # F-25 classifier verdict + inputs (additive; --json via asdict)
    attempt_decision: Optional[dict] = None  # shared continuation-policy decision from observed evidence
    # F-28a (v10, prd.md:302) — immutable route-record link, read-only. route_file is the
    # record's on-disk path (may be /tmp and already gone by the time fleet reads it — tolerant,
    # never an error); route_hash is absent for proc jobs (AGENT_ROUTE_HASH is not exported,
    # plan §3.2.2) so integrity still rests on the record's own recomputed hash (route.py P1).
    route_file: Optional[str] = None    # pipe route_file= / env AGENT_ROUTE_FILE
    route_id: Optional[str] = None      # pipe route_id= / env AGENT_ROUTE_ID
    route_hash: Optional[str] = None    # pipe route_hash= (jobs.log rows only)
    route_node: Optional[str] = None    # pipe route_node= / env AGENT_ROUTE_NODE — the node
                                        # this job is executing
    owner_route_file: Optional[str] = None  # validated route binding for a depth-1 owner
    owner_route_id: Optional[str] = None    # separate from a stage job's route tuple
    owner_route_hash: Optional[str] = None
    attempt_id: Optional[str] = None    # canonical registry attempt identity (SD-49)
    attention_reason: Optional[str] = None  # shared terminal policy; separate from process liveness
    stall_observation: Optional[dict] = None  # exact current attempt advisory; never process liveness
    registry_order: Optional[int] = None  # append order in canonical jobs.log
    registry_priority: Optional[int] = None  # 0 canonical; larger values are legacy fallbacks
    title: Optional[str] = None         # the child session's own sidecar title, adopted in
                                        # collect_all (F-14 reach into dispatch rows) — None
                                        # keeps the slug as the row identity
    title_ts: Optional[float] = None
    summary: Optional[str] = None       # the child session's own live sidecar summary,
                                        # adopted the same way as title (F-16/F-17 merge)
    summary_ts: Optional[float] = None  # F-63: sidecar write time of `summary`, adopted
                                        # with it so render can tag its age
    # F-29: runtime-native sub-agents owned by this exact dispatch attempt. None means
    # no trustworthy source; [] means the source was checked and found no calls.
    subagents: Optional[list] = None
    note: Optional[str] = None          # SD-64/71: registry `note=` annotation for this exact
                                        # attempt (e.g. "dead-parent-orphaned"); None = no note
    resume_boundary: Optional[str] = None  # SD-64/71: first incomplete route node, set only
                                        # alongside note == "dead-parent-orphaned"
    # F-50d (v33): the openai-codex plugin-queue record exactly as observed, so `--json`
    # consumers read the third-party fields verbatim instead of a fleet re-interpretation.
    # The prompt body is the one omission (F-50d: fleet never carries a prompt), marked as
    # `prompt_omitted` inside `request`.
    plugin_job: Optional[dict] = None
    # F-50f (v34): context/token telemetry joined from the plugin job's own Codex rollout
    # (`threadId` == rollout filename sid, exact-1 only). Display-layer additive — it is
    # attached after the F-50b state verdict and is never an input to it. None = honest gap
    # (no match, ambiguous match, or unparseable tail).
    plugin_telemetry: Optional[dict] = None
    # F-65: exact registered-dispatch telemetry uses the same public shape as a
    # live Session.  The counters stay explicit because active context and
    # cumulative session usage are different quantities.
    ctx_pct: Optional[int] = None
    active_context_tokens: Optional[int] = None
    context_window_tokens: Optional[int] = None
    context_display_window_tokens: Optional[int] = None
    context_policy: Optional[dict] = None
    compaction_pressure: Optional[dict] = None
    session_input_tokens: Optional[int] = None
    session_cached_input_tokens: Optional[int] = None
    session_output_tokens: Optional[int] = None
    session_reasoning_output_tokens: Optional[int] = None
    session_total_tokens: Optional[int] = None
    exec_child: Optional[dict] = None
    # `exec_tool` may also carry `target` (an allow-listed summary of what the call acts
    # on: a worktree-relative file, or an executable with one subcommand word or worktree
    # file; never a raw command or text) and `since` (its native start time). `last_tool`
    # is the last finished call in the same form {'name', 'target'?}. None = not in the
    # stream read.
    exec_tool: Optional[dict] = None
    last_tool: Optional[dict] = None
    shell_jobs: list[ShellJob] = field(default_factory=list)
    shell_job_observation: Optional[dict] = None
    context: Optional[ContextProjection] = None
    work_projection: Optional[WorkProjection] = None
    cap_grounding: Optional[dict] = None   # {capability, mode?, intensity?} for an inline entry
                                            # session (capability-grounding marker); None otherwise.
    association_ambiguity: Optional[str] = None
    # Exact resource ownership is independent of cwd, slug, and model activity.
    resource_children: list = field(default_factory=list)
    resource_wait: Optional[dict] = None  # display-only current parked activity; summary is preserved
    _context_evidence: Optional[ContextEvidence] = field(default=None, repr=False, compare=False)
    _dispatch_context_owned: bool = field(default=False, repr=False, compare=False)
    _context_window_source: Optional[str] = field(default=None, repr=False, compare=False)
    # True only once this job's own native activity was read: the sole ground for "no tool".
    _tool_observed: bool = field(default=False, repr=False, compare=False)
    _refresh_source: Optional[dict] = field(default=None, repr=False, compare=False)
    # The runtime's row_is_registered_only verdict for this registry row: a pre-registered
    # serial successor that has not launched yet (no process, no log).
    _registered_only: bool = field(default=False, repr=False, compare=False)

    def to_dict(self):
        return _public_value(self)


def current_attempt_rank(job):
    """Order of one route node's attempts; the highest is the node's current attempt.

    An attempt that has started outranks one that is only registered: a continuation or
    planned serial chain registers every sub-session up front, so the last registered row
    is not yet the running one. Among started (or among registered-only) attempts the
    canonical registry, then the later registry row, then the shorter age wins."""
    priority = getattr(job, "registry_priority", None)
    order = getattr(job, "registry_order", None)
    elapsed = getattr(job, "elapsed_min", None)
    return (
        not getattr(job, "_registered_only", False),
        -(priority if priority is not None else 0),
        order if order is not None else -1,
        -(elapsed if elapsed is not None else 10**9),
    )


@dataclass
class ResourceJob:
    """One detached lab resource, deliberately separate from dispatch jobs."""
    run_id: str
    cwd: str = ""
    project: str = "(unknown)"
    job_type: str = "resource"
    resource_class: str = "lab"
    resource_policy: Optional[str] = None
    observer_of: Optional[str] = None
    elapsed_min: Optional[int] = None
    liveness: str = "stale"
    pid: Optional[int] = None
    starttime: Optional[str] = None
    command_hash: Optional[str] = None
    command: Optional[list] = None  # registry argv, display only; never ownership proof
    process_group: Optional[int] = None
    pid_namespace: Optional[str] = None
    # Recorded attribution for a composed remote compute execution. Displaying
    # this receipt does not authorize a fresh remote observation.
    execution: Optional[dict] = None
    compute_host: Optional[str] = None
    compute_run_id: Optional[str] = None
    registry_status: Optional[str] = None
    registry_path: Optional[str] = None
    log_path: Optional[str] = None
    log_updated_at: Optional[float] = None
    log_size: Optional[int] = None  # observed bytes; empty differs from unreadable
    route: Optional[str] = None
    node: Optional[str] = None
    config_ref: Optional[str] = None
    config_sha256: Optional[str] = None
    source_commit: Optional[str] = None
    source_dirty: Optional[bool] = None
    source_git_state: Optional[str] = None
    started_at: Optional[float] = None
    training_progress: Optional[dict] = None
    progress_file: Optional[str] = None
    progress: Optional[dict] = None  # declared workload counters; never a state verdict
    experiment_observation: Optional[dict] = None
    experiment_run_record: Optional[dict] = None
    # Display-only remote production candidates (no liveness verdict); joined
    # to non-self compute hosts by host-qualified identity, never consumed as
    # local proof. Emitted by the registry scanner, hence a pinned field.
    remote_training: Optional[list] = None
    local_placement: Optional[dict] = None  # exact local descendants; selection is not GPU use
    # Tracked-workflow projection (OPERATIONS §5.12): a resource row exposes why it
    # ended, which registered attempt owns it, and what the workflow thinks it is.
    workflow_state: Optional[str] = None
    exit_code: Optional[int] = None
    ended_at: Optional[float] = None
    failure_class: Optional[str] = None
    parent_attempt_id: Optional[str] = None
    sentinel: Optional[str] = None
    state_evidence: Optional[dict] = None
    # The registry scanner emits these; a field it produces and this class does
    # not accept raises TypeError inside the collector's per-row try, so the row
    # is dropped into diagnostics nobody reads and Fleet can show no resource
    # runs at all. A producer/consumer key-set test pins this boundary.
    artifact_root: Optional[str] = None
    route_file: Optional[str] = None
    route_hash: Optional[str] = None
    route_id: Optional[str] = None
    route_node: Optional[str] = None

    display_title: Optional[str] = None  # exact cycle metadata, filled only by the detail pass

    def to_dict(self):
        return _public_value(self)


# =============================================================================
# F-25 — single state classifier (PRD v8 §4.8). The ONLY place a fleet liveness
# string is decided. Collectors gather evidence; they do not judge.
#
# Source priority (plan §2.1) — a lower tier NEVER beats a higher tier when they
# contradict. A lower tier may only judge when the higher tier is SILENT, or
# refine a higher-tier verdict WITHIN THE SAME AXIS (§2.2):
#   tier 1  explicit registry declaration (jobs.log status / sessions/<pid>.json)
#   tier 2  strong process evidence (exact pid + start-time, fd ownership, env, orphan cwd)
#   tier 3  mtime heuristics (transcript/rollout/db recency) — derived, shown with `~`
# =============================================================================

# --- F-25 state model constants (single block; PRD v8 §4.8) ---
SESSION_WORK_SEC       = 60      # absorbed from liveness.py `age_min < 1.0`
SESSION_STALE_MIN      = 48 * 60 # absorbed from liveness.py STALE_MIN
CODEX_REGISTRY_SKEW_SEC = 1.0    # registry idle older than rollout by more is silent
JOB_STALE_MIN          = 15      # absorbed from dispatch.py _job_liveness(stale_min=15)
JOB_QUEUED_GRACE_MIN   = 15      # absorbed from dispatch.py _QUEUED_GRACE_MIN
ATTEMPT_HEARTBEAT_LIVE_SEC = JOB_STALE_MIN * 60
UNUSED_ACTIVITY_MS     = 2000    # §2.2: updatedAt-startedAt at or below this = never prompted
                                 # (measured: the pid 1168514 ghost sits at 119ms)

# F-50b (v33) — the openai-codex plugin queue declares its own status vocabulary in
# state.json. Only the words the plugin actually emits are translated into fleet's job
# vocabulary; anything else stays `unknown` rather than being given a synthesized meaning
# (F-50a: 미지 status 어휘는 의미 합성 금지). `running` is deliberately absent — its
# activity axis is decided by the pid evidence, not by the word alone.
PLUGIN_QUEUE_STATES = {
    "queued":    "queued",
    "completed": "done",
    "failed":    "dead",
    "cancelled": "killed",
}

# Downgrade dwell — a threshold must hold CONTINUOUSLY this long before the state drops.
# Upgrades (activity resumed) and strong evidence (dead/killed) are immediate (0).
# ★ Applies to tier-3 (mtime-derived) transitions ONLY — see HYST_APPLIES_TO_TIER.
HYST_DOWNGRADE_DWELL_SEC = {
    ("working", "idle"):   90,   # tick=2s → 45 ticks. Absorbs mtime 60s-boundary flapping.
    ("working", "stale"):  300,
    ("idle",    "stale"):  300,
    ("working", "queued"): 300,
    # The two 0-entries below are belt-and-braces documentation, not live config: both are
    # already settled earlier in settle() — idle→unused by the equal-rank fast path (idle and
    # unused both rank 4, so it is not a downgrade), and queued→dead by HYST_IMMEDIATE_STATES.
    # They are listed so the table reads as a complete statement of intent.
    ("idle",    "unused"):  0,   # unused rests on registry evidence, not time decay → immediate
    ("queued",  "dead"):    0,   # strong evidence
}
HYST_IMMEDIATE_STATES = ("dead", "killed", "done")   # never delayed
HYST_APPLIES_TO_TIER  = (3,)     # ★ dwell only for tier-3 derivations; tier-1/2 = immediate

# Downgrade ordering. Pairs absent from HYST_DOWNGRADE_DWELL_SEC settle immediately.
_STATE_RANK = {"working": 5, "idle": 4, "unused": 4, "blocked": 4, "queued": 3,
               "stale": 2, "dead": 1, "killed": 1, "done": 1, "unknown": 0}


class StateTracker:
    """Cross-tick memory backing the hysteresis dwell.

    Owned by model.py (not the render loop) because --json / --once / live all funnel
    through collect_all(); parking it beside the classifier is the only placement that
    behaves identically on all three paths.

    Keys: session ("s", harness, pid, proc_start) — proc_start is what makes this
    PID-reuse-proof; job ("j", slug).

    `prev` means "the previous SETTLE for this key", which is the previous tick only because
    each key is settled at most once per tick. Two settles of one key in a single tick would
    manufacture a dwell out of a first observation. That cannot currently happen — sessions
    key on (pid, proc_start) and jobs are deduped by slug before classification
    (dispatch.py `_scan_jobs_log` skips slugs already seen as proc rows, and the drill
    reconcile passes track=False for the row it drops) — so the invariant holds structurally.
    If a second same-tick settle ever becomes reachable, this is where the guard belongs.
    """

    def __init__(self):
        self._store = {}
        self._seen = set()

    def settle(self, key, state, tier, now, desc=None):
        """(effective_state, hysteresis|None, effective_tier, effective_desc).

        `desc` is the (source, rule) pair describing THIS tick's verdict. When a dwell holds
        the old state, the old state's own descriptors are returned too — otherwise the
        evidence would claim `working` while its `rule` read "no activity within 60s", and
        F-25's entire purpose is evidence you can actually audit.
        """
        self._seen.add(key)
        prev = self._store.get(key)
        if prev is None:
            # First observation — nothing to hold back against. --once/--json land here
            # every time, which is exactly why hysteresis is a no-op on snapshot paths.
            self._store[key] = {"state": state, "since": now, "pending": None,
                                "tier": tier, "desc": desc}
            return state, None, tier, desc
        if state == prev["state"]:
            prev.update({"pending": None, "tier": tier, "desc": desc})
            return state, None, tier, desc
        if (state in HYST_IMMEDIATE_STATES or tier not in HYST_APPLIES_TO_TIER
                or _STATE_RANK.get(state, 0) >= _STATE_RANK.get(prev["state"], 0)):
            # Strong evidence, a higher-tier truth, or an upgrade → land it now.
            prev.update({"state": state, "since": now, "pending": None,
                         "tier": tier, "desc": desc})
            return state, None, tier, desc
        dwell = HYST_DOWNGRADE_DWELL_SEC.get((prev["state"], state), 0)
        if dwell <= 0:
            prev.update({"state": state, "since": now, "pending": None,
                         "tier": tier, "desc": desc})
            return state, None, tier, desc
        pending = prev.get("pending")
        if not pending or pending[0] != state:
            # Target changed mid-dwell (A→B held, now A→C) → restart the clock against C.
            prev["pending"] = (state, now)
            pending = prev["pending"]
        elapsed = now - pending[1]
        if elapsed >= dwell:
            prev.update({"state": state, "since": now, "pending": None,
                         "tier": tier, "desc": desc})
            return state, None, tier, desc
        # Hold the old state. Report the held state's OWN tier/rule, and record the verdict
        # being suppressed under `hysteresis` so nothing is hidden.
        sup_source, sup_rule = desc if desc else (None, None)
        hyst = {"pending": state, "dwell_sec": dwell, "elapsed_sec": round(elapsed, 1),
                "suppressed_tier": tier, "suppressed_source": sup_source,
                "suppressed_rule": sup_rule}
        return prev["state"], hyst, prev.get("tier", tier), prev.get("desc", desc)

    def sweep(self):
        """Drop keys not seen this tick (unbounded-growth guard). Call once per tick."""
        for key in [k for k in self._store if k not in self._seen]:
            del self._store[key]
        self._seen.clear()

    def reset(self):
        self._store.clear()
        self._seen.clear()


_TRACKER = StateTracker()


def tracker_sweep():
    _TRACKER.sweep()


def reset_state_tracker():
    """Test hermeticity: clear cross-tick memory so dwell never leaks between cases."""
    _TRACKER.reset()


def session_parent_visible(session):
    """F-80 L2a: single definition of "attributable as a live dispatch parent."

    ``collected AND NOT (liveness in {stale, dead} OR app_server)`` — collect_all's own
    ParentEdgeTracker calls this to decide confirmation, and render's group `shown` filter
    calls the exact same function so ``--json`` and the screen consume one value (C6/C13b).
    Does not consult ``--all``/``_SHOW_ALL``: that toggle changes what is DISPLAYED, never
    attribution history, so it must never reach this predicate.

    B-6/4: an app-server row whose managed TUI client has already died is not a
    "hidden companion" — it IS the real session (title, summary, tier-1/2 lifecycle
    and all), just without a living client process. `_managed_client_present` (set by
    `collectors/codex.share_managed_tags`) is the exact managed_dir pairing evidence
    that distinguishes that case from an ordinary paired app-server companion; only a
    row that also carries a `session_id` is eligible, so a companion with no identity
    at all still hides.
    """
    app_server = getattr(session, "app_server", False)
    if (
        app_server
        and getattr(session, "session_id", None)
        and getattr(session, "_managed_client_present", None) is False
    ):
        app_server = False
    return not (getattr(session, "liveness", None) in ("stale", "dead") or app_server)


def unique_managed_parents(sessions):
    """Exact-one interactive client per managed directory; never choose by order."""
    found = {}
    ambiguous = set()
    for session in sessions:
        directory = getattr(session, "managed_dir", None)
        if (getattr(session, "harness", None) != "codex"
                or getattr(session, "app_server", False)
                or getattr(session, "is_child", False) or not directory):
            continue
        key = os.path.normpath(directory)
        if key in found:
            ambiguous.add(key)
        else:
            found[key] = session
    for key in ambiguous:
        found.pop(key, None)
    return found


# Grace window for a dispatch job's parent-session edge (F-80), in ticks — not seconds.
# The 0.66-1.37s sid-registry gap measured at session-end is comfortably inside 3 ticks at
# the default 2s render interval (~6s), and genuine death promotes immediately via
# dead_evidence, so this window is never a delay on a real-death orphan marker.
_PARENT_EDGE_GRACE_TICKS = 3


class ParentEdgeTracker:
    """Cross-tick memory for a dispatch job's parent-session edge (F-80).

    Separate from StateTracker (different subject — an edge between two rows, not one
    row's own state) but owned here for the same reason: collect_all() is the one funnel
    for --json / --once / live, so this is the only placement that behaves identically on
    all three paths.

    A parent session going quiet for one tick can mean collection loss OR a display-filter
    transition (stale/app_server) — neither is confirmed death. This retains the last
    CONFIRMED exact edge for a bounded number of ticks so a transient gap does not demote
    the job's children to a project-level orphan. It never invents an edge that was not
    already confirmed at least once (no cwd-only synthesis, F-68 unchanged): an edge with
    no prior confirmed observation and an invisible parent resolves to orphan immediately,
    which is also why grace is a structural no-op on a single --once/--json snapshot — a
    lone observation has no earlier tick to have confirmed anything against.

    Key: ("pe", slug) -> {"parent_sid": str, "confirmed": bool, "missing_ticks": int}.
    """

    def __init__(self):
        self._store = {}
        self._seen = set()

    def resolve_unknown(self, slug):
        """Age only the already-confirmed edge using the existing missing-tick policy."""
        entry = self._store.get(("pe", slug))
        if not entry or not entry.get("confirmed"):
            self._seen.add(("pe", slug))
            return None, False
        return self.resolve(slug, entry["parent_sid"], None, False)

    def resolve(self, slug, parent_sid, parent_visible, dead_evidence, display_sid=None):
        """(edge_sid_or_None, promoted_orphan: bool) for this tick's verdict.

        parent_visible: True the parent session currently passes the render `shown`
        predicate (collected AND NOT stale/dead/app_server); False it is collected but
        filtered; None it was not observed at all this tick.
        dead_evidence: True only for active death proof this tick (parent liveness ==
        "dead", which classify_session already folds pid-absence and proc_start mismatch
        into) — elapsed time alone is never proof (F-46/F-62).
        """
        key = ("pe", slug)
        self._seen.add(key)
        if not parent_sid:
            self._store.pop(key, None)
            return None, False
        if parent_visible:
            edge_sid = display_sid or parent_sid
            self._store[key] = {"parent_sid": parent_sid, "edge_sid": edge_sid,
                                "confirmed": True, "missing_ticks": 0}
            return edge_sid, False
        if dead_evidence:
            self._store.pop(key, None)
            return None, True
        entry = self._store.get(key)
        if not entry or entry.get("parent_sid") != parent_sid or not entry.get("confirmed"):
            # Never confirmed this exact edge — grace only extends an already-confirmed
            # edge, so an unconfirmed one promotes immediately (also the --once/--json
            # no-op case: a single observation can never have a prior confirmation).
            self._store.pop(key, None)
            return None, True
        missing = entry.get("missing_ticks", 0) + 1
        if missing > _PARENT_EDGE_GRACE_TICKS:
            self._store.pop(key, None)
            return None, True
        entry["missing_ticks"] = missing
        return entry["edge_sid"], False

    def sweep(self):
        """Drop keys not seen this tick (unbounded-growth guard). Call once per tick."""
        for key in [k for k in self._store if k not in self._seen]:
            del self._store[key]
        self._seen.clear()

    def reset(self):
        self._store.clear()
        self._seen.clear()


_PARENT_EDGE_TRACKER = ParentEdgeTracker()


def parent_edge_resolve(slug, parent_sid, parent_visible, dead_evidence, display_sid=None):
    return _PARENT_EDGE_TRACKER.resolve(
        slug, parent_sid, parent_visible, dead_evidence, display_sid)


def parent_edge_unknown(slug):
    return _PARENT_EDGE_TRACKER.resolve_unknown(slug)


def parent_edge_sweep():
    _PARENT_EDGE_TRACKER.sweep()


def reset_parent_edge_tracker():
    """Test hermeticity: clear cross-tick memory so grace never leaks between cases."""
    _PARENT_EDGE_TRACKER.reset()


def _evidence(state, tier, source, rule, inputs, raw_status=None, hysteresis=None):
    # `inputs` is copied: evidence is a snapshot of the tick that produced it, and the
    # caller's dict must not be able to mutate a verdict after the fact.
    # `source` and `rule` are extensible strings, not closed-enum values; classifiers
    # may add vocabulary without changing the state_evidence object shape.
    return {"state": state, "tier": tier, "source": source, "rule": rule,
            "derived": tier == 3, "inputs": dict(inputs), "raw_status": raw_status,
            "hysteresis": hysteresis}


def _settle(key, state, tier, now, source, rule):
    """Tracker hand-off shared by both classifiers → (state, tier, (source, rule), hysteresis)."""
    state, hyst, tier, desc = _TRACKER.settle(key, state, tier, now, (source, rule))
    return state, tier, desc, hyst


def exec_child_evidence(exec_child):
    """The `exec_child` dict when it is usable F-47 evidence, else None.

    The age gate reads `etime_s`, which is the TOOL CALL's elapsed (2026-09-16) — so it now asks
    the question it always meant to ask ("has this session been on one call for a while"),
    where the pre-correction leaf elapsed reset on every `sleep` and silently withheld the evidence.
    Re-applies the ≥`SESSION_WORK_SEC` age gate here rather than trusting the collector:
    `classify_session` is a pure function over a caller-supplied evidence dict (demo
    fixtures, `--json` replays, tests), so the threshold has to hold at the decision point
    too. A malformed/short-lived entry is silent, never a promotion.
    """
    if not isinstance(exec_child, dict):
        return None
    comm = exec_child.get("comm")
    etime = exec_child.get("etime_s")
    if not comm or not isinstance(etime, (int, float)) or isinstance(etime, bool):
        return None
    if etime < SESSION_WORK_SEC:
        return None
    return exec_child


# F-47 (v47, generalized 2026-09-16) — wait/guard primitives. A tool call that bottoms out on one
# of these with nothing under it is WAITING, not working: a poll loop's instantaneous sample
# almost always lands on its `sleep`. They are TRANSPARENT while a real workload runs
# beneath them, though — `flock … timeout … node …` is node's work, and reading the top name
# alone misread 121/121 measured samples of exactly that shape as a wait (2026-09-16).
# `collectors/procscan.py` owns the descent and records its verdict as `kind`; this list is
# only the vocabulary. Deliberately a tiny POSIX-primitive list, not a helper list that rots
# (F-26): these names are the OS's fixed vocabulary, not this harness's.
EXEC_WAIT_COMMS = ("sleep", "wait", "inotifywait", "flock", "timeout")


def exec_child_work_age(exec_child):
    """How long the process running RIGHT NOW has been running, in seconds, else None.

    Deliberately not `etime_s`. `etime_s` is the CALL's elapsed — the right answer for "how
    long has this session been on this one thing", which is what the badge shows. "Is a tool
    actually running right now" is a different question and needs the leaf's own age: a poll
    loop's 3-second `curl` is not 15 minutes of work just because its loop is.

    Letting `etime_s` answer both is exactly what review B1 (2026-09-16) caught — before
    `etime_s` moved to the call, the ≥60s gate happened to sit on the leaf and that is what
    held `owned_exec_work` still while a loop alternated body/`sleep`. `etime_s` is the
    fallback for evidence dicts written before `leaf_etime_s` existed.
    """
    if not isinstance(exec_child, dict):
        return None
    for key in ("leaf_etime_s", "etime_s"):
        value = exec_child.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return value
    return None


def exec_child_is_wait(exec_child):
    """True when the exec evidence describes waiting rather than work (F-47).

    `kind` is the collector's verdict over the whole descent and is what a live scan
    carries. `comm` is the fallback for evidence dicts written before `kind` existed
    (`--json` replays, demo fixtures, hand-built tests) — reading it alone is the misread
    above, so it is a compatibility path, not the rule.
    """
    if not isinstance(exec_child, dict):
        return False
    kind = exec_child.get("kind")
    if kind in ("wait", "work"):
        return kind == "wait"
    return exec_child.get("comm") in EXEC_WAIT_COMMS


def exec_child_is_background(exec_child, updated_at, now):
    """Whether later registry activity proves that an old child is background work.

    Claude can retain a background Bash process while later model turns continue.  Its
    registry then stays at ``shell`` even though that particular child no longer describes
    the foreground turn.  ``etime_s`` gives the child's approximate start and registry
    ``updatedAt`` gives the latest session activity.  A full work-window gap avoids treating
    ordinary status-write/process-start skew as a later turn.

    This realizes F-47's existing ``background child -> idle + dim badge`` contract.  Missing
    or malformed clocks preserve the older fail-open classification.
    """
    child = exec_child_evidence(exec_child)
    if child is None:
        return False
    if (
        not isinstance(updated_at, (int, float))
        or isinstance(updated_at, bool)
        or not isinstance(now, (int, float))
        or isinstance(now, bool)
    ):
        return False
    child_started_at = now - child["etime_s"]
    return updated_at > child_started_at + SESSION_WORK_SEC


def owned_exec_work(ev_in, now=None):
    """Positive execution activity, independent of model/supervisor waiting."""
    child = exec_child_evidence(ev_in.get("exec_child"))
    if child is None or child.get("ownership_verified") is not True or exec_child_is_wait(child):
        return None
    # The LEAF must itself be substantial (review B1): a background poll loop otherwise
    # alternates `working` (body, tier 2 here) with `idle` (sleep, tier 1 registry) on every
    # tick, and `_group_activity_rank` re-sorts the project card each time it flips.
    work_age = exec_child_work_age(child)
    if work_age is None or work_age < SESSION_WORK_SEC:
        return None
    ancestry = child.get("ancestry")
    if not child.get("proc_start") or not isinstance(ancestry, list) or len(ancestry) < 2:
        return None
    if any(not isinstance(edge, dict) or not edge.get("pid") or not edge.get("start")
           for edge in ancestry):
        return None
    if (ancestry[0]["pid"] != child.get("root_pid")
            or ancestry[0]["start"] != child.get("root_start")
            or ancestry[-1]["pid"] != child.get("pid")
            or ancestry[-1]["start"] != child["proc_start"]
            or len({edge["pid"] for edge in ancestry}) != len(ancestry)
            or any(edge.get("ppid") != parent["pid"]
                   for parent, edge in zip(ancestry, ancestry[1:]))):
        return None
    if ev_in.get("attempt_id"):
        if child.get("attempt_id") != ev_in["attempt_id"]:
            return None
    elif (child.get("root_pid") != ev_in.get("pid")
          or child.get("root_start") != str(ev_in.get("proc_start"))):
        return None
    if exec_child_is_background(child, ev_in.get("updated_at"), now):
        return None
    return child


def _session_status_state(status):
    """tier-1 registry status → activity-axis state. None = registry is silent.

    v30 read `shell` as "the Bash tool is running" and promoted `shell` + a long-lived child
    to `working`. Measured 2026-09-16 (Claude Code 2.1.273 and 2.1.272,
    `~/.claude/sessions/<pid>.json`), that premise is backwards: a FOREGROUND Bash call holds
    `busy` for its whole duration — `updatedAt` does not move for 90s — and `shell` is written
    only AFTER the turn ends, while a background shell job survives. So `shell` means "idle
    with a detached job", the promotion painted finished turns as working, and both it and
    its v47 wait-primitive exception are gone: `shell` is idle and the badge alone carries
    the surviving job.

    Running vs waiting is a DISPLAY distinction (`⚙` vs `⏳`), not a state. A busy session
    waiting on a script still holds a live turn, so the activity axis stays two-valued and
    `_status_desc` records which of the two it is. Adding a third state would have to be
    answered by every `liveness == "working"` consumer — hysteresis rank, sort rank, group
    tier, pulse census — for a distinction the badge already owns.

    Scope: this is the tier-1 REGISTRY rule only. `classify_session` consults
    `owned_exec_work` (tier 2) before it, and `procscan.scan` always collects with
    `expected_start`, so in production every row carries ownership-verified evidence and a
    `shell` row whose owned workload is genuinely running still resolves to `working` there
    (review M1, 2026-09-16 — main does the same). `shell` is idle *by the registry*, not
    unconditionally; `test_ownership_verified_child_still_decides_before_the_registry` pins
    the real layering so this docstring cannot drift into the stronger claim.
    """
    if status == "busy":
        return "working"
    if status in ("idle", "shell"):
        return "idle"
    return None


def _status_desc(status, exec_child=None):
    """(source, rule) for a tier-1 registry verdict — names what the tool call is doing.

    This rule text is where the run/wait distinction reaches `--json` and the L3 evidence
    line, since the activity axis above stays two-valued on purpose.
    """
    child = exec_child_evidence(exec_child)
    if child is None:
        return ("claude-registry", "registry status=%s" % status)
    comm = child.get("comm")
    secs = int(child.get("etime_s") or 0)
    if status == "shell":
        # Say only what was observed: the turn ended and something is still alive. Whether
        # that something is detached background work is `exec_child_is_background`'s
        # question, and a call's own `sleep` is not background at all (review m2).
        if exec_child_is_wait(child):
            return ("claude-registry+proc",
                    "registry status=shell: turn ended, call still waiting %ds (leaf %s)"
                    % (secs, comm))
        # Name and clock from the SAME process (review r2 N2): pairing the leaf's comm with
        # the call's elapsed said "curl (900s) still alive" for a 3-second curl.
        leaf_secs = int(exec_child_work_age(child) or 0)
        return ("claude-registry+proc",
                "registry status=shell: turn ended, call %ds, running %s (%ds)"
                % (secs, comm, leaf_secs))
    if status == "busy":
        if exec_child_is_wait(child):
            return ("claude-registry+proc",
                    "registry status=busy + tool call waiting %ds (leaf %s)" % (secs, comm))
        return ("claude-registry+proc",
                "registry status=busy + tool call running %s (%ds)" % (comm, secs))
    return ("claude-registry", "registry status=%s" % status)


def _codex_registry_idle_is_stale(ev_in):
    """Whether newer primary rollout evidence makes Codex registry ``idle`` silent."""
    if ev_in.get("harness") != "codex" or ev_in.get("status") != "idle":
        return False
    updated_at = ev_in.get("updated_at")
    mtime = ev_in.get("mtime")
    numeric = (int, float)
    if (not isinstance(updated_at, numeric) or isinstance(updated_at, bool)
            or not isinstance(mtime, numeric) or isinstance(mtime, bool)):
        return False
    if not math.isfinite(updated_at) or not math.isfinite(mtime):
        return False
    # Both values are wall clocks; their numeric delta does not prove causal order.
    return mtime - updated_at > CODEX_REGISTRY_SKEW_SEC


def deterministic_progress_fingerprint(ev_in):
    """Hash only bounded, attempt-scoped progress evidence.

    Transcript text/mtime and speech are deliberately excluded.  Callers may
    pass a registry transition, heartbeat, tool call, the position of the worker's
    newest event row (``turn``: a new turn is progress, its prose is never read),
    file/artifact signature,
    or test result.  The normalized JSON digest is stable across processes.
    """
    scoped = {
        "attempt_id": ev_in.get("attempt_id"),
        "route_id": ev_in.get("route_id"),
        "route_node": ev_in.get("route_node"),
        "registry_transition": ev_in.get("registry_transition"),
        "heartbeat": ev_in.get("heartbeat"),
        "tool": ev_in.get("tool"),
        "turn": ev_in.get("turn"),
        "file_signature": ev_in.get("file_signature"),
        "artifact_signature": ev_in.get("artifact_signature"),
        "test_result": ev_in.get("test_result"),
        "terminal_observation": ev_in.get("terminal_observation"),
    }
    present = {key: value for key, value in scoped.items() if value not in (None, "", {})}
    if not any(key in present for key in (
        "registry_transition", "heartbeat", "tool", "turn", "file_signature",
        "artifact_signature", "test_result", "terminal_observation",
    )):
        return ""
    payload = json.dumps(present, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _matching_attempt_heartbeat(ev_in):
    """Return a structurally valid heartbeat for this exact route attempt."""
    heartbeat = ev_in.get("heartbeat")
    identity = ("attempt_id", "route_id", "route_node")
    if not isinstance(heartbeat, dict) or any(not ev_in.get(key) for key in identity):
        return None
    if any(heartbeat.get(key) != ev_in.get(key) for key in identity):
        return None
    if heartbeat.get("phase") not in PROGRESS_PHASES:
        return None
    try:
        if int(heartbeat.get("sequence", 0)) <= 0 or float(heartbeat.get("updated_at", 0)) <= 0:
            return None
    except (TypeError, ValueError):
        return None
    return heartbeat


def _worker_liveness_heartbeat(ev_in):
    """A matching heartbeat the worker itself wrote, for the liveness ladder only.

    The launcher seeds ``phase=launch`` right after spawn (wrapper
    ``seed_launch_heartbeat``, chain ``watch_launched_attempt``). It says the
    launch happened, not that the worker is still running, so it never keeps a
    row "working". Every other heartbeat consumer keeps the seed.
    """
    heartbeat = _matching_attempt_heartbeat(ev_in)
    if heartbeat is None or heartbeat.get("phase") == "launch":
        return None
    return heartbeat


def _matching_attempt_terminal(ev_in):
    """Return exact attempt-scoped terminal infrastructure evidence."""

    terminal = ev_in.get("terminal_observation")
    identity = ("attempt_id", "route_id", "route_node")
    if not isinstance(terminal, dict) or any(not ev_in.get(key) for key in identity):
        return None
    if any(terminal.get(key) != ev_in.get(key) for key in identity):
        return None
    action = terminal.get("terminal_action")
    if not isinstance(action, str) or not (
        action in {"process-exited", "registry-terminal", "completed-marker"}
        or action.startswith("dead-")
    ):
        return None
    return terminal


def _fresh_attempt_turn(ev_in, now):
    """Display evidence only; never a completion or delivery acknowledgement."""
    activity = ev_in.get("runtime_activity")
    if not isinstance(activity, dict) or activity.get("source") != "codex-attempt-stream":
        return False
    if (ev_in.get("harness") != "codex" or not ev_in.get("attempt_id")
            or activity.get("attempt_id") != ev_in["attempt_id"]
            or not activity.get("thread_id") or not activity.get("turn_id")
            or activity["thread_id"] != ev_in.get("runtime_session_id")):
        return False
    stamp = activity.get("observed_at")
    return (isinstance(stamp, (int, float)) and not isinstance(stamp, bool)
            and isinstance(now, (int, float)) and not isinstance(now, bool)
            and 0 <= now - stamp <= SESSION_WORK_SEC)


def has_attempt_identity(ev_in):
    """Whether the exact classifier owns this row instead of cwd mtime."""
    return (
        (ev_in.get("pid") is not None and bool(ev_in.get("proc_start")))
        or (ev_in.get("pid_local") is not None and bool(ev_in.get("pid_local_start")))
        or all(ev_in.get(key) for key in ("attempt_id", "route_id", "route_node"))
    )


def classify_attempt_evidence(ev_in, now=None):
    """Pure F-25 exact-attempt verdict shared by all dispatch surfaces.

    Return ``None`` only when neither an exact PID/start pair nor canonical
    attempt/route identity is available. Otherwise return an auditable verdict
    with deterministic progress evidence. This function never reads the process
    table itself.
    """
    if not has_attempt_identity(ev_in):
        return None
    has_process_identity = ev_in.get("pid") is not None and bool(ev_in.get("proc_start"))
    heartbeat = _worker_liveness_heartbeat(ev_in)
    terminal = _matching_attempt_terminal(ev_in)
    pid_scope = ev_in.get("pid_scope")
    observed = ev_in.get("observed_liveness")
    observed_state = observed.get("state") if isinstance(observed, dict) else None
    # The shared observer is authoritative only when it has a positive exact
    # process/registry conclusion.  ``unverifiable`` is deliberately no verdict:
    # Fleet may still have a stronger local procscan/transcript signal for older
    # current-contract rows that predate namespace metadata.
    if observed_state in {
        "alive",
        "terminal",
        "reconcile-needed",
        "parked-supervised",
    }:
        state = {
            "alive": "working",
            "terminal": "done",
            "reconcile-needed": "stale",
            "parked-supervised": "idle",
        }[observed_state]
        source = "shared-observer"
        rule = (
            "terminal-observed/reconcile-needed"
            if observed_state == "reconcile-needed"
            else "shared observed-liveness: %s (%s)"
            % (observed_state, observed.get("reason", "unknown"))
        )
        work = owned_exec_work(ev_in, now)
        if observed_state == "parked-supervised" and work is not None:
            state, source = "working", "shared-observer+proc"
            rule = "supervisor parked; exact owned tool is running: %s" % work["comm"]
        elif observed_state == "parked-supervised" and _fresh_attempt_turn(ev_in, now):
            state, source = "working", "shared-observer+runtime"
            rule = "supervisor waiting phase; fresh exact runtime turn activity"
    # A positive exact-attempt tag is process evidence from the current
    # namespace. It keeps execution live even when the recorded leader is
    # missing/reused and must outrank terminal summaries and heartbeats, but
    # not a terminal artifact-proof exception already resolved by the shared
    # observer above.
    elif pid_scope == "namespace-local" and ev_in.get("attempt_descendants") == "populated":
        state, source = "working", "namespace"
        rule = "namespace-local attempt has a surviving exact attempt-tagged process"
    elif terminal:
        completed = (
            terminal.get("terminal_action") == "completed-marker"
            or terminal.get("note") == "completed-marker"
        )
        state, source = ("done" if completed else "dead"), "terminal-observation"
        rule = (
            "exact attempt has completion-marker terminal evidence"
            if completed
            else f"exact attempt observed terminal action {terminal['terminal_action']}"
        )
    elif pid_scope == "namespace-local":
        if (
            ev_in.get("pid_authoritative") is True
            and ev_in.get("pid_alive") is True
            and ev_in.get("proc_start_match") is True
        ):
            state, source = "working", "proc"
            rule = "namespace-bound authoritative pid/start-time is live"
        elif ev_in.get("attempt_descendants") == "populated":
            state, source = "working", "namespace"
            rule = "namespace-local attempt has a surviving attempt-tagged process"
        elif ev_in.get("pid_authoritative") is True and (
            ev_in.get("pid_alive") is False
            or ev_in.get("proc_start_match") is False
        ):
            state, source = "dead", "proc"
            rule = "namespace-bound authoritative process identity ended or changed"
        elif (isinstance(ev_in.get("parent_extinction"), dict)
              and ev_in["parent_extinction"].get("state") == "proven"):
            state, source = "dead", "parent"
            rule = ev_in["parent_extinction"].get("reason", "proven parent extinction")
        elif ev_in.get("namespace_extinct") is True:
            # Both recorded PID namespaces have left the host and a host-wide
            # walk finds no tagged process: nothing of this attempt can run.
            # Computed by the caller from the shared quiescence verdict.
            state, source = "dead", "namespace"
            rule = "namespace-local attempt's recorded PID namespaces no longer exist"
        elif ev_in.get("attempt_descendants") == "empty":
            # SD-58: a heartbeat is the attempt talking about itself, and a row
            # that stopped mid-sentence keeps a fresh one forever. A proven-empty
            # scan for the attempt's own tag outranks it -- nothing is running,
            # whatever the last message said. Freshness alone left these rows
            # permanently open, because classify() produced no note to close on.
            state, source = "dead", "namespace"
            rule = "namespace-local attempt has no surviving attempt-tagged process"
        elif heartbeat and now is not None and now - float(heartbeat["updated_at"]) <= ATTEMPT_HEARTBEAT_LIVE_SEC:
            state, source = "working", "heartbeat"
            rule = "namespace-local attempt has a fresh worker heartbeat"
        else:
            # Reached when the scan itself was impossible (`unverifiable`), or on
            # an older caller that supplies no probe at all. Both stay fail-closed.
            state, source = "unknown", "namespace"
            rule = "namespace-local process identity has no authoritative observer proof"
    elif not has_process_identity:
        state, source = "unknown", "registry"
        rule = "exact registered attempt has no process identity"
    elif ev_in.get("pid_alive") is False:
        source = "proc"
        state, rule = "dead", "recorded attempt pid is not alive"
    elif ev_in.get("proc_start_match") is False:
        source = "proc"
        state, rule = "dead", "recorded attempt start-time mismatch (pid reuse)"
    elif ev_in.get("pid_alive") is True and ev_in.get("proc_start_match") is True:
        source = "proc"
        state, rule = "working", "recorded attempt pid/start-time is live"
    else:
        source = "proc"
        state, rule = "unknown", "exact attempt identity is not currently verifiable"
    return {
        "state": state,
        "tier": 2,
        "source": source,
        "rule": rule,
        "classifier_source": ATTEMPT_CLASSIFIER_SOURCE,
        "attempt_id": ev_in.get("attempt_id"),
        "route_id": ev_in.get("route_id"),
        "route_node": ev_in.get("route_node"),
        "pid": ev_in.get("pid"),
        "pid_scope": pid_scope,
        "proc_start": ev_in.get("proc_start"),
        "actual_proc_start": ev_in.get("actual_proc_start"),
        "pid_authoritative": ev_in.get("pid_authoritative"),
        "pid_identity_source": ev_in.get("pid_identity_source"),
        "pid_local": ev_in.get("pid_local"),
        "pid_local_start": ev_in.get("pid_local_start"),
        "pid_host": ev_in.get("pid_host"),
        "pid_host_start": ev_in.get("pid_host_start"),
        "pid_host_ns": ev_in.get("pid_host_ns"),
        "pid_ns": ev_in.get("pid_ns"),
        "pid_observer_ns": ev_in.get("pid_observer_ns"),
        "pid_host_proof": ev_in.get("pid_host_proof"),
        "pgid": ev_in.get("pgid"),
        "heartbeat": ev_in.get("heartbeat"),
        "terminal_observation": terminal,
        "parent_extinction": ev_in.get("parent_extinction"),
        "observed_liveness": observed,
        "runtime_activity": ev_in.get("runtime_activity"),
        "exec_child": ev_in.get("exec_child"),
        "registry_transition": ev_in.get("registry_transition"),
        "progress_fingerprint": deterministic_progress_fingerprint(ev_in),
        "observed_at": now,
    }


def _is_unused(state, ev_in):
    """§2.2 — `unused` refines `idle` on the inactivity-history axis using the SAME
    tier-1 registry evidence (startedAt/updatedAt) that declared `idle`, so the
    "lower tier never beats higher tier" invariant holds.

    Hard guard: `busy` is NEVER narrowed to unused (that would cross axes), and
    tier-3 mtime alone can never mint an unused (registry evidence is mandatory).
    All three conditions must hold; any one absent → stay `idle` (tolerate).
    """
    if state != "idle" or ev_in.get("transcript"):
        return False
    act = ev_in.get("activity_ms")
    return act is not None and act <= UNUSED_ACTIVITY_MS


def classify_session(ev_in, now, stale_min=SESSION_STALE_MIN, key=None):
    """(state, evidence). ev_in = collected evidence, never a live probe (hermetic).

    Recognized keys: pid_alive, proc_start_match, orphan, interaction_wait, status,
    task_lifecycle, exec_child, mtime, transcript, started_at, updated_at, activity_ms,
    harness, pid, proc_start, fd_owner, is_worker.
    """
    def out(state, tier, source, rule):
        if key is None:
            return state, _evidence(state, tier, source, rule, ev_in,
                                    raw_status=ev_in.get("status"))
        state, tier, (source, rule), hyst = _settle(key, state, tier, now, source, rule)
        return state, _evidence(state, tier, source, rule, ev_in,
                                raw_status=ev_in.get("status"), hysteresis=hyst)

    # --- tier 2: existence axis terminates everything. A vanished process is not a
    # contradiction of the registry's activity claim — it ends the row. ---
    if not ev_in.get("pid_alive", True):
        return out("dead", 2, "proc", "pid not alive")
    if ev_in.get("proc_start_match") is False:
        # registry procStart != /proc/<pid>/stat field 22 → the pid was recycled; every
        # registry claim about it is about a DIFFERENT process → discard, fail closed.
        return out("dead", 2, "proc", "start-time mismatch (pid reuse) — registry evidence discarded")
    if ev_in.get("orphan"):
        return out("stale", 2, "proc", "orphan cwd (deleted worktree)")

    if (ev_in.get("session_identity_evidence") or {}).get("verdict") == "conflict":
        return out("unknown", 2, "session-identity", "current session claims conflict")

    interaction_wait = ev_in.get("interaction_wait")
    waits = ([interaction_wait] if isinstance(interaction_wait, dict) else [])
    if isinstance(interaction_wait, list):
        waits.extend(row for row in interaction_wait if isinstance(row, dict))
    valid_waits = [row for row in waits if row.get("kind") in INTERACTION_KINDS]
    if valid_waits:
        sources = sorted({str(row.get("source") or "unknown") for row in valid_waits})
        kinds = sorted({str(row["kind"]) for row in valid_waits})
        source = "+".join(sources)
        return out(
            "blocked",
            2,
            "interaction:%s" % source,
            "unresolved %s wait" % "+".join(kinds),
        )

    status = ev_in.get("status")
    st = _session_status_state(status)
    st_source, st_rule = _status_desc(status, ev_in.get("exec_child"))
    m = ev_in.get("mtime")
    stale_codex_idle = _codex_registry_idle_is_stale(ev_in)
    if stale_codex_idle:
        st = None
        freshness_rule = (
            "registry status=idle ignored: Codex rollout mtime is %.3fs newer "
            "than registry updated_at" % (m - ev_in["updated_at"])
        )
    else:
        freshness_rule = None

    work = owned_exec_work(ev_in, now)
    if work is not None:
        return out("working", 2, "owned-exec",
                   "exact owned tool is running: %s" % work["comm"])

    lifecycle = ev_in.get("task_lifecycle")
    if ev_in.get("harness") == "codex" and st is None:
        if lifecycle == "task_started":
            source = (
                "codex-lifecycle+registry-freshness"
                if stale_codex_idle else "codex-lifecycle"
            )
            rule = "latest exact Codex task is started"
            if freshness_rule:
                rule = freshness_rule + "; " + rule
            return out("working", 2, source, rule)
        if lifecycle in {"task_complete", "turn_aborted"}:
            source = (
                "codex-lifecycle+registry-freshness"
                if stale_codex_idle else "codex-lifecycle"
            )
            rule = f"latest exact Codex task is {lifecycle}"
            if freshness_rule:
                rule = freshness_rule + "; " + rule
            return out("idle", 2, source, rule)

    if m is None:
        # No recency signal at all → lean on the registry, else idle.
        if st:
            if _is_unused(st, ev_in):
                return out("unused", 1, "claude-registry",
                           "idle refined to unused (no transcript, updatedAt≈startedAt)")
            return out(st, 1, st_source, st_rule)
        return out("unknown", 3, "observation", "no mtime and no registry status")

    age_min = (now - m) / 60.0
    if age_min > stale_min:
        # Inactivity-history axis (§2.2, same axis as unused): silent past the session
        # window. Preserves the pre-F-25 ordering — status never rescued a 48h-silent row —
        # EXCEPT the unused ghost shape: its mtime is frozen at spawn by definition, so the
        # window would auto-hide exactly the rows F-26 exists to surface. While the process
        # is alive an unused ghost stays `unused` (user decision 2026-07-15); death still
        # terminates it via the tier-2 existence axis above.
        if st and _is_unused(st, ev_in):
            return out("unused", 1, "claude-registry",
                       "unused exempt from the stale window (mtime frozen at spawn)")
        source = "mtime+codex-registry-freshness" if stale_codex_idle else "mtime"
        rule = "no activity for > %d min" % stale_min
        if freshness_rule:
            rule = freshness_rule + "; " + rule
        return out("stale", 3, source, rule)
    if st:
        if _is_unused(st, ev_in):
            return out("unused", 1, "claude-registry",
                       "idle refined to unused (no transcript, updatedAt≈startedAt)")
        return out(st, 1, st_source, st_rule)
    # codex/opencode expose no status field → recency heuristic (fresh write == working)
    if age_min * 60.0 < SESSION_WORK_SEC:
        source = "mtime+codex-registry-freshness" if stale_codex_idle else "mtime"
        rule = "activity within %ds" % SESSION_WORK_SEC
        if freshness_rule:
            rule = freshness_rule + "; " + rule
        return out("working", 3, source, rule)
    source = "mtime+codex-registry-freshness" if stale_codex_idle else "mtime"
    rule = "no activity within %ds" % SESSION_WORK_SEC
    if freshness_rule:
        rule = freshness_rule + "; " + rule
    return out("idle", 3, source, rule)


def _classify_plugin_queue_job(ev_in, raw, out):
    """F-50b — one plugin-queue row's state. `out` is classify_job's own settler.

    The plugin's explicit `status` is a tier-1 registry declaration, exactly like a jobs.log
    word. `running` is the only status whose activity axis needs process evidence: a verified
    pid (the job's own node worker, else the queue broker) is tier-2 proof, and with neither
    the row stays `working` as a tier-3 derivation so the render layer marks it `~`.
    """
    if raw == "running":
        verified = ev_in.get("pid_verified")
        if verified == "job":
            return out("working", 2, "plugin-queue",
                       "registry running and the job's own worker pid is alive")
        if verified == "broker":
            return out("working", 2, "plugin-queue",
                       "registry running and the queue broker pid is alive")
        return out("working", 3, "plugin-queue",
                   "registry running, no pid could be verified")
    mapped = PLUGIN_QUEUE_STATES.get(raw)
    if mapped:
        return out(mapped, 1, "plugin-queue", "plugin state.json status=%s" % raw)
    # Unknown third-party word: report the absence, never a guess (F-50a).
    return out("unknown", 1, "plugin-queue",
               "plugin status outside the known vocabulary (raw preserved)")


def classify_job(ev_in, now, key=None):
    """(state, evidence) for a dispatch job. ev_in keys: source, key, is_loop, harness,
    status (raw jobs.log word), elapsed_min, transcript (tier-3 signal string), proc_liveness.
    """
    raw = ev_in.get("status")

    def out(state, tier, source, rule):
        if key is None:
            return state, _evidence(state, tier, source, rule, ev_in, raw_status=raw)
        state, tier, (source, rule), hyst = _settle(key, state, tier, now, source, rule)
        return state, _evidence(state, tier, source, rule, ev_in, raw_status=raw,
                                hysteresis=hyst)

    # F-50b: the plugin queue is a third-party registry with its own vocabulary and its own
    # evidence (a node worker pid / the broker pid), so it never reaches the jobs.log rules
    # below — but it is still decided HERE, by the one classifier.
    if ev_in.get("source") == "plugin-queue":
        return _classify_plugin_queue_job(ev_in, raw, out)

    # tier-2: a live loop process IS the evidence (dispatch.py:305 contract).
    if ev_in.get("source") == "proc" and ev_in.get("is_loop"):
        return out("working", 2, "proc", "loop process alive")

    # tier-1: terminal registry words. `killed`/`cancelled` stay unreachable through
    # collect() — dispatch.py drops those rows BEFORE classification. `done` IS reachable
    # since F-46 (v29): a done row inside the afterglow window survives the merge carrying
    # `afterglow=True`, and lands here to be settled as the tier-1 `done` state. This is a
    # vocabulary contract so the render layer can never reinterpret a raw word.
    #
    # F-64: a terminal word contradicted by the row's own live pid identity (collector-set
    # `row_terminal_mismatch`) must NOT settle here — the registry lied about a process that
    # verifiably still runs, so the verdict falls through to the exact attempt evidence
    # below. The raw word still survives in raw_status for auditability.
    terminal_contradicted = bool(ev_in.get("row_terminal_mismatch"))
    if raw == "done" and not terminal_contradicted:
        return out("done", 1, "registry", "jobs.log status=done")
    if raw == "killed" and not terminal_contradicted:
        return out("killed", 1, "registry", "jobs.log status=killed")
    if raw == "cancelled" and not terminal_contradicted:
        # fleet's job vocabulary has no `cancelled`; `killed` carries the same
        # "terminated by outside intervention" axis. The distinction survives in raw_status.
        return out("killed", 1, "registry", "jobs.log status=cancelled → killed (raw preserved)")
    if terminal_contradicted:
        # The collector set the flag only on positive process evidence (row pid identity
        # alive, or a live harness process carrying this attempt id) — settle as working
        # here rather than letting a terminal completion sidecar re-settle the lie.
        return out("working", 2, "proc",
                   "live process contradicts terminal registry word (F-64)")

    # tier-2: a registry row carrying the canonical (pid, start-time) identity must
    # never be revived by another retry's cwd-wide transcript activity.  A matching
    # process proves the attempt is still alive; a missing/reused process terminates
    # that exact attempt immediately.  Legacy rows without both identity halves keep
    # the mtime fallback below.
    exact = classify_attempt_evidence(ev_in, now)
    if exact:
        state, evidence = out(exact["state"], exact["tier"], exact["source"], exact["rule"])
        evidence["classifier_source"] = exact["classifier_source"]
        evidence["attempt"] = exact
        return state, evidence

    t = ev_in.get("transcript")
    if t == "unknown":
        state, tier, rule = "unknown", 3, "no cwd to resolve a transcript"
    elif t == "working":
        state, tier, rule = "working", 3, "transcript within %d min" % JOB_STALE_MIN
    elif t == "stale":
        state, tier, rule = "stale", 3, "transcript older than %d min" % JOB_STALE_MIN
    else:
        # transcript absent. tier-1 `open` × tier-3 absence cross-rule (F-15c).
        if (ev_in.get("source") == "jobs" and raw == "open"
                and (ev_in.get("elapsed_min") or 0) <= JOB_QUEUED_GRACE_MIN):
            state, tier, rule = "queued", 3, (
                "registry open with no transcript yet, within %d min grace" % JOB_QUEUED_GRACE_MIN)
        else:
            state, tier, rule = "dead", 3, "no transcript"

    # tier-2 override: F-18a drill correlation merged a live proc row's evidence onto
    # this canonical registry row. A live process outranks a mtime-derived verdict.
    pl = ev_in.get("proc_liveness")
    if pl in ("working", "idle") and state in ("queued", "stale", "dead", "unknown"):
        return out(pl, 2, "proc", "live correlated process (F-18a) outranks mtime derivation")
    return out(state, tier, "mtime", rule)
