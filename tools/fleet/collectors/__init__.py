"""collect_all() — backbone process scan → per-harness enrichment → liveness → dispatch jobs.

Assembled incrementally: procscan is the backbone (session existence). Enrichment,
liveness, and dispatch modules are imported defensively so a partial checkout / a failing
enricher never drops backbone rows (PRD §1: enrichment fills fields; it does not decide existence).
"""
import importlib
import copy
import os
from pathlib import Path
import sys
import time as _time
from types import SimpleNamespace

from . import procscan
from ..refresh import LiveSnapshot


_JOB_OBSERVATIONS = {}
_OBSERVATION_SUCCESSES = {}
FIRST_FRAME_USAGE_WAIT = 5.0


def _copy_job_observation_fallback(jobs, node_evidence, degradations,
                                  pending_delivery, malformed):
    """Keep only the fields used to preserve jobs after a failed registry read."""
    copied_jobs, copied_degradations, copied_pending = copy.deepcopy(
        (jobs, degradations, pending_delivery))
    return SimpleNamespace(
        # node_evidence was copied at dispatch's collector boundary and is
        # immutable after publication, so the fallback snapshot can share it.
        jobs=copied_jobs, node_evidence=node_evidence,
        degradations=copied_degradations, pending_delivery=copied_pending,
        malformed=malformed,
    )


def _observation_health(key, source, error=None, cause=None):
    """The same health vocabulary as RefreshPump, bound to this publication.

    ``error`` is the short text shown on screen; ``cause`` (default: the same text) is the more
    specific stage and reason the persisted observation record keeps."""
    now = _time.monotonic()
    cache_key = (key, source)
    if error is None:
        _OBSERVATION_SUCCESSES[cache_key] = now
        if len(_OBSERVATION_SUCCESSES) > 32:
            _OBSERVATION_SUCCESSES.pop(next(iter(_OBSERVATION_SUCCESSES)))
    success = _OBSERVATION_SUCCESSES.get(cache_key)
    return {"state": "failed" if error else "idle", "last_error": error,
            # The persisted observation record carries ``reason``, not ``last_error``.
            **({"reason": str(cause or error)[:160]} if error else {}),
            "last_success_at": success, "age": None if success is None else now - success}


def _enrich_steward(sessions, *, fast_first=False, record_supervision=True):
    """Keep the optional steward badge out of the fast required observation."""
    if fast_first:
        return
    try:
        from . import steward
        steward.enrich(sessions, **({} if record_supervision else {"record_supervision": False}))
    except Exception:
        pass


def _route_stem(path):
    return os.path.splitext(os.path.basename(path))[0] if isinstance(path, str) and path else None


def _scoped_resource_keep(sessions, jobs):
    """Which experiment runs a scoped (one-session) pass can show: the runs of a kept
    job's attempt (`projection._attach_resource_children`), of a kept route
    (`explorer.live` run children by route id / route file stem), and of a kept
    session's project (the STATUS popup's `changed:` line, `explorer.live._repo_results`).
    Any other run is not read. Fail-open: a run the test cannot judge is read, and an
    unbuildable test reads all."""
    try:
        from .. import route_chain
        from ..model import project_of
        projects = {project_of(getattr(session, "cwd", None)) for session in sessions}
        attempts, routes = set(), set()
        for job in jobs:
            attempt = getattr(job, "attempt_id", None)
            if attempt and attempt != "-":
                attempts.add(attempt)
            for name in ("route_id", "owner_route_id"):
                value = getattr(job, name, None)
                if value:
                    routes.add(value)
        for session in sessions:
            for line in route_chain.session_lines(session):
                if line.get("route_id"):
                    routes.add(line["route_id"])
    except Exception:
        return None

    run_projects = {}

    def keep(run):
        try:
            if (run.get("parent_attempt_id") in attempts
                    or run.get("route_id") in routes
                    or _route_stem(run.get("route")) in routes
                    or _route_stem(run.get("route_file")) in routes):
                return True
            cwd = run.get("cwd") if isinstance(run.get("cwd"), str) else ""
            if cwd not in run_projects:
                run_projects[cwd] = project_of(cwd)
            return run_projects[cwd] in projects
        except Exception:
            return True
    return keep


def _usage_cache_observation(snapshot, *, refresh_pending=False):
    """A completed cache read is ready even while an optional HTTP refresh is pending."""
    if not isinstance(snapshot, dict):
        return {"state": "failed", "attempted": True,
                "reason": "usage-cache-read-invalid"}
    item = {"state": "ok", "cache_state": snapshot.get("freshness") or "unknown",
            "attempted": True}
    if snapshot.get("observed_at") is not None:
        item["observed_at"] = snapshot.get("observed_at")
    if refresh_pending:
        item["refresh_state"] = "pending"
    elif isinstance(snapshot.get("error_observation"), dict):
        item["refresh_state"] = "failed"
        item["refresh_reason"] = snapshot["error_observation"].get("reason")
    return item


def _same_path(a, b):
    if not a or not b:
        return False
    return a == b or os.path.realpath(a) == os.path.realpath(b)


def _parent_read_context():
    utilities = str(Path(__file__).resolve().parents[3] / "utilities")
    if utilities not in sys.path:
        sys.path.insert(0, utilities)
    try:
        from peer_read_context import PeerReadContext
        from dispatch_supervision import passive_read_context
        return passive_read_context() or PeerReadContext()
    except ImportError:
        return None


def _effective_job_parent(job, *, read_context=None):
    """Display parent from the shared handover interpreter; never rewrite the row."""
    registered = getattr(job, "parent_sid", None)
    metadata, registry = getattr(job, "_registry_metadata", None), getattr(job, "_registry_path", None)
    if not isinstance(metadata, dict) or not registry:
        return registered, ""
    try:
        import sys
        from pathlib import Path
        utilities = str(Path(__file__).resolve().parents[3] / "utilities")
        if utilities not in sys.path:
            sys.path.insert(0, utilities)
        from dispatch_seat_handover import resolve_recipient
        context = read_context if read_context is not None else _parent_read_context()
        answer = resolve_recipient("job-holder", metadata=metadata, jobs=registry, read_context=context)
        return answer.session_id, answer.harness
    except ImportError:
        return "", ""


def _mark_dispatch_child_sessions(sessions, jobs):
    """Hide runtime session rows that are already represented by dispatch jobs.

    Claude exposes an env marker for child sessions at procscan time, but Codex/OpenCode
    headless runs only become identifiable after jobs.log is collected. Match active child
    jobs by runtime+cold cwd, while explicitly protecting the parent session cwd/id.
    """
    child_jobs = []
    parent_context = _parent_read_context()
    for j in jobs:
        if not getattr(j, 'cwd', None) or not getattr(j, 'harness', None):
            continue
        # F-50c: a plugin-queue row is its job's ONLY visible surface, and its cwd is the
        # plugin workspace — reconciling it against a same-cwd session would reclassify an
        # unrelated interactive session as that job's child (misattribution, not enrichment).
        if getattr(j, 'source', None) == 'plugin-queue':
            continue
        # A proc-scanned loop is a script, not a harness session; its cwd (often $HOME
        # after `cd "$AGENT_SCAN_ROOT"`) proves nothing about a session sitting there.
        if getattr(j, 'source', None) == 'proc' and str(getattr(j, 'mode', '') or '').startswith('loop/'):
            continue
        if not (getattr(j, 'is_child', False) or getattr(j, 'parent_sid', None)
                or getattr(j, 'parent_cwd', None) or getattr(j, 'parent_slug', None)):
            continue
        child_jobs.append(j)
    if not child_jobs:
        return
    # A procscan-marked child is stronger evidence than cwd reconciliation. Once a
    # runtime child already represents a job in the same harness/cwd, do not let that
    # job's shared cwd reclassify interactive root sessions as children as well.
    represented = {
        (s.harness, os.path.realpath(s.cwd))
        for s in sessions
        if getattr(s, 'is_child', False) and getattr(s, 'cwd', None)
    }
    for s in sessions:
        if getattr(s, 'is_child', False) or getattr(s, 'app_server', False) or not getattr(s, 'cwd', None):
            continue
        for j in child_jobs:
            if s.harness != j.harness:
                continue
            # A cwd-only dispatch record cannot identify an anonymous/root session:
            # absent parent identity is missing evidence, not proof that this session
            # is the runtime child. Direct procscan child markers and exact session
            # joins elsewhere remain the stronger association evidence.
            if not getattr(j, 'parent_sid', None):
                continue
            if not _same_path(s.cwd, j.cwd):
                continue
            if (j.harness, os.path.realpath(j.cwd)) in represented:
                continue
            # L1 (F-80): a session with no observed session_id cannot be proven to differ
            # from j.parent_sid. Absence of proof is not proof of absence — fail-closed and
            # never reclassify it as this job's child, rather than reading the missing id
            # as "not the parent."
            if getattr(j, 'parent_sid', None) and not getattr(s, 'session_id', None):
                continue
            parent_sid, _parent_harness = _effective_job_parent(j, read_context=parent_context)
            if not parent_sid:
                continue  # Unknown current lineage cannot prove this is a child.
            if s.session_id and parent_sid == s.session_id:
                continue
            if getattr(j, 'parent_cwd', None) and _same_path(s.cwd, j.parent_cwd):
                continue
            s.is_child = True
            break


def resolve_parent_edges(sessions, jobs):
    """F-80 L2a/L2b: resolve each dispatch job's parent-session edge exactly once.

    Sets ``j._parent_edge_sid`` (the sid to attach under, confirmed or grace-held, else
    None) and ``j._parent_edge_promoted_orphan`` (True only when this tick's verdict is a
    fresh project-level orphan promotion) on every job with ``is_child`` and a
    ``parent_sid``. render and any ``--json`` consumer read these instead of re-deriving
    orphan status from a display-filtered session list (C6/C13b) — a single decision point,
    not a parallel copy. Both ephemeral attributes follow the existing leading-underscore,
    non-dataclass-field convention (e.g. ``_runtime_session_id`` in dispatch.py) so they
    never leak into ``--json`` output on their own.
    """
    from .. import model
    sessions_by_sid = {}
    for session in sessions:
        if getattr(session, "session_id", None):
            sessions_by_sid.setdefault(session.session_id, []).append(session)
    managed_parents = model.unique_managed_parents(sessions)
    parent_context = _parent_read_context()
    for j in jobs:
        parent_sid = getattr(j, "parent_sid", None)
        if not parent_sid and getattr(j, "caller_sid", None):
            # Caller identity is observational: an exact SID or a verified session
            # continuation may link it. A pane/cwd alone never selects another user.
            caller_sid, harness = j.caller_sid, getattr(j, "caller_harness", None)
            candidates = [s for s in sessions if harness == s.harness
                          and caller_sid in [s.session_id, *(getattr(s, "session_aliases", None) or [])]
                          and model.session_parent_visible(s) and not getattr(s, "is_child", False)]
            j._parent_edge_sid = candidates[0].session_id if len(candidates) == 1 else None
            j._parent_edge_promoted_orphan = False
            continue
        if not (getattr(j, "is_child", False) and parent_sid):
            continue
        parent_sid, parent_harness = _effective_job_parent(j, read_context=parent_context)
        j._current_route_holder = None
        j._route_holder = None
        metadata, registry = getattr(j, "_registry_metadata", None), getattr(j, "_registry_path", None)
        if isinstance(metadata, dict) and registry:
            from dispatch_seat_handover import eligible_row, route_assigned
            if eligible_row(metadata):
                if metadata["worker_type"] == "owner" and getattr(j, "status", None) in ("open", "running"):
                    # An empty pair records an unknown holder on an open owner row.
                    # None leaves the legacy display links available for other rows.
                    j._current_route_holder = (parent_harness, parent_sid) if parent_harness and parent_sid else ("", "")
                elif parent_sid and route_assigned(metadata, registry, read_context=parent_context):
                    j._route_holder = (parent_harness, parent_sid)
        if not parent_sid:
            j._parent_edge_sid, j._parent_edge_promoted_orphan = model.parent_edge_unknown(j.slug)
            continue  # Unreadable current lineage cannot establish a new managed-dir edge.

        candidates = sessions_by_sid.get(parent_sid, [])
        if parent_harness:
            candidates = [s for s in candidates if s.harness == parent_harness]
        visible = [s for s in candidates if model.session_parent_visible(s)
                   and not getattr(s, "is_child", False)]
        parent_session = (visible[0] if len(visible) == 1 else
                          candidates[0] if len(candidates) == 1 else None)
        resolved_sid = parent_sid
        directory = getattr(j, "parent_managed_dir", None)
        # A managed app-server can know the current fork while its visible TUI
        # still carries the original thread. Resolve the exact client here,
        # before grace/orphan classification, not later in the renderer.
        hidden_companion = (parent_session is not None
                            and getattr(parent_session, "app_server", False)
                            and getattr(parent_session, "managed_dir", None) == directory
                            and getattr(parent_session, "liveness", None) != "dead")
        if (not visible and (not candidates or hidden_companion) and directory
                and getattr(j, "source", None) != "plugin-queue"):
            client = managed_parents.get(os.path.normpath(directory))
            if client is not None and getattr(client, "session_id", None):
                parent_session = client
                resolved_sid = client.session_id
        if parent_session is None:
            # Complete collector-side absence — cannot be told apart from a real registry
            # gap, so it gets grace like any other non-visible reason (F-80 L2c "완전 부재").
            parent_visible = None
            dead_evidence = False
        else:
            parent_visible = model.session_parent_visible(parent_session)
            dead_evidence = getattr(parent_session, "liveness", None) == "dead"
        edge_sid, promoted = model.parent_edge_resolve(
            j.slug, parent_sid, parent_visible, dead_evidence, display_sid=resolved_sid)
        j._parent_edge_sid = edge_sid
        j._parent_edge_promoted_orphan = promoted


def _adopt_child_titles(sessions, jobs):
    """Atomically associate title, NOW, context/exec, and sub-agents from one exact child."""
    children = [s for s in sessions if getattr(s, 'is_child', False)]
    by_identity = {}
    by_session_id = {}
    by_cwd = {}
    for child in children:
        identity = (getattr(child, 'harness', None), getattr(child, 'pid', None),
                    getattr(child, 'proc_start', None))
        if all(item is not None for item in identity):
            by_identity.setdefault(identity, []).append(child)
        if child.harness and child.session_id:
            by_session_id.setdefault((child.harness, child.session_id), []).append(child)
        if child.cwd and child.harness:
            by_cwd.setdefault((child.harness, os.path.realpath(child.cwd)), []).append(child)
    for job in jobs:
        # F-50c: a plugin-queue row already carries the plugin's own name/summary and has no
        # runtime child session of its own — there is nothing to adopt, and a cwd-wide match
        # would borrow another session's title.
        if getattr(job, 'source', None) == 'plugin-queue':
            continue
        source = None
        ambiguity = None
        identity = (getattr(job, 'harness', None), getattr(job, 'pid', None),
                    getattr(job, 'proc_start', None))
        if all(item is not None for item in identity):
            candidates = by_identity.get(identity, [])
            if len(candidates) == 1:
                source = candidates[0]
            elif len(candidates) > 1:
                ambiguity = "multiple-child-identity-candidates"
        runtime_sid = getattr(job, '_runtime_session_id', None)
        if source is None and ambiguity is None and runtime_sid and getattr(job, 'harness', None):
            candidates = by_session_id.get((job.harness, runtime_sid), [])
            if len(candidates) == 1:
                source = candidates[0]
            elif len(candidates) > 1:
                ambiguity = "multiple-child-session-id-candidates"
        has_exact_binding = all(item is not None for item in identity) or bool(runtime_sid)
        if (source is None and ambiguity is None and not has_exact_binding
                and getattr(job, 'cwd', None) and getattr(job, 'harness', None)):
            candidates = by_cwd.get((job.harness, os.path.realpath(job.cwd)), [])
            if len(candidates) == 1:
                source = candidates[0]
            elif len(candidates) > 1:
                ambiguity = "multiple-child-cwd-candidates"
        if source is None:
            if ambiguity:
                job.association_ambiguity = ambiguity
                # Refuse the ambiguous Session join, but retain an independently
                # attempt-owned fallback summary when dispatch already supplied one.
                if not getattr(job, "_summary_sid", None):
                    job.summary = None
                    job.summary_ts = None
            continue
        source_sid = getattr(source, "session_id", None)
        source_attempt = getattr(source, "attempt_id", None)
        job_attempt = getattr(job, "attempt_id", None)
        if ((runtime_sid and source_sid and runtime_sid != source_sid)
                or (job_attempt and source_attempt and job_attempt != source_attempt)):
            job.association_ambiguity = "child-native-identity-conflict"
            continue
        job._child_session_associated = True
        # Identity association alone is not enough to suppress the attempt-log
        # fallback.  `claude -p --no-session-persistence` exposes a session id and
        # process but no persistent transcript, so only a child with an actual
        # refresh input can own title/NOW generation.
        job._child_refresh_associated = bool(
            getattr(source, "_transcript_path", None)
            or getattr(source, "_refresh_source", None)
        )
        # Values cross the boundary as one association decision. Attempt-stream
        # telemetry/sub-agents already attached to the job are stronger and stay
        # authoritative.  This fallback never borrows from the parent session.
        if not getattr(job, 'title', None):
            job.title = getattr(source, 'title', None)
        if not getattr(job, 'summary', None):
            job.summary = getattr(source, 'summary', None)
            job.summary_ts = getattr(source, 'summary_ts', None)
        if getattr(job, 'subagents', None) is None:
            job.subagents = getattr(source, 'subagents', None)
        runtime_sid = getattr(job, "_runtime_session_id", None)
        if (source_sid and (runtime_sid is None or runtime_sid == source_sid)
                and source_attempt == job_attempt):
            from . import shell_jobs
            job.shell_jobs = shell_jobs.merge_jobs(
                getattr(job, "shell_jobs", None), getattr(source, "shell_jobs", None))
            current_observation = getattr(job, "shell_job_observation", None)
            if (not isinstance(current_observation, dict)
                    or current_observation.get("state") == "unavailable"):
                job.shell_job_observation = getattr(source, "shell_job_observation", None)
        # The cwd join above remains useful for legacy TITLE/NOW, but cannot
        # authorize telemetry. Reject conflicting facts even when another key
        # (for example a PID before reuse) matched.
        exact_process = (all(item is not None for item in identity)
                         and identity == (source.harness, source.pid, source.proc_start))
        exact_session = bool(runtime_sid and runtime_sid == source_sid)
        conflicts = any(left is not None and right is not None and left != right
                        for left, right in (
                            (runtime_sid, source_sid), (job_attempt, source_attempt)))
        # A native child can have a different PID from its registered wrapper.
        # Equal PIDs with conflicting start times are reuse, not a wrapper join.
        if (getattr(job, 'pid', None) == getattr(source, 'pid', None)
                and getattr(job, 'proc_start', None) is not None
                and getattr(source, 'proc_start', None) is not None
                and job.proc_start != source.proc_start):
            conflicts = True
        if (not getattr(job, '_dispatch_context_owned', False)
                and (exact_process or exact_session) and not conflicts):
            for field_name in (
                    'ctx_pct', 'active_context_tokens', 'context_window_tokens',
                    'context_display_window_tokens', 'context_policy', 'compaction_pressure',
                    'session_input_tokens', 'session_cached_input_tokens',
                    'session_output_tokens', 'session_reasoning_output_tokens',
                    'session_total_tokens', 'exec_tool'):
                setattr(job, field_name, getattr(source, field_name, None))
            job._context_evidence = getattr(source, '_context_evidence', None)
            job._dispatch_context_owned = True


def answer_wait_view(answer_waits, sessions):
    """Fleet's view of the shared answer board, each sent message answer marked with what it waits for.

    Read live here (rule 5): a window's shell and release are not part of the shared answer record,
    and only a session whose state says it rests waits on the person (a working one takes the
    answer when its turn ends). Run once each session's liveness is classified.
    """
    import session_shell
    from ..refresh import fleet_answer_wait_view
    states = {(session.harness, sid): session.liveness for session in sessions
              for sid in (session.session_id, *(getattr(session, "session_aliases", None) or ())) if sid}
    session_shell.mark_answer_waits(answer_waits.get("items", ()), states)
    return fleet_answer_wait_view(answer_waits)


def shell_upgrade_view(sessions):
    """Mark each session whose shell host runs an older release (and whether it
    can hand over to a successor on its own), read live from its one exact
    shell binding. Display/selection facts only; no binding leaves both false.
    """
    import session_shell

    by_key = {}
    for row in session_shell.bindings():
        by_key.setdefault((row.get("harness"), row.get("sid")), []).append(row)
    for session in sessions:
        session.shell_upgrade_reason = None
        session.tidy_stage = ""
        sids = [sid for sid in (session.session_id,
                                *(getattr(session, "session_aliases", None) or ())) if sid]
        rows = [row for sid in sids for row in by_key.get((session.harness, sid), ())]
        if len(rows) != 1:
            continue
        binding = rows[0]
        try:
            session.old_shell = session_shell.release_behind(binding) is True
        except Exception:
            session.old_shell = False
        # A merged background row describes the viewer's window. For all
        # other rows the row's own native birth must match the binding.
        viewer = getattr(session, "_parked_viewer_process", None)
        if viewer is not None or getattr(session, "_parked_viewer", None):
            if not isinstance(viewer, (tuple, list)) or len(viewer) != 2:
                continue
            pid, start = viewer
        else:
            pid, start = getattr(session, "pid", None), getattr(session, "proc_start", None)
        birth_ok = (type(pid) is int and pid > 1 and isinstance(start, str) and bool(start)
                    and binding.get("native_pid") == pid and binding.get("native_start") == start)
        expected_sid = (getattr(session, "_parked_viewer", None)
                        if viewer is not None or getattr(session, "_parked_viewer", None)
                        else session.session_id)
        if birth_ok and binding.get("sid") == expected_sid:
            # Only a window with an active stage needs the more expensive
            # result lookup. As in the panel, a waiting result takes priority.
            try:
                from .steward import _shell_seat
                import session_tidy

                pane = _shell_seat(session.harness, expected_sid, pid, binding=binding)
                if pane is not None:
                    seat = session_tidy.session_seat(pane, session.harness, expected_sid)
                    stage, _ = session_tidy.stage_notice_display(seat, session.harness, expected_sid)
                    if stage and not session_tidy.waiting_notice_display(
                            seat, session.harness, expected_sid, with_level=True)[0]:
                        session.tidy_stage = stage
            except Exception:
                session.tidy_stage = ""
        if session.old_shell and birth_ok:
            try:
                session.shell_upgrade_reason = session_shell.upgrade_wait_reason(binding)
            except Exception:
                pass


# Where a row's window is, display only: what a viewer hands to the session it holds.
_WINDOW_FIELDS = ("herdr_attached", "pane_location", "multiplexer", "pane_corner",
                  "tmux_pane", "tmux_server", "detached", "_herdr_name")


def merge_parked_viewers(sessions, *, links=None):
    """One row for a conversation sent to the background: the held session's, in the viewer's window.

    Claude's `/bg` leaves the window's process as a viewer of the old session id while the
    conversation goes on as another session in another process, so two live processes would draw
    two rows: the window under the old id, and the held session with no window. When
    ``session_registry.steady_parked_links`` (the one judgment, read live once for the pass) links
    them, the viewer's row goes and its window placement and its waits for the person move to the
    held session's row, which also answers to the old id (a display join, like a resume alias).
    No link, a missing or second row on either side, or a row whose process start is not the
    link's keeps both rows: two rows are better than one wrong one.

    This is the pass's decision: each merged row carries ``_parked_viewer`` (the old id), and the
    number assignment and the pane header read that, never a second judgment. ``sessions`` is
    changed in place; the merged ``{viewer id: held id}`` is returned.
    """
    from .. import session_registry
    from . import interaction as interaction_collector
    if links is None:
        if not any(getattr(s, "harness", None) == "claude" for s in sessions):
            return {}
        links = session_registry.steady_parked_links("claude")
    gone, merged = set(), {}
    for viewer_sid, link in (links.get("successor") or {}).items():
        def rows(sid, pid):
            return [s for s in sessions if getattr(s, "harness", None) == "claude"
                    and getattr(s, "session_id", None) == sid and getattr(s, "pid", None) == pid]
        viewers, held = rows(viewer_sid, link.get("viewer_pid")), rows(link.get("session_id"), link.get("pid"))
        if len(viewers) != 1 or len(held) != 1 or id(viewers[0]) in gone:
            continue
        viewer, row = viewers[0], held[0]
        if getattr(row, "proc_start", None) not in (None, link.get("proc_start")):
            continue
        for name in _WINDOW_FIELDS:
            if hasattr(viewer, name):
                setattr(row, name, getattr(viewer, name))
        # The old id still owns its waits for the person (ownership does not move): the row the
        # window now shows carries them, as the window's row did.
        row.interaction_state = interaction_collector.prefer(
            getattr(row, "interaction_state", None), getattr(viewer, "interaction_state", None))
        seen = {item.get("item_id") for item in (row.interaction_observations or []) if isinstance(item, dict)}
        row.interaction_observations = list(row.interaction_observations or []) + [
            item for item in (getattr(viewer, "interaction_observations", None) or [])
            if not (isinstance(item, dict) and item.get("item_id") in seen)]
        row.session_aliases = list(dict.fromkeys(
            [*(getattr(row, "session_aliases", None) or []), viewer_sid,
             *(getattr(viewer, "session_aliases", None) or [])]))
        row._parked_viewer = viewer_sid
        row._parked_viewer_process = (link.get("viewer_pid"), link.get("viewer_start"))
        merged[viewer_sid] = row.session_id
        gone.add(id(viewer))
    if gone:
        sessions[:] = [s for s in sessions if id(s) not in gone]
    return merged


def apply_session_aliases(sessions):
    """Attach each row's prior session ids (resume/fork), display-join use only.

    Must run before the peer and steward joins — both key on `(harness, session_id)` and
    both can be addressed by an id the session no longer uses. A window whose conversation was
    sent to the background becomes the held session's row first (``merge_parked_viewers``).
    """
    from .. import session_registry
    try:
        merge_parked_viewers(sessions)
    except Exception:
        pass
    # A merged window's old id is still a live process's identity: only its own merged row
    # answers to it.
    live_ids = {(str(getattr(s, "harness", "") or "").lower(), sid) for s in sessions
                for sid in (getattr(s, "session_id", None), getattr(s, "_parked_viewer", None)) if sid}
    for s in sessions:
        harness = str(getattr(s, "harness", "") or "").lower()
        if not getattr(s, "pid", None) or harness not in session_registry.HARNESSES:
            continue
        own = getattr(s, "_parked_viewer", None)
        try:
            aliases = session_registry.session_aliases(harness, s.pid)
        except Exception:
            continue
        # A `--fork-session` parent can still be running under its own row. Adopting its
        # id here would make two rows answer to one key and hand the parent's messages to
        # the child, so an id that is still someone's current identity is never an alias.
        aliases = [a for a in aliases if a == own or (harness, a) not in live_ids]
        existing = getattr(s, "session_aliases", None) or []
        merged = list(dict.fromkeys(
            alias for alias in (*existing, *aliases) if alias == own or (harness, alias) not in live_ids
        ))
        if merged:
            s.session_aliases = merged


def apply_peer_rows(sessions, by_key):
    """Project the ledger's per-session rows onto the Session objects.

    Joins over every id a row answers to, not just its current one: a resumed session's
    receipts are split across its old and new id, and only the older key carries the
    sender identity (measured 2026-09-09 — the newer key held a bare `notice` whose
    `from.session_id` was empty). Counters sum; each "last" takes the freshest entry
    (`age_min` counts minutes since, so smaller is newer).
    """
    from .. import session_registry
    for s in sessions:
        if not getattr(s, "session_id", None):
            continue
        rows = [by_key[key] for key in session_registry.session_join_keys(s) if key in by_key]
        if rows:
            s.peer_sent_1h = sum(row.get("sent_1h", 0) for row in rows)
            s.peer_recv_1h = sum(row.get("recv_1h", 0) for row in rows)
        def _age(entry):
            # A missing or non-numeric age must not win the "freshest" comparison — `or 0`
            # would rank an unparseable entry ahead of every real one.
            age = entry.get("age_min")
            return age if isinstance(age, (int, float)) and not isinstance(age, bool) else float("inf")

        for field, attr in (("last_recv", "peer_last_recv"), ("last_sent", "peer_last_sent")):
            entries = [row[field] for row in rows if row.get(field)]
            if entries:
                setattr(s, attr, min(entries, key=_age))
        duties = [entry for row in rows for entry in row.get("pending_obligations", [])]
        if duties:
            s.peer_obligations = sorted(
                duties, key=lambda item: (item.get("kind", ""), item.get("age_min", 0))
            )[:8]


def _session_census_observation(sessions, herdr_observed):
    """Join this process snapshot to herdr and native session identities.

    ``herdr_observed.complete`` covers herdr's own observation only. It cannot
    certify the separately collected process rows, so the downstream absence
    count is complete only when both observations and every row identity are
    complete in this same collection pass.
    """
    herdr_complete = (isinstance(herdr_observed, dict)
                      and herdr_observed.get("complete") is True)
    process_complete = getattr(sessions, "census_complete", False) is True
    reasons = list(getattr(sessions, "census_reasons", ()))
    live = set()
    native_sid_complete = True
    for session in sessions:
        harness = getattr(session, "harness", None)
        sid = getattr(session, "session_id", None)
        if (not isinstance(harness, str) or harness.lower() not in procscan.HARNESSES
                or not isinstance(sid, str) or not sid.strip()):
            native_sid_complete = False
            continue
        live.add((harness.lower(), sid))
    if not process_complete and not reasons:
        reasons.append("process-census-unverified")
    if not native_sid_complete:
        reasons.append("native-session-id-unobserved")
    return {
        "complete": herdr_complete and process_complete and native_sid_complete,
        "herdr_complete": herdr_complete,
        "process_complete": process_complete,
        "process_reasons": tuple(dict.fromkeys(reasons)),
        "native_sid_complete": native_sid_complete,
        "live": frozenset(live),
    }


def _collect_all(harness_filter=None, jobs_path=None, usage="cache-only", fast_first=False, *,
                 include_report_verification=True, route_sessions=None, route_view=None):
    """Return (sessions, jobs).

    harness_filter: optional iterable of harness names (fleet + dispatch both honor it).
    jobs_path:      override for .dispatch/jobs.log (else env / default).
    usage:          only exact ``refresh`` may schedule a background usage fetch;
                    all other values are cache-only.
    fast_first:     internal basic-live observation hint. Exact classification,
                    NOW and resource inputs stay attached; display details fill
                    independently. ``--once``/JSON keep the full pass.
    route_sessions: collect only what a display of these native sessions draws; the
                    peer-message ledger, prompt display, event times, location,
                    campaign label and pending-delivery count are left out.
    route_view:     ``"routes"`` (with ``route_sessions``): the routes popup, which
                    also draws no steward badge. Any other value is ignored.
    """
    job_key = (str(jobs_path or os.environ.get("AGENT_DISPATCH_JOBS") or ""),
               tuple(sorted(harness_filter or ())))
    if route_sessions is not None:
        job_key += (tuple(sorted(route_sessions)),)
    observations = {}
    sessions = procscan.scan(harness_filter=harness_filter)

    # --- per-harness passive enrichment (each enricher self-resolves its home from env) ---
    enrichers = {}
    modules = {}
    for name in ("claude", "codex", "opencode"):
        try:
            mod = importlib.import_module("." + name, __package__)
            modules[name] = mod
            enrichers[name] = mod.enrich
        except Exception:
            pass
    # Reserve strong process-owned identities before any PID-ordered fallback.
    # Codex uses this to prevent one same-cwd rollout from labeling two TUIs.
    codex_tick = None
    try:
        prepare = getattr(modules.get("codex"), "prepare_tick", None)
        if prepare and any(s.harness == "codex" for s in sessions):
            codex_tick = prepare(sessions, wait_timeout=0.0 if fast_first else 0.2)
    except Exception:
        pass
    for s in sessions:
        s._fast_first = bool(fast_first)
        fn = enrichers.get(s.harness)
        if s.harness == "claude":
            continue  # resolve once after the existing foreground pane observation
        if fn:
            try:
                if s.harness == "codex" and codex_tick is not None:
                    fn(s, tick=codex_tick)
                else:
                    fn(s)
            except Exception:
                pass  # enrichment failure never removes the backbone row
    # Managed Codex: the hidden app-server row shares the tag its TUI client minted,
    # joined on the exact managed state dir (additive; never touches an existing tag).
    try:
        share_tags = getattr(modules.get("codex"), "share_managed_tags", None)
        if share_tags and codex_tick is not None:
            share_tags(sessions)
    except Exception:
        pass
    # B-2c: server → client copy of tier-1 session_registry state (sessionId/status),
    # the same managed_dir pairing as share_tags above but the opposite direction.
    try:
        share_registry_state = getattr(modules.get("codex"), "share_managed_registry_state", None)
        if share_registry_state and codex_tick is not None:
            share_registry_state(sessions)
    except Exception:
        pass
    # One exact OpenCode session id → one row. If multiple process rows prove
    # the same current selection, keep the strongest binding before the exact
    # herdr/steward/peer joins below, which all key on session_id.
    try:
        collapse = getattr(modules.get("opencode"), "collapse_duplicate_sids", None)
        if collapse and any(s.harness == "opencode" and getattr(s, "session_id", None)
                            for s in sessions):
            collapse(sessions)
    except Exception:
        pass

    # F-100b: herdr attachment — one `herdr agent list` per snapshot, exact session-id
    # match; additive enrichment that never touches liveness or row existence.
    herdr_observed = None
    try:
        from . import herdr as _herdr
        observed = _herdr.enrich(sessions, wait_timeout=0.0 if fast_first else 0.2)
        if isinstance(observed, dict):
            herdr_observed = observed
            incomplete = not observed.get("complete")
            observations["herdr"] = _observation_health(
                job_key, "herdr", observed.get("last_error") if incomplete else None,
                observed.get("cause") if incomplete else None)
    except Exception as exc:
        observations["herdr"] = _observation_health(job_key, "herdr", "%s: %s" % (type(exc).__name__, exc))
    if not fast_first:
        # aedd50: the tmux pane of sessions Herdr did not place (display only).
        try:
            from . import tmux as _tmux
            _tmux.enrich(sessions)
        except Exception:
            pass
    for s in sessions:
        if s.harness == "claude" and enrichers.get("claude"):
            try:
                enrichers["claude"](s, tick={s.pid: getattr(s, "_pane_session_claim", None)},
                                    **({"defer_subagents": True} if route_sessions is not None else {}))
            except Exception:
                pass
    # Session directories describe work; the foreground observation above used
    # process launch directories. Do not change those matching inputs mid-pass.
    from .. import session_cwd
    session_cwd.project(sessions)
    # Claude ids and directories exist only now: join their clear/compact predecessors on
    # the pane the herdr pass matched, before any join that keys on session id.
    try:
        from . import herdr as _herdr_aliases
        _herdr_aliases.join_deferred_pane_aliases(sessions)
    except Exception:
        pass
    # Exact Fleet-owned decision/approval waits are additive enrichment. Run
    # after harness identity resolution and before the single liveness verdict.
    try:
        from . import interaction as _interaction
        interaction_now = _time.time()
        for s in sessions:
            try:
                _interaction.enrich(s, now=interaction_now)
            except Exception:
                pass
    except Exception:
        pass

    # Resume/fork aliases must be resolved BEFORE the two ledger joins below, which both
    # key on `(harness, session_id)`: a resumed session's older receipts and any steward
    # marker written before the resume still name the id it used to have.
    try:
        apply_session_aliases(sessions)
    except Exception:
        pass

    # Resume attention is a read-only view of existing notice/ledger facts.
    try:
        import session_resume
        import session_tidy
        with session_tidy.seat_ledger_readonly_scope():     # (the view only looks at the rows)
            for session in sessions:
                try:
                    session._resume_attention = session_resume.status_for_session(
                        session.harness, getattr(session, "session_id", None))
                except (OSError, ValueError, KeyError, TypeError, RuntimeError):
                    pass
    except ImportError:
        pass

    answer_waits = None
    fleet_answer_waits = None
    try:
        utilities = str(Path(__file__).resolve().parents[3] / "utilities")
        if utilities not in sys.path:
            sys.path.insert(0, utilities)
        import human_wait_state
        answer_waits = human_wait_state.cached_fleet_view(now=_time.time())
        if answer_waits is None:
            answer_waits = {"items": [], "by_session": {}, "complete": False,
                            "total": 0, "older": 0, "health": [
                                {"source": "cache", "state": "unknown"}]}
        from ..refresh import fleet_answer_wait_view
        fleet_answer_waits = fleet_answer_wait_view(answer_waits)
        # A row answers for its own id and its resume/fork aliases (a merged window's old id
        # among them); an id more than one row answers to belongs to none of them here.
        from .. import session_registry
        answering = {}
        for session in sessions:
            for key in session_registry.session_join_keys(session):
                answering.setdefault(key, set()).add(id(session))
        for session in sessions:
            own = {key[1] for key in session_registry.session_join_keys(session)
                   if answering.get(key) == {id(session)}}
            harness = getattr(session, "harness", None)
            ids = {item.get("id") for item in answer_waits.get("items", ())
                   if item.get("session_id") in own and item.get("harness") == harness
                   and item.get("stale") == "current" and item.get("answer") != "sent"}
            if ids:
                session.interaction_observations.extend(
                    {"kind": {"human gate": "decision", "blocked owner": "decision",
                              "marker": "decision"}.get(item.get("kind"), item.get("kind")),
                 "source": item.get("source"),
                 "waiting_since": item.get("since"), "item_id": item.get("id")}
                for item in answer_waits.get("items", ())
                if item.get("id") in ids)
        if not answer_waits.get("complete", False):
            reasons = ";".join(str(item.get("state", "unknown"))
                                for item in answer_waits.get("health", ()))
            observations["answer-waits"] = _observation_health(
                job_key, "answer-waits", reasons[:160] or "observation-incomplete")
    except Exception as exc:
        observations["answer-waits"] = _observation_health(
            job_key, "answer-waits", "%s: %s" % (type(exc).__name__, str(exc)[:160]))

    # One shared live assignment pass; peer trailers and Herdr read the same snapshot. It ends by
    # redrawing a Herdr pane header that still shows another number.
    # Preserve each collector's claimed number before either assignment pass
    # overwrites it: the overview judges claimed-vs-shared mismatch from it.
    for s in sessions:
        if getattr(s, "session_tag", None):
            s.claimed_tag = s.session_tag
    try:
        from ..session_tags import assign
        assign(sessions)
    except Exception:
        pass
    try:
        from ..session_handle import resolve_tag
        for s in sessions:
            if s.harness in {"claude", "codex", "opencode"} and s.session_id:
                if getattr(s, "session_tag", None) and not getattr(s, "claimed_tag", None):
                    s.claimed_tag = s.session_tag
                s.session_tag = resolve_tag(s.harness, s.session_id)
    except Exception:
        pass
    # Keep a claim only where assignment overwrote it. An equal claim says
    # nothing the shared tag does not, and whether a collector read it before
    # the passes depends on that collector's warm cache, so a warm process and
    # a new one would publish different snapshots for the same sessions.
    for s in sessions:
        if getattr(s, "claimed_tag", None) == getattr(s, "session_tag", None):
            s.claimed_tag = None

    # F-100c: the badge is optional for first-screen readiness. The detail
    # worker attaches it after the required screen has completed.
    if not (route_sessions is not None and route_view == "routes"):
        _enrich_steward(sessions, fast_first=fast_first,
                        record_supervision=route_sessions is None)

    # F-51d: JSON telemetry projection — cache-only lookup (never schedules a background
    # `git rev-list`; the live render path's own ahead_behind() calls are what populate the
    # cache over ticks). Absence stays None (F-51d "absence is normal"), never synthesized 0.
    try:
        from .. import gitinfo
        for s in sessions:
            counts = gitinfo.cached_ahead_behind(getattr(s, "cwd", None))
            if counts:
                s.branch_ahead, s.branch_behind = counts
    except Exception:
        pass

    # --- account usage: cache snapshot on every path; only live may request refresh ---
    usage_meta = {}
    usage_snapshots = {}
    try:
        from . import usage_cache
        for harness in ("claude", "codex", "opencode"):
            if harness_filter is not None and harness not in set(harness_filter):
                continue
            snap = usage_cache.account_usage(harness, usage=usage if usage == "refresh" else "cache-only")
            if not isinstance(snap, dict):
                raise TypeError("usage-cache-read-invalid")
            usage_snapshots[harness] = snap
            error_observation = snap.get("error_observation")
            usage_meta[harness] = {k: snap.get(k) for k in ("freshness", "observed_at")}
            freshness = snap.get("freshness")
            refresh_pending = (usage == "refresh" and usage_cache.refresh_in_flight(
                harness, max_age=FIRST_FRAME_USAGE_WAIT))
            observations["usage:" + harness] = _usage_cache_observation(
                snap, refresh_pending=refresh_pending)
            if harness == "opencode":
                go_scope = opencode_scope = entitlement_scope = None
                selected = None
                opencode_v2 = False
                try:
                    utilities = Path(__file__).resolve().parents[3] / "utilities"
                    if str(utilities) not in sys.path:
                        sys.path.insert(0, str(utilities))
                    import opencode_runtime
                    opencode_v2 = opencode_runtime.is_v2()
                    if opencode_v2:
                        selected = opencode_runtime.selected_go_usage_observation()
                        if selected.state == "unavailable":
                            go_scope = opencode_scope = entitlement_scope = None
                        else:
                            go_scope = selected.provider_scope or "unscoped"
                            opencode_scope = selected.opencode_scope or "unscoped"
                            entitlement_scope = selected.entitlement_scope
                    else:
                        go_observation = opencode_runtime.account_scope_observation("opencode-go")
                        opencode_observation = opencode_runtime.account_scope_observation("opencode")
                        go_scope = go_observation.scope
                        opencode_scope = opencode_observation.scope
                        entitlement_scope = opencode_scope
                    openai_observation = opencode_runtime.account_scope_observation("openai")
                    openai_scope = openai_observation.scope
                    scopes = {scope for scope in (go_scope, opencode_scope, openai_scope)
                              if scope is not None}
                    providers = usage_cache.provider_records("opencode", account_scopes=scopes)
                    snap["providers"] = providers
                    usage_meta[harness]["providers"] = providers
                    payload = snap.get("payload")
                    availability = payload.get("provider_availability") if isinstance(payload, dict) else None
                    if isinstance(availability, dict):
                        current_scope = {
                            "opencode-go": go_scope,
                            "opencode-go-entitlement": entitlement_scope,
                            "opencode": opencode_scope,
                            "openai": openai_scope,
                        }
                        payload["provider_availability"] = {
                            provider: row for provider, row in availability.items()
                            if isinstance(row, dict)
                            and row.get("account_scope") == current_scope.get(provider)
                        }
                    payload_scope = payload.get("account_scope") if isinstance(payload, dict) else None
                    if opencode_v2 and isinstance(payload, dict):
                        if not isinstance(payload_scope, str):
                            prior_scopes = {
                                row.get("account_scope")
                                for provider, row in (availability or {}).items()
                                if provider in {"opencode-go", "opencode-go-entitlement"}
                                and isinstance(row, dict)
                                and isinstance(row.get("account_scope"), str)
                            }
                            payload_scope = next(iter(prior_scopes)) if len(prior_scopes) == 1 else None
                    if (opencode_v2 and isinstance(payload, dict)
                            and (go_scope is None or payload_scope != go_scope)):
                        # The account can switch while the usage request is in
                        # flight. Keep its observation tagged to its source, but
                        # do not render its quota or denial as the new account's.
                        for key in ("rl_5h", "rl_7d", "rl_ms", "rs_5h", "rs_7d",
                                    "rl_windows", "windows", "error", "detail", "reason",
                                    "credential_integration_id", "credential_source",
                                    "credential_type"):
                            payload.pop(key, None)
                except Exception:
                    usage_meta[harness]["providers"] = []
                if isinstance(error_observation, dict):
                    error_scope = error_observation.get("account_scope")
                    selected_unavailable = (selected is not None
                                             and selected.state == "unavailable")
                    local_reason = (getattr(selected, "reason", None)
                                    if selected_unavailable else None)
                    # An unscoped marker is meaningful only while the currently
                    # selected credential still confirms that exact local absence.
                    if (error_scope is None and not (
                            selected_unavailable and local_reason == error_observation.get("reason")
                            and local_reason in {"credential-not-found", "credential-store-unavailable",
                                                 "credential-store-read-failed"})):
                        error_observation = None
                        snap["error_observation"] = None
                    elif (error_scope is not None and error_scope != (go_scope or "unscoped")):
                        error_observation = None
                        snap["error_observation"] = None
                if (opencode_v2 and selected is not None and selected.state == "unavailable"
                        and getattr(selected, "reason", None) in {
                            "credential-not-found", "credential-store-unavailable",
                            "credential-store-read-failed"}
                        and not (isinstance(snap.get("payload"), dict)
                                 and snap["payload"].get("error"))
                        and not isinstance(error_observation, dict)):
                    snap["error_observation"] = {
                        "error": "missing-credential",
                        "reason": selected.reason,
                        "observed_at": _time.time(),
                    }
                    error_observation = snap["error_observation"]
                # Scope and credential details are comparison inputs only. The
                # published snapshot carries the bounded reason and quota values.
                if isinstance(error_observation, dict):
                    safe_observation = {key: error_observation.get(key)
                                        for key in ("error", "reason", "observed_at")}
                    snap["error_observation"] = safe_observation
                    error_observation = safe_observation
                if isinstance(snap.get("payload"), dict):
                    payload = snap["payload"]
                    for private_key in ("detail", "account_scope", "credential_integration_id",
                                        "credential_source", "credential_type"):
                        payload.pop(private_key, None)
                    availability = payload.get("provider_availability")
                    if isinstance(availability, dict):
                        for row in availability.values():
                            if isinstance(row, dict):
                                row.pop("account_scope", None)
            payload = snap.get("payload") or {}
            if not isinstance(payload, dict):
                continue
            if payload.get("error"):
                usage_meta[harness]["error"] = payload.get("error")
            elif isinstance(error_observation, dict):
                usage_meta[harness]["error"] = error_observation.get("error")
            account_windows = payload.get("rl_windows")
            if account_windows is None:
                account_windows = payload.get("windows")
            for s in sessions:
                if s.harness != harness or (harness == "claude" and s.is_child):
                    continue
                for key in ("rl_5h", "rl_7d", "rl_ms"):
                    value = payload.get(key)
                    # B-6/2: when the account snapshot lacks a key, the session field must
                    # go to None too — a missing account value means "unknown", not
                    # "keep whatever this session's stale rollout attribution left behind".
                    setattr(s, key, value if value not in (None, []) else None)
                if account_windows:
                    s.rl_windows = account_windows
                elif harness == "codex" and (
                        payload.get("rl_5h") is not None or payload.get("rl_7d") is not None):
                    # Account data is newer than rollout enrichment.  Do not let an old
                    # dynamic window (for example a former 5h primary) override its labels.
                    s.rl_windows = None
                if payload.get("rs_5h") or payload.get("rs_7d"):
                    s.rl_rs = (payload.get("rs_5h"), payload.get("rs_7d"))
                if payload.get("error"):
                    # Fetch-level failure class (e.g. opencode-go {"error": "auth"} —
                    # key present but rejected). Render shows the cause instead of a
                    # silently blank gauge.
                    s._usage_error = payload.get("error")
                    s._usage_error_reason = payload.get("reason")
                elif harness == "opencode" and isinstance(error_observation, dict):
                    s._usage_error = error_observation.get("error")
                    s._usage_error_reason = error_observation.get("reason")
                s._usage_freshness = snap.get("freshness")
                s._usage_observed_at = snap.get("observed_at")
    except Exception:
        for harness in ("claude", "codex", "opencode"):
            observations.setdefault("usage:" + harness, {
                "state": "failed", "attempted": True,
                "reason": "usage-cache-read-failed"})
        usage_meta = {}
        usage_snapshots = {}
    collect_all.last_usage = usage_meta
    # Account quota belongs to the harness, not to an individual process row.  Keep the
    # complete cache snapshot available even when session cleanup leaves no visible row.
    collect_all.last_usage_snapshots = usage_snapshots

    # --- liveness → 4-state ---
    try:
        from . import liveness
        now = _time.time()
        for s in sessions:
            s.liveness = liveness.classify(s, now)
    except Exception:
        pass

    if answer_waits is not None:
        try:
            fleet_answer_waits = answer_wait_view(answer_waits, sessions)
        except Exception:
            pass

    try:
        shell_upgrade_view(sessions)
    except Exception:
        pass

    # A session display asks the existing collector/projector for only its
    # native identities. No display request is evidence of existence/liveness.
    if route_sessions is not None:
        requested = set(route_sessions)
        sessions = [session for session in sessions if any(
            (session.harness, sid) in requested for sid in
            (session.session_id, *(getattr(session, "session_aliases", None) or ())))]
        if not sessions:
            return LiveSnapshot(sessions=[], jobs=[], resources=[],
                                observations={"basic": {"all_new": True}})
        # The sub-agent tail was deferred for every Claude row; read it for the ones kept.
        fill = getattr(modules.get("claude"), "fill_subagents", None)
        for session in sessions:
            if fill is not None and session.harness == "claude":
                try:
                    fill(session)
                except Exception:
                    pass

    # --- dispatch section ---
    herdr_session_observation = _session_census_observation(sessions, herdr_observed)
    jobs = []
    previous = _JOB_OBSERVATIONS.get(job_key) if route_sessions is None else None
    job_error = None
    node_evidence, degradations, pending_delivery, malformed = {}, {}, None, 0
    try:
        from . import dispatch
        jobs = dispatch.collect(jobs_path=jobs_path, harness_filter=harness_filter,
                                session_rows=sessions,
                                session_observation=herdr_session_observation,
                                **({"route_display": True} if route_sessions is not None else {}),
                                **({"fast_first": True} if fast_first else {}))
        if answer_waits is not None:
            by_attempt = {}
            for item in answer_waits.get("items", ()):
                attempt = item.get("attempt_id")
                # An answer the person already sent waits on no one (rule 5, 11-14).
                if attempt and item.get("stale") == "current" and item.get("answer") != "sent":
                    by_attempt.setdefault(attempt, []).append(
                        {"kind": {"human gate": "decision", "blocked owner": "decision",
                                  "marker": "decision"}.get(item.get("kind"), item.get("kind")),
                         "source": item.get("source"),
                         "waiting_since": item.get("since"), "item_id": item.get("id")})
            for job in jobs:
                values = by_attempt.get(getattr(job, "attempt_id", None), ())
                if values:
                    job.interaction_observations.extend(values)
        # Capture the collector's output at its boundary, never in render or
        # from the independent detail worker. Older readers keep the attributes.
        evidence = getattr(dispatch.collect, "last_route_nodes", {})
        node_evidence = (evidence if isinstance(evidence, dispatch.RegistryEvidence)
                         else copy.deepcopy(evidence or {}))
        degradations = copy.deepcopy(getattr(dispatch.collect, "last_degradations", {}) or {})
        pending_delivery = copy.deepcopy(getattr(dispatch.collect, "last_pending_delivery", None))
        malformed = getattr(dispatch.collect, "last_malformed", 0)
    except Exception as exc:
        job_error = "%s: %s" % (type(exc).__name__, str(exc)[:160])
        if previous is not None:
            jobs = copy.deepcopy(previous.jobs)
            node_evidence = (previous.node_evidence
                if isinstance(previous.node_evidence, dispatch.RegistryEvidence)
                else copy.deepcopy(previous.node_evidence))
            degradations = copy.deepcopy(previous.degradations)
            pending_delivery, malformed = previous.pending_delivery, previous.malformed
            for job in jobs:
                job._last_observed_liveness = job.liveness
                job.liveness = "unknown"
                job._observation_stale = True
    dispatch_rows = list(jobs)

    # F-50 (v33): the openai-codex plugin queue is a SEPARATE runtime surface (F-35e), so its
    # rows are appended, never merged or deduped against jobs.log attempts — no plugin job is
    # currently reachable through both. Defensive import like every other enricher: an absent
    # or broken plugin state tree costs the plugin rows, never the dispatch section.
    try:
        from . import codex_companion
        jobs = jobs + codex_companion.collect()
    except Exception:
        pass

    try:
        from ..process_identity import finalize_process_roles
        finalize_process_roles(sessions, jobs)
    except Exception:
        pass

    try:
        _mark_dispatch_child_sessions(sessions, jobs)
    except Exception:
        pass

    # F-80 L2a/L2b: a dispatch job's parent-session edge, resolved through the shared
    # parent_visible predicate + ParentEdgeTracker so --json and render consume one
    # decision (C6/C13b). Sessions/liveness are already settled above; jobs are already
    # collected, so every input this needs is final for this tick.
    try:
        resolve_parent_edges(sessions, jobs)
    except Exception:
        pass

    try:
        from ..projection import normalize_context, _evidence, _is_live
        now = _time.time()
        for session in sessions:
            # liveness is already classified above, so F-62's live exemption is decidable here.
            session.context, session._context_evidence = normalize_context(
                _evidence(session), now=now, live=_is_live(session))
    except Exception:
        pass

    try:
        # This joins already observed exact child fields without further IO.
        # NOW/context/exec must be available in the basic snapshot too.
        _adopt_child_titles(sessions, jobs)
        if not fast_first and route_sessions is None:
            from .. import titles
            titles.annotate(sessions + jobs)
    except Exception:
        pass

    route_chain_ready = True
    try:
        from .. import route_chain as _route_chain
        _route_chain.enrich(sessions, jobs=jobs,
                             node_evidence=node_evidence,
                             now=_time.time(), **({"fast_first": True} if fast_first else {}))
    except Exception:
        route_chain_ready = False

    # Resources remain a separate source/count, but their exact parent edge feeds
    # the common projection before any group/process/JSON consumer sees the snapshot.
    resource_jobs = []
    resource_collector = None
    resource_collection_error = None
    try:
        from . import resource_runs as resource_collector
        resource_keep = _scoped_resource_keep(sessions, jobs) if route_sessions is not None else None
        resource_jobs = resource_collector.collect(
            **({"keep": resource_keep} if resource_keep is not None else {}))
    except Exception as exc:
        resource_collection_error = "%s: %s" % (type(exc).__name__, str(exc)[:160])
    collect_all.last_resource_jobs = resource_jobs
    resource_diagnostics = list(getattr(
        resource_collector.collect, "last_diagnostics", []) or []) if resource_collector is not None else []
    if resource_collection_error is not None:
        resource_diagnostics = [{"kind": "resource-collector", "error": resource_collection_error}]
    collect_all.last_resource_diagnostics = resource_diagnostics

    # v16: all surfaces receive one projection after evidence collection and association.
    projection_ready = True
    try:
        from ..projection import attach_projections
        # F-28a's terminal-row node evidence (dispatch.py's _scan_registry_evidence) is the only
        # place a route node's `done`/`failed` state survives once its live job has already
        # gone terminal — thread it through so the projection never regresses to "pending"
        # for a node the registry already resolved.
        attach_projections(sessions, jobs, artifact_root=os.environ.get("AGENT_ARTIFACT_ROOT"),
                           now=_time.time(),
                           node_evidence=node_evidence,
                           degradations=degradations,
                           resources=resource_jobs,
                           include_report_verification=include_report_verification,
                           **({"fast_first": True} if fast_first else {}))
    except Exception:
        projection_ready = False
        # Projection failure is fail-closed at the row boundary, never a reason to drop data.
        from ..model import WorkProjection
        for entity in sessions + jobs:
            if getattr(entity, "work_projection", None) is None:
                entity.work_projection = WorkProjection(source="none", ambiguity="projection-error")

    if not fast_first:
        from ..work_titles import annotate
        annotate(sessions, jobs, resource_jobs)

    # F-98: read-only peer-message ledger projection. Additive and fail-soft — a missing
    # or unreadable ledger must leave every Session field at its default so the rendered
    # snapshot is byte-identical to a pre-SD-122 board.
    peer = None
    try:
        from . import peer_messages
        peer = None if fast_first or route_sessions is not None else peer_messages.collect()
        apply_peer_rows(sessions, (peer or {}).get("by_session") or {})
    except Exception:
        peer = None
    if route_sessions is None:   # only the full pass reads the ledger (`fleet --json`); a display's pass leaves it be
        collect_all.last_peer_messages = peer

    if not fast_first and route_sessions is None:
        try:
            from . import prompt_inputs
            prompt_inputs.enrich(sessions)
        except Exception:
            pass

    # F-25: drop cross-tick hysteresis entries for rows that no longer exist. Runs after
    # BOTH sessions and jobs are classified — sweeping earlier would evict live job keys.
    try:
        from .. import model
        model.tracker_sweep()
        model.parent_edge_sweep()
    except Exception:
        pass

    observations["jobs"] = _observation_health(job_key, "jobs", job_error)
    from ..display_snapshot import build as build_display_snapshot
    display_snapshot = build_display_snapshot(sessions, jobs, resource_jobs)
    basic_identity = "fleet:%d:%d" % (os.getpid(), _time.time_ns())
    basic_observed_at = _time.time()
    resource_skipped = (getattr(resource_collector.collect, "last_skipped", 0)
                        if route_sessions is not None and resource_collector is not None else 0)
    resource_skipped = resource_skipped if isinstance(resource_skipped, int) else 0
    unread_runs = [item for item in resource_diagnostics if not (
        isinstance(item, dict) and item.get("kind") == "missing-registry"
        and item.get("reason") == "registered-path-absent" and item.get("blocking") is False)]
    resource_source_failed = resource_collection_error is not None or bool(unread_runs)
    # The list of runs itself, against one record on it.
    run_list_failed = resource_collection_error is not None or any(
        not isinstance(item, dict) or item.get("kind") in (None, "resource-collector", "malformed-index")
        for item in unread_runs)
    observations["resource-runs"] = {
        "state": ("failed" if resource_source_failed else
                  "ok" if resource_jobs or resource_skipped else "absent"),
        "attempted": True,
        "all_new": not run_list_failed,
        "generation_identity": basic_identity,
        "observed_at": basic_observed_at,
        **({"reason": "resource-census-incomplete"} if resource_source_failed else {}),
        **({"unread": sorted("/".join(str(item.get(name) or "-") for name in ("kind", "path", "run_id", "entry"))
                             for item in unread_runs)} if unread_runs and not run_list_failed else {}),
    }
    observations["basic"] = {
        "state": "ok" if job_error is None else "failed",
        "generation_identity": basic_identity,
        "observed_at": basic_observed_at,
        "all_new": job_error is None,
    }
    snapshot = LiveSnapshot(
        sessions=sessions, jobs=jobs, resources=resource_jobs,
        usage_snapshots=usage_snapshots, node_evidence=node_evidence,
        degradations=degradations, pending_delivery=pending_delivery,
        malformed=malformed,
        resource_diagnostics=copy.deepcopy(resource_diagnostics),
        observations=observations,
        display_snapshot=display_snapshot,
        answer_waits=fleet_answer_waits,
    )
    # Scheduled work no session could be tied to (12-14): Fleet's screen residual list.
    # The collector's own cache bounds the systemctl reads; any failure leaves none.
    try:
        from . import scheduled as _scheduled_collector
        from ..session_tags import assigned_tags as _assigned_tags
        _tag_of = _assigned_tags()
        _known_tags = {_tag_of(sess.harness, sid)
                       for sess in sessions
                       for sid in (getattr(sess, "session_id", None),
                                   *(getattr(sess, "session_aliases", None) or ()))} - {None}
        snapshot.scheduled_unattributed = _scheduled_collector.unattributed(
            _scheduled_collector.collect(), _known_tags)
    except Exception:
        snapshot.scheduled_unattributed = []
    if not sessions and not jobs and node_evidence:
        from ..projection import terminal_route_entities
        snapshot.route_entities = terminal_route_entities(
            node_evidence, degradations,
            include_report_verification=include_report_verification)
    from ..projection import required_projection_details_complete, unread_projection_details
    from ..refresh import set_required_details
    first_rows = sessions + jobs + snapshot.route_entities
    passed = not fast_first and route_chain_ready and projection_ready and job_error is None
    details_ready = passed and required_projection_details_complete(first_rows)
    unread_rows = unread_projection_details(first_rows) if passed and not details_ready else []
    set_required_details(
        snapshot, "pending" if fast_first else ("ok" if details_ready else "partial"),
        reason=(None if details_ready else
                "required-detail-pass-not-run" if fast_first else "required-detail-source-incomplete"),
        all_new=details_ready or bool(unread_rows), observed_at=_time.time(), unread=unread_rows)
    if job_error is None and route_sessions is None:
        # Cache projected rows, not a reference later mutated by another reader.
        _JOB_OBSERVATIONS[job_key] = _copy_job_observation_fallback(
            dispatch_rows, node_evidence, degradations, pending_delivery, malformed)
        if len(_JOB_OBSERVATIONS) > 16:
            _JOB_OBSERVATIONS.pop(next(iter(_JOB_OBSERVATIONS)))
    return snapshot


def collect_all(harness_filter=None, jobs_path=None, usage="cache-only", fast_first=False, *,
                include_report_verification=True, route_sessions=None, route_view=None):
    """Run one Fleet observation with shared artifact, admission and registry inputs."""
    from contextlib import ExitStack
    from . import dispatch
    import artifact_producer
    import dispatch_registry_cache
    with ExitStack() as stack:
        if dispatch.artifact_reader is not None:
            stack.enter_context(dispatch.artifact_reader.read_scope(
                dispatch._ARTIFACT_READ_CACHE))
        collection_read_scope = getattr(dispatch, "collection_read_scope", None)
        if callable(collection_read_scope):
            stack.enter_context(collection_read_scope())
        stack.enter_context(artifact_producer.artifact_index_observation_scope())
        stack.enter_context(dispatch_registry_cache.registry_read_scope())
        from ..pass_scope import collection_pass, install
        install()
        stack.enter_context(collection_pass())
        return _collect_all(
            harness_filter, jobs_path, usage, fast_first,
            include_report_verification=include_report_verification,
            route_sessions=route_sessions, route_view=route_view)


collect_all.last_resource_jobs = []
collect_all.last_resource_diagnostics = []
collect_all.last_usage = {}
collect_all.last_usage_snapshots = {}
collect_all.last_peer_messages = None
