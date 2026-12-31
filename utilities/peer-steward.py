#!/usr/bin/env python3
"""SD-122 steward surfaces over herdr: (9) wait/start, (10) watch/join/status/rearm/ack.

Checked wrapper around `herdr agent wait|get|start` — completion watching is
event-driven with no self-written sleep/poll loop. Foreground launch/retire
bookkeeping uses fixed monotonic deadlines. Ledger writes go through
`utilities/peer-message.py`'s own `cmd_record`, so the ledger root is always
resolved via `dispatch_contract.resolve_dispatch_state_root` exactly as the
writer of every other peer_message_v1 record resolves it — never a
hardcoded stable literal.

(10) adds three separable lifetimes. `watch` spawns a detached watcher whose
lifetime is not the caller's tool-task lifetime (backgrounding `wait` lost it
to Claude Code interrupt/lifecycle kills 3/3, hearting-21 2026-09-02~03); the
watcher fixes the completion fact in an immutable disk receipt that outlives
it; and `ack` makes an at-least-once wake idempotent to display. `wait` keeps
its bounded-foreground semantics unchanged.

Module map. This file keeps the command line and every subcommand, the
herdr session and watch wake state, the readiness API, retire and handoff
bookkeeping, and the obligation runner -- module state (globals rebound with
`global`, mutable caches) and every function that reads it directly or
through calls, plus code that names its own module. Stateless code lives in
sibling modules; each imports only from the ones above it in this list, and
this file re-exports every name they define:

    peer_steward_base     constants, prompt/herdr/tmux/retire helpers
    peer_steward_watch    watch identities, claims, arms, close evidence, join
    peer_steward_status   status rows, watch readiness and transition helpers
    peer_steward_native   native receiving-turn resume, settled native receipts
    peer_steward_duties   runner duty discovery, reconcile limits, peer indexes

A test that replaces a name with `mock.patch` must patch the module whose code
looks the name up; patching it here reaches only the code in this file and
callers that go through this module. `split_module_fixture.patch_split` and
`set_split` reach this file and every part that binds the name.
"""
import argparse
import calendar
import contextlib
import contextvars
import datetime
import errno
import functools
import fcntl
import hashlib
import importlib.util
import io
import json
import math
import os
import re
import select
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import secrets
import time
import typing
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

_UTILITIES_DIR = Path(__file__).resolve().parent

sys.path.insert(0, str(_UTILITIES_DIR))
from dispatch_contract import (pidfd_open, process_namespace_identity, process_start_ticks, resolve_agent_home,
                               resolve_dispatch_state_root)  # noqa: E402
from parent_next_directive import STEWARD_WAKES, steward_fields  # noqa: E402
import peer_obligations  # noqa: E402
import process_row  # noqa: E402
from process_row import descriptor_path  # noqa: E402
import shared_readiness  # noqa: E402
import dispatch_batch_obligations  # noqa: E402
import herdr_observation  # noqa: E402
import terminal_surface  # noqa: E402


# Re-exported so every name this module defined before the split stays an
# attribute of `peer-steward` (callers, older releases and tests use them).
from peer_steward_base import (  # noqa: F401
    _AGENT_STATES, _ANSI_TOKEN, _BESIDE_READY_SECONDS, _caller_is_claude, _CLAIM_TIMEOUT_MS,
    _codex_home_dir, _CWD_FLAG, _default_permission_mode, _DEFAULTS_SPEC,
    _ensure_steward_runner, _fallback, _from_name, _handoff_lifetime_valid,
    _headless_session_bindings, _herdr_env_for_server, _HERDR_GET_TIMEOUT_SECONDS,
    _herdr_missing, _interpret_payload, _MANAGED_ENTRY_MARK, _MANAGED_ENV_MARK,
    _MANAGED_INGRESS, _managed_ingress_dir, _OPENCODE_RETIRE_SECONDS, _SHELL_RETIRE_GRACE_SECONDS,
    _opencode_tui_scoped_config, _PATHS_SPEC, _payload_cwd, _PERMISSION_FLAGS, _plain,
    _PM_SPEC, _print_steward_limited, _proc_cwd, _proc_start_ticks, _project_of,
    _PROMPT_BARE_TAG_ADDRESS, _prompt_collapse_rows, _prompt_fleet_tag, _PROMPT_HARNESSES,
    _prompt_inventory_fields, _prompt_inventory_panes, _prompt_listed_session_id,
    _prompt_message_kind, _PROMPT_TAG_ADDRESS, _retained_tui_selection, _RETIRE_ACTIONS,
    _process_born_after, _retire_background_dialog_lines, _retire_booked_foreground, _retire_predecessor,
    _retire_process_record, _RETIRE_SECONDS, _retire_shell_returned, _retire_subject_state,
    _retire_zombie_matches, _screen_lines, _seat_successor_lock, _seat_successor_path,
    _session_registry, _source_before_acceptance, _start_request_key, _start_stderr_code,
    _surface_missing, _tmux_agent, _tmux_census, _tmux_input_refusal, _TMUX_INPUT_WAIT,
    _tmux_inventory, _tmux_launch_line, _tmux_named_pane, _tmux_ready_shell,
    _tmux_shell_identity, _TMUX_START_SECONDS, _tmux_surface, _tmux_target_address,
    _typed_line, _unavailable, _UNSET_NAME, _UTILITIES_DIR, DEFAULTS, end_with_test,
    INSTALL_PATHS, peer_message,
)
from peer_steward_watch import (  # noqa: F401
    _acquire_bounded, _alive, _already_armed_line, _armed_line, _boot_id,
    _confirmed_watch_successor, _dedupe_key, _exit_for_state, _herdr_get_timeout, _JOIN_EXIT,
    _JoinTimeout, _lock_held, _logical_watch_claim_key, _new_watch_id, _open_lock,
    _persist_watch_session, _persist_watch_session_under_alias_lock, _pid_identity_ok,
    _prepare_watch_notice, _preserve_watch_native_result_unknown, _publish_observation,
    _read_json, _receipt_line,
    _record_own_watch_identity, _record_watch_native_result, _seat_claim_path,
    _steward_check_module, _steward_seat, _stop_watch_wait, _TARGET_RELEASED, _terminal_watch_request,
    _until_field, _utc_now, _wake_current_watch_observer, _wake_watch_observer,
    _watch_alias_lock_key, _watch_arm_matches, _watch_arm_scope_matches,
    _watch_claim_path_for_arm, _watch_close_reason, _watch_deadline, _watch_entries,
    _watch_monotonic_deadline, _watch_native_binding_evidence, _watch_native_result_identity,
    _watch_observer_duty_argv, _watch_observer_takeover_argvs, _watch_paths,
    _watch_readiness_identity_matches_arm, _WATCH_RECEIPT_CONTENDED, _WATCH_RECEIPT_EXPIRED,
    _WATCH_RECEIPT_PENDING, _watch_root, _WATCH_SCHEMA,
    _watch_selected_readiness_endpoint, _WATCH_SERVER_ENDPOINT_PREFIX, _WATCH_STATES,
    _watch_timeout_remaining_ms, _WATCH_TRANSITION_LOCK_BUDGET_SEC,
    _WatchCloseEvidence, _WatchDeadlineExpired, _watcher_present, _WatchPaths,
    _WatchTransitionLockBusy, _write_json_atomic, _write_watch_claim, _write_watch_observation,
    cmd_join as _watch_cmd_join, watch_head_line,
)
from peer_steward_status import (  # noqa: F401
    _arm_steward_facts, _blocking_screen, _codex_location_menu, _CODEX_LOCATION_TOKENS,
    _EXEC_NEVER_STARTED_ERRNOS, _FORM_TOKENS, _herdr_prompt_payload, _NATIVE_TRUST_TOKENS,
    _peer_recipient_state, _peer_status_codex_observer, _peer_status_line, _PEER_STATUS_MAX_ROWS,
    _PEER_STATUS_MAX_THREADS, _peer_status_rows, _PEER_STATUS_RPC_BUDGET,
    _PEER_STATUS_RPC_TIMEOUT, _PROMPT_EXIT, _PROMPT_LEDGER_STATUS, _PROMPT_VERIFY_TIMEOUT_MS,
    _read_watch_steward_index, _receipt_watch_entries, _status_entry, _tmux_prompt,
    _wake_shared_runner, _watch_may_reach, _watch_note_transition_lock_contention,
    _watch_readiness_fields_match, _watch_selected_jobs_path, _WATCH_STEWARD_INDEX,
    _WATCH_STEWARD_INDEX_MAX_BYTES, _watch_transition_authority_lock,
    _write_watch_steward_index,
)
from peer_steward_native import (  # noqa: F401
    _closed_registered_route_outcome, _FLUSH_MAX_ROWS,
    _FLUSH_ROW_TIMEOUT_S, _FLUSH_STUCK_HOURS, _has_completion, _message_obligation_id, settle_queued_notice,
    _native_continuation_message, _NATIVE_QUEUE_MESSAGE_LIMIT, _native_user_message_sources,
    native_agent, native_lifetime,
    _resume_native_receiving_turn, _settle_claude_native_dispatch_receipt,
    _target_from_readiness_view,
)
from peer_steward_duties import (  # noqa: F401
    _acquire_ensure_obligations_lock, _CLEAR_EXIT, _CLEAR_LEDGER_STATUS,
    _codex_rollout_exists, _component_has_open_binding, _component_has_role_rows,
    _component_last_activity, _discover_session_notice_duties, _draft_state,
    _external_obligation_signature, _external_obligation_snapshot,
    _external_obligation_snapshot_unchanged, _herdr_lags, _lineage_components,
    _live_recipients, _marker_remainder, _native_trust_reason, _obligation_retry_fingerprint,
    _open_run_ids, _peer_history_order,
    _prefill_live_inboxes, _prefill_recipient_inbox, _prompt_carrier_note, _proven_session,
    _prune_received_peer_history, _publish_lineage_rows_duty, _publish_peer_indexes,
    _publish_run_states, _publish_steward_relations, _purge_retired_archives, _REF_LOCK_NAME,
    _ROLE_ROW_EVENTS, _ROLE_ROW_KEYS, _RULE_LINE, _run_jobs_for_row, _runner_duty_signature,
    _runner_lock_current, _screen_ready, _settled_handoff_acceptance_duties,
    _sid_has_open_notice, _watch_readiness_identity, _watch_readiness_pending,
    _watch_reconciliation_needed, cmd_ensure_obligations, INBOX_PREFILL_DUE_SECONDS,
    LINEAGE_ROWS_DUE_SECONDS, MAINTENANCE_DUE_SECONDS, MAINTENANCE_TIME_BUDGET_S, WORKTREE_DUE_SECONDS,
    NOTICE_BATCH_LIMIT, PEER_HISTORY_RETENTION_SECONDS, PEER_HISTORY_TIME_BUDGET_S,
    PEER_INDEX_DUE_SECONDS, PEER_INDEX_TIME_BUDGET_S, RECONCILE_DUE_SECONDS,
    RECONCILE_MAX_ROWS, RECONCILE_TIME_BUDGET_S, RETIRE_ACTIVITY_SECONDS,
    RETIRE_ARCHIVE_DIRECTORY, RETIRE_ARCHIVE_SECONDS, RUN_STATES_DUE_SECONDS,
    STEWARD_RELATIONS_DUE_SECONDS,
)

# Moved classes report the module they were defined in before the split (for
# this path-loaded file, the first copy loaded in the process), so tracebacks
# and reprs read as before.
for _moved_class in (
    _JoinTimeout, _WatchCloseEvidence, _WatchDeadlineExpired, _WatchPaths,
    _WatchTransitionLockBusy,
):
    if _moved_class.__module__.startswith("peer_steward_"):
        _moved_class.__module__ = __name__
del _moved_class

# herdr runs one server per session (`herdr session list`), each with its own
# socket and its own pane namespace -- `w1:p1` names a different pane in every
# one of them. A bare `herdr ...` call always reaches the default server, so on
# a machine running more than one session every steward surface either reports
# `agent_not_found` for a pane that plainly exists, or resolves the id against
# the wrong server. Every herdr invocation below therefore carries the selected
# session, and the environment variable is what a detached watcher re-armed
# from a hook inherits.
_HERDR_SESSION = os.environ.get("AGENT_HERDR_SESSION") or None
# The Herdr namespace (socket) a retained window address was first read on; the courier
# sets it from the duty so a later re-resolution never moves to another server.
_PEER_NAMESPACE = None
# The runner's own server while a notice is sent, whatever duty's window server the two names
# above stand for.
_SENDING_SERVER = contextvars.ContextVar("peer_steward_sending_server", default=None)
_RETIRE_FOLLOWUP_COMPLETE = set()
_HANDOFF_ACCEPTANCE_REPLAYED = set()


def _herdr_session():
    sending = _SENDING_SERVER.get()
    return _HERDR_SESSION if sending is None else sending or None


def _peer_namespace():
    return _PEER_NAMESPACE if _SENDING_SERVER.get() is None else None


def _herdr_argv(*args):
    """`herdr [--session <name>] <args...>` for the selected herdr session."""
    argv = ["herdr"]
    if server := _herdr_session():
        argv += ["--session", server]
    return argv + list(args)

def _current_session_identity():
    """`(session_id, harness)` — delegates to `dispatch_parent_completion
    .interactive_parent_identity`, the one resolver every identity consumer shares, so the
    sender of a peer message is the harness the route-chain writer and compose name.

    Never guesses a native id: when the resolver finds the caller ambiguous or invalid, or
    an explicit harness name has no session id of its own, the sender stays unknown
    (`AGENT_SESSION_ID` if set, else `("", "unknown")`) and the message is still recorded.
    The old claude > codex > opencode fallback named a Codex thread `claude [bc]`."""
    try:
        from dispatch_parent_completion import interactive_parent_identity
        harness, sid = interactive_parent_identity()
        if harness == "codex":
            from pane_ownership import current_codex_thread_for_caller
            # The caller's own thread id or process identity; no window is read.
            current = current_codex_thread_for_caller("")
            if current is not None:
                return current, "codex"
        if sid:
            return sid, harness
    except Exception:   # caller-harness-ambiguous/invalid -> sender unknown, never guessed
        pass
    if os.environ.get("AGENT_SESSION_ID"):
        return os.environ["AGENT_SESSION_ID"], "unknown"
    return "", "unknown"


def _caller_pane():
    """The common live ownership judgment, never the inherited pane label."""
    sid, harness = _current_session_identity()
    return _verified_caller_pane(harness, sid)


def _verified_caller_pane(harness, sid):
    """The caller's own Herdr pane, else (no Herdr pane hint) its own tmux pane, proven live."""
    from pane_ownership import verified_pane
    pane = verified_pane(os.environ.get("HERDR_PANE_ID", ""), harness, sid,
                         server=_HERDR_SESSION)
    if pane or os.environ.get("HERDR_PANE_ID"):
        return pane
    tmux_pane, socket = terminal_surface.caller_tmux_pane()
    return verified_pane(tmux_pane, harness, sid, tmux=socket) if tmux_pane else ""


_SESSION_ID_ADDRESS_RE = re.compile(
    r"^(?:(?:claude|codex|opencode):)?"
    r"(?:[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}|ses_[A-Za-z0-9]+)$"
)


def _slug_name_target(target):
    """The herdr slug for a plain display-name target, else None.

    Only a name address earns the slug retry: pane addresses, session ids and
    Fleet tags already say exactly what they mean in herdr, and retrying them
    slugged would query a name nobody has."""
    if not isinstance(target, str) or not target.strip():
        return None
    if terminal_surface.is_tmux_pane(target):
        return None
    try:
        import peer_address
        if peer_address.is_pane_address(target):
            return None
    except Exception:  # noqa: BLE001 - an unreadable address table keeps the plain retry off
        return None
    if _PROMPT_TAG_ADDRESS.fullmatch(target) or _SESSION_ID_ADDRESS_RE.fullmatch(target):
        return None
    slug = _herdr_agent_name(target)
    return slug if slug != target else None


def _resolve_address_name(target, server=None, *, started=None, **options):
    """`peer_address.resolve`, with one slug retry for a display name.

    A session started under a Korean or spaced display name is registered in
    herdr under its slug; the registry may carry either spelling, so a miss
    on the display name retries the slug the same way herdr lookups do. The
    caller's own starts (``started``) are asked once neither spelling is found.
    ``options`` are `peer_address.resolve`'s (``unselected``)."""
    import peer_address
    slug = _slug_name_target(target)
    if slug:
        identity, reason = peer_address.resolve(target, server=server, **options)
        if identity is None and reason != "target-name-ambiguous":
            identity, reason = peer_address.resolve(slug, server=server, **options)
        if reason != "target-name-not-found" or not started:
            return identity, reason
    return peer_address.resolve(target, server=server, started=started, **options)


def _resolve_target(target):
    """`herdr agent get <target>` → (harness, session_id, name); every miss is None.
    herdr reports an id for Claude (UUID) and Codex (thread id), none for OpenCode
    (measured 2026-09-03) — so an OpenCode target keeps session_id=None and the pane
    pid probe in Fleet's herdr collector is what joins it."""
    tmux = _tmux_surface(target)
    if tmux is not None:
        payload = tmux.agent(target)
        agent = (payload.get("result") or {}).get("agent") if isinstance(payload, dict) else None
    elif _surface_missing(target):
        return None, None, None
    else:
        def herdr_agent(name):
            try:
                proc = subprocess.run(_herdr_argv("agent", "get", name), capture_output=True,
                                      text=True, timeout=5)
                found = json.loads(proc.stdout or "")
            except Exception:
                return None
            return (found.get("result") or {}).get("agent") if isinstance(found, dict) else None

        agent = herdr_agent(target)
        if not isinstance(agent, dict):
            # A display name herdr holds only under its slug (see
            # `_herdr_agent_name`): one retry, name addresses only.
            slug = _slug_name_target(target)
            agent = herdr_agent(slug) if slug else None
    if not isinstance(agent, dict):
        return None, None, None
    harness = (agent.get("agent") or None)
    sid = (agent.get("agent_session") or {}).get("value") or None
    return harness, sid, agent.get("name") or None


def _prompt_agent_inventory(tmux=None):
    """Read the selected herdr endpoint's complete agent inventory, or explain why not.

    Without herdr, the tmux server this process runs in answers the same shape;
    ``tmux`` is a tmux server an address already named."""
    tmux = tmux if tmux is not None else _tmux_inventory()
    if tmux is not None:
        payload = tmux.agents()
        if payload is None:
            return None, "tmux-agent-list-unavailable"
        return payload["result"]["agents"], None
    if _herdr_missing():
        return None, "herdr-not-found"
    try:
        proc = subprocess.run(_herdr_argv("agent", "list"), capture_output=True,
                              text=True, timeout=_herdr_get_timeout())
    except (OSError, subprocess.SubprocessError):
        return None, "herdr-agent-list-unavailable"
    if proc.returncode != 0:
        return None, "herdr-agent-list-unavailable"
    try:
        payload = json.loads(proc.stdout or "")
    except (json.JSONDecodeError, TypeError):
        return None, "herdr-agent-list-malformed"
    result = payload.get("result") if isinstance(payload, dict) else None
    agents = result.get("agents") if isinstance(result, dict) else None
    if not isinstance(agents, list) or any(not isinstance(agent, dict) for agent in agents):
        return None, "herdr-agent-list-malformed"
    return agents, None


def _prompt_process_session(pane, harness, info):
    """Return one current native session claim across all foreground processes."""
    if (not isinstance(info, dict) or info.get("pane_id") != pane
            or not isinstance(info.get("foreground_processes"), list)):
        return None, "target-observation-unavailable"
    claims = set()
    try:
        try:
            attachment, attachment_error = _pane_shell_binding_result(pane, harness, info=info)
            if attachment_error:
                return None, attachment_error
        except ImportError:
            # The optional attachment/Fleet reader is absent in partial
            # runtimes. Keep independent native process proof available.
            attachment = None
        if attachment is not None and not _seat_claims_no_session(attachment):
            claims.add(attachment["sid"])
        if harness == "codex":
            from pane_ownership import current_codex_thread
            executable = shutil.which("herdr")
            for process in info["foreground_processes"]:
                pid = process.get("pid") if isinstance(process, dict) else None
                if type(pid) is not int or pid <= 0:
                    continue
                session_id = current_codex_thread(
                    pane, pid, executable=executable, server=_herdr_session())
                if peer_message.usable_session_id(session_id):
                    claims.add(session_id)
        else:
            tools_dir = Path(__file__).resolve().parent.parent / "tools"
            if tools_dir.is_dir() and str(tools_dir) not in sys.path:
                sys.path.insert(0, str(tools_dir))
            from fleet.process_identity import PROVEN, process_identity
            for process in info["foreground_processes"]:
                pid = process.get("pid") if isinstance(process, dict) else None
                if type(pid) is not int or pid <= 0:
                    continue
                found = process_identity(pid, harness)
                if (found.confidence == PROVEN
                        and peer_message.usable_session_id(found.session_id)):
                    claims.add(found.session_id)
    except Exception:
        return None, "target-observation-unavailable"
    if len(claims) > 1:
        return None, "target-identity-changed"
    return (next(iter(claims)), None) if claims else (None, None)


def _prompt_current_candidate(pane, *, expected_harness=None, expected_sid=None,
                              expected_name=None, require_process_session=False,
                              target_observation=None, pane_info=None, native_address=None):
    """Bind one pane to a single current native identity before prompt admission."""
    if target_observation is None:
        state, ident, _code, unavailable = _retire_target(pane)
    else:
        if len(target_observation) == 2:
            state, ident = target_observation
            unavailable = None
        else:
            state, ident, _code, unavailable = target_observation
    if state == "agent-not-found":
        return None, "target-not-found"
    if unavailable or state in {"herdr-unavailable", "timeout"}:
        return None, "target-observation-unavailable"
    harness = ident.get("harness")
    current_pane = ident.get("pane")
    if (harness not in _PROMPT_HARNESSES or current_pane != pane
            or not isinstance(pane, str) or not pane or pane == "-"):
        return None, "target-identity-changed"
    if expected_harness and harness != expected_harness:
        return None, "target-identity-changed"
    name = ident.get("name")
    if expected_name is not None and name != expected_name:
        return None, "target-identity-changed"
    herdr_sid = peer_message.usable_session_id(ident.get("session_id"))
    info = pane_info if pane_info is not None else _retire_pane_info(pane)
    if info is None and native_address != (harness, expected_sid, pane):
        return None, "target-observation-unavailable"
    process_sid, process_error = (_prompt_process_session(pane, harness, info)
                                  if info is not None else (None, None))
    if process_error:
        return None, process_error
    expected_sid = peer_message.usable_session_id(expected_sid)
    if (expected_sid and process_sid and expected_sid != process_sid
            or not expected_sid and herdr_sid and process_sid and herdr_sid != process_sid):
        return None, "target-identity-changed"
    verified_address = (native_address == (harness, expected_sid, pane) and expected_sid is not None)
    if (expected_sid or herdr_sid or require_process_session) and not process_sid and not verified_address:
        return None, "target-identity-unverified"
    session_id = process_sid or (expected_sid if verified_address else None)
    if require_process_session and not session_id:
        return None, "target-identity-unverified"
    return {"state": state, "harness": harness, "session_id": session_id,
            "name": name if isinstance(name, str) and name and name != "-" else None,
            "pane": pane, "_identity": dict(ident, session_id=session_id or "-"), "_pane_info": info,
            "_native_session_id": process_sid}, None


def _prompt_candidate_snapshot(target, *, wanted_tag=None, allow_unselected=False):
    """Discover address candidates before proving their exact native identities."""
    # A tmux pane address (`%N` or `%N@/socket`) is answered by its own tmux
    # server alone; only a Herdr window address or a name/tag asks Herdr.
    named_tmux = None
    if terminal_surface.is_tmux_pane(target):
        named_tmux = terminal_surface.pane_surface(target)
        if named_tmux is None or not named_tmux.answers():
            return None, "pane-census-unavailable", [target]
    agents, inventory_error = (_prompt_agent_inventory(named_tmux) if named_tmux is not None
                               else _prompt_agent_inventory())
    endpoint = herdr_observation.endpoint_name(_HERDR_SESSION)
    census = (_tmux_census(agents, endpoint) if (named_tmux or _tmux_inventory()) is not None
              else herdr_observation.pane_census(session=_HERDR_SESSION))
    if census is None:
        return None, "pane-census-unavailable", sorted(_prompt_inventory_panes(agents))
    panes = getattr(census, "panes", None)
    if not isinstance(panes, (tuple, list)):
        return None, "pane-census-malformed", sorted(_prompt_inventory_panes(agents))
    census_ids = sorted({item.get("pane_id") for item in panes
                         if isinstance(item, dict)
                         and isinstance(item.get("pane_id"), str)
                         and item.get("pane_id")})
    if (getattr(census, "complete", False) is not True
            or getattr(census, "endpoint", None) != endpoint):
        return None, "pane-census-unavailable", sorted(
            set(census_ids) | _prompt_inventory_panes(agents))
    census_by_pane = {}
    known_panes = set()
    for item in panes:
        pane = item.get("pane_id") if isinstance(item, dict) else None
        if not isinstance(pane, str) or not pane or pane == "-" or pane in census_by_pane:
            return None, "pane-census-malformed", sorted(known_panes)
        known_panes.add(pane)
        census_by_pane[pane] = item

    if agents is None:
        return None, inventory_error or "target-observation-unavailable", sorted(known_panes)

    listed_by_pane = {}
    malformed_panes = set()
    for agent in agents:
        fields = _prompt_inventory_fields(agent)
        if fields is None:
            pane = agent.get("pane_id") if isinstance(agent, dict) else None
            if isinstance(pane, str) and pane:
                malformed_panes.add(pane)
            else:
                malformed_panes.update(known_panes)
            continue
        listed_by_pane.setdefault(fields["pane"], []).append(fields)
    if malformed_panes:
        return None, "herdr-agent-list-malformed", sorted(malformed_panes | known_panes)

    rows, unknown_panes, unknown_reason = [], set(), None
    for pane, item in census_by_pane.items():
        raw_harness = item.get("agent")
        if raw_harness in (None, ""):
            continue
        if not isinstance(raw_harness, str):
            unknown_panes.add(pane)
            unknown_reason = unknown_reason or "pane-census-malformed"
            continue
        harness = raw_harness.lower()
        if harness not in _PROMPT_HARNESSES:
            continue
        listed = _prompt_collapse_rows(listed_by_pane.get(pane, []))
        if listed is None or len(listed or []) != 1:
            unknown_panes.add(pane)
            unknown_reason = unknown_reason or "herdr-agent-list-incomplete"
            continue
        row = listed[0]
        census_session = item.get("agent_session")
        census_sid, census_error = None, None
        if census_session is not None:
            if (not isinstance(census_session, dict)
                    or census_session.get("kind") not in (None, "id")):
                census_error = "pane-census-malformed"
            else:
                census_sid = peer_message.usable_session_id(census_session.get("value"))
                if census_session.get("value") not in (None, "", "-") and not census_sid:
                    census_error = "pane-census-malformed"

        # Names, selected-pane metadata, and shared tags locate candidates. They
        # do not establish identity; only matching panes reach native proof.
        observed = _retire_target(pane)
        observed_ident = (observed[1] if isinstance(observed, tuple)
                          and len(observed) > 1 and isinstance(observed[1], dict) else {})
        observed_sid = peer_message.usable_session_id(observed_ident.get("session_id"))
        sid_hints = list(dict.fromkeys(
            sid for sid in (census_sid, row.get("session_id"), observed_sid) if sid))
        name_values = [row.get("name"), observed_ident.get("name"),
                       item.get("display_agent"), item.get("title"),
                       item.get("terminal_title_stripped")]
        names = {value for value in name_values
                 if isinstance(value, str) and value and value != "-"}
        for sid_hint in sid_hints:
            try:
                registry_name = _from_name(harness, sid_hint)
            except Exception:
                registry_name = None
            if isinstance(registry_name, str) and registry_name and registry_name != "-":
                names.add(registry_name)

        if target == pane:
            names.add(pane)
        # A display name herdr registered under its slug matches by the slug;
        # record the display spelling too so downstream matching sees it.
        slug = _slug_name_target(target)
        if slug and slug in names:
            names.add(target)
        name_match = target in names
        name_unresolved = not names and not sid_hints
        tag_match, tag_unresolved = False, False
        if wanted_tag is not None:
            if not sid_hints:
                tag_unresolved = True
            for sid_hint in sid_hints:
                current_tag, tag_error = _prompt_fleet_tag(
                    harness, sid_hint, pane=pane,
                    cwd=item.get("cwd") or item.get("foreground_cwd"))
                if tag_error:
                    tag_unresolved = True
                elif current_tag == wanted_tag:
                    tag_match = True
        if (not name_match and not name_unresolved
                and not tag_match and not tag_unresolved):
            continue

        if census_error:
            unknown_panes.add(pane)
            unknown_reason = unknown_reason or census_error
            continue
        if row["harness"] != harness:
            unknown_panes.add(pane)
            unknown_reason = unknown_reason or "target-identity-changed"
            continue
        expected_sid = census_sid or row.get("session_id") or observed_sid
        if (observed_ident.get("harness") not in (None, harness)
                or observed_ident.get("pane") not in (None, pane)):
            unknown_panes.add(pane)
            unknown_reason = unknown_reason or "target-identity-changed"
            continue
        candidate, reason = _prompt_current_candidate(
            pane, expected_harness=harness, expected_sid=expected_sid,
            require_process_session=not (allow_unselected and name_match and wanted_tag is None),
            target_observation=observed,
            native_address=(harness, expected_sid, pane)
            if census_sid and census_sid == row.get("session_id") else None)
        if candidate is None:
            unknown_panes.add(pane)
            unknown_reason = unknown_reason or reason or "target-identity-unverified"
            continue
        if isinstance(candidate.get("name"), str) and candidate["name"] != "-":
            names.add(candidate["name"])
        try:
            registry_name = _from_name(harness, candidate["session_id"])
        except Exception:
            registry_name = None
        if isinstance(registry_name, str) and registry_name and registry_name != "-":
            names.add(registry_name)
        if slug and slug in names:
            names.add(target)
        name_match = name_match or target in names
        if not names:
            unknown_panes.add(pane)
            unknown_reason = unknown_reason or "target-name-observation-unavailable"
            continue
        if wanted_tag is not None and (tag_match or tag_unresolved):
            current_tag, tag_error = _prompt_fleet_tag(
                candidate["harness"], candidate["session_id"], pane=candidate["pane"],
                cwd=item.get("cwd") or item.get("foreground_cwd"))
            if tag_error or current_tag != wanted_tag:
                unknown_panes.add(pane)
                unknown_reason = unknown_reason or tag_error or "target-identity-changed"
                continue
        elif not name_match:
            continue
        row_cwd = item.get("cwd") or item.get("foreground_cwd")
        rows.append({**candidate, "names": names, "cwd": row_cwd,
                     "endpoint": endpoint, "census": item})

    for pane, listed in listed_by_pane.items():
        if pane not in census_by_pane:
            unknown_panes.add(pane)
            unknown_reason = unknown_reason or "pane-census-inconsistent"
            continue
        if census_by_pane[pane].get("agent") in (None, ""):
            unknown_panes.add(pane)
            unknown_reason = unknown_reason or "pane-census-inconsistent"

    rows_by_pane = {row["pane"]: row for row in rows}
    for pane in unknown_panes:
        if pane not in rows_by_pane:
            rows_by_pane[pane] = {"pane": pane, "unknown": True}
    return list(rows_by_pane.values()), unknown_reason, sorted(unknown_panes)


def _resolve_prompt_target(target, *, allow_unselected=False):
    """Resolve a prompt address once to a pane and exact current session identity.

    Names are matched against the complete selected-endpoint inventory, Fleet tags use
    the shared tag definition against current process identities, and pane IDs retain
    their direct meaning. Every success is pinned to a pane for all later guards/carriers.
    A bare two-hex Fleet number (``e8``) is a name first; only when the name stage
    settles on no match does it resolve as the bracketed tag ``[e8]``.
    """
    result = _resolve_prompt_address(target, allow_unselected=allow_unselected)
    if (result[1] == "target-name-not-found" and isinstance(target, str)
            and _PROMPT_BARE_TAG_ADDRESS.fullmatch(target)):
        return _resolve_prompt_address("[" + target + "]")
    return result


def _resolve_prompt_address(target, *, allow_unselected=False):
    if not isinstance(target, str) or not target:
        return None, "target-not-found", []
    if (":" in target and target.split(":", 1)[0] in _PROMPT_HARNESSES
            and not any(char.isspace() for char in target)):
        import peer_address
        identity, reason = peer_address.resolve(target, server=_HERDR_SESSION)
        if identity is None:
            return None, reason, []
        harness, sid = identity["harness"], identity["session_id"]
        pane = _proven_pane(harness, sid)
        if pane is None:
            return None, "target-identity-unverified", []
        candidate, reason = _prompt_current_candidate(
            pane, expected_harness=harness, expected_sid=sid, require_process_session=True)
        return candidate, reason, [pane]
    tag_match = _PROMPT_TAG_ADDRESS.fullmatch(target)
    is_tag = tag_match is not None
    is_pane = ((not is_tag and ":" in target and not any(char.isspace() for char in target))
               or terminal_surface.is_tmux_pane(target))

    if is_pane:
        candidate, reason = _prompt_current_candidate(target)
        if candidate:
            return candidate, None, [target]
        if reason != "target-identity-unverified":
            return None, reason, [target]

    wanted_tag = tag_match.group(1).lower() if is_tag else None
    rows, snapshot_error, unknown_panes = _prompt_candidate_snapshot(
        target, wanted_tag=wanted_tag, allow_unselected=allow_unselected)
    if rows is None:
        return None, snapshot_error or "target-observation-unavailable", unknown_panes
    matches = {}
    uncertain = set(unknown_panes)
    uncertainty_reason = snapshot_error
    for row in rows:
        if row.get("unknown"):
            continue
        if target in row["names"]:
            matches[row["pane"]] = row
        if wanted_tag is not None:
            current_tag, tag_error = _prompt_fleet_tag(
                row["harness"], row["session_id"], pane=row["pane"], cwd=row.get("cwd"))
            if tag_error or current_tag is None:
                uncertain.add(row["pane"])
                uncertainty_reason = uncertainty_reason or tag_error or "fleet-tag-observation-unavailable"
            elif current_tag == wanted_tag:
                matches[row["pane"]] = row

    candidate_panes = sorted(set(matches) | uncertain)
    if uncertain:
        return None, uncertainty_reason or "target-observation-unavailable", candidate_panes
    if not matches:
        return None, "fleet-tag-not-found" if is_tag else "target-name-not-found", []
    if len(matches) > 1:
        return None, "fleet-tag-ambiguous" if is_tag else "target-name-ambiguous", candidate_panes
    row = next(iter(matches.values()))
    # Re-read the pinned pane immediately before admission. Historical names and
    # tags select a pane but never stand in for its current native identity.
    candidate, reason = _prompt_current_candidate(
        row["pane"], expected_harness=row["harness"], expected_sid=row["session_id"],
        require_process_session=not (allow_unselected and row["session_id"] is None),
        native_address=(row["harness"], row["session_id"], row["pane"])
        if not row.get("_native_session_id") else None)
    if not candidate:
        return None, reason, candidate_panes
    if wanted_tag is not None:
        current_tag, tag_error = _prompt_fleet_tag(
            candidate["harness"], candidate["session_id"], pane=candidate["pane"], cwd=row.get("cwd"))
        if tag_error or current_tag != wanted_tag:
            return None, tag_error or "target-identity-changed", candidate_panes
    return candidate, None, candidate_panes


def _prompt_exact_candidate(pane, *, expected_harness, expected_sid, target_observation=None):
    """Revalidate a pinned address for prompt and its existing continuation."""
    current, error = _prompt_current_candidate(
        pane, expected_harness=expected_harness, expected_sid=expected_sid,
        require_process_session=True, target_observation=target_observation)
    if current is None and error == "target-identity-unverified" and expected_harness == "codex":
        current, error, _panes = _resolve_prompt_target(pane)
        if current is not None and (current["harness"], current["session_id"], current["pane"]) != (
                expected_harness, expected_sid, pane):
            return None, "target-identity-changed"
    return current, error


def _prompt_failure_ledger(target, reason, candidate_panes, *, kind="steer", ref=(),
                           from_identity=None, from_name=_UNSET_NAME):
    """Record a bounded resolution failure without persisting or publishing its body."""
    target_text = target if isinstance(target, str) else str(target or "")
    candidates = sorted({pane for pane in candidate_panes
                         if isinstance(pane, str) and pane})
    shown, omitted = [], 0
    for pane in candidates:
        value = pane[:96]
        preview = shown + [value]
        receipt = json.dumps({"reason": str(reason)[:96], "target": target_text[:256],
                              "candidate_panes": preview,
                              "candidate_panes_omitted": omitted + len(candidates) - len(preview)},
                             ensure_ascii=False, separators=(",", ":"))
        if len(receipt.encode("utf-8")) > 1400 or len(shown) >= 24:
            omitted += len(candidates) - len(shown)
            break
        shown.append(value)
    receipt = json.dumps({"reason": str(reason)[:96], "target": target_text[:256],
                          "candidate_panes": shown,
                          "candidate_panes_omitted": omitted},
                         ensure_ascii=False, separators=(",", ":"))
    if from_identity is None:
        sid, harness = _current_session_identity()
        from_identity = (sid, harness, _project_of(os.getcwd()))
    if from_name is _UNSET_NAME:
        from_name = _from_name(from_identity[1], from_identity[0])
    _record(to_harness="unknown", to_name=target_text[:256], kind=kind,
            receipt="prompt-resolution:" + receipt, status="unknown",
            from_identity=from_identity, from_name=from_name, ref=ref, surface="unresolved")


def _record(*, to_harness, to_name, kind, ref=None, summary_text=None,
            receipt=None, status="sent", from_identity=None, to_session_id=None,
            to_pane=None, transfer_ref=None, from_name=_UNSET_NAME, surface="herdr",
            producer_binding=None):
    """Write one peer_message_v1 row.

    `from_identity` exists for the detached watcher: `_current_session_identity`
    reads the *environment*, and a watcher re-armed from a hook does not
    necessarily inherit the steward's environment. The watcher therefore carries
    the steward identity on argv and passes it here explicitly. `wait`/`start`
    keep the environment-derived default. `to_session_id` (F-100c) is the
    target's exact session id resolved through `herdr agent get`.
    """
    if from_identity is not None:
        from_sid, from_harness, from_project = from_identity
    else:
        from_sid, from_harness = _current_session_identity()
        from_project = _project_of(os.getcwd())
    body_file = None
    tmp_path = None
    if summary_text is not None:
        fd, tmp_path = tempfile.mkstemp(prefix="peer-steward-summary-")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(summary_text)
        body_file = tmp_path
    ns = peer_message.argparse.Namespace(
        from_harness=from_harness,
        from_session_id=from_sid,
        from_project=from_project,
        from_name=_from_name(from_harness, from_sid) if from_name is _UNSET_NAME else from_name,
        to_harness=to_harness,
        to_session_id=to_session_id,
        to_name=to_name,
        to_pane=to_pane,
        kind=kind,
        surface=surface,
        status=status,
        receipt=receipt,
        ref=list(ref or []),
        body_file=body_file,
        body_stdin=False,
        transfer_ref=transfer_ref,
        producer_binding=producer_binding,
    )
    try:
        peer_message.cmd_record(ns)
    finally:
        if tmp_path is not None:
            try:
                # destructive-ok: reason=this call's own mkstemp summary file, already consumed by cmd_record; boundary=<TMPDIR>/peer-steward-summary-<random>
                os.unlink(tmp_path)
            except OSError:
                pass


def _run_herdr_wait(target, until, timeout_ms):
    global _LAST_HERDR_EXIT
    if terminal_surface.is_tmux_pane(target):
        _LAST_HERDR_EXIT = None
        tmux = _tmux_surface(target)
        payload = tmux.wait_agent(target, tuple(until or ()), timeout_ms) if tmux else None
        if isinstance(payload, dict):
            _LAST_HERDR_EXIT = 1 if payload.get("error") else 0
        return payload
    cmd = _herdr_argv("agent", "wait", target)
    for state in until or []:
        cmd += ["--until", state]
    if timeout_ms is not None:
        cmd += ["--timeout", str(timeout_ms)]
    _LAST_HERDR_EXIT = None
    try:
        # A wedged herdr socket must not hang the caller past its own bound
        # (review round 1, minor 3); an unbounded wait stays unbounded.
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=(timeout_ms / 1000 + 15) if timeout_ms is not None else None)
    except (OSError, subprocess.SubprocessError):
        return None
    _LAST_HERDR_EXIT = proc.returncode
    # Measured 2026-09-02 (herdr 0.8.0): a successful wait prints its
    # `agent_info` JSON on stdout and exits 0, but `{"error":{"code":...}}`
    # goes to STDERR with exit 1.  Reading stdout alone therefore turns every
    # real `timeout` and `agent_not_found` into `herdr-unavailable`, which is
    # the wrong exit code (4 instead of 3/2) and the wrong fallback advice.
    for stream in (proc.stdout, proc.stderr):
        try:
            payload = json.loads(stream)
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(payload, dict):
            return payload
    return None
_LAST_HERDR_EXIT = None          # real `herdr agent wait` return code of the last call (m3)


_SEAT_UNPROVEN = object()


def _recorded_target_server(from_harness, from_sid, to):
    """The server the caller's marker already records for ``to`` on the same pane, else None.

    That entry is the one the grant renews (``peer_message.grant_steward``: its key, or
    the name-only launch entry a later SID completes). Herdr pane ids repeat across
    servers, so the server the pane was recorded on (``start``) stays with it: a watch
    or wait that reads it under another default (no option, an inherited
    ``HERDR_SESSION``) does not move it to that default."""
    if not from_sid or not to.get("pane"):
        return None
    try:
        with open(peer_message.steward_marker_path(from_harness, from_sid), encoding="utf-8") as fh:
            targets = json.load(fh).get("targets")
    except (OSError, ValueError, TypeError, AttributeError):
        return None
    if not isinstance(targets, dict):
        return None
    key = to.get("session_id") or to.get("name") or "-"
    entries = [targets.get(key)]
    if to.get("session_id") and to.get("name"):
        entries += [entry for other, entry in targets.items()
                    if other != key and isinstance(entry, dict)
                    and not entry.get("session_id") and entry.get("name") == to["name"]]
    for entry in entries:
        if (isinstance(entry, dict) and entry.get("harness") == to.get("harness")
                and entry.get("pane") == to["pane"]
                and isinstance(entry.get("server"), str) and entry["server"]):
            return entry["server"]
    return None


def _mark_observed(to_harness, to_session_id, to_name, from_identity=None, *, pane=None,
                   target_cwd=None, steward_seat=_SEAT_UNPROVEN, server=None, admit=None, chosen=None, aimed=None):
    """F-100c-2 — the ONE place `source=watch` steward evidence is written: after
    the shared observer answered about a real target (`wait` returned a typed state other than
    agent-not-found, or `watch` armed its watcher). The `kind=watch` ledger row itself
    is only the message; `record` never marks (review round 1, #1/#2). ``server`` is the
    Herdr server the pane was seen on: the entry keeps it as `start` does, so the check
    reads that server's window list for it. A server already recorded for this target on
    this same pane (:func:`_recorded_target_server`) stays; ``server`` fills only none. An entry
    the steward still has under an old ID of the target's row (a person's /clear with no watch to
    move it: Fleet's `target_aim`) is this target's: the grant renews it under this ID with its
    record (12-09), judged on the native registry's rows (the grant asks Herdr nothing; an ID with
    a row of its own there is its own target, #2213). ``aimed``: a wait's rule, locked here so its
    admission under the grant lock reads no screen; the renewal shares its one lineage read."""
    if from_identity is not None:
        from_sid, from_harness = from_identity[0], from_identity[1]
    else:
        from_sid, from_harness = _current_session_identity()
    sid = peer_message.usable_session_id(to_session_id)
    to = {"harness": to_harness if to_harness and to_harness != "-" else "unknown",
          "session_id": sid,
          "name": to_name if isinstance(to_name, str) and to_name and to_name != "-" else None,
          "pane": pane if isinstance(pane, str) and pane and pane != "-" else None}
    to["server"] = (_recorded_target_server(from_harness, from_sid, to)
                    or (server if isinstance(server, str) and server else None))
    # The caller's own seat serializes the grant. The watch/wait entry proves it without
    # asking Herdr about other panes (`_steward_seat`); `watch` has already done so.
    if steward_seat is _SEAT_UNPROVEN:
        steward_seat = _steward_seat(from_harness, from_sid)
    same, fleet = None, peer_message._fleet_steward()
    with contextlib.suppress(Exception):  # unread, the entry under this ID alone is renewed (as before)
        same = fleet.target_aim(to["harness"], sid, whole=False, lineage=getattr(aimed, "lineage", None)) if (
            fleet and sid) else None
    if aimed is not None:
        aimed.lock()  # under the grant lock, no screen read
    result = peer_message.grant_steward(from_harness, from_sid, to, "watch", _utc_now(),
                                        source="watch", target_cwd=target_cwd,
                                        steward_seat=steward_seat, admit=admit, chosen=chosen, same=same)
    _print_steward_limited(result)
    return result


def _observe_target(payload, target, *, server=None):
    """Normalize observation identity without granting native input or activity."""
    observed = _interpret_payload(payload, target)
    state, ident, code, reason = observed
    if reason or state in {"timeout", "herdr-unavailable"}:
        return observed
    harness = ident.get("harness")
    sid = peer_message.usable_session_id(ident.get("session_id"))
    pane = ident.get("pane")
    if pane in {None, "", "-"}:
        if (not isinstance(target, str) or any(c.isspace() for c in target)
                or not (":" in target or terminal_surface.is_tmux_pane(target))):
            return observed
        pane = target
    try:
        binding, conflict = _pane_shell_binding_result(
            pane, harness if harness in _PROMPT_HARNESSES else None, server=server)
    except ImportError:
        return observed
    if conflict:
        return "unknown", ident, 4, conflict
    if binding is None or _seat_claims_no_session(binding):
        return observed
    if sid and sid != binding["sid"]:
        return "unknown", ident, 4, "target-identity-changed"
    current = dict(ident, harness=binding["harness"], session_id=binding["sid"], pane=pane)
    # The attachment proves the conversation, not its activity. An absent
    # transport agent has no idle/done evidence; retain a typed unknown.
    native_state = (state if harness in _PROMPT_HARNESSES and sid == binding["sid"]
                    and state != "agent-not-found" else "unknown")
    return native_state, current, 0, None


def _aims_at(harness, sid, screens=None, *, release=False, whole=True):
    """Fleet's one rule naming an entry or a watch's agent this target, the row it shows (`target_aim`: after a person's
    /clear, an old ID with no row of its own is the target's), on the screen's rows read at most once per harness
    (``screens`` shares that read: a panel SAVE's releases; a wait as it begins and under the grant lock), their lineage
    asked against this target alone. A release also follows confirmed cross-harness handovers. Not ``whole``: the target's
    own ID and earlier ones alone, never a later ID that a release by an old one lets go too."""
    fleet = peer_message._fleet_steward()
    if fleet is None:  # no Fleet: the target's own ID alone
        aimed = lambda e: isinstance(e, dict) and e.get("harness") == harness and bool(sid) and e.get("session_id") == sid  # noqa: E731
        aimed.lock = lambda: None
        return aimed
    screens = {} if screens is None else screens
    return fleet.target_aim(harness, sid, lambda: screens[harness] if harness in screens else screens.setdefault(
        harness, fleet.row_keys(harness, fleet._projection_sessions())), fleet.Lineage(), whole, drawn=True, release=release)


def _watch_agent(record):
    """A watch's (its arm, receipt or reference) agent on the server it watches: what `_aims_at` reads its window by."""
    return {"server": (record or {}).get("server"), **((record or {}).get("agent") or {})}


def _names_target(steward, harness, sid, pane=None, aimed=None):
    """Whether ``steward`` (``(sid, harness)``) names this target now: an entry of its marker (under the target's ID or an
    old one of its row, ``aimed`` (`_aims_at`), or a launch entry on its window), else one a role it holds after its own
    /clear carries. Unreadable: None. An entry under the target's own ID, or a launch entry, is asked first, then one on
    the target's window: another reads that entry's window ledger and lineage."""
    try:
        aimed = aimed or _aims_at(harness, sid)
        own = lambda e: isinstance(e, dict) and e.get("harness") == harness and (  # noqa: E731
            bool(sid) and e.get("session_id") == sid or bool(pane) and not e.get("session_id") and e.get("pane") == pane)
        holder = {"harness": steward[1], "sid": steward[0]}
        entries = list(peer_message.steward_evidence_targets(_read_json(peer_message.steward_marker_path(
            steward[1], steward[0]))))
        if any(map(own, entries)):
            return True
        entries += [entry for row in peer_message.open_roles_of(steward[1], steward[0]) if row.get("holder") == holder
                    for entry in row.get("targets") or ()]
        return any(map(own, entries)) or any(isinstance(e, dict) and aimed(e) for e in sorted(
            entries, key=lambda e: not (isinstance(e, dict) and bool(pane) and e.get("pane") == pane)))
    except Exception:  # noqa: BLE001 - a wait's answer is printed whatever this reads
        return None


def _target_watches(steward, harness, sid, ids=None, aimed=None):
    """``{watch_id: why}`` for ``steward``'s (``(sid, harness)``) watches on this target (``aimed``, `_aims_at`: an old ID of
    its row too): why each ended or is ending (its receipt's, else its end request's reason), None while open. ``ids``:
    those alone, read again (under the grant lock); else one listing of the watch folder, an arm `.steward-index.json`
    gives another steward left unread. None: unreadable."""
    root = _watch_root()
    if ids is None:
        try:
            with os.scandir(root) as directory:
                names = [entry.name for entry in directory if not entry.name.startswith(".")]
        except FileNotFoundError:
            return {}
        except OSError:
            return None
        known = _read_watch_steward_index(root)
        ids = {name[: -len(".receipt.json") if name.endswith(".receipt.json") else -len(".json")] for name in names
               if name.endswith(".json") and not name.endswith((".ack.json", ".observation.json"))}
        ids = [watch_id for watch_id in ids if (known.get(watch_id) or [steward[1], steward[0]])[:2] == [steward[1], steward[0]]]
    found, aimed = {}, aimed or _aims_at(harness, sid)
    for watch_id in ids:
        paths = _watch_paths(watch_id, root)
        receipt, pending = _read_json(paths.receipt), _read_json(paths.observation) or {}
        seen = receipt if isinstance(receipt, dict) else _read_json(paths.arm) or {}
        try:
            ours = (((seen.get("steward") or {}).get("harness"), (seen.get("steward") or {}).get("session_id"))
                    == (steward[1], steward[0]) and aimed(_watch_agent(seen)))
        except Exception:  # noqa: BLE001 - the lineage or a window's ledger unread
            return None
        if ours:
            found[watch_id] = (receipt.get("reason") or "-" if isinstance(receipt, dict)
                               else pending.get("reason") or "-" if pending.get("state") == "terminal_pending" else None)
    return found


def cmd_wait(args):
    """Resolve and wait from Hearting's native session records only."""
    target = args.target = _tmux_target_address(args.target)
    server = _HERDR_SESSION or "default"
    try:
        import peer_address
        identity, why = peer_address.resolve(target, server=server)
    except Exception:
        identity, why = None, "target-observation-unavailable"
    if not isinstance(identity, dict):
        _record(to_harness="unknown", to_name=target, kind="watch", ref=args.ref)
        return _unavailable("target-" + str(why or "unresolved"))
    harness, sid = identity.get("harness"), identity.get("session_id")
    pane = identity.get("pane")
    _record(to_harness=harness or "unknown", to_name=target, kind="watch", ref=args.ref,
            to_session_id=sid, to_pane=pane)
    if not isinstance(sid, str) or not sid:
        return _unavailable("native-session-unresolved")
    # Chosen as it begins: an answer after the steward let go of the target meanwhile (a panel takeover, its own release:
    # its entry gone, or a watch of its on the target not yet ending as the wait began released since) takes nothing back,
    # and one landing as a takeover runs is no newer than the claim taking it over. Unreadable as it begins: named. Its
    # entry or watch on an old ID of the target's row (a person's /clear) is on the target, by the rule a takeover lets go
    # by (`_aims_at`), the screen read here once and never under the grant lock.
    begun, me, aimed = _utc_now(), _current_session_identity(), _aims_at(harness, sid)
    named, ended = _names_target(me, harness, sid, pane, aimed) is not False, _target_watches(me, harness, sid, aimed=aimed)
    try:
        payload = terminal_surface.wait_native(
            harness, sid, args.until, args.timeout, pane=pane, server=server)
    except Exception:
        payload = None
    agent = (payload or {}).get("result", {}).get("agent") if isinstance(payload, dict) else None
    error = (payload or {}).get("error", {}) if isinstance(payload, dict) else {}
    if not isinstance(agent, dict) and error.get("code") == "session_ended":
        # `wait_native` carries the confirmed-ended agent beside the error, not
        # under `result`; without this a confirmed end printed as unknown.
        agent = payload.get("agent")
    if not isinstance(agent, dict):
        state = "timeout" if error.get("code") == "timeout" else "unknown"
        print(_typed_line(state, harness, sid, target, pane or "-"))
        return 3 if state == "timeout" else _unavailable("native-observation-unavailable")
    state = agent.get("agent_status") or "unknown"
    if error.get("code") == "session_ended":
        state = "session-ended"
    if state not in _AGENT_STATES and state != "session-ended":
        state = "unknown"
    if state != "unknown":
        # Its watches on the target not ending as the wait began, listed here and read again under the grant lock alone.
        since = _target_watches(me, harness, sid, aimed=aimed)
        since = None if since is None or ended is None else [watch_id for watch_id in since if not ended.get(watch_id)]

        def admit():  # it names the target now; or named none as it began and has let none of those watches go since
            if _names_target(me, harness, sid, pane, aimed) is True:
                return True
            if named or since is None:
                return False
            watches = _target_watches(me, harness, sid, since, aimed=aimed)
            return watches is not None and _TARGET_RELEASED not in watches.values()
        _mark_observed(harness, sid, agent.get("name") or target,
                       pane=agent.get("pane_id") or pane,
                       target_cwd=agent.get("cwd"), server=agent.get("server") or server,
                       admit=admit, chosen=begun, aimed=aimed)
    print(_typed_line(state, harness, sid, agent.get("name") or target,
                      agent.get("pane_id") or pane or "-"))
    return 2 if state == "session-ended" else 0


def _pane_has_agent(pane):
    """Return pane-occupied, pane-unknown, or None for an observed empty pane.

    Typing into a pane that is running an agent would inject text into that agent's
    prompt. `herdr agent start` requires a bare shell prompt for the same reason, so this
    only declines to act where the start itself is going to refuse.
    """
    try:
        proc = subprocess.run(_herdr_argv("pane", "get", pane), capture_output=True,
                              text=True, timeout=5)
        payload = json.loads(proc.stdout or "")
    except Exception:
        return "pane-unknown"  # unreadable pane: type nothing
    result = payload.get("result") if isinstance(payload, dict) else None
    block = result.get("pane") if isinstance(result, dict) else None
    if (proc.returncode != 0 or not isinstance(payload, dict) or payload.get("error")
            or not isinstance(block, dict)):
        return "pane-unknown"
    return "pane-occupied" if block.get("agent") else None


def _wait_for_shell_prompt(pane, timeout_ms=None):
    """Observe an idle shell prompt before sending cwd/PATH bootstrap text."""
    timeout_ms = int(_herdr_get_timeout() * 1000 if timeout_ms is None else timeout_ms)
    try:
        proc = subprocess.run(
            _herdr_argv("pane", "wait-output", pane, "--regex",
                        r"(?m)(?:^|[ ])(?:[$#%❯])\s*(?-m:$)",
                        "--source", "visible", "--timeout", str(timeout_ms)),
            capture_output=True, text=True, timeout=max(1, timeout_ms / 1000 + 1))
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def _pane_foreground_shell(pane):
    """Observe the actual shell, not an old prompt left by a foreground job."""
    try:
        proc = subprocess.run(_herdr_argv("pane", "process-info", "--pane", pane),
                              capture_output=True, text=True, timeout=5)
        payload = json.loads(proc.stdout or "")
        result = payload.get("result") if isinstance(payload, dict) else None
        info = result.get("process_info") if isinstance(result, dict) else None
        if (proc.returncode != 0 or not isinstance(payload, dict) or payload.get("error")
                or not isinstance(info, dict) or info.get("pane_id") != pane):
            return "pane-unknown"
        shell = info.get("shell_pid")
        group = info.get("foreground_process_group_id")
        processes = info.get("foreground_processes")
        if (type(shell) is not int or shell <= 0 or type(group) is not int or group <= 0
                or not isinstance(processes, list)):
            return "pane-unknown"
        if group != shell:
            return "pane-busy"
        if not processes or any(not isinstance(item, dict) or type(item.get("pid")) is not int
                                or item["pid"] <= 0 for item in processes):
            return "pane-unknown"
        return None if all(item["pid"] == shell for item in processes) else "pane-busy"
    except (OSError, subprocess.SubprocessError, ValueError):
        return "pane-unknown"


def _ensure_pane_ingress(pane, kind, cwd=None):
    """Put hearting's launcher wrapper first on the PANE's PATH. Returns a typed reason.

    ``None`` means nothing was needed or nothing was typed; any other value names why, and
    is carried into the launch receipt so an unmanaged launch can never be silent.
    """
    directory = _managed_ingress_dir(kind)
    bootstrap_cwd = cwd if kind == "claude" and cwd else None
    if directory is None and bootstrap_cwd is None:
        return None
    pane_state = _pane_has_agent(pane)
    if pane_state:
        return pane_state
    if not _wait_for_shell_prompt(pane):
        return _native_trust_reason(kind, _read_screen(pane)) or "shell-readiness-timeout"
    # The wait searches existing screen output too. Recheck occupancy and the native
    # foreground identity after it, before typing into what may now be a job or form.
    pane_state = _pane_has_agent(pane) or _pane_foreground_shell(pane)
    if pane_state:
        return _native_trust_reason(kind, _read_screen(pane)) or pane_state
    commands = []
    if bootstrap_cwd:
        commands.append("cd -- %s" % shlex.quote(bootstrap_cwd))
    if directory:
        commands.append('export PATH="%s:$PATH"' % directory)
    line = " && ".join(commands)
    try:
        block = _blocking_screen(kind, _read_screen(pane))
        if block:
            return block
        text = subprocess.run(_herdr_argv("pane", "send-text", pane, line),
                              capture_output=True, text=True, timeout=5)
        if text.returncode != 0:
            return "ingress-send-failed"
        enter = subprocess.run(_herdr_argv("pane", "send-keys", pane, "Enter"),
                               capture_output=True, text=True, timeout=5)
        if enter.returncode != 0:
            return "ingress-send-failed"
    except Exception:
        return "ingress-send-failed"
    return None


def _pane_is_managed(pane):
    """Did a hearting-managed entry actually run in this pane? Read, never inferred.

    Two shapes, because the managed launch has two: the entry process itself is
    `codex-managed-entry.py` in its own argv, and the app-server and TUI client it spawns
    carry `AGENT_CODEX_MANAGED_GATEWAY` in their environment instead. The first version of
    this check looked only for the env var on the foreground process and reported
    `managed=false` for a launch that was, in fact, managed (measured 2026-09-10) — the
    entry sets that variable for its CHILDREN, not for itself.
    """
    try:
        if terminal_surface.is_tmux_pane(pane):
            processes = (_retire_pane_info(pane) or {}).get("foreground_processes") or []
        else:
            proc = subprocess.run(_herdr_argv("pane", "process-info", "--pane", pane),
                                  capture_output=True, text=True, timeout=5)
            payload = json.loads(proc.stdout or "")
            info = (payload.get("result") or {}).get("process_info") or {}
            processes = info.get("foreground_processes") or []
    except Exception:
        return None
    for process in processes:
        if not isinstance(process, dict):
            continue
        argv = " ".join(str(part) for part in (process.get("argv") or []))
        if _MANAGED_ENTRY_MARK in argv or _MANAGED_ENTRY_MARK in str(process.get("cmdline") or ""):
            return True
        pid = process.get("pid")
        if not pid:
            continue
        if any(entry.startswith(_MANAGED_ENV_MARK.encode() + b"=")
               for entry in process_row.environ(pid) or ()):
            return True
    return False if processes else None


def _start_shell_identity(pane):
    info = _retire_pane_info(pane)
    if (info is None or info["foreground_process_group_id"] != info["shell_pid"]
            or len(info["foreground_processes"]) != 1
            or not isinstance(info["foreground_processes"][0], dict)
            or type(info["foreground_processes"][0].get("pid")) is not int
            or info["foreground_processes"][0]["pid"] != info["shell_pid"]):
        return None
    start = _proc_start_ticks(info["shell_pid"])
    return (info["shell_pid"], start) if start else None


def _retire_first_key_via_host(seat, duty_id, operation, value, epoch):
    """Send retire's first key through the host's atomic check-and-send.

    Returns ``("sent", None)`` when the host checked and sent it in one turn,
    ``("fallback", None)`` when this host cannot do it (an older host without
    the op, or one that never started the request) so the caller sends over
    the pane as before, and ``("stop", reason)`` when the host refused (the
    retire stays pending with that reason, nothing sent).
    """
    import session_shell
    answer = session_shell.control(
        seat, "retire-keys", ref=f"retire:{duty_id}", epoch=epoch,
        keys=[{"op": operation, "value": value}])
    if not isinstance(answer, dict):
        return "stop", "exit-send-unknown"
    if answer.get("ok") is True:
        return "sent", None
    reason = answer.get("reason")
    if reason == "unsupported-operation" or (
            reason == "control-unavailable" and answer.get("not_started") is True):
        return "fallback", None
    if reason == "control-unavailable":
        return "stop", "exit-send-unknown"
    word = answer.get("refused") or reason
    stop = {"epoch": "target-changed", "attachment": "foreground-changed",
            "relay": "foreground-unverified", "ended": "target-changed",
            "retire-deadline": "target-changed",
            "succeeding": "target-changed",
            "not-running": "foreground-unverified",
            "attachment-changed": "foreground-changed", "state": "target-changed",
            "form": "shell-editor-open", "settings": "shell-editor-open",
            "fleet": "shell-editor-open"}.get(word, "draft-unknown")
    return "stop", stop


def _pane_send(pane, operation, value):
    """One retire keystroke (`send-text` text or `send-keys` key) to ``pane``; True when accepted.

    A tmux pane takes it through its surface, which refuses a pane in a tmux mode,
    with input off or with synchronized neighbours; Herdr keeps its own call.
    """
    if terminal_surface.is_tmux_pane(pane):
        tmux = _tmux_surface(pane)
        if tmux is None:
            return False
        if operation == "send-text":
            return tmux.send_text(pane, value)
        key = {"enter": "Enter", "ctrl+d": "C-d"}.get(str(value).lower())
        return bool(key) and tmux.send_keys(pane, key)
    sent = subprocess.run(_herdr_argv("pane", operation, pane, value),
                          capture_output=True, text=True, timeout=5)
    if (sent.stdout or sent.stderr).strip():
        try:
            payload = json.loads(sent.stdout or sent.stderr)
            if not isinstance(payload, dict) or payload.get("error"):
                return False
        except ValueError:
            return False
    return sent.returncode == 0


def _dialog_send(pane, operation, value):
    """One answer to Claude's exit-time dialog. Herdr's call keeps its old shape (its
    answer was never read); a refused tmux keystroke stops the dialog as a send error."""
    if terminal_surface.is_tmux_pane(pane):
        if not _pane_send(pane, operation, value):
            raise OSError("tmux input refused")
        return
    subprocess.run(_herdr_argv("pane", operation, pane, value),
                   capture_output=True, text=True, timeout=5)


def _close_pane(pane):
    if terminal_surface.is_tmux_pane(pane):
        tmux = _tmux_surface(pane)
        return bool(tmux is not None and tmux.close(pane))
    try:
        proc = subprocess.run(_herdr_argv("pane", "close", pane),
                              capture_output=True, text=True, timeout=5)
        payload = json.loads(proc.stdout or "")
        result = payload.get("result") if isinstance(payload, dict) else None
        return (proc.returncode == 0 and isinstance(payload, dict) and not payload.get("error")
                and isinstance(result, dict) and result.get("type") == "ok")
    except (OSError, subprocess.SubprocessError, ValueError):
        return False


def _tidy_plan(pane, duty=None):
    """The tab `pane` is in and its other panes, read before the last safety check.

    None for a same-seat handoff: its successor was split from this very cell, so the close
    alone gives the tab back as it was, and arranging it could move the seat.

    A tmux pane is read on the server its own address names (`_tmux_surface`), by the
    bare id that server lists. Unreadable or nothing left means no tidy."""
    if _same_seat_handoff(duty):
        return None
    try:
        bare = terminal_surface.tmux_address(pane)[0]
        surface = _tmux_surface(pane) if bare else _herdr_surface()
        layout = surface.layout(bare or pane)
        rest = [p["pane_id"] for p in layout["panes"] if p["pane_id"] != (bare or pane)]
        return (surface, layout["workspace_id"], layout["tab_id"], rest) if rest else None
    except Exception:  # noqa: BLE001 - reading is only for the tidy
        return None


def _tidy_closed(plan):
    """Arrange the tab a retired pane left, once, after the retire is recorded and printed.

    The tidy runs only on a claim free right now (`tidy_tab`); a busy one skips it, so
    nothing here holds back the retire's exit, receipt or the runner's next duty."""
    if plan:
        try:
            sys.stdout.flush()  # the receipt line reaches its reader before any tidy work
            terminal_surface.tidy_tab(*plan)
        except (Exception, KeyboardInterrupt):  # noqa: BLE001 - the pane is closed and recorded
            pass


def _start_pane_screen(pane):
    """Return the visible screen verbatim; never interpret it as a prompt."""
    try:
        proc = subprocess.run(_herdr_argv("pane", "read", pane, "--source", "visible",
                                          "--format", "ansi"),
                              capture_output=True, text=True, timeout=5)
        if (proc.returncode or not isinstance(proc.stdout, str)
                or len(proc.stdout.encode("utf-8")) > 65536):
            return None
        try:
            payload = json.loads(proc.stdout)
        except ValueError:
            payload = None
        if isinstance(payload, dict) and payload.get("error"):
            return None
        return proc.stdout
    except (OSError, subprocess.SubprocessError):
        return None


def _start_shell_snapshot(pane, original_shell, deadline=None):
    """Two equal observations before native start, within one second."""
    if original_shell is None:
        return None
    previous = None
    deadline = min(time.monotonic() + 1, deadline) if deadline is not None else time.monotonic() + 1
    while time.monotonic() < deadline:
        if (_pane_has_agent(pane) is not None
                or _start_shell_identity(pane) != original_shell):
            return None
        screen = _start_pane_screen(pane)
        if screen is None:
            return None
        if (screen.strip() and screen == previous
                and _start_shell_identity(pane) == original_shell
                and _pane_has_agent(pane) is None):
            return screen
        previous = screen
        time.sleep(min(.05, max(0, deadline - time.monotonic())))
    return None


def _wait_for_created_shell(pane, cwd, original_shell, deadline):
    """Finish this split's cwd/bootstrap before snapshot and the one start request."""
    while time.monotonic() < deadline:
        occupied = _pane_has_agent(pane)
        if occupied:
            return occupied, original_shell
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        info = _retire_pane_info(pane, timeout=min(5, remaining))
        if info is None:
            return "beside-shell-unverified", original_shell
        start = _proc_start_ticks(info["shell_pid"])
        if not start:
            return "beside-shell-unverified", original_shell
        current = (info["shell_pid"], start)
        if original_shell is None:
            original_shell = current
        if current != original_shell:
            return "beside-shell-changed", original_shell
        remaining = deadline - time.monotonic()
        if (remaining > 0 and _start_shell_identity(pane) == original_shell
                and (cwd is None or _proc_cwd(original_shell[0]) == cwd)
                and _wait_for_shell_prompt(pane, timeout_ms=max(1, min(200, int(remaining * 1000))))
                and time.monotonic() < deadline
                and _start_shell_identity(pane) == original_shell
                and _pane_has_agent(pane) is None):
            return None, original_shell
        time.sleep(min(.05, max(0, deadline - time.monotonic())))
    return "beside-shell-readiness-timeout", original_shell


def _failed_start_cleanup_observation(pane, original_shell, original_screen):
    if (_pane_has_agent(pane) is not None
            or _proc_start_ticks(original_shell[0]) != original_shell[1]):
        return "retained"
    info = _retire_pane_info(pane)
    if info is None or info["shell_pid"] != original_shell[0]:
        return "retained"
    if _start_shell_identity(pane) == original_shell:
        if _start_pane_screen(pane) != original_screen:
            return "retained"
        if (_start_shell_identity(pane) != original_shell
                or _pane_has_agent(pane) is not None
                or _start_pane_screen(pane) != original_screen):
            return "retained"
        return "closed" if _close_pane(pane) else "close-failed"
    return None


def _failed_start_cleanup(pane, original_shell, original_screen, deadline=None):
    # Never close a caller-provided pane, a replaced shell or a late-starting
    # agent. The fresh split is the only pane owned by this failed invocation.
    if original_shell is None or original_screen is None:
        return "retained"
    deadline = time.monotonic() + 5 if deadline is None else deadline
    while time.monotonic() < deadline:
        result = _failed_start_cleanup_observation(pane, original_shell, original_screen)
        if result is not None:
            return result
        time.sleep(min(.1, max(0, deadline - time.monotonic())))
    # If late-start observation spent the shared wait budget, still perform the
    # ordinary last cleanup observation, without another wait or a new deadline.
    return _failed_start_cleanup_observation(pane, original_shell, original_screen) or "retained"


def _export_opencode_tui_scoped(pane):
    """Export OPENCODE_TUI_CONFIG into the pane before an owned OpenCode start.

    Best-effort enhancement, never a launch refusal: any failure degrades to
    a receipt note and the start proceeds. Mirrors the ingress send-text
    shape (prompt wait, occupancy recheck, ordered typing, no clock wait).
    Codex/Claude paths and binder semantics are untouched.
    """
    scoped = _opencode_tui_scoped_config()
    if scoped is None:
        return "missing"
    if _pane_has_agent(pane):
        return "pane-occupied"
    if not _wait_for_shell_prompt(pane):
        return "shell-readiness-timeout"
    state = _pane_has_agent(pane) or _pane_foreground_shell(pane)
    if state:
        return state
    # An explicit OPENCODE_TUI_CONFIG the pane already carries wins: the
    # scoped file only fills an unset-or-empty value, so user overrides keep
    # their options, plugins, and disables through the official merge order.
    line = ("export OPENCODE_TUI_CONFIG=${OPENCODE_TUI_CONFIG:-%s}"
            % shlex.quote(scoped))
    try:
        block = _blocking_screen("opencode", _read_screen(pane))
        if block:
            return block
        text = subprocess.run(_herdr_argv("pane", "send-text", pane, line),
                              capture_output=True, text=True, timeout=5)
        if text.returncode != 0:
            return "send-failed"
        enter = subprocess.run(_herdr_argv("pane", "send-keys", pane, "Enter"),
                               capture_output=True, text=True, timeout=5)
        if enter.returncode != 0:
            return "send-failed"
    except Exception:
        return "send-failed"
    return "exported"


def _mark_seat_successor(pane, beside, kind, session_id):
    """`start --beside`: the started pane is the seat successor of the agent beside it.

    The one fact a later `retire` from this pane needs to hand that agent's routes on
    (OPERATIONS same-seat change). Best effort: a missing mark only means no handover."""
    try:
        with _seat_successor_lock(pane):
            path = _seat_successor_path(pane)
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"schema": 1, "pane": pane, "beside": beside,
                                       "server": _HERDR_SESSION or "default",
                                       "successor": {"harness": kind, "session_id": session_id or ""},
                                       "at": time.time()}, sort_keys=True), encoding="utf-8")
            os.replace(tmp, path)
    except OSError:
        pass


def _seat_handover(ident, own_sid, own_harness, *, requester=None, accepted_at=None, recheck=None, wait=None,
                   retain_mark=False):
    """Transfer to the exact successor; physical retirement settles separately.
    The pane started beside the predecessor inherits its routes across harnesses
    (`dispatch_seat_handover.record_retire_handover`). Returns the receipt value, or None when
    this is not a seat change (the receipt then stays as it was); it never fails the retire."""
    pane = requester.get("pane") if requester is not None else _caller_pane()
    if not pane:
        return None
    try:
        with _seat_successor_lock(pane, wait=wait):
            return _seat_handover_locked(ident, own_sid, own_harness, pane,
                                         requester=requester, accepted_at=accepted_at, recheck=recheck,
                                         retain_mark=retain_mark)
    except OSError:
        return "error"


def _legacy_requester_projection(duty, *, expected_pane=None):
    """Resolve an old empty requester pane from one exact pre-acceptance mark."""
    global _HERDR_SESSION
    import opencode_session_runtime as native
    intent = duty.get("intent") or {}
    requester = intent.get("requester")
    identity = intent.get("identity") or {}
    if not isinstance(requester, dict) or not requester:
        return None
    pane = requester.get("pane")
    if isinstance(pane, str) and pane not in {"", "-"}:
        if expected_pane is None or pane == expected_pane:
            return requester
        return None
    sid, harness = requester.get("session_id"), requester.get("harness")
    server = requester.get("server")
    accepted_at = duty.get("accepted_at")
    predecessor_pane = identity.get("pane")
    if (not isinstance(sid, str) or not sid or sid == "-"
            or harness not in _RETIRE_ACTIONS
            or not isinstance(server, str) or not server
            or not isinstance(predecessor_pane, str) or not predecessor_pane
            or not isinstance(accepted_at, (int, float)) or isinstance(accepted_at, bool)):
        return None
    root = peer_message.peer_state_root() / "seat-successors"
    candidates = []
    try:
        paths = sorted(root.glob("*.json"))
    except OSError:
        return None
    for path in paths:
        try:
            record = native._read_native_record(path)
            if record is None:
                continue
            mark = json.loads(record["raw"])
        except (OSError, ValueError, TypeError, native.OpenCodeTransportError):
            continue
        candidate_pane = mark.get("pane") if isinstance(mark, dict) else None
        successor = mark.get("successor") if isinstance(mark, dict) else None
        if (not isinstance(candidate_pane, str) or not candidate_pane
                or _seat_successor_path(candidate_pane) != path
                or type(mark.get("schema")) is not int or mark.get("schema") != 1
                or mark.get("beside") != predecessor_pane
                or mark.get("server", "default") != server
                or not isinstance(successor, dict)
                or successor.get("harness") != harness
                or successor.get("session_id") not in (None, "", sid)):
            continue
        candidates.append((candidate_pane, record, mark))
    if len(candidates) != 1:
        return None
    candidate_pane, record, mark = candidates[0]
    if (expected_pane is not None and candidate_pane != expected_pane
            or not _source_before_acceptance(record["source"], accepted_at, mark.get("at"))):
        return None

    old_server = _HERDR_SESSION
    _HERDR_SESSION = None if server == "default" else server
    try:
        observed = _retire_target(candidate_pane, server=server)
        pane_info = _retire_pane_info(candidate_pane, server=server)
        current, reason = _prompt_current_candidate(
            candidate_pane, expected_harness=harness, expected_sid=sid,
            require_process_session=True, target_observation=observed,
            pane_info=pane_info)
        if (current is None or reason
                or current.get("pane") != candidate_pane
                or current.get("harness") != harness
                or current.get("session_id") != sid
                or (current.get("_identity") or {}).get("server", server) != server):
            return None
    finally:
        _HERDR_SESSION = old_server
    projected = dict(requester)
    projected.update(pane=candidate_pane, server=server)
    return projected


def _seat_handover_locked(ident, own_sid, own_harness, pane, *, requester=None, accepted_at=None,
                          recheck=None, retain_mark=False):
    from opencode_session_runtime import _read_native_record, OpenCodeTransportError
    path = _seat_successor_path(pane)
    try:
        record = _read_native_record(path)
        if record is None:
            return None
        mark = json.loads(record["raw"])
    except (OSError, ValueError, OpenCodeTransportError):
        return "skipped:successor-unverified"
    if (not isinstance(mark, dict) or type(mark.get("schema")) is not int or mark["schema"] != 1
            or mark.get("pane") != pane or mark.get("beside") != ident["pane"]):
        return None
    server = requester.get("server", "default") if requester is not None else _HERDR_SESSION or "default"
    if mark.get("server", "default") != server:
        return "skipped:successor-unverified"
    successor = mark.get("successor")
    if not isinstance(successor, dict):
        return "skipped:successor-unverified"
    recorded = successor.get("session_id")
    if (not isinstance(own_sid, str) or not own_sid or own_sid == "-"
            or not isinstance(recorded, str) or ident.get("session_id") in {None, "", "-"}
            or own_harness not in {"claude", "codex", "opencode"}
            or successor.get("harness") != own_harness or (recorded and recorded != own_sid)):
        return "skipped:successor-unverified"
    if requester is not None:
        if (requester.get("pane") != pane or requester.get("server") != server
                or requester.get("harness") != own_harness or requester.get("session_id") != own_sid
                or ident.get("server", "default") != server
                or not _source_before_acceptance(record["source"], accepted_at, mark.get("at"))):
            return "skipped:successor-unverified"
    if retain_mark:
        current, reason = _prompt_current_candidate(
            pane, expected_harness=own_harness, expected_sid=own_sid,
            require_process_session=True)
        if (reason or current is None or current.get("pane") != pane
                or current.get("harness") != own_harness
                or current.get("session_id") != own_sid):
            return "skipped:successor-unverified"
    try:
        import dispatch_seat_handover as handover
        booked = {}
        if requester is not None:
            import session_tidy
            seat_env = _herdr_env_for_server(server)
            booked["successor_seat"] = session_tidy._pane_seat_of(
                pane, endpoint=session_tidy._endpoint_scope(seat_env),
                socket_path=seat_env.get("HERDR_SOCKET_PATH", ""))
        if _read_native_record(path) != record or (recheck is not None and not recheck()):
            return "skipped:predecessor-unverified"
        row = handover.record_retire_handover(
            ident["session_id"], ident["harness"], own_sid, own_harness, env=os.environ, **booked)
    except Exception as exc:  # noqa: BLE001 - the retire itself already succeeded
        # Nothing was recorded because the registry could not be read, so this
        # is not the verified-empty "none": keep the receipt unresolved.
        if getattr(exc, "reason", "") == "registry-unreadable":
            return "skipped:registry-unreadable"
        return "error"
    try:
        if row is not None and not retain_mark and _read_native_record(path) == record:
            path.unlink()
    except (OSError, OpenCodeTransportError):
        pass
    return str(len(row["bindings"])) if row else "none"


def _retire_handover(duty, *, wait=None):
    """Consume only the accepted retirement's original succession, on any observer."""
    intent = duty.get("intent") or {}
    requester = intent.get("requester")
    projected_legacy = False
    legacy_blank_pane = (isinstance(requester, dict) and bool(requester)
                         and requester.get("pane") in (None, "", "-"))
    try:
        if legacy_blank_pane:
            own_sid, own_harness = requester.get("session_id"), requester.get("harness")
        elif not isinstance(requester, dict) or not requester:
            requester = None
            own_sid, own_harness = _current_session_identity()
        else:
            own_sid, own_harness = requester.get("session_id"), requester.get("harness")
        resolved = _retire_predecessor(duty)
    except Exception:  # noqa: BLE001 - the retire itself already succeeded
        return "error"
    if resolved is None:
        return None
    identity, evidence = resolved
    if legacy_blank_pane:
        projected = _legacy_requester_projection(duty)
        if projected is None:
            # No successor mark is a normal no-handover case when the
            # predecessor currently owns no registered route. Keep the
            # retained duty unresolved only when that same shared authority
            # reader still finds work it cannot safely bind to a pane.
            try:
                import dispatch_seat_handover as handover
                jobs = handover._default_jobs()
                if not jobs or not Path(jobs).is_file():
                    return "skipped:successor-unverified"
                from dispatch_registry_cache import registry_view
                # No append_only here: this prewarm seeds the shared cache the
                # retire recheck reads, and an asserted-suffix view must not
                # stand in for its digest-verified generation.
                registry_view(Path(jobs))
                if handover._handover_candidates(
                        identity.get("harness", ""), identity.get("session_id", ""), jobs):
                    return "skipped:successor-unverified"
                return None
            except (OSError, ValueError, TypeError, RuntimeError):
                return "skipped:successor-unverified"
        requester = projected
        own_sid, own_harness = requester.get("session_id"), requester.get("harness")
        projected_legacy = True
    def recheck():
        if evidence and _retire_predecessor(duty) != resolved:
            return False
        if projected_legacy:
            return _legacy_requester_projection(
                duty, expected_pane=requester.get("pane")) == requester
        return True
    return _seat_handover(identity, own_sid, own_harness, requester=requester,
                          accepted_at=duty.get("accepted_at"),
                          recheck=recheck if evidence or projected_legacy else None,
                          wait=wait, retain_mark=(duty.get("state") != "complete"
                              and (duty.get("observation") or {}).get("phase", "waiting") == "waiting"
                              and _retire_subject_state(duty) != "gone"))


def _retire_cutover(duty):
    """Move a proven successor's duties before checking what the seat still holds."""
    try:
        _retire_handover(duty, wait=0)
    except Exception:
        pass


def _observed_start_agent(args, deadline=None, wait=False):
    """Settle an existing/late start from this pane; never launch or type again."""
    deadline = time.monotonic() + 5 if deadline is None else deadline
    while time.monotonic() < deadline:
        remaining = deadline - time.monotonic()
        try:
            proc = subprocess.run(_herdr_argv("agent", "get", args.pane),
                                  capture_output=True, text=True,
                                  timeout=max(.01, min(_herdr_get_timeout(), remaining)))
            payload = json.loads(proc.stdout or "")
        except (OSError, subprocess.SubprocessError, ValueError):
            payload = None
        result = payload.get("result") if isinstance(payload, dict) else None
        agent = result.get("agent") if isinstance(result, dict) else None
        if isinstance(agent, dict) and proc.returncode == 0 and not payload.get("error"):
            if agent.get("pane_id") != args.pane or agent.get("agent") != args.kind:
                return None
            cwd = os.path.realpath(os.path.expanduser(args.cwd)) if args.cwd else None
            if cwd and os.path.realpath(str(agent.get("cwd") or "")) != cwd:
                # Not this start. Name the miss so a refused start receipt explains
                # why the pane's agent was not adopted (herdr may report no cwd).
                args.observed_miss = "cwd-mismatch" if agent.get("cwd") else "cwd-empty"
                return None
            name = agent.get("name")
            # Herdr only ever carries the sanitized form of the display name.
            herdr_name = _herdr_agent_name(args.name)
            if name and name != herdr_name:
                return None
            if not name:
                # Metadata API only: no Enter, bootstrap, or prompt input in a live agent.
                try:
                    renamed = subprocess.run(_herdr_argv("agent", "rename", args.pane, herdr_name),
                                             capture_output=True, text=True,
                                             timeout=max(.01, min(5, deadline - time.monotonic())))
                    answer = json.loads(renamed.stdout or "")
                    if renamed.returncode or not isinstance(answer, dict) or answer.get("error"):
                        return None
                except (OSError, subprocess.SubprocessError, ValueError):
                    return None
                # Re-read after naming; conflicting name/kind/cwd stays unclaimed.
                continue
            return agent
        if not wait or deadline - time.monotonic() <= .05:
            break
        time.sleep(min(.05, max(0, deadline - time.monotonic())))
    return None


def _mark_started(args, sid, mode):
    _record(to_harness=args.kind, to_name=args.name, kind="steer",
            summary_text=f"[start] {args.name} kind={args.kind} mode={mode}",
            to_session_id=sid)
    if getattr(args, "own_seat", False):
        return  # a session starting its own successor supervises nobody by it
    from_sid, from_harness = _current_session_identity()
    # The pane's server makes the pane id exact (Herdr ids repeat across servers), so a
    # later check can see that this target's own window has closed.
    import peer_address
    endpoint = peer_address.caller_endpoint(server=_HERDR_SESSION)
    server = (getattr(args, "start_request", None) or {}).get("server") or endpoint["server"]
    target = {"harness": args.kind, "session_id": sid, "name": args.name, "pane": args.pane, "server": server}
    if args.kind == "codex" and not server.startswith("tmux:"):
        target["namespace"] = endpoint["socket"]
    if not sid and (pane := peer_address.started_pane_address(target, endpoint)):
        # Anchor the launched process itself (any harness): when that exact
        # process is alive later with its session id known, the steward check
        # completes this id-less entry from the anchor alone — never by
        # guessing from whoever holds the pane then.
        with contextlib.suppress(OSError, ValueError):
            rows = peer_address.pane_sessions(pane, endpoint)
            if len(rows) == 1 and rows[0]["harness"] == args.kind:
                pid = rows[0]["pid"]
                if start := _proc_start_ticks(pid):
                    target["start_process"] = [pid, start]
    result = peer_message.grant_steward(
        from_harness, from_sid, target,
        "start", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), source="start",
        target_cwd=getattr(args, "cwd", None))
    _print_steward_limited(result)


def _placement_result(*argv):
    proc = subprocess.run(_herdr_argv(*argv), capture_output=True, text=True,
                          timeout=_herdr_get_timeout())
    payload = json.loads(proc.stdout or "")
    result = payload.get("result") if isinstance(payload, dict) else None
    if proc.returncode or not isinstance(result, dict) or payload.get("error"):
        return {}
    return result


def _project_start_hint():
    """The window value in this process's environment as a lookup hint, else ``""``.

    A session Claude's background daemon started carries the window value the daemon inherited
    from whichever window first started it, not one a window gave this session: no hint."""
    hint = os.environ.get("HERDR_PANE_ID", "")
    if not hint:
        return ""
    try:
        import peer_address
        return "" if peer_address._service_hosted(os.getpid()) else hint
    except Exception:
        return ""


def _project_start_workspace():
    """A directory match locates a workspace; it never proves caller ownership."""
    hint = _project_start_hint()
    if not hint:
        return None
    try:
        pane = _placement_result("agent", "get", hint).get("agent")
        if not isinstance(pane, dict) or pane.get("pane_id") != hint:
            return None
        workspace, cwd = pane.get("workspace_id"), pane.get("foreground_cwd")
        if (not isinstance(workspace, str) or not workspace.strip()
                or not hint.startswith(workspace + ":") or not isinstance(cwd, str)
                or not os.path.isabs(cwd) or not os.path.isdir(cwd)):
            return None
        caller = INSTALL_PATHS.primary_checkout(os.getcwd()).resolve()
        foreground = INSTALL_PATHS.primary_checkout(cwd).resolve()
        return workspace if caller == foreground else None
    except (OSError, subprocess.SubprocessError, ValueError, RuntimeError):
        return None


def _herdr_surface():
    """The selected Herdr session as the shared pane surface."""
    return terminal_surface.HerdrSurface(
        lambda argv: subprocess.run(argv, capture_output=True, text=True,
                                    timeout=_herdr_get_timeout()),
        _HERDR_SESSION)


def _retain_start_failure(requester, requested, actual, result):
    """One message to the original native controller; the normal start remains the retry."""
    sid, harness = requester
    if not peer_message.usable_session_id(sid) or harness not in _PROMPT_HARNESSES:
        return
    sender = {"harness": harness, "session_id": sid}
    request_key = _start_request_key(sender, requested)
    ref_key = "peer-start:" + request_key
    # Include received rows: this failed request never wakes its controller twice.
    for path in peer_message._pending_dir().glob("*.json"):
        try:
            row = peer_message._read_pending(path.stem)
        except (OSError, ValueError):
            continue
        if (row and (row.get("refs") == [ref_key] or row.get("start_retry_key") == request_key)
                and row.get("from") == sender and row.get("to") == sender):
            _schedule_message_obligation(row, "")
            return
    command = ["hearting", "run", "peer-steward", "--herdr-session", requested["server"],
               "start", requested["name"], "--kind", requested["kind"]]
    # A split that cleanup closed is no longer a retry destination. A retained
    # pane still enters the normal observe/adopt and occupied-pane checks.
    pane = requested.get("pane")
    if actual.get("pane_cleanup") in {"retained", "close-failed"}:
        pane = actual.get("pane") or pane
    if pane:
        command += ["--pane", pane]
    elif requested.get("beside"):
        command += ["--beside", requested["beside"]]
    if requested.get("cwd"):
        command += ["--cwd", requested["cwd"]]
    if requested.get("permission_mode"):
        command += ["--permission-mode", requested["permission_mode"]]
    command += _body_flag(requested.get("body_file"))
    if requested.get("project_workspace") and not pane:
        # Recreate the original project lookup using its existing cwd/pane hint,
        # without turning that hint into physical caller ownership.
        command = ["env", "-C", requested["launch_cwd"],
                   "HERDR_PANE_ID=" + requested["project_hint"], *command]
    body = ("[notice] Your requested peer start did not complete. "
        "Reobserve the same endpoint and original request on this native turn. "
        "If the requested agent already started, adopt that exact observation; otherwise continue the same start. "
        "Keep the requested workspace/tab/pane and do not select another window.\n"
        + "Request: " + json.dumps(requested, sort_keys=True, ensure_ascii=False)
        + "\nObserved result: " + result.strip()
        + (f"\nagent_args=omitted({requested['agent_args_count']}) (not kept: add after -- only what this start still needs)"
           if requested.get("agent_args_count") else "")
        + "\nSame start: " + shlex.join(command))
    _text, ref = peer_message.prepare_peer_message(body, sender, sender, defer=True,
                                                  refs=[ref_key], receipt="peer-start-failed")
    retry = dict(requested)
    retry.pop("agent_args_sha256", None)
    if pane:
        retry.update(pane=pane, beside=None, project_workspace=None)
    with peer_message.pending_lock(ref):
        row = peer_message._read_pending(ref)
        if row is None:
            return
        row.update(start_request=requested, start_retry_key=_start_request_key(sender, retry))
        peer_message._save_pending(row)
    _schedule_message_obligation(row, "")


def cmd_start(args, *, retain_failure=True):
    import io
    requester = _current_session_identity()
    requested = {key: getattr(args, key, None) for key in
                 ("name", "kind", "pane", "beside", "cwd", "permission_mode")}
    native_args = list(getattr(args, "agent_args", None) or [])
    if native_args:
        requested["agent_args_sha256"] = hashlib.sha256(json.dumps(native_args).encode()).hexdigest()
        requested["agent_args_count"] = len(native_args)
    if getattr(args, "body_file", None):
        requested["body_file"] = args.body_file
    requested.update(server=_HERDR_SESSION or os.environ.get("HERDR_SESSION") or "default",
                     launch_cwd=os.getcwd())
    if not requested["cwd"]:
        requested["cwd"] = os.getcwd()
    requested["cwd"] = os.path.realpath(os.path.expanduser(str(requested["cwd"])))
    args.start_request = requested
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        code = _start_request(args)
    result = output.getvalue()
    if result:
        print(result, end="")
    # No herdr is not a failed attempt: a retry cannot succeed either, so no retained
    # notice asks this session to repeat it. The one printed line is the whole answer.
    if (code != 0 and retain_failure and "reason=herdr-not-found" not in result
            and "reason=tmux-not-found" not in result):
        try:
            _retain_start_failure(requester, requested, vars(args), result)
        except (OSError, ValueError, KeyError, TypeError):
            pass  # Preserve the actual start failure when no native carrier is available.
    return code


_FIRST_INPUT_RESOLVE_SECONDS = 10  # for a new window's session or seat to show
_FIRST_INPUT_SEAT_SECONDS = 3  # a new Codex may name no session before its first message
_FIRST_INPUT_RECEIPT_SECONDS = 5


def _body_flag(body_file):
    return ["--body-file", body_file] if body_file else []


def _argument_refusal_detail(agent_args):
    what = ("줄바꿈이 있습니다" if any("\n" in a or "\r" in a for a in agent_args)
            else "셸에 그대로 옮길 수 없는 글자(제어 문자 등)가 있습니다")
    return f" detail=-- 뒤 인자에 {what}. 첫 글은 --body-file <파일> 로 실으세요"


def _opencode_first_text(agent_args):
    """A first text written last, as for the other harnesses, goes to OpenCode's ``--prompt``. Its one positional
    is the project, which the start gives: with a second one it leaves at once and says nothing."""
    text = agent_args[-1] if agent_args else ""
    if not text or text.startswith("-") or os.path.isdir(text) or any(a.startswith("-") for a in agent_args[-2:-1]):
        return agent_args
    return [*agent_args[:-1], "--prompt", text]


def cmd_start_cli(args):
    """`start` as typed: the same start, then one stderr line saying what became of the first text."""
    if args.kind == "opencode":
        args.agent_args = _opencode_first_text(args.agent_args)
    body = None
    if args.body_file:
        args.body_file, error = os.path.abspath(args.body_file), None
        try:
            with open(args.body_file, encoding="utf-8", errors="replace", newline="") as handle:
                body = handle.read()
        except OSError:
            error = "body-file-unreadable"
        if error or not body.strip():
            print(f"started=false reason={error or 'empty-body'} agent={args.kind} name={args.name} "
                  f"pane={args.pane or '-'} detail=첫 글 파일을 읽지 못했거나 비어 있어 창을 열지 않았습니다: {args.body_file}")
            return 1
    output = io.StringIO()
    try:
        with contextlib.redirect_stdout(output):
            code = cmd_start(args)
    finally:
        sys.stdout.write(output.getvalue())  # the start's own receipt, still its one stdout line
    if code == 0:
        sys.stdout.flush()
        sys.stderr.write(_first_input_line(args, body, output.getvalue()) + "\n")
    return code


def _first_input_line(args, body, receipt):
    """``first_input=delivered|waiting|none`` for a window `start` has just opened or adopted."""
    command = ["hearting", "run", "peer-steward"]
    if _HERDR_SESSION:
        command += ["--herdr-session", _HERDR_SESSION]
    # A Codex with no session id yet has no address for `prompt`; `start --pane` adopts that window.
    command += (["start", args.name, "--kind", args.kind, "--pane", args.pane]
                if args.kind == "codex" and re.search(r" session_id=-(?!\S)", receipt) else ["prompt", args.pane])
    command = shlex.join(command) + " --body-file <파일>"
    if body is None:
        # A text on the harness's own command line (OpenCode's: `_opencode_first_text`).
        given = [] if getattr(args, "adopted", False) else args.agent_args
        if any(a == "--prompt" or a.startswith("--prompt=") for a in given) or args.kind != "opencode" and any(
                not a.startswith("-") and any(c.isspace() for c in a) for a in given):
            held = re.search(r" ready=false reason=(\S+)", receipt)
            return (f"first_input=waiting reason={held[1]} via=launch-args" if held
                    else "first_input=delivered via=launch-args")
        return f"first_input=none detail=첫 글이 없어 이 창은 입력을 기다립니다. 일 맡기기: {command}"
    try:
        sent = _send_first_input(args, body)
    except Exception as exc:  # noqa: BLE001 - the window is open; say what did not happen
        sent = f"prompted=false reason={type(exc).__name__}"
    verdict, reason, ref = (re.search(pattern, sent) for pattern in
                            (r"prompted=(\S+)", r" reason=(\S+)", r" ref=([0-9a-f]{32})"))
    reason, ref = reason[1] if reason else "-", ref[1] if ref else None
    accepted = bool(verdict) and verdict[1] == "true"

    def look():
        with contextlib.suppress(OSError, ValueError):
            return peer_message._read_pending(ref) or {}
        return {}

    row = look() if ref else {}
    deadline = time.monotonic() + _FIRST_INPUT_RECEIPT_SECONDS
    while time.monotonic() < deadline:
        if not ref or accepted or row.get("state") == "received":
            break
        time.sleep(.2)
        row = look()
    if accepted or row.get("state") == "received":
        return f"first_input=delivered ref={ref}"
    if not ref:
        return f"first_input=none reason={reason} detail=첫 글이 들어가지 않았습니다. 다시 보내기: {command}"
    reason = (row.get("held") or {}).get("reason") or reason
    return (f"first_input=waiting reason={reason} ref={ref} "
            "detail=첫 글은 보관했고 창이 받을 수 있게 되면 들어갑니다. 다시 보내지 마세요")


def _send_first_input(args, body):
    """The first text through `prompt`'s own path to the new window; the line `prompt` printed."""
    import peer_address
    import session_shell
    found, started = None, time.monotonic()
    deadline = started + _FIRST_INPUT_RESOLVE_SECONDS
    while time.monotonic() < deadline:
        identity, _reason = peer_address.resolve(args.pane, server=_herdr_session(), unselected=True)
        if identity and identity.get("harness") == args.kind:
            found = identity
            break
        if args.kind == "codex" and time.monotonic() - started >= _FIRST_INPUT_SEAT_SECONDS:
            seat = session_shell.pane_seat(_retire_pane_info(args.pane), "codex")
            if seat and seat.get("sid") == "-":
                found = {"harness": "codex", "session_id": None, "pane": args.pane,
                         "seat": [seat["native_pid"], seat["native_start"]]}
                break
        time.sleep(.2)

    def mark(ref):  # this window was opened for the text, so it may be its first input (`session_shell`)
        with peer_message.pending_lock(ref):
            if row := peer_message._read_pending(ref):
                peer_message._save_pending(dict(row, start_input=True))

    prompt = build_parser().parse_args(["prompt", args.pane])
    prompt.text = body
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        cmd_prompt(prompt, resolved_recipient=found, on_prepared=mark)
    return output.getvalue()


def _herdr_agent_name(name):
    """The name herdr accepts for `agent start`: [A-Za-z0-9._-], at most 32 chars.

    The caller's name stays the display name everywhere else; when sanitizing
    changes it, a short hash suffix keeps distinct names distinct. Korean or
    spaced names reached herdr verbatim before and died `invalid_agent_name`
    after the pane was already created (12-13, note3 (1)). An empty or
    whitespace-only name passes through unchanged, exactly as before: herdr
    refuses it, and inventing an agent name for it would start a session the
    caller never named."""
    text = str(name or "")
    if not text.strip():
        return text
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-._") or "agent"
    if slug == text and len(slug) <= 32:
        return slug
    suffix = hashlib.sha256(text.encode("utf-8")).hexdigest()[:6]
    base = slug[:25].rstrip("-._") or "agent"
    return f"{base}-{suffix}"


def _start_request(args):
    if len(args.name) > 32:
        print(f"started=false reason=agent-name-too-long agent={args.kind} name={args.name} "
              "max_length=32 detail=이름은 최대 32자까지 사용할 수 있습니다")
        return 1
    # Only an explicit --beside may take a fifth pane in its tab; a start that
    # merely borrows the caller's pane keeps the 2x2 rule (core/OPERATIONS.md).
    args.beside_explicit = bool(getattr(args, "beside", None))
    if not args.pane and not args.beside:
        args.beside = _caller_pane() or None
        if not args.beside:
            args.project_workspace = _project_start_workspace()
    args.start_request.update(beside=args.beside,
                              project_workspace=getattr(args, "project_workspace", None),
                              project_hint=_project_start_hint())
    if terminal_surface.is_tmux_pane(args.beside or args.pane or ""):
        return _start_tmux_request(args)
    workspace = (args.beside.split(":")[0] if args.beside else
                 getattr(args, "project_workspace", None))
    if workspace and not args.cwd:
        try:
            args.cwd = str(INSTALL_PATHS.primary_checkout(os.getcwd()))
        except OSError:
            args.cwd = None
    if args.cwd:
        args.start_request["cwd"] = os.path.realpath(os.path.expanduser(str(args.cwd)))
    if not workspace:
        return _start_in_pane(args)
    # Hold the workspace claim until native start settles, including shell reuse.
    # A second start then reads the new layout instead of splitting the old cell.
    with terminal_surface.workspace_lock(_herdr_surface(), workspace):
        return _start_in_pane(args)


def _tidy_after_start(args, started, surface):
    """`` layout=...`` for the receipt of a start that split a pane of the reference tab.

    The arrangement is the same `pane tidy`, run once inside the start's own workspace
    claim (tidy re-enters it), so no other start reads the layout in between. Its
    outcome ends the one receipt line as ``layout=tidied|unchanged|unconfirmed:<note>``;
    a tidy that cannot run leaves the start result as it is."""
    if (not started or getattr(args, "placement", None) != "split" or not args.beside
            or getattr(args, "same_cell", False)):  # the predecessor's close gives its cell back as it was
        return ""
    try:
        # A pane split into another tab leaves the reference tab as the start found it.
        layout = surface.layout(args.beside)
        pane = surface._target(args.pane) if isinstance(surface, terminal_surface.TmuxSurface) else args.pane
        if pane is None or (layout and pane not in [p.get("pane_id") for p in layout["panes"]]):
            return ""
    except Exception:  # noqa: BLE001 - an unreadable tab is the tidy's own note
        pass
    try:
        result = terminal_surface.tidy_panes(
            near=terminal_surface.Near(surface, pane=args.beside, same_tab=True))
    except Exception as exc:  # noqa: BLE001 - the started session stays as it is
        return f" layout=unconfirmed:pane-tidy-unconfirmed:{type(exc).__name__}"
    if result.notes:
        return f" layout=unconfirmed:{result.notes[0]}"
    return " layout=tidied" if result.changed else " layout=unchanged"


def _start_tmux_request(args):
    """`start` beside a tmux pane, or in a given empty tmux shell, under the session claim."""
    surface = _tmux_surface(args.beside or args.pane)
    if surface is None or not surface.answers():
        print(f"started=false reason=tmux-not-found agent={args.kind} name={args.name} pane=- "
              "detail=tmux 서버에 닿지 못했습니다. 이 일은 지금 세션에서 이어서 하세요")
        return 4
    if args.beside and not args.cwd:
        try:
            args.cwd = str(INSTALL_PATHS.primary_checkout(os.getcwd()))
        except OSError:
            args.cwd = None
    if args.cwd:
        args.start_request["cwd"] = os.path.realpath(os.path.expanduser(str(args.cwd)))
    args.start_request["server"] = "tmux:" + (surface.socket or "default")
    workspace = surface.workspace_of(args.beside or args.pane)
    if not workspace:
        print(f"started=false reason=pane-layout-unavailable agent={args.kind} name={args.name} "
              f"pane={args.pane or '-'}")
        return 1
    with terminal_surface.workspace_lock(surface, workspace):
        return _start_in_tmux(args, surface)


def _start_in_tmux(args, surface):
    """Open the pane, type the launch line once into its proven shell, observe the runtime.

    Placement is the shared `open_pane` (inside the reference pane's window). The one
    typed line goes only into a shell this start opened or the caller named, after
    the same shell shows the same empty prompt twice and the pane takes keys alone
    (no copy mode, no synchronize-panes). A pane this start opened is closed only
    while that shell still shows that screen; after the line was typed it is kept.
    """
    pane_cwd = (os.path.realpath(os.path.expanduser(str(args.cwd))) if args.cwd else None)
    cwd_note = f" cwd={pane_cwd}" if pane_cwd else ""
    if pane_cwd and not os.path.isdir(pane_cwd):
        print(f"started=false reason=cwd-not-a-directory agent={args.kind} name={args.name} "
              f"pane={args.pane or '-'}{cwd_note}")
        return 1
    created = False
    shell = screen = None

    def cleanup():
        if not created:
            return ""
        result = "retained"
        if (shell is not None and screen is not None and _tmux_agent(surface, args.pane) is None
                and _tmux_shell_identity(surface, args.pane) == shell
                and surface.read_visible(args.pane) == screen):
            result = "closed" if surface.close(args.pane) else "close-failed"
        args.pane_cleanup = result
        return f" pane_cleanup={result}"

    def refuse(reason, extra=""):
        print(f"started=false reason={reason} agent={args.kind} name={args.name} "
              f"pane={args.pane or '-'}{cwd_note}{extra}")
        return 1

    if args.pane:
        args.pane = surface.address(args.pane) or args.pane
        existing = _tmux_agent(surface, args.pane)
        if existing is not None:
            if (existing.get("agent") != args.kind or existing.get("name") not in (None, args.name)
                    or (pane_cwd and os.path.realpath(str(existing.get("cwd") or "")) != pane_cwd)):
                return refuse("pane-occupied")
            # The retained-pane reuse command after a late start: adopt, never type.
            args.adopted = True
            return _tmux_started(args, surface, existing, "observed-pane", cwd_note)
    else:
        opened = terminal_surface.open_pane(
            near=terminal_surface.Near(surface, pane=args.beside, same_tab=True,
                                       explicit_beside=getattr(args, "beside_explicit", False),
                                       same_cell=bool(getattr(args, "same_cell", False))),
            cwd=pane_cwd)
        if opened.pane is None:
            return refuse(opened.notes[0] if opened.notes else "pane-layout-unavailable",
                          f" beside={args.beside}")
        args.pane, created = surface.address(opened.pane) or opened.pane, opened.placement != "reuse"
        args.placement = opened.placement
    shell, screen, reason = _tmux_ready_shell(
        surface, args.pane, pane_cwd if created else None,
        time.monotonic() + _BESIDE_READY_SECONDS)
    if reason:
        return refuse(reason, cleanup())
    line, _mode = _tmux_launch_line(args, None if created else pane_cwd)
    if (_tmux_shell_identity(surface, args.pane) != shell
            or surface.read_visible(args.pane) != screen):
        return refuse("beside-shell-changed", cleanup())
    # The surface's one typed input: refused in a tmux mode, with input off or with
    # synchronized panes (it would reach the neighbours), rechecked before Enter.
    rc, payload = surface.prompt(args.pane, line)
    if rc is None:
        reason = ((payload or {}).get("error") or {}).get("reason") or "tmux-launch-not-started"
        return refuse(reason, cleanup())
    # The runtime process proves the start; its own session record usually follows
    # within seconds (an OpenCode or a not-yet-prompted Codex may have none to show).
    deadline = time.monotonic() + _TMUX_START_SECONDS
    agent, seen = None, None
    while time.monotonic() < deadline:
        agent = _tmux_agent(surface, args.pane)
        if agent is not None and agent.get("agent") == args.kind and seen is None:
            seen = time.monotonic()
        if agent is not None and (agent.get("agent") != args.kind or agent.get("agent_session")
                                  or (seen is not None and time.monotonic() - seen >= 5)):
            break
        time.sleep(.2)
    if agent is None or agent.get("agent") != args.kind:
        retry = ["hearting", "run", "peer-steward", "start", args.name, "--kind", args.kind,
                 "--pane", args.pane]
        if pane_cwd:
            retry += ["--cwd", pane_cwd]
        if args.permission_mode:
            retry += ["--permission-mode", args.permission_mode]
        retry += _body_flag(getattr(args, "body_file", None))
        reason = "tmux-start-failed" if rc else "tmux-start-unobserved"
        omitted = f" agent_args=omitted({len(args.agent_args)})" if getattr(args, "agent_args", None) else ""
        return refuse(reason, " pane_cleanup=retained" + omitted + " reuse_command=" + shlex.quote(shlex.join(retry)))
    return _tmux_started(args, surface, agent, None, cwd_note)


def _tmux_started(args, surface, agent, start_verify, cwd_note):
    sid = peer_message.usable_session_id((agent.get("agent_session") or {}).get("value"))
    mode = args.permission_mode or _default_permission_mode()
    if type(agent.get("pid")) is int:
        surface.name_started(args.pane, agent["pid"], args.name)
    if sid:
        try:
            peer_message._session_handle()  # Make the shared tools package importable.
            from fleet.session_tags import assign_observed
            assign_observed(args.kind, sid, pane_id=args.pane)
        except Exception:
            pass
    _mark_started(args, sid, mode)
    if getattr(args, "beside", None) and args.pane != args.beside:
        _mark_seat_successor(args.pane, args.beside, args.kind, sid)
    trust_wait = _native_trust_reason(args.kind, _read_screen(args.pane))
    managed = "-"
    if _MANAGED_INGRESS.get(args.kind):
        verdict = _pane_is_managed(args.pane)
        managed = "unknown" if verdict is None else str(verdict).lower()
    print(f"started=true agent={args.kind} name={args.name} pane={args.pane} "
          f"permission_mode={mode} session_id={sid or '-'} managed={managed}"
          + (" hint=use-pane-address-instead-of-name" if args.kind == "codex" and not sid else "")
          + (f" ready=false reason={trust_wait}" if trust_wait else "")
          + cwd_note + " surface=tmux"
          + (f" start_verify={start_verify}" if start_verify else "")
          + _tidy_after_start(args, True, surface))
    return 0


def _start_in_pane(args):
    if _herdr_missing():
        print(f"started=false reason=herdr-not-found agent={args.kind} name={args.name} pane=- "
              "detail=새 세션 창은 herdr가 있어야 열립니다. 이 일은 지금 세션에서 이어서 하세요")
        return 4
    workspace = getattr(args, "project_workspace", None)
    if not args.pane and not args.beside and not workspace:
        print(f"started=false reason=pane-unknown agent={args.kind} name={args.name} "
              "pane=- detail=호출자의 창 또는 같은 프로젝트 작업공간을 확인하지 못했습니다")
        return 1
    pane_cwd = None
    cwd_flag = []
    if args.cwd:
        flag = _CWD_FLAG.get(args.kind)
        pane_cwd = os.path.realpath(os.path.expanduser(str(args.cwd)))
        if not os.path.isdir(pane_cwd):
            print(f"started=false reason=cwd-not-a-directory agent={args.kind} "
                  f"name={args.name} pane={args.pane or '-'} cwd={pane_cwd}")
            return 1
        if flag:
            cwd_flag = [flag, pane_cwd]

    if args.pane:
        # The normal retained-pane reuse command may arrive after the runtime did.
        # Observe first so a retry never bootstraps or starts over that live agent.
        existing = _observed_start_agent(args, deadline=time.monotonic() + .5)
        if existing is not None:
            args.adopted = True
            sid = peer_message.usable_session_id((existing.get("agent_session") or {}).get("value"))
            mode = args.permission_mode or _default_permission_mode()
            _mark_started(args, sid, mode)
            trust_wait = _native_trust_reason(args.kind, _read_screen(args.pane))
            print(f"started=true agent={args.kind} name={args.name} pane={args.pane} "
                  f"permission_mode={mode} session_id={sid or '-'} managed=- "
                  "start_verify=observed-pane" + (f" cwd={pane_cwd}" if pane_cwd else "")
                  + (" hint=use-pane-address-instead-of-name" if args.kind == "codex" and not sid else "")
                  + (f" ready=false reason={trust_wait}" if trust_wait else ""))
            return 0

    created_shell = created_screen = created_deadline = None
    created_pane = False
    failure_deadline = None

    def cleanup():
        if not created_pane:
            return ""
        result = (_failed_start_cleanup(args.pane, created_shell, created_screen)
                  if failure_deadline is None else
                  _failed_start_cleanup(args.pane, created_shell, created_screen,
                                        deadline=failure_deadline))
        note = f" pane_cleanup={result}"
        args.pane_cleanup = result
        if result in {"retained", "close-failed"}:
            retry = ["hearting", "run", "peer-steward", "--herdr-session",
                     args.start_request["server"], "start", args.name,
                     "--kind", args.kind, "--pane", args.pane]
            if pane_cwd:
                retry += ["--cwd", pane_cwd]
            if args.permission_mode:
                retry += ["--permission-mode", args.permission_mode]
            retry += _body_flag(getattr(args, "body_file", None))
            if getattr(args, "agent_args", None):
                note += f" agent_args=omitted({len(args.agent_args)})"
            note += " reuse_command=" + shlex.quote(shlex.join(retry))
        return note

    if args.beside or workspace:
        # The shared pane opener places and creates the pane; the agent start below
        # still runs inside the workspace claim cmd_start holds.
        opened = terminal_surface.open_pane(
            near=terminal_surface.Near(_herdr_surface(), pane=None if workspace else args.beside,
                                       workspace=workspace, same_tab=not workspace,
                                       explicit_beside=bool(getattr(args, "beside_explicit", False))
                                       and not workspace,
                                       same_cell=bool(getattr(args, "same_cell", False)) and not workspace),
            cwd=pane_cwd)
        if opened.pane is None:
            reason = opened.notes[0] if opened.notes else "pane-layout-unavailable"
            print(f"started=false reason={reason} agent={args.kind} "
                  f"name={args.name} pane=- beside={args.beside}")
            return 1
        args.pane = opened.pane
        args.placement = opened.placement
        if opened.placement != "reuse":
            created_pane = True
            created_shell = _start_shell_identity(args.pane)
            created_deadline = time.monotonic() + _BESIDE_READY_SECONDS
            readiness, created_shell = _wait_for_created_shell(
                args.pane, pane_cwd, created_shell, created_deadline)
            if readiness:
                print(f"started=false reason={readiness} agent={args.kind} name={args.name} "
                      f"pane={args.pane}" + (f" cwd={pane_cwd}" if pane_cwd else "") + cleanup())
                return 1

    # Before the agent is started, not after: this is the line that decides whether the
    # session that comes up is hearting-managed at all.
    # split --cwd already supplies cwd in our new shell. Do not type a second
    # Claude cd; existing caller-provided panes still use their normal bootstrap.
    ingress_note = _ensure_pane_ingress(args.pane, args.kind, None if created_pane else pane_cwd)
    if ingress_note:
        print(f"started=false reason={ingress_note} agent={args.kind} name={args.name} "
              f"pane={args.pane}" + (f" cwd={pane_cwd}" if pane_cwd else "") + cleanup())
        return 1

    # Owned scoped TUI config for OpenCode only: best-effort export, never a
    # refusal. Every other kind keeps its exact previous behavior.
    tui_scoped = None
    if args.kind == "opencode":
        tui_scoped = _export_opencode_tui_scoped(args.pane)

    mode = args.permission_mode or _default_permission_mode()
    agent_args = list(getattr(args, "agent_args", None) or [])
    prefix = list(_PERMISSION_FLAGS.get(args.kind, [])) if mode == "bypass" else []
    project_arg = [pane_cwd] if args.kind == "opencode" and pane_cwd else []
    # Shared-daemon defaults and caller-supplied connection flags pass through unchanged.
    # Identity is resolved once from the started foreground process below.
    full_agent_args = prefix + cwd_flag + project_arg + agent_args

    # herdr `agent start <NAME> --kind --pane` — the display name is a required
    # positional (herdr 0.8+ prints `unknown option: <kind>` and starts nothing when
    # it is missing; measured 2026-09-03, F-100 comms test).
    cmd = _herdr_argv("agent", "start", _herdr_agent_name(args.name), "--kind", args.kind, "--pane", args.pane)
    if full_agent_args:
        cmd += ["--"] + full_agent_args

    if created_pane:
        readiness = "beside-shell-readiness-timeout"
        while time.monotonic() < created_deadline:
            readiness, created_shell = _wait_for_created_shell(
                args.pane, pane_cwd, created_shell, created_deadline)
            if readiness:
                break
            created_screen = _start_shell_snapshot(
                args.pane, created_shell, deadline=created_deadline)
            if created_screen is not None:
                break
            time.sleep(min(.05, max(0, created_deadline - time.monotonic())))
        if readiness or created_screen is None:
            readiness = readiness or "beside-shell-readiness-timeout"
            print(f"started=false reason={readiness} agent={args.kind} name={args.name} "
                  f"pane={args.pane}" + (f" cwd={pane_cwd}" if pane_cwd else "") + cleanup())
            return 1

    try:
        # `cwd=` here moves only this CLI process, never the launched agent — the agent
        # is put in place by `_CWD_FLAG` above. Kept because herdr itself resolves some
        # relative paths against its caller.
        proc = subprocess.run(cmd, capture_output=True, text=True, cwd=args.cwd or None)
    except (OSError, subprocess.SubprocessError):
        if created_pane:
            print(f"started=false reason=herdr-invocation-failed agent={args.kind} "
                  f"name={args.name} pane={args.pane}" + cleanup())
            return 1
        return _unavailable("herdr-invocation-failed")

    # herdr answers `agent_started` with the agent block; any harness can initially
    # omit its SID. Record it when available, otherwise keep the named pane join.
    # `started` needs exit 0 AND no error body (review round 1, #9): a herdr that exits
    # 0 with `{"error": …}` launched nobody.
    started_sid = None
    agent_block = None
    payload_error = None
    try:
        for stream in (proc.stdout, proc.stderr):
            try:
                payload = json.loads(stream or "")
            except ValueError:
                continue
            if isinstance(payload, dict):
                payload_error = payload.get("error")
                agent_block = (payload.get("result") or {}).get("agent")
                break
        if isinstance(agent_block, dict) and args.kind != "codex":
            started_sid = peer_message.usable_session_id((agent_block.get("agent_session") or {}).get("value"))
    except Exception:
        agent_block = None
    started = proc.returncode == 0 and not payload_error
    start_verify = None
    code = payload_error.get("code") if isinstance(payload_error, dict) else None
    # `agent_not_ready`: herdr opened the window and started the agent but gave up
    # waiting for its ready state; the same bounded re-observation settles it.
    if not started and code in {"timeout", "agent_pane_busy", "pane_busy", "agent_not_ready"}:
        failure_deadline = time.monotonic() + 5
        observed = _observed_start_agent(args, deadline=failure_deadline, wait=True)
        if observed is not None:
            agent_block = observed
            if args.kind != "codex":
                started_sid = peer_message.usable_session_id(
                    (observed.get("agent_session") or {}).get("value"))
            started = True
            start_verify = "observed-pane"
    # herdr can report an error body with exit 0 (e.g. agent_name_taken).
    # Preserve its bounded machine-readable code instead of silently discarding
    # the only explanation of a refused start. A non-JSON native stderr becomes
    # a bounded control-free code; the full stream is never printed here.
    failure_reason = ""
    if not started:
        code = payload_error.get("code") if isinstance(payload_error, dict) else None
        # Native stderr may echo the start prompt or other private arguments.
        stderr_code = _start_stderr_code(proc.stderr) if not agent_args else ""
        failure_reason = (code if isinstance(code, str)
                          and re.fullmatch(r"[A-Za-z0-9_-]{1,80}", code)
                          else "herdr-start-error" if payload_error
                          else "herdr-stderr-" + stderr_code if stderr_code
                          else "herdr-start-failed")
    cleanup_note = cleanup() if not started else ""
    trust_wait = _native_trust_reason(args.kind, _read_screen(args.pane)) if started else None
    # Herdr's start receipt is not process-identity proof for Codex. A single live
    # resolver read may supply the SID; unknown leaves the successful launch intact.
    if started and args.kind == "codex":
        try:
            started_sid = peer_message.usable_session_id(_process_session(args.pane, "codex"))
        except Exception:
            started_sid = None
    if started and started_sid:
        try:
            peer_message._session_handle()  # Make the shared tools package importable.
            from fleet.session_tags import assign_observed
            assign_observed(args.kind, started_sid, pane_id=args.pane)
        except Exception:
            pass  # Numberless pending does not change a successful start.
    # A successful agent block or this pane's observed matching runtime proves the
    # start. An unresolved refusal or unparsable answer grants no role marker.
    if started and isinstance(agent_block, dict):
        _mark_started(args, started_sid, mode)
    else:
        _record(to_harness=args.kind, to_name=args.name, kind="steer",
                summary_text=f"[start] {args.name} kind={args.kind} mode={mode}",
                to_session_id=started_sid)
    # `session_id=-` means the shared process-identity resolver could not prove the
    # started Codex TUI's current thread; it does not change the successful start result.
    #
    # `cwd=` only when one was asked for: it is the receipt that the flag was honored,
    # and an unasked-for value would cost an extra herdr call on every start.
    # `managed=` is read off the started process, not inferred from how it was launched.
    # Interactive managed ingress is retired, so `managed=false` is no longer a defect
    # signal; the field stays for receipt compatibility and `session_id=` is what says
    # whether the session got an identity.
    if started and getattr(args, "beside", None) and args.pane != args.beside:
        _mark_seat_successor(args.pane, args.beside, args.kind, started_sid)
    managed = "-"
    if started and _MANAGED_INGRESS.get(args.kind):
        verdict = _pane_is_managed(args.pane)
        managed = "unknown" if verdict is None else str(verdict).lower()
    print(
        f"started={str(started).lower()} agent={args.kind} name={args.name} "
        f"pane={args.pane} permission_mode={mode} session_id={started_sid or '-'} "
        f"managed={managed}"
        + (" hint=use-pane-address-instead-of-name" if started and args.kind == "codex" and not started_sid else "")
        + (f" ready=false reason={trust_wait}" if trust_wait else "")
        + (f" reason={failure_reason} herdr_rc={proc.returncode}" if failure_reason else "")
        + (f" observed={args.observed_miss}" if not started and getattr(args, "observed_miss", None) else "")
        + (f" ingress={ingress_note}" if ingress_note else "")
        + (f" cwd={pane_cwd}" if pane_cwd else "")
        + cleanup_note
        + (f" tui_scoped={tui_scoped}" if tui_scoped else "")
        + (f" start_verify={start_verify}" if start_verify else "")
        + (f" placement=project-workspace workspace={workspace}" if workspace else "")
        + _tidy_after_start(args, started, _herdr_surface())
        + (_argument_refusal_detail(agent_args) if failure_reason == "invalid_agent_argument" else "")
    )
    return 0 if started else 1


def _peer_pane_env():
    if namespace := _peer_namespace():
        return dict(_herdr_env_for_server(_herdr_session() or "default"), HERDR_SOCKET_PATH=namespace)


def _retire_pane_info(pane, timeout=5, *, server=None):
    if terminal_surface.is_tmux_pane(pane):
        tmux = _tmux_surface(pane)
        info = tmux.process_info(pane) if tmux else None
        return info if (isinstance(info, dict) and info.get("pane_id") == pane
                        and info.get("foreground_processes")) else None
    try:
        argv = (_herdr_argv("pane", "process-info", "--pane", pane) if server is None else
                ["herdr"] + ([] if server == "default" else ["--session", server])
                + ["pane", "process-info", "--pane", pane])
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                              env=_herdr_env_for_server(server) if server is not None else _peer_pane_env())
        payload = json.loads(proc.stdout or "")
        result = payload.get("result") if isinstance(payload, dict) else None
        info = result.get("process_info") if isinstance(result, dict) else None
        if (proc.returncode or not isinstance(payload, dict) or payload.get("error")
                or not isinstance(info, dict) or info.get("pane_id") != pane
                or any(type(info.get(key)) is not int or info[key] <= 0
                       for key in ("shell_pid", "foreground_process_group_id"))
                or not isinstance(info.get("foreground_processes"), list)
                or not info["foreground_processes"]):
            return None
        return info
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def _wrapped_foreground(pane, harness, info, *, allow_unselected=False):
    """The native lifetime behind a proved carrier; never reinterpret the owner as native.

    The pane's shell seat (``session_shell.pane_seat``) already proves that this
    pane's foreground owns the attachment and that the native TUI descends from
    it with its recorded birth. That one fact names the seat's native process and
    session; later steps compare against this identity instead of re-proving it.
    """
    if harness not in {"claude", "codex", "opencode"} or not isinstance(info, dict):
        return None, False
    observed = False
    try:
        import session_shell
        binding, reason = _pane_shell_binding_result(pane, harness, info=info,
            **({"allow_unselected": True} if allow_unselected else {}))
        reopened = ""
        if (harness == "codex" and not reason and not allow_unselected
                and (binding is None or binding["sid"] == _UNSELECTED_SEAT)):
            # A reopened Codex before its first turn: the seat names no thread, Codex does. The
            # join returns the seat itself when Codex proved no thread for it: its footer may.
            seat, reason = (binding, reason) if binding is not None else _pane_shell_binding_result(
                pane, harness, info=info, allow_unselected=True)
            reopened = session_shell.codex_reopened_thread(seat) if seat else ""
            if reopened and not session_shell.codex_reopened_shown(seat, reopened):
                reopened = ""
            if reopened:
                binding = seat
        if binding is None:
            return None, bool(reason)
        observed = True
        pid = binding["native_pid"]
        identity = _retire_process_record(pid)
        shell_start = _proc_start_ticks(info.get("shell_pid"))
        if (not identity or identity["start"] != binding["native_start"] or not shell_start):
            return None, True
        # Protection: the join proves birth and foreground, not role. Only the
        # requested harness's own TUI (no service, no registered worker) is a target.
        from pane_ownership import _native_session, _native_user_tui
        if not _native_user_tui(pid, harness):
            return None, True
        # An unselected seat (a native that has not taken its first prompt, so the
        # shell host has no session for it) has no session another could be confused
        # with: its births are its identity, on every adapter. Its first start hook
        # selects a session and so changes the attachment, which every later look
        # compares. A native that proves a session of its own never reaches here: the
        # join leaves a Codex or Claude one to its own record, as with no seat, and
        # refuses an OpenCode one.
        unselected = binding["sid"] == _UNSELECTED_SEAT
        # Protection, not re-proof: a shared Codex daemon can retain several roots,
        # so input goes only to the thread the TUI currently selects.
        if harness == "codex" and not unselected and not session_shell._codex_current_root(
                pid, binding["native_start"], binding["sid"]):
            return None, True
        # Protection: Claude's own record must still show the attachment's session
        # (a /resume to another session in the same TUI is not the booked target).
        if harness == "claude" and not unselected and _native_session(pid, harness) != binding["sid"]:
            return None, True
        keys = ("harness", "sid", "incarnation", "socket", "host_pid", "host_start",
                "native_pid", "native_start", "broker_pid", "broker_start")
        return {"pid": pid, **identity, "shell_pid": info["shell_pid"],
                "shell_start": shell_start, "session_id": reopened or binding["sid"],
                "attachment": {key: binding[key] for key in keys if key in binding}}, True
    except ImportError:
        return None, observed  # Optional reader absence keeps independent bare proof available.
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None, observed


def _retire_foreground(pane, harness, *, strict=True, info=None):
    info = _retire_pane_info(pane) if info is None else info
    wrapped, observed = _wrapped_foreground(pane, harness, info)
    if observed:
        return wrapped
    if info is None or (strict and len(info["foreground_processes"]) != 1):
        return None
    leaders = [item for item in info["foreground_processes"]
               if isinstance(item, dict)
               and item.get("pid") == info["foreground_process_group_id"]]
    if len(leaders) != 1:
        return None
    item = leaders[0]
    pid = item.get("pid") if isinstance(item, dict) else None
    argv = item.get("argv") if isinstance(item, dict) else None
    if (type(pid) is not int or pid <= 0 or pid == info["shell_pid"]
            or pid != info["foreground_process_group_id"]
            or not isinstance(argv, list) or not argv
            or any(not isinstance(arg, str) for arg in argv)
            or os.path.basename(argv[0]) != harness):
        return None
    identity = _retire_process_record(pid)
    shell_start = _proc_start_ticks(info["shell_pid"])
    if (identity is None or not shell_start or identity["argv"] != argv
            or identity["group"] != info["foreground_process_group_id"]):
        return None
    return {"pid": pid, **identity, "shell_pid": info["shell_pid"],
            "shell_start": shell_start}


def _same_window(left, right):
    """Whether two readings of a pane's foreground are one agent in one shell, on one session.

    The host that draws the window is not compared: installing a release replaces it and leaves the
    agent running, so what was booked or sealed before the update is still about this window."""
    if not isinstance(left, dict) or not isinstance(right, dict):
        return left == right

    def lasting(seen):
        return (*(seen.get(key) for key in ("pid", "start", "shell_pid", "shell_start", "session_id")),
                (seen.get("attachment") or {}).get("sid"))
    return lasting(left) == lasting(right)


_UNSELECTED_SEAT = "-"


def _unselected_seat(ident, booked):
    """Whether a retire booked an unselected seat: no session in the booked attachment, and
    Herdr's view (``ident``) and the booked foreground agree: none, or the thread a Codex
    window was reopened with. The one place this is decided.

    Such a seat has had no turn: every turn starts with the native start hook, which
    selects the seat and so changes the booked attachment (the host at once, its record
    a moment later). Its ``unknown`` turn is therefore no turn; the empty composer and
    form checks that follow still decide. ``booked`` is the duty's booked foreground."""
    booked = booked if isinstance(booked, dict) else {}
    attachment = booked.get("attachment") if isinstance(booked.get("attachment"), dict) else {}
    return (isinstance(ident, dict) and bool(ident.get("session_id"))
            and booked.get("session_id") == ident["session_id"]
            and attachment.get("sid") == _UNSELECTED_SEAT)


def _retire_turn(state, ident, booked):
    """``(state, source)`` the retire waits on (see :func:`_unselected_seat`)."""
    turn, source = _effective_retire_state(state, ident)
    if turn == "unknown" and _unselected_seat(ident, booked):
        return "idle", "unselected-seat"
    return turn, source


def _retire_seat(identity):
    """The session-shell attachment a retire booked, as a binding, else None.

    Screen, wait reason and the last look before the exit read this exact attachment
    (never a lookup by the target's name, which finds no seat for a pane id)."""
    attachment = identity.get("attachment") if isinstance(identity, dict) else None
    if not isinstance(attachment, dict) or not attachment:
        return None
    import session_shell
    return {**attachment, "schema": session_shell.SCHEMA}


def _retire_input_arrived(pane, harness, ident, identity, booked, screen_epoch=None):
    """Why the exit must not start now, else ``""``: the last look right before its first key.

    Input may have reached the seat since the screen was read: a turn shows in Herdr's
    or the host's state, and a first prompt's start hook selects the seat in the host at
    once while its attachment record is written only after (host.cjs, ``source('register')``
    on ``setImmediate``). The host answers a request only for the attachment it holds
    now, so the booked one answering proves no selection came in between.

    Keys that reached the host before that hook (a first prompt and its Enter) change
    none of these, so the booked attachment's answer must also show the input box the
    screen showed (``screen_epoch``, read with it): the same ``epoch`` (the host counts
    every key it takes), no shell editor in front (``focused``) and the box empty. The
    host reads the box only for a selected seat (host.cjs ``refreshReadiness`` answers
    ``empty=false`` with no SID); for the booked unselected seat the screen judged empty
    at that same epoch is that reading. A missing value is no answer: zero keys, the
    duty waits."""
    if _retire_foreground(pane, harness) != identity:
        return "foreground-changed"
    state, current, _code, reason = _retire_target(pane)
    turn, _source = _retire_turn(state, current, booked)
    if reason or any(current.get(key) != ident.get(key) for key in ("harness", "session_id", "pane")):
        return "target-changed"
    if turn not in ("idle", "done"):
        return "target-changed"
    seat = _retire_seat(identity)
    if seat is None:
        return ""
    import session_shell
    answer = session_shell.control(seat, "status")
    if not isinstance(answer, dict) or answer.get("ok") is not True:
        return ("foreground-changed" if isinstance(answer, dict)
                and answer.get("reason") == "attachment-changed" else "foreground-unverified")
    if answer.get("state") in ("working", "submitting", "blocked"):
        return "target-changed"
    if answer.get("focused") is not False:
        return "shell-editor-open" if answer.get("focused") is True else "draft-unknown"
    epoch = answer.get("epoch")
    if type(epoch) is not int or type(screen_epoch) is not int:
        return "draft-unknown"
    if epoch != screen_epoch:
        return "target-changed"
    if (answer.get("empty") is not True or answer.get("unseen")) and not _unselected_seat(current, booked):
        return "draft-unknown"
    # The bound host itself must enforce the deadline. A running older host
    # may know retire-keys but send long after our RPC and card lock have ended.
    if answer.get("retire_deadline") is not True:
        return "retire-host-outdated"
    return ""


def _retire_send_stopped(store, duty_id, reason, sent, *, unknown=False):
    """Leave on the duty what a stopped exit actually sent; returns ``reason``.

    With no key sent nothing reached the pane, so no exit was requested after all: the
    duty waits again and a later retire or its runner looks anew. After a key (or a
    send whose arrival is unknown) the exit stays requested, with the keys that went out."""
    if sent == 0 and not unknown:
        store.claim_phase(duty_id, {"exit-requested"}, "waiting", state="pending",
                          extra={"reason": reason, "keys_sent": 0})
    else:
        store.claim_phase(duty_id, {"exit-requested"}, "exit-requested", state="pending",
                          extra={"reason": reason, "keys_sent": sent})
    return reason


def _retire_target(target, *, server=None):
    try:
        payload = (_run_herdr_get(target) if server is None
                   else _run_herdr_get(target, server=server))
        state, ident, rc, reason = _interpret_payload(payload, target)
        if any(not isinstance(value, str) or not value for value in ident.values()):
            raise ValueError("malformed target")
        return state, ident, rc, reason
    except (AttributeError, TypeError, ValueError):
        return ("herdr-unavailable", {"harness": "-", "session_id": "-",
                "name": target, "pane": "-"}, 4, "herdr-protocol-error")


def _native_opencode_turn(ident, *, foreground=None):
    """Read a fresh OpenCode status event bound to this exact foreground birth."""
    if (not isinstance(ident, dict) or ident.get("harness") != "opencode"
            or any(not isinstance(ident.get(key), str) or ident[key] in {"", "-"}
                   for key in ("pane", "session_id"))):
        return None
    foreground = foreground or _retire_foreground(ident["pane"], "opencode", strict=False)
    if not isinstance(foreground, dict):
        return None
    return herdr_observation.read_native_status(
        ident.get("server") or _HERDR_SESSION or "default", ident["pane"],
        "opencode", ident["session_id"], foreground["pid"], foreground["start"],
    )


def _effective_retire_state(state, ident):
    native = _native_opencode_turn(ident)
    if isinstance(native, dict) and native.get("status") in {"idle", "working", "blocked"}:
        return native["status"], "opencode-session-status"
    return state, "herdr-corroboration"


def _retire_request_identity(ident, foreground):
    named = peer_message.usable_session_id((foreground or {}).get("session_id"))
    held = peer_message.usable_session_id(ident.get("session_id"))
    # A reopened Codex that Herdr has no number for yet stays unbooked: its bound work
    # is looked up by that number.
    unheld = named and not held and (foreground.get("attachment") or {}).get("sid") == _UNSELECTED_SEAT
    if (foreground and foreground.get("session_id") and held
            and foreground["session_id"] != ident["session_id"]) or unheld:
        foreground = None
    exact = {"server": _HERDR_SESSION or "default", "pane": ident["pane"],
             "harness": ident["harness"], "session_id": ident["session_id"],
             "name": ident["name"], "foreground": foreground}
    return exact


def _read_window_identity(ident, *, info=None):
    """The identity a handoff or a retire books for the window ``ident`` names, as it reads now.

    ``foreground`` is None when that window's process could not be proved."""
    return _retire_request_identity(
        ident, _retire_foreground(ident["pane"], ident["harness"], strict=False, info=info))


def _window_listed(pane, server):
    """Whether its own server lists ``pane`` now; None unless that whole list was read."""
    if terminal_surface.is_tmux_pane(pane):
        tmux = _tmux_surface(pane)
        return tmux.listed(pane) if tmux is not None else None
    import peer_address
    if _PEER_NAMESPACE and peer_address.herdr_namespace(
            _herdr_env_for_server(server), server) != os.path.realpath(_PEER_NAMESPACE):
        return None  # the list this process reads is another Herdr's
    census = herdr_observation.pane_census(session=server)
    if herdr_observation.confirms_absence(census, pane, endpoint=server):
        return False
    return True if census is not None and any(row.get("pane_id") == pane for row in census.panes) else None


def _reread_window(identity, since):
    """Look again at a window that was booked at ``since`` without its process: ``(state, exact)``.

    ``same``: the booked session is in it, in a process that was already there at ``since``;
    ``exact`` is the identity the booking would have read. ``gone``: a whole window list lacks it,
    the agent in it started later, or only its shell is left and the session is proven ended.
    ``unknown``: anything else, such as an unread list or another conversation in the old process."""
    global _HERDR_SESSION
    pane, harness, sid = (identity.get(key) for key in ("pane", "harness", "session_id"))
    if not isinstance(pane, str) or pane in {"", "-"}:
        return "unknown", None
    server = identity.get("server") or "default"
    old_server = _HERDR_SESSION
    _HERDR_SESSION = None if server == "default" else server
    try:
        listed = _window_listed(pane, server)
        if not listed:
            return ("unknown" if listed is None else "gone"), None
        observed = _retire_target(pane)
        state, now, _code, unavailable = observed
        named = peer_message.usable_session_id(sid)
        if state == "agent-not-found":
            return ("gone" if named and _session_ended(harness, sid) else "unknown"), None
        if unavailable or now.get("pane") != pane:
            return "unknown", None
        held = _retire_foreground(pane, now["harness"], strict=False)
        later = _process_born_after(held["start"], since) if _handoff_lifetime_valid(held) else None
        if later:
            return "gone", None
        if later is None or now["harness"] != harness:
            return "unknown", None
        info = None
        if named:
            current, _reason = _prompt_current_candidate(
                pane, expected_harness=harness, expected_sid=sid, require_process_session=True,
                target_observation=observed)
            if current is None or current["_native_session_id"] != sid:
                return "unknown", None
            now, info = dict(current["_identity"], session_id=sid), current["_pane_info"]
        elif now["session_id"] != sid:
            return "unknown", None
        exact = _read_window_identity(now, info=info)
        found = exact["foreground"]
        if not _handoff_lifetime_valid(found) or (found["pid"], found["start"]) != (held["pid"], held["start"]):
            return "unknown", None
        return "same", exact
    finally:
        _HERDR_SESSION = old_server


def _complete_gone_retire(store, duty):
    handover = _retire_handover(duty)
    phase = (duty.get("observation") or {}).get("phase", "waiting")
    before = store.get(duty["id"]) or duty
    observation = {"phase": "complete", "reason": "target-already-gone"}
    # Closing replaces the observation; the last thing it waited on stays on the record.
    waited = (before.get("observation") or {}).get("reason")
    if waited and waited != "target-already-gone":
        observation["waited_on"] = waited
    settled = store.update(duty["id"], state="complete", result="target-already-gone",
                           delivery="completed", cleanup="complete", expected_phases={phase},
                           observation=observation)
    if settled.get("state") == "complete":
        ident = (duty.get("intent") or {}).get("identity") or {}
        if settled.get("result") == "normal-exit":
            # Another observer (the retained runner) finished the same requested
            # exit first and closed the pane; report what the duty records.
            print(f"retired=true reason=normal-exit agent={ident.get('harness', '-')} "
                  f"name={ident.get('name', '-')} pane={ident.get('pane', '-')}"
                  + (f" handover={handover}" if handover else ""))
            return True
        _mark_completed_retire_followup(store, settled, ident,
                                        "target-already-gone", handover,
                                        defer_if_missing=True)
        handoff_ref = (settled.get("intent") or {}).get("handoff_ref")
        named_handoff = False
        if handoff_ref:
            with contextlib.suppress(OSError, ValueError):
                accepted = peer_message._read_pending(handoff_ref) or {}
                context = accepted.get("handoff") or {}
                named_handoff = (not context.get("same_seat") and isinstance(context.get("source_seat"), dict)
                                 and (accepted.get("acceptance") or {}).get("read_and_accepted") is True)
        if (before.get("state") != "complete" and not named_handoff
                and (requester := _retire_result_requester(settled, ident)) is not None):
            try:
                _retain_retire_result(requester, settled, ident.get("name"), handover,
                                      outcome="target-already-gone")
            except (OSError, ValueError, KeyError, TypeError):
                pass  # The completed duty itself remains the record.
        print(f"retired=true reason=target-already-gone agent={ident.get('harness', '-')} "
              f"name={ident.get('name', '-')} pane={ident.get('pane', '-')}"
              + (f" handover={handover}" if handover else ""))
        return True
    return False


def _same_seat_handoff(duty):
    """Whether this retire closes the window whose successor its own handoff started in its cell."""
    ref = ((duty or {}).get("intent") or {}).get("handoff_ref")
    try:
        row = peer_message._read_pending(ref) if ref else None
    except (OSError, ValueError):
        return False
    return bool(((row or {}).get("handoff") or {}).get("same_seat"))


def successor_placeholder(harness, predecessor_sid):
    """The name a handoff's window has while its predecessor still holds the real one."""
    return f"{harness}-{predecessor_sid[:8]}"


def _take_seat_name(duty, identity):
    """The successor of a same-seat handoff takes the closed window's name (or its having none).

    Herdr keeps one name to one live window, so this waits for the close. Best effort: a successor
    a person named, or one Herdr will not rename, keeps the name it has."""
    global _HERDR_SESSION
    requester = (duty.get("intent") or {}).get("requester") or {}
    pane, sid, name = requester.get("pane"), identity.get("session_id"), identity.get("name")
    if not pane or not sid or not _same_seat_handoff(duty):
        return
    old_server, server = _HERDR_SESSION, requester.get("server") or "default"
    _HERDR_SESSION = None if server == "default" else server
    try:
        tmux = _tmux_surface(pane)
        agent = (((tmux.agent(pane) if tmux is not None else _run_herdr_get(pane)) or {}).get("result") or {}).get("agent")
        if not isinstance(agent, dict) or agent.get("name") != successor_placeholder(requester.get("harness"), sid):
            return
        named = name if isinstance(name, str) and name not in {"", "-"} else None
        if tmux is not None:
            tmux.name_started(pane, agent.get("pid"), named or "")
        else:
            subprocess.run(_herdr_argv("agent", "rename", pane, named or "--clear"),
                           capture_output=True, text=True, timeout=5)
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        pass
    finally:
        _HERDR_SESSION = old_server


def _retire_screen_reason(pane, harness, seat, seen=None):
    """What the window's own screen (a draft, a form, no screen) withholds an exit for, else ``""``."""
    lines = _read_screen(pane, seat=seat, seen=seen)
    if lines:
        return _native_trust_reason(harness, lines) or _screen_ready(harness, lines) or ""
    # A shell seat's own reason for no screen (too large, an editor open) is the wait's.
    return _shell_screen_reason(pane, seat=seat) or "screen-unavailable"


def retire_waits_on(duty_id):
    """What an accepted retire waits on now (``""``: nothing), by the checks the retire makes itself."""
    duty = peer_obligations.ObligationStore().get(duty_id) or {}
    return window_waits_on((duty.get("intent") or {}).get("identity") or {}, _retire_booked_foreground(duty))


def window_waits_on(identity, booked=None, blockers=None, stays=None):
    """What a retire of the window ``identity`` names would wait on now (``""``: nothing); it books nothing.
    ``blockers`` (a list) takes the ``(attempt, route, why)`` of its open work; ``stays`` is ``_pane_readiness``'s."""
    global _HERDR_SESSION
    old_server, server = _HERDR_SESSION, identity.get("server") or "default"
    _HERDR_SESSION = None if server == "default" else server
    try:
        state, ident, _code, reason = _retire_target(identity.get("pane") or "")
        turn, source = _retire_turn(state, ident, booked)
        if reason or turn not in {"idle", "done"}:
            return reason or f"agent-{turn}-{source}"
        if identity["session_id"] not in {"-", ident["session_id"]}:
            return "target-identity-changed"
        readiness = _pane_readiness(identity["pane"], state, expected_harness=identity["harness"],
                                    expected_pane=identity["pane"], expected_sid=ident["session_id"],
                                    purpose="retire", unselected_seat=booked, stays=stays)
        if readiness.state != "ready":
            if blockers is not None:
                blockers.extend(readiness.blockers)
            return readiness.reason
        foreground = _retire_foreground(identity["pane"], identity["harness"])
        return ("foreground-unverified" if foreground is None else
                _retire_screen_reason(identity["pane"], identity["harness"], _retire_seat(foreground)))
    finally:
        _HERDR_SESSION = old_server


def _window_moves(harness, sid):
    """Whether this conversation goes on on another server (``session_move.left``), so that its registered work here
    neither holds its window nor loses the session to tell. What cannot be read moves nothing."""
    try:
        import session_move
        return session_move.left(harness, sid)
    except (ImportError, OSError, ValueError):
        return False


def _retire_followup_successor_pane(duty):
    intent = duty.get("intent") or {}
    requester = intent.get("requester")
    if isinstance(requester, dict) and requester:
        return requester.get("pane")
    return _caller_pane()


def _release_retired_session(identity, summary=None, moves=False):
    """Let go of the roles and supervision watches a retired session still held. (One that only ``moves`` keeps them,
    as one whose process ended does.)

    Returns False only when a transient failure should be retried by the existing
    follow-up; any other outcome is recorded in ``summary`` and never blocks it."""
    harness, sid = identity.get("harness"), identity.get("session_id")
    if not all(isinstance(value, str) and value and value != "-" for value in (harness, sid)):
        return True
    try:
        result = peer_message.release_closed_session(
            harness, sid, reason="session-ended" if moves else "retired", settle_watch=settle_steward_exited_watch)
    except OSError:
        return False
    except Exception as exc:  # noqa: BLE001 - best effort; the retire itself already ended
        result = {"error": type(exc).__name__}
    if summary is not None:
        summary["steward_release"] = json.dumps(result, sort_keys=True, separators=(",", ":"))
    return True


def _retire_followup_ready(duty, identity, reason, handover, *,
                           defer_if_missing=False, summary=None):
    unresolved = (handover == "error" or (isinstance(handover, str)
                  and handover.startswith("skipped:")))
    if handover is None and defer_if_missing:
        unresolved = True
    _take_seat_name(duty, identity)
    pane = _retire_followup_successor_pane(duty)
    if pane:
        from opencode_session_runtime import _read_native_record, OpenCodeTransportError
        try:
            record = _read_native_record(_seat_successor_path(pane))
            mark = json.loads(record["raw"]) if record is not None else {}
            # Only a mark beside this window is its own (`_seat_handover_locked`); the
            # requester's mark for the window it took over says nothing about this retire.
            if not isinstance(mark, dict) or mark.get("beside") == identity.get("pane"):
                unresolved = True
        except (OSError, ValueError, OpenCodeTransportError):
            unresolved = True
    # A window that goes on on another server only closed: what it supervises, and who watches it, goes with it or
    # waits here for it (`supervision_of`, `_goes_on_reopened`).
    moves = _window_moves(identity.get("harness"), identity.get("session_id"))
    try:
        # No watch can be asked for by a session id this retire never had.
        if (identity.get("session_id") not in (None, "", "-")
                and _request_watch_terminal(identity, "session-ended" if moves else reason) is None):
            unresolved = True
    except Exception:
        unresolved = True
    if not _release_retired_session(identity, summary, moves):
        unresolved = True
    return not unresolved


def _clear_retired_wait(identity):
    """The retired session no longer waits on anyone: clear its exact Fleet wait.

    Claude and OpenCode clear it from their own session-end hook; a Codex thread
    lives on in its app-server daemon, whose SessionEnd comes only when the
    thread unloads. Retire has seen the TUI leave, so it clears the wait itself.
    """
    session_id, harness = identity.get("session_id"), identity.get("harness")
    if not session_id or not harness:
        return
    try:
        tools_dir = str(Path(__file__).resolve().parent.parent / "tools")
        if tools_dir not in sys.path:
            sys.path.insert(0, tools_dir)
        from fleet import interaction
        interaction.clear_wait(session_id, harness)
    except Exception:  # noqa: BLE001 -- retire never depends on Fleet state
        pass


def _mark_completed_retire_followup(store, duty, identity, reason, handover, *,
                                    defer_if_missing=False):
    _clear_retired_wait(identity)
    release = {}
    complete = _retire_followup_ready(
        duty, identity, reason, handover, defer_if_missing=defer_if_missing,
        summary=release)
    observation = dict(duty.get("observation") or {})
    observation.update(terminal_followup="complete" if complete else "pending",
                       terminal_followup_result=str(handover or "none"), **release)
    try:
        return store.update(duty["id"], observation=observation)
    except (OSError, ValueError, RuntimeError):
        return duty


def _retire_requester_matches(duty, requester):
    """Match only the same requester, projecting an old blank pane from its mark."""
    saved = (duty.get("intent") or {}).get("requester")
    if not isinstance(saved, dict) or not isinstance(requester, dict):
        return False
    if saved == requester:
        return True
    if ((saved.get("session_id"), saved.get("harness"), saved.get("server"))
            != (requester.get("session_id"), requester.get("harness"), requester.get("server"))
            or saved.get("pane") not in (None, "", "-")):
        return False
    projected = _legacy_requester_projection(duty, expected_pane=requester.get("pane"))
    return projected == requester


def _unbound_retire_requester_matches(duty, requester):
    """Logical ownership only for a no-input settlement, never permission to retire."""
    saved = (duty.get("intent") or {}).get("requester")
    if (not isinstance(saved, dict) or _retire_booked_foreground(duty) is not None
            or not requester.get("session_id") or requester.get("harness") not in _PROMPT_HARNESSES):
        return False
    settled = duty.get("state") == "cancelled" and duty.get("result") == "target-closed-unproven"
    if not settled and (duty.get("observation") or {}).get("phase", "waiting") != "waiting":
        return False
    return (all(saved.get(key) == requester.get(key) for key in ("session_id", "harness", "server"))
            and saved.get("pane") in (None, "", "-", requester.get("pane")))


def _reread_unbound_retire(store, duty, requester=None):
    """Look again at the window of an unsent retire booked without its process; the duty as it now stands.

    The process found there is what the request then closes. A window that is gone settles it
    (``cancelled``) without claiming a normal exit. ``requester`` is the session asking in a command,
    which looks only for its own request; the runner looks for every one it keeps."""
    duty = store.get(duty["id"]) or duty
    identity = (duty.get("intent") or {}).get("identity") or {}
    if requester is not None and (not _unbound_retire_requester_matches(duty, requester)
                                  or identity.get("server") != requester.get("server")):
        return duty
    if duty.get("state") != "cancelled":
        if (_retire_booked_foreground(duty) is not None
                or (duty.get("observation") or {}).get("phase", "waiting") != "waiting"):
            return duty
        pane = identity.get("pane")
        state, exact = _reread_window(identity, duty.get("accepted_at"))
        if state == "same":
            with _retire_source_lock(identity):
                return _bind_unbound_retire(store, duty, exact)
        if state != "gone":
            return duty
        duty = store.update(duty["id"], state="cancelled", result="target-closed-unproven",
            delivery="not-required", cleanup="complete", expected_phases={"waiting"},
            observation={"phase": "cancelled", "reason": "target-closed-unproven"})
        if duty.get("result") != "target-closed-unproven":
            return duty
        _record(to_harness=identity.get("harness"), to_name=identity.get("name"), kind="notice",
                to_session_id=identity.get("session_id"), to_pane=pane,
                summary_text="[retire] request settled; native exit unproven",
                receipt="target-closed-unproven", status="failed")
    elif duty.get("result") != "target-closed-unproven":
        return duty
    print(f"retired=false reason=target-closed-unproven request_id={duty['id']}")
    return duty


def _bind_unbound_retire(store, duty, exact):
    """Give ``duty`` the process in ``exact``, unless another open request already closes that one."""
    foreground = exact.get("foreground")
    if (_retire_booked_foreground(duty) is not None or not _handoff_lifetime_valid(foreground)
            or any(row["id"] != duty["id"] and _same_retire_source(row["intent"]["identity"], exact)
                   and _same_window(row["intent"]["identity"].get("foreground"), foreground)
                   for row in store.list(states=peer_obligations._PENDING_STATES, kinds={"retire"}))):
        return duty
    return store.bind_retire_lifetime(duty["id"], foreground) or duty


def _booked_unbound(duty):
    """Whether this retire was booked without its window's process, found since or not: its id says so."""
    intent = duty["intent"]
    return duty["id"] == peer_obligations.stable_duty_id(
        "retire", {**intent["identity"], "foreground": None}, intent.get("retry_of") or intent.get("target"))


def _retire_source_lock(identity, *, wait=None):
    """The logical lock already held by this session's card and prompt writers."""
    import session_tidy as st
    key = st._native_session_key(identity["harness"], identity["session_id"])
    return st.seat_lock(key, wait=wait) if key else contextlib.nullcontext()


def _same_retire_source(left, right):
    return all(left.get(k) == right.get(k) for k in ("server", "pane", "harness", "session_id"))


_HEIR_ENDED = "handoff-successor-ended"  # confirmed: the handoff was taken back, so its retire is over


def _heir_ended(heir):
    """Whether the session now in ``heir``'s place (itself, or its own confirmed successor) is over.

    The census has no answer while some other runtime is starting; the window process sealed with
    the handoff still tells then that ``heir``'s window is gone."""
    import dispatch_seat_handover as handover
    held = handover.resolve_recipient("seat-successor", session=heir["session_id"], harness=heir["harness"])
    if held.state == "unreadable":
        return False
    window = heir.get("foreground") or {}
    return _session_ended(held.harness, held.session_id) or (
        held.state == "no-handover" and _handoff_lifetime_valid(window)
        and not _pid_identity_ok(window["pid"], window["start"]))


def _end_heirless_retire(store, duty):
    return store.update(duty["id"], state="cancelled", cleanup="complete", expected_phases={"waiting"},
                        observation={"phase": "cancelled", "reason": _HEIR_ENDED})


def end_heirless_retires(source, heir=None):
    """Drop what a handoff booked for ``source``'s window; the caller confirmed its successor ended, or that
    ``heir``, ``(harness, sid)``, sits there now (a /clear): only what another session asked for is dropped then."""
    store = peer_obligations.ObligationStore()
    for duty in store.list(states=peer_obligations._PENDING_STATES, kinds={"retire"}):
        asked = duty["intent"].get("requester") or {}
        if (duty["intent"].get("handoff_ref") and (asked.get("harness"), asked.get("session_id")) != heir
                and _same_retire_source(duty["intent"].get("identity") or {}, source)):
            _end_heirless_retire(store, duty)


def _handoff_retire_deferral(duty):
    """Recheck the accepted source card, and that its successor has not ended, at the first-exit boundary."""
    intent = duty["intent"]
    ref = intent.get("handoff_ref")
    if not ref:
        return ""
    import session_tidy_runner as runner
    try:
        row = peer_message._read_pending(ref)
        context, predecessor, successor, requester, _target = runner._handoff_context(row, peer=peer_message)
        if ((row.get("acceptance") or {}).get("read_and_accepted") is not True
                or not _same_retire_source(predecessor, intent["identity"])
                or not _same_window(predecessor.get("foreground"), intent["identity"].get("foreground"))
                or not _retire_requester_matches(duty, requester)):
            return "handoff-context-unreadable"
        if _heir_ended(successor):
            return _HEIR_ENDED
        return (runner._handoff_context_deferral(row, context)
                or ("" if row["acceptance"].get("retire_id") == duty["id"] else "handoff-acceptance-unsettled"))
    except (OSError, ValueError, TypeError, KeyError):
        return "handoff-context-unreadable"


def _matching_handoff_retire(store, exact, requester):
    matches = [d for d in store.list(states=peer_obligations._PENDING_STATES | {"complete"}, kinds={"retire"})
               if _same_retire_source(d["intent"].get("identity") or {}, exact)]
    if matches and (len(matches) != 1 or not _retire_requester_matches(matches[0], requester)):
        raise ValueError("handoff-retire-requester-conflict")
    return matches[0] if matches else None


def _bind_existing_handoff_retire(store, exact, requester, ref, *, replace=False):
    """Use the existing request, even if an observer has claimed its exit phase."""
    duty = _matching_handoff_retire(store, exact, requester)
    if not duty or not ref or duty.get("state") == "complete":
        return duty
    duty = _bind_unbound_retire(store, duty, exact)
    previous_ref = duty["intent"].get("handoff_ref")
    if previous_ref and (previous_ref == ref or not replace or not _handoff_retire_deferral(duty)):
        return duty
    return store.bind_retire_handoff(duty["id"], ref)


def reserve_handoff_retire(target, exact, requester, *, handoff_ref=None):
    """Reserve or bind the existing duty before it can submit another key."""
    store = peer_obligations.ObligationStore()
    with _retire_source_lock(exact):
        duty = _bind_existing_handoff_retire(store, exact, requester, handoff_ref, replace=True)
        if duty is None:
            if not _handoff_lifetime_valid(exact.get("foreground")):
                raise ValueError("handoff-predecessor-lifetime-unverified")
            store, duty = _retire_request(target, exact, requester=requester, handoff_ref=handoff_ref)
    peer_obligations.ensure_normal_runner()
    return duty["id"]


def _retire_request(target, exact, *, requester=None, handoff_ref=None):
    duty_id = peer_obligations.stable_duty_id("retire", exact, target)
    store = peer_obligations.ObligationStore()
    duty = store.get(duty_id)
    retry_of = None
    # Cancellation is history, not an outstanding exit claim. Derive the next
    # id from that history so repeated requests still converge on one duty.
    # An id without a process names no lifetime either: a finished one is history as well.
    while duty is not None and (duty.get("state") == "cancelled"
                                or duty.get("state") == "complete" and exact.get("foreground") is None):
        retry_of = duty_id
        duty_id = peer_obligations.stable_duty_id("retire", exact, retry_of)
        duty = store.get(duty_id)
    if duty is None:
        if requester is None:
            own_sid, own_harness = _current_session_identity()
            requester = {"session_id": own_sid, "harness": own_harness,
                         "pane": _caller_pane(), "server": _HERDR_SESSION or "default"}
            # The same accepted handoff may have been booked using a pane
            # address while this ordinary retry used its display name; a request
            # booked before its window's process could be read has another id too.
            booked = [row for row in store.list(states=peer_obligations._PENDING_STATES, kinds={"retire"})
                      if _same_retire_source(row["intent"]["identity"], exact)
                      and (row["intent"].get("handoff_ref") or _booked_unbound(row))
                      and ((held := _retire_booked_foreground(row)) is None
                           or _same_window(held, exact.get("foreground")))
                      and _retire_requester_matches(row, requester)]
            if len([row for row in booked if row["intent"].get("handoff_ref")
                    and _retire_booked_foreground(row) is not None]) > 1:
                raise ValueError("handoff-retire-requester-conflict")
            if booked:
                # Several can wait unread under different addresses: one closes the window, the rest settle on it.
                chosen = min(booked, key=lambda row: (_retire_booked_foreground(row) is None,
                                                      not row["intent"].get("handoff_ref"), row["id"]))
                return store, _bind_unbound_retire(store, chosen, exact)
        intent = {"target": target, "requester": requester}
        if handoff_ref:
            intent["handoff_ref"] = handoff_ref
        if retry_of:
            intent["retry_of"] = retry_of
        duty = store.create(duty_id, "retire", exact, intent)
    peer_obligations.ensure_normal_runner()
    return store, duty


def _session_ended(harness, session_id):
    """True only when the Fleet census proves this exact session ended."""
    try:
        tools_dir = str(Path(__file__).resolve().parent.parent / "tools")
        if tools_dir not in sys.path:
            sys.path.insert(0, tools_dir)
        from fleet.collectors.steward import session_liveness
        return session_liveness(harness, session_id, agents=()) == "ended"
    except Exception:  # noqa: BLE001 -- doubt keeps the notification owed
        return False


def _retire_result_requester(duty, identity):
    """The booked requester a retire completion belongs to, when it can receive it.

    A reserved retire outlives the direct call: its result goes to the session
    that asked for the seat change, not to the retiring session itself. No
    requester, the retiring session itself, an unaddressable legacy pane, or a
    requester already proven ended all return None (record-only, as before).
    """
    requester = _legacy_requester_projection(duty)
    if not isinstance(requester, dict):
        return None
    sid, harness = requester.get("session_id"), requester.get("harness")
    pane = requester.get("pane")
    if (not isinstance(sid, str) or not sid or sid == "-"
            or harness not in _PROMPT_HARNESSES
            or not isinstance(pane, str) or not pane or pane == "-"):
        return None
    if (sid, harness) == (identity.get("session_id"), identity.get("harness")):
        return None
    if _session_ended(harness, sid):
        return None
    return requester


def _retire_heir_words(duty, requester, handover):
    """Which window took the closed one's place, in one sentence to the person of ``requester``'s window; "" when none did.

    It is the window that accepted the handoff the close was booked by, else the asking one when it was recorded as
    the closed session's successor (``_seat_handover``: how many works went over, 0 as well)."""
    row, ref = None, (duty.get("intent") or {}).get("handoff_ref")
    with contextlib.suppress(OSError, ValueError):
        row = peer_message._read_pending(ref) if ref else None
    if row and (row.get("acceptance") or {}).get("read_and_accepted") is True:
        heir = peer_message.pending_delivery_recipient(row) or row.get("to") or {}
    elif str(handover or "").isdigit():
        heir = requester
    else:
        return ""
    harness, sid = heir.get("harness"), heir.get("session_id")
    if (harness, sid) == (requester.get("harness"), requester.get("session_id")):
        return " " + _retire_text("retire.result.taken_here", "This window took over from it.")
    tag = None
    with contextlib.suppress(Exception):    # no number read: the name alone
        tools_dir = str(Path(__file__).resolve().parent.parent / "tools")
        if tools_dir not in sys.path:
            sys.path.insert(0, tools_dir)
        from fleet.session_tags import assigned_tag
        tag = assigned_tag(harness, sid)
    name = (f"[{tag}]" if tag else "") or heir.get("name") or harness
    return " " + _retire_text("retire.result.taken", "{name} took over from it.", name=name) if name else ""


def _retain_retire_result(requester, duty, retired_name, handover="", *, outcome="normal-exit"):
    """Retain the one result message the booked requester will actually receive.

    A ledger row alone never enters a resting session's input, so the result
    goes through the same retained peer-message path as a start failure: one
    deferred pending row addressed to the requester, scheduled on the normal
    message obligation whose runner delivers it into that session. The ref
    key is the retire duty id, so reprocessing the same completion reuses the
    pending row instead of announcing twice, however an earlier release worded it.
    ``outcome="held"`` reports a booking that stays open on a stale card; it is keyed
    by that card. The text is the person's: what became of the window. The reason, the
    handover count and the last wait stay on the duty and on the command's own line.
    """
    sid, harness = requester.get("session_id"), requester.get("harness")
    if not peer_message.usable_session_id(sid) or harness not in _PROMPT_HARNESSES:
        return False
    sender = {"harness": harness, "session_id": sid}
    ref_key = "peer-retire:" + duty["id"]
    if outcome == "held":
        ref_key = f"peer-retire-held:{duty['id']}:{(duty.get('intent') or {}).get('handoff_ref')}"
    for path in peer_message._pending_dir().glob("*.json"):
        try:
            row = peer_message._read_pending(path.stem)
        except (OSError, ValueError):
            continue
        if (row and row.get("refs") == [ref_key]
                and (row.get("to") or {}).get("session_id") == sid):
            _schedule_message_obligation(row, "")
            return True
    identity = (duty.get("intent") or {}).get("identity") or {}
    # A window with no name is told by its pane address; "-" only when no pane is known either.
    named = retired_name if retired_name not in (None, "", "-") else identity.get("pane") or "-"
    receipt = "retire-complete"
    if outcome == "held":
        receipt = "retire-held"
        body = _retire_text(
            "retire.result.held",
            "The window ‘{name}’ is still open. It got input after its handoff was written, so it "
            "is not closed on that handoff. Ask it for a new handoff, or read what it added and close "
            "the window by hand.", name=named)
    elif outcome == "normal-exit":
        body = _retire_text("notice.retire.result", "The window ‘{name}’ was closed.", name=named)
    else:
        body = _retire_text(
            "retire.result.gone",
            "The window ‘{name}’ had already ended, so there was nothing left to close.", name=named)
    if outcome != "held":
        body += _retire_heir_words(duty, requester, handover)
    _text, ref = peer_message.prepare_peer_message(
        body, sender, sender, defer=True, refs=[ref_key], receipt=receipt)
    with peer_message.pending_lock(ref):
        row = peer_message._read_pending(ref)
        if row is None:
            return False
    _schedule_message_obligation(row, "")
    return True


def _report_held_retire(store, duty_id, identity):
    """Tell the booked requester, once per card, that its booking cannot run on it.

    The retire condition is unchanged: the duty stays open and a new accepted
    handoff rebinds it (`_bind_existing_handoff_retire`)."""
    duty = store.get(duty_id) or {}
    observation = duty.get("observation") or {}
    reason = observation.get("reason")
    card = (duty.get("intent") or {}).get("handoff_ref")
    if (duty.get("state") not in peer_obligations._PENDING_STATES
            or reason not in _CARD_STALE_WAITS or observation.get("retire_held_told") == card):
        return
    requester = _retire_result_requester(duty, identity)
    # Ask the card again: a new handoff may have rebound the duty since the reason was written.
    if requester is None or _handoff_retire_deferral(duty) not in _CARD_STALE_WAITS:
        return
    try:
        if _retain_retire_result(requester, duty, identity.get("name"), outcome="held"):
            store.update(duty_id, expected_phases={"waiting"},
                         observation={**observation, "retire_held_told": card})
    except (OSError, ValueError, KeyError, TypeError):
        pass  # The duty keeps the reason; a later pass tries again.


def _finish_retire_cleanup(store, duty, ident, foreground):
    """Resume only shell-return/close work; never send an exit key from here."""
    pane = ident.get("pane", "")
    server = (duty.get("intent") or {}).get("identity", {}).get("server") or "default"
    global _HERDR_SESSION
    old_server = _HERDR_SESSION
    _HERDR_SESSION = None if server == "default" else server
    try:
        info = _retire_pane_info(pane)
        still_exact = (
            isinstance(info, dict)
            and info.get("pane_id") == pane
            and info.get("shell_pid") == foreground.get("shell_pid")
            and info.get("foreground_process_group_id") == foreground.get("shell_pid")
            and _proc_start_ticks(foreground.get("shell_pid")) == foreground.get("shell_start")
        )
        if not still_exact or not _retire_shell_returned(info, foreground):
            if _retire_subject_state(duty) == "gone":
                return 0 if _complete_gone_retire(store, duty) else 1
            current = store.get(duty["id"]) or duty
            observation = {**(current.get("observation") or {}),
                           "phase": "shell-returned", "reason": "shell-return-unverified"}
            store.update(duty["id"], state="cleanup-pending", observation=observation,
                         cleanup="pending", skip_unchanged=True)
            return 1
        plan = _tidy_plan(pane, duty)  # read before the last shell check, never between it and the close
        final_info = _retire_pane_info(pane)
        if (not final_info or final_info.get("shell_pid") != foreground.get("shell_pid")
                or _proc_start_ticks(foreground.get("shell_pid")) != foreground.get("shell_start")
                or not _retire_shell_returned(final_info, foreground)):
            if _retire_subject_state(duty) == "gone":
                return 0 if _complete_gone_retire(store, duty) else 1
            return 1
        handover = _retire_handover(duty)
        if not _close_pane(pane):
            current = store.get(duty["id"]) or duty
            store.update(duty["id"], state="cleanup-pending",
                         observation={**(current.get("observation") or {}),
                                      "phase": "shell-returned", "reason": "pane-close-failed"},
                         cleanup="pending")
            return 1
        current = store.get(duty["id"]) or duty
        already_complete = (current.get("state") == "complete"
                            and current.get("result") == "normal-exit")
        store.update(duty["id"], state="complete", result="normal-exit",
                     delivery="completed", cleanup="complete",
                     observation={"phase": "complete", "reason": "normal-exit"})
        _mark_completed_retire_followup(
            store, store.get(duty["id"]) or duty, {**ident, "server": server},
            "completed-retire", handover)
        if already_complete:
            # The same completion processed again (a second observer pass)
            # must not announce twice; the first pass already recorded it.
            pass
        elif (requester := _retire_result_requester(current, ident)) is not None:
            # The result must reach the resting requester's input, not only
            # the ledger: retain it on the normal message obligation (which
            # records what it actually sends when it delivers).
            try:
                _retain_retire_result(requester, current, ident["name"], handover)
            except (OSError, ValueError, KeyError, TypeError):
                pass  # The completed duty itself remains the record.
        else:
            _record(to_harness=ident["harness"], to_name=ident["name"], kind="notice",
                    to_session_id=ident["session_id"], to_pane=pane,
                    summary_text=f"[retire] {ident['name']} normal-exit",
                    receipt="normal-exit", status="sent")
        print(f"retired=true reason=normal-exit agent={ident['harness']} "
              f"name={ident['name']} pane={pane}"
              + (f" handover={handover}" if handover else ""))
        _tidy_closed(plan)
        return 0
    finally:
        _HERDR_SESSION = old_server


def _resume_retire_obligation(duty, store, *, read_context=None,
                              persist_followup=False, runner_lock_held=False):
    global _HERDR_SESSION
    intent = duty.get("intent") or {}
    ident = dict((duty.get("intent") or {}).get("identity") or {})
    target = intent.get("target") or ""
    observation = duty.get("observation") or {}
    phase = observation.get("phase", "waiting")
    if duty.get("state") == "complete":
        if duty.get("result") not in {"normal-exit", "target-already-gone"}:
            return
        followup_key = (str(store.root.resolve(strict=False)), duty.get("id", ""))
        if observation.get("terminal_followup") == "complete":
            # Older versions could finish a blank-pane requester's terminal
            # follow-up without reaching its successor mark. Re-read that same
            # retained duty so an installed runner can repair the missed ledger
            # row; an absent, changed, or ambiguous mark still grants nothing.
            try:
                handover = _retire_handover(duty, wait=0)
            except Exception:
                return
            if handover in (None, "", "none", "error") or (
                    isinstance(handover, str) and handover.startswith("skipped:")):
                _RETIRE_FOLLOWUP_COMPLETE.add(followup_key)
                return
            if not _retire_followup_ready(duty, ident, "completed-retire", handover):
                return
            latest = store.get(duty["id"]) or duty
            latest_observation = dict(latest.get("observation") or {})
            if latest_observation.get("terminal_followup_result") != str(handover):
                latest_observation.update(terminal_followup="complete",
                                          terminal_followup_result=str(handover))
                try:
                    store.update(duty["id"], observation=latest_observation)
                except (OSError, ValueError, RuntimeError):
                    return
            _RETIRE_FOLLOWUP_COMPLETE.add(followup_key)
            return
        try:
            handover = _retire_handover(duty, wait=0)
            if not _retire_followup_ready(
                    duty, ident, "completed-retire", handover):
                return
            if persist_followup:
                current = store.get(duty["id"]) or duty
                current_observation = dict(current.get("observation") or {})
                if current_observation.get("terminal_followup") != "complete":
                    current_observation.update(
                        terminal_followup="complete",
                        terminal_followup_result=str(handover or "none"))
                    store.update(duty["id"], observation=current_observation)
            _RETIRE_FOLLOWUP_COMPLETE.add(followup_key)
            if len(_RETIRE_FOLLOWUP_COMPLETE) > 4096:
                _RETIRE_FOLLOWUP_COMPLETE.clear()
        except Exception:
            # The active duty is revisited on the next runner pass. Keeping
            # that lineage is the retry; a fingerprint scan of other inputs
            # would add a second owner for the same decision.
            return
        return
    if duty.get("state") == "cancelled":
        return
    if phase == "waiting" and _retire_booked_foreground(duty) is None:
        duty = _reread_unbound_retire(store, duty)
        if duty.get("state") == "cancelled":
            return
        ident = dict(duty["intent"]["identity"])
    if phase == "shell-returned":
        foreground = observation.get("foreground") or {}
        if foreground:
            _finish_retire_cleanup(store, duty, ident, foreground)
        return
    if phase == "exit-requested":
        foreground = observation.get("foreground") or {}
        server = ident.get("server") or "default"
        old_server = _HERDR_SESSION
        _HERDR_SESSION = None if server == "default" else server
        try:
            info = _retire_pane_info(ident.get("pane", ""))
            settle_by = time.monotonic() + 1.0
            while time.monotonic() < settle_by:
                # Between the exited foreground and the shell retaking its terminal
                # the pane reads empty for a moment; a requested exit is read again
                # before it is called gone (a gone path does not close the pane).
                if info is not None or _retire_subject_state(duty) != "gone":
                    break
                time.sleep(0.2)
                info = _retire_pane_info(ident.get("pane", ""))
            if info is not None and foreground and _retire_shell_returned(info, foreground):
                claimed = store.claim_phase(
                    duty["id"], {"exit-requested"}, "shell-returned",
                    state="cleanup-pending", extra={"foreground": foreground})
                if claimed:
                    _finish_retire_cleanup(store, claimed, ident, foreground)
            elif _retire_subject_state(duty) == "gone":
                _complete_gone_retire(store, duty)
            elif (ident.get("harness") == "claude" and foreground
                    and _retire_foreground(ident["pane"], "claude") == foreground
                    and _retire_background_dialog_lines(_read_screen(ident["pane"])) is not None):
                requester = intent.get("requester") or {}

                def finish(reason, retired=False, **kwargs):
                    return _finish_retire(store, duty, target, ident, reason,
                                          retired=retired, **kwargs)

                # Finish the exit already sent, on its booked pane/lifetime.
                # A late dialog needs its answer, never another /exit.
                _retire_claude_background_confirm(
                    ident["pane"], ident["pane"], "claude", ident, foreground, finish,
                    requester.get("session_id"), requester.get("harness"), duty=duty, store=store)
            else:
                store.update(duty["id"], state="pending",
                             expected_phases={"exit-requested"}, skip_unchanged=True,
                             observation={**observation, "reason": "exit-result-unobserved"})
        finally:
            _HERDR_SESSION = old_server
        return
    server = ident.get("server") or "default"
    old_server = _HERDR_SESSION
    _HERDR_SESSION = None if server == "default" else server
    try:
        _retire_cutover(duty)
        if read_context is not None:
            # The cutover may have just moved this seat's work: read that, not the pass's lineage.
            read_context.invalidate_lineage_graph()
        subject = _retire_subject_state(duty)
        if subject == "gone":
            _complete_gone_retire(store, duty)
            return
        if subject == "unknown":
            store.update(duty["id"], state="unknown", expected_phases={"waiting"},
                         observation={"phase": "waiting", "reason": "foreground-unverified"},
                         skip_unchanged=True)
            return
        state, observed, _code, reason = _retire_target(target)
        if (reason or observed.get("harness") != ident.get("harness")
                or (ident.get("session_id") != "-"
                    and observed.get("session_id") != ident.get("session_id"))
                or observed.get("pane") != ident.get("pane")):
            store.update(duty["id"], state="unknown",
                         expected_phases={"waiting"}, skip_unchanged=True,
                         observation={"phase": "waiting", "reason": reason or "target-identity-changed"})
            return
        # The same booked pane and seat, and the same work that may stay, as the command reads (see cmd_retire).
        moves = _window_moves(ident["harness"], observed["session_id"])
        readiness = _pane_readiness(ident["pane"], state,
                                    expected_harness=ident["harness"],
                                    expected_sid=observed["session_id"],
                                    purpose="retire",
                                    read_context=read_context,
                                    unselected_seat=_retire_booked_foreground(duty),
                                    stays=[] if moves else None)
        if readiness.state != "ready":
            store.update(duty["id"], state="unknown" if readiness.state == "unknown" else "pending",
                         expected_phases={"waiting"}, skip_unchanged=True,
                         observation={"phase": "waiting", "reason": readiness.reason,
                                      "state": readiness.state})
            return
        cmd_retire(argparse.Namespace(target=target, _resume_request_id=duty["id"],
                                     _runner_lock_held=runner_lock_held))
        _report_held_retire(store, duty["id"], ident)
    finally:
        _HERDR_SESSION = old_server


# The wait only a new handoff from the retiring session can end: the person typed in a same-seat
# handoff's old window after its card, and no later look takes that back.
_CARD_STALE_WAITS = ("handoff-context-new-input",)

# What releases a pending retire, by the family of its reason (`retire.wait.*`).
_RETIRE_WAITS = {
    "draft": "draft", "draft-unknown": "draft-unknown",
    "form-open": "form", "native-trust-wait": "form",
    "foreground-unverified": "foreground", "pane-identity-unverified": "foreground",
    "foreground-unread": "unread",
    "foreground-changed": "changed", "target-changed": "changed", "shell-changed": "changed",
    "screen-unavailable": "screen", "shell-screen-large": "screen", "shell-editor-open": "screen",
    "shell-no-answer": "screen", "shell-host-outdated": "screen",
    "retire-already-pending": "exit", "retire-duty-already-claimed": "exit",
    "exit-send-unknown": "exit", "exit-send-failed": "exit", "exit-result-unobserved": "exit",
    "shell-return-unverified": "exit", "agent-still-running": "exit", "pane-close-failed": "exit",
    "registered-bindings-unavailable": "bindings-unknown",
    "registered-process-live": "process-live", "registered-process-unknown": "process-unknown",
    "registered-route-open": "route-open", "registered-route-unknown": "route-unknown",
    "registered-delivery-unread": "delivery-unread", "registered-delivery-unknown": "delivery-unknown",
    **{reason: "card" for reason in _CARD_STALE_WAITS},
}


def _retire_text(key, fallback, **fields):
    """A catalog line in the declared language; a missing catalog keeps ``fallback``."""
    try:
        catalog = str(Path(__file__).resolve().parent.parent / "tools" / "i18n")
        if catalog not in sys.path:
            sys.path.insert(0, catalog)
        import ui_text
        line = ui_text.translator()(key, **fields)
    except Exception:  # noqa: BLE001 - a missing catalog keeps the line itself
        line = fallback.format(**fields)
    return " ".join(line.split())


def _retire_wait_detail(reason):
    """One line saying what releases a pending retire; it names no new command or step."""
    key = _RETIRE_WAITS.get(reason)
    if key is None:
        key = ("background" if reason.startswith("retire-declined-background-work")
               else "turn-unknown" if reason.startswith(("agent-unknown", "native-turn-unknown",
                                                         "native-turn-unclassified"))
               else "turn" if reason.startswith(("agent-", "native-turn"))
               else "tmux" if reason.startswith("pane-") and reason.endswith("-wait")
               else "work" if reason.startswith(("bound-registered-work", "registered-"))
               else "other")
    return _retire_text("retire.wait." + key, "waiting on {reason}", reason=reason)


def _finish_retire(store, duty, target, ident, reason, retired=False, handover=None,
                   detail=None, pending=False, *, duty_id=None, blockers=()):
    """Record the same retire result from the command or its retained continuation."""
    duty_id = duty["id"] if duty else duty_id
    pending = pending and reason != _HEIR_ENDED
    tail = f" handover={handover}" if handover else ""
    summary = f"[retire] {target} {reason}{tail}"
    receipt = reason
    if detail:
        summary += f" {detail}"
        receipt += f" {detail}"
        print(detail, file=sys.stderr)
    for attempt_id, route_id, work_reason in blockers:
        print(f"attempt={attempt_id} route={route_id or '-'} reason={work_reason}", file=sys.stderr)
    if duty:
        current = store.get(duty["id"]) or duty
        observation = dict(current.get("observation") or {})
        if retired:
            store.update(duty["id"], state="complete", result="normal-exit",
                         delivery="completed", cleanup="complete",
                         observation={"phase": "complete", "reason": reason})
        elif reason == "self-target":
            store.update(duty["id"], state="cancelled", cleanup="complete",
                         observation={"phase": "cancelled", "reason": reason})
        elif reason == _HEIR_ENDED:
            _end_heirless_retire(store, duty)
        elif reason == "pane-close-failed" and observation.get("foreground"):
            store.update(duty["id"], state="cleanup-pending",
                         observation={**observation, "phase": "shell-returned",
                                      "reason": reason}, cleanup="pending")
        elif pending:
            store.update(duty["id"], state="unknown" if reason.endswith("unknown") else "pending",
                         expected_phases={observation.get("phase", "waiting")},
                         observation={**observation, "reason": reason}, skip_unchanged=True)
    if retired and duty:
        _mark_completed_retire_followup(
            store, store.get(duty["id"]) or duty,
            {"server": _HERDR_SESSION or "default", "pane": ident.get("pane"),
             "harness": ident.get("harness"), "session_id": ident.get("session_id"),
             "foreground": duty.get("intent", {}).get("identity", {}).get("foreground")},
            "completed-retire", handover)
    _record(to_harness=ident["harness"], to_name=ident["name"], kind="notice",
            to_session_id=ident["session_id"], to_pane=ident["pane"],
            summary_text=summary, receipt=receipt,
            status="sent" if retired else "unknown" if pending else "failed")
    work_reasons = {work_reason for _, _, work_reason in blockers}
    wait_reason = next(iter(work_reasons)) if len(work_reasons) == 1 else reason
    if reason == "foreground-unverified" and duty and _retire_booked_foreground(duty) is None:
        wait_reason = "foreground-unread"  # the runner reads that window again on every pass
    print(f"retired={str(retired).lower()} reason={reason} agent={ident['harness']} "
          f"name={ident['name']} pane={ident['pane']}{tail}"
          + (f" pending=true request_id={duty_id}" if pending and duty_id else "")
          + (f" detail={_retire_wait_detail(wait_reason)}" if pending and not retired else ""))
    return 0 if retired or pending else 1


def cmd_retire(args):
    target = args.target
    ident = {"harness": "-", "session_id": "-", "name": target, "pane": "-"}
    store = peer_obligations.ObligationStore()
    duty_id = getattr(args, "_resume_request_id", None)
    duty = store.get(duty_id) if duty_id else None

    def finish(reason, retired=False, handover=None, detail=None, pending=False, *, blockers=()):
        return _finish_retire(store, duty, target, ident, reason, retired, handover,
                              detail, pending, duty_id=duty_id, blockers=blockers)

    if _herdr_missing():
        # Without Herdr a tmux pane (or the name `start` gave its runtime) is the target.
        target = _tmux_named_pane(target)
        if not terminal_surface.is_tmux_pane(target):
            return finish("herdr-not-found")
        if _surface_missing(target):
            return finish("tmux-not-found")
    state, ident, _, reason = _retire_target(target)
    if not isinstance(ident.get("pane"), str) or ident["pane"] in {"", "-"}:
        # The pane may be gone while the accepted request still proves the
        # lifetime and its successor. Never borrow another requester's duty.
        own_sid, own_harness = _current_session_identity()
        own_pane = _caller_pane()
        current_requester = {"session_id": own_sid, "harness": own_harness,
                             "pane": own_pane, "server": _HERDR_SESSION or "default"}
        matches = [row for row in store.list(states=peer_obligations._PENDING_STATES | {"complete", "cancelled"},
                                             kinds={"retire"})
                   if row["intent"].get("target") == target
                   and (row.get("state") != "cancelled" or row.get("result") == "target-closed-unproven")
                   and (_retire_requester_matches(row, current_requester)
                        or _unbound_retire_requester_matches(row, current_requester))]
        if own_sid and own_pane:
            active = [row for row in matches if row.get("state") in peer_obligations._PENDING_STATES]
            if active:
                matches = active  # Settled history is not another current request.
            else:
                previous = {(row.get("intent") or {}).get("retry_of") for row in matches
                            if isinstance((row.get("intent") or {}).get("retry_of"), str)}
                current = [row for row in matches if row["id"] not in previous]
                if current:
                    matches = current  # Existing retry edges, not timestamps, name the terminal tip.
                if len(matches) > 1 and all(row.get("state") == "cancelled"
                        and row.get("result") == "target-closed-unproven" for row in matches):
                    print("retired=false reason=target-closed-unproven")
                    return 0  # All owned requests settled; no lifetime or handover is selected.
        if own_sid and own_pane and len(matches) == 1:
            saved = matches[0]
            if saved.get("state") == "complete" and saved.get("result") in {"normal-exit", "target-already-gone"}:
                handover = _retire_handover(saved)
                print("retired=true reason=already-complete"
                      + (f" handover={handover}" if handover else ""))
                return 0
            if _retire_subject_state(saved) == "gone" and _complete_gone_retire(store, saved):
                return 0
            settled = _reread_unbound_retire(store, saved, current_requester)
            if settled.get("state") == "cancelled" and settled.get("result") == "target-closed-unproven":
                return 0
        return finish(reason or "pane-unverified")
    pane, harness = ident["pane"], ident["harness"]
    if duty is not None:
        requester = (duty.get("intent") or {}).get("requester") or {}
        own_sid, own_harness = requester.get("session_id"), requester.get("harness")
        own_pane = requester.get("pane")
        own_server = requester.get("server", (duty.get("intent") or {}).get(
            "identity", {}).get("server", "default"))
    else:
        own_sid, own_harness = _current_session_identity()
        own_pane, own_server = _caller_pane(), _HERDR_SESSION or "default"
    if ((own_pane and pane == own_pane and own_server == (_HERDR_SESSION or "default"))
            or (own_sid and ident["session_id"] == own_sid and harness == own_harness)):
        return finish("self-target")
    if harness not in _RETIRE_ACTIONS:
        return finish("normal-exit-unverified")
    if duty is None:
        if getattr(args, "_resume_request_id", None):
            return finish("retire-obligation-missing", pending=True)
        exact = _read_window_identity(ident)
        with _retire_source_lock(exact):
            store, duty = _retire_request(target, exact)
        duty_id = duty["id"]
    else:
        duty_id = duty["id"]
    if duty.get("state") == "complete":
        _resume_retire_obligation(duty, store)
        print(f"retired=true reason=already-complete agent={harness} "
              f"name={ident['name']} pane={pane}")
        return 0
    if duty.get("state") == "cancelled":
        return finish("retire-cancelled")
    phase = (duty.get("observation") or {}).get("phase", "waiting")
    if phase != "waiting":
        return finish("retire-already-pending", pending=True)
    _retire_cutover(duty)
    subject = _retire_subject_state(duty)
    if subject == "gone":
        if _complete_gone_retire(store, duty):
            return 0
        return finish("retire-already-pending", pending=True)
    if subject == "unknown":
        return finish("foreground-unverified", pending=True)
    booked = (duty.get("intent") or {}).get("identity") or {}
    if (booked.get("pane") != pane or booked.get("harness") != harness
            or (booked.get("session_id") != "-"
                and booked.get("session_id") != ident["session_id"])):
        return finish("target-changed", pending=True)
    booked_foreground = _retire_booked_foreground(duty)
    retire_state, state_source = _retire_turn(state, ident, booked_foreground)
    if reason or retire_state not in {"idle", "done"}:
        return finish(reason or f"agent-{retire_state}-{state_source}", pending=True)
    # From here the booked pane and its booked attachment are read as themselves: a
    # target's name finds no shell seat, and the framed pane would read as an empty box.
    stays = [] if _window_moves(harness, ident["session_id"]) else None

    def retire_readiness():
        return _pane_readiness(pane, state, expected_harness=harness, expected_pane=pane,
                               expected_sid=ident["session_id"], purpose="retire",
                               unselected_seat=booked_foreground, stays=stays)

    readiness = retire_readiness()
    if readiness.state != "ready":
        return finish(readiness.reason, pending=True, blockers=readiness.blockers)
    if wait := _handoff_retire_deferral(duty):
        return finish(wait, pending=True)
    identity = _retire_foreground(pane, harness)
    if identity is None:
        return finish("foreground-unverified", pending=True)
    if not _same_window(identity, booked_foreground):
        return finish("foreground-changed", pending=True)
    seat = _retire_seat(identity)
    seen = {}  # the seat's screen epoch: the last look before the first key compares it
    screen_reason = _retire_screen_reason(pane, harness, seat, seen)
    if screen_reason:
        return finish(screen_reason, pending=True)
    # A tmux pane in a mode, with input off or synchronized takes no keys: nothing is
    # sent, so the duty stays waiting and a later retire or its runner tries again.
    refusal = _tmux_input_refusal(pane)
    if refusal:
        return finish(refusal + "-wait", pending=True)
    claimed = store.claim_phase(
        duty_id, {"waiting"}, "exit-requested", state="pending",
        extra={"foreground": identity, "reason": "normal-exit-requested"})
    if claimed is None:
        return finish("retire-duty-already-claimed", pending=True)
    duty = claimed
    sent = 0
    try:
        readiness = retire_readiness()
        if readiness.state != "ready":
            _retire_send_stopped(store, duty_id, readiness.reason, sent)
            return finish(readiness.reason, pending=True, blockers=readiness.blockers)
        stop = _retire_input_arrived(pane, harness, ident, identity, booked_foreground, seen.get("epoch"))
        if stop:
            return finish(_retire_send_stopped(store, duty_id, stop, sent), pending=True)
        # A job bound after the pre-loop observation must still hold the retire.
        readiness = retire_readiness()
        if readiness.state != "ready":
            return finish(_retire_send_stopped(store, duty_id, readiness.reason, sent),
                          pending=True, blockers=readiness.blockers)
        if wait := _handoff_retire_deferral(duty):
            return finish(_retire_send_stopped(store, duty_id, wait, sent), pending=True)
        for work in stays or ():  # the runner tells the session of its end from now on
            if (work.told and not peer_obligations.retain_registered_completion(
                    _watch_selected_jobs_path(), work.answers, ident["session_id"])
                    and (work.process != "quiescent" or work.delivery)):
                return finish(_retire_send_stopped(store, duty_id, "registered-delivery-unknown", sent), pending=True)
        sent, stop, unknown = _send_retire_keys(store, duty, pane, harness, identity, seat, seen.get("epoch"))
        if stop == "retire-duty-changed":
            return finish(stop, pending=True)
        if stop:
            return finish(_retire_send_stopped(store, duty_id, stop, sent, unknown=unknown), pending=True)
    except (OSError, subprocess.SubprocessError):
        _retire_send_stopped(store, duty_id, "exit-send-unknown", sent, unknown=True)
        return finish("exit-send-unknown", pending=True)
    wait_seconds = _OPENCODE_RETIRE_SECONDS if harness == "opencode" else _RETIRE_SECONDS
    if identity.get("attachment"):
        # The shell's PTY owner returns to the pane shell only after its display
        # settles (pty_owner.py gives the display host 2 s after the native exit).
        wait_seconds += _SHELL_RETIRE_GRACE_SECONDS
    deadline = time.monotonic() + wait_seconds
    event_transport = None

    def settle_shell_returned(info):
        nonlocal duty
        if info is None or not _retire_shell_returned(info, identity):
            return None
        transitioned = store.claim_phase(
            duty_id, {"exit-requested"}, "shell-returned", state="cleanup-pending",
            extra={"foreground": identity, "reason": "shell-returned"})
        if transitioned is None:
            current = store.get(duty_id) or {}
            if current.get("state") == "complete" and current.get("result") == "normal-exit":
                # The retained runner finished this same requested exit first.
                print(f"retired=true reason=normal-exit agent={harness} "
                      f"name={ident['name']} pane={pane}")
                return 0
            return finish("shell-return-unverified", pending=True)
        duty = transitioned
        cleanup_rc = _finish_retire_cleanup(store, duty, ident, identity)
        if cleanup_rc:
            current = store.get(duty_id) or duty
            cleanup_reason = (current.get("observation") or {}).get("reason", "cleanup-pending")
            return finish(cleanup_reason, pending=True)
        return 0

    try:
        socket_path = (None if terminal_surface.is_tmux_pane(pane) else
                       herdr_observation.socket_path_for_endpoint(_HERDR_SESSION or "default"))
        if socket_path:
            event_transport = herdr_observation.ObservationTransport(
                _HERDR_SESSION or "default", socket_path,
                timeout=min(0.15, _HERDR_GET_TIMEOUT_SECONDS))
        initial = event_transport.observe() if event_transport is not None else None
        if initial is not None:
            while time.monotonic() < deadline:
                remaining = deadline - time.monotonic()
                event = event_transport.wait_for_event(
                    pane, remaining,
                    event_types={"pane.closed", "pane.exited", "pane.updated",
                                 "pane.agent_detected", "pane.agent_status_changed",
                                 "pane_closed", "pane_exited", "pane_updated",
                                 "pane_agent_detected", "pane_agent_status_changed"},
                )
                if event is None:
                    if not event_transport._state.complete:
                        event_transport.observe()
                    break
                envelope_data = event.get("data") or {}
                event_name = event.get("event") or envelope_data.get("type")
                if event_name in {"pane.closed", "pane.exited", "pane_closed", "pane_exited"}:
                    current = event_transport.resnapshot()
                    if (current is None or not current.complete
                            or any(row.get("pane_id") == pane for row in current.panes)):
                        continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                info = _retire_pane_info(pane, timeout=max(0.1, min(2.0, remaining)))
                settled = settle_shell_returned(info)
                if settled is not None:
                    return settled
        else:
            # Keep the existing event-driven agent wait as the bounded
            # fallback; its status is only a wake signal, never shell-return
            # proof. One final pane/kernel observation decides the result.
            # For OpenCode, the exact native idle state that authorized this
            # exit can satisfy `idle` before the foreground process has left.
            # Wait for terminal `done`; the exact PID/birth check below still
            # decides whether the normal exit completed.
            wait_states = ["done"] if harness == "opencode" else ["idle", "done"]
            _run_herdr_wait(target, wait_states, int(wait_seconds * 1000))
    finally:
        if event_transport is not None:
            event_transport.close()

    final_info = _retire_pane_info(pane, timeout=2.0)
    settled = settle_shell_returned(final_info)
    if settled is not None:
        return settled
    while time.monotonic() < deadline:
        # tmux sends no exit event and the agent wait can return as soon as the
        # runtime leaves; the shell's return is read again until the same deadline.
        time.sleep(min(0.2, max(0.0, deadline - time.monotonic())))
        final_info = _retire_pane_info(pane, timeout=2.0)
        settled = settle_shell_returned(final_info)
        if settled is not None:
            return settled
    if _retire_subject_state(duty) == "gone" and _complete_gone_retire(store, duty):
        return 0
    if final_info is None:
        return finish("shell-return-unverified", pending=True)
    if harness == "claude":
        # The retained runner uses this same lock; only one observer answers
        # the exit dialog while the foreground command is still returning.
        # A runner already holding it must not contend with its own second fd.
        lock = (contextlib.nullcontext(True) if getattr(args, "_runner_lock_held", False)
                else peer_obligations.legacy_runner_lock(store))
        with lock as acquired:
            if acquired:
                # Its screen is read on the booked pane, as the runner reads it.
                return _retire_claude_background_confirm(
                    pane, pane, harness, ident, identity, finish,
                    own_sid, own_harness, duty=duty, store=store)
        return finish("retire-already-pending", pending=True)
    return finish("agent-still-running", pending=True)


def _send_retire_keys(store, duty, pane, harness, identity, seat, epoch):
    """Commit the exit under the source card writer's existing lock."""
    duty_id = duty["id"]
    sent = 0
    try:
        with _retire_source_lock(duty["intent"]["identity"], wait=0):
            # The phase claim predates this boundary. An acceptance can bind
            # that same request while the runner is still checking the pane.
            current = store.get(duty_id)
            if (not current or current.get("state") not in peer_obligations._PENDING_STATES
                    or (current.get("observation") or {}).get("phase") != "exit-requested"):
                return sent, "retire-duty-changed", False
            if wait := _handoff_retire_deferral(current):
                return sent, wait, False
            for index, (operation, value) in enumerate(_RETIRE_ACTIONS[harness]):
                if index and _retire_foreground(pane, harness) != identity:
                    return sent, "foreground-changed", False
                if index == 0 and seat is not None:
                    # This host advertised deadline enforcement during the input
                    # check. Its explicit pre-write refusal allows pane fallback.
                    via, stop = _retire_first_key_via_host(seat, duty_id, operation, value, epoch)
                    if via == "sent":
                        sent = 1
                        continue
                    if via == "stop":
                        return sent, stop, stop == "exit-send-unknown"
                if not _pane_send(pane, operation, value):
                    refusal = _tmux_input_refusal(pane) if index == 0 else None
                    if refusal:
                        return sent, refusal + "-wait", False
                    return sent, "exit-send-unknown", True
                sent = index + 1
    except BlockingIOError:
        return sent, "handoff-context-busy", False
    except (OSError, subprocess.SubprocessError):
        return sent, "exit-send-unknown", True
    return sent, "", False


def _retire_claude_background_confirm(target, pane, harness, ident, identity, finish,
                                      own_sid, own_harness, *, duty=None, store=None):
    """Finish one normal retire path through Claude's background-work confirm.

    The default picks 1 (exit and stop tasks): retire closes a handed-over
    session, and registered hearting work and compute-hosts runs live apart
    from the session, so only the session's own shell, reservations and
    monitors stop. 2 (move to background) is never used -- it forks the
    session itself into the background, where it keeps running and can
    collide with its successor. The stopped lines stay in the receipt. When
    the window is ambiguous the dialog is closed with a typed 3 (Stay) and
    the reason is returned; the pane is left usable, never stuck open. No
    keys go out unless the live selection UI is certain.

    A window that only goes on on another server keeps what runs in it: there
    the answer is 3, and the request ends with it.
    """
    lines = _read_screen(target)
    tasks = _retire_background_dialog_lines(lines)
    if tasks is None:
        return finish("agent-still-running" if lines else _shell_screen_reason(target) or "screen-unavailable",
                      pending=True)
    stopped = " stopped-background=" + json.dumps(tasks, ensure_ascii=False) if tasks else ""
    if _retire_foreground(pane, harness) != identity:
        return finish("foreground-changed", pending=True)
    def observed_dialog():
        current = _read_screen(target)
        if _retire_foreground(pane, harness) != identity:
            return None, "foreground-changed"
        current_tasks = _retire_background_dialog_lines(current)
        if current_tasks is not None:
            return current_tasks, None
        return None, _blocking_screen(harness, current) if current else _shell_screen_reason(target)

    current_tasks, screen_block = observed_dialog()
    if current_tasks is None:
        return finish(screen_block or "agent-still-running", pending=True)

    def stay():
        """Close the dialog with 3 (Stay); the reason why it could not, or ``""``."""
        try:
            _dialog_send(pane, "send-text", "3")
            tasks, block = observed_dialog()
            if tasks is None:
                return block or "agent-still-running"
            _dialog_send(pane, "send-keys", "enter")
        except (OSError, subprocess.SubprocessError):
            return "agent-still-running"
        return ""

    declined = "retire-declined-background-work" + (stopped or "")
    if duty and _window_moves(harness, ident.get("session_id")):
        if block := stay():
            return finish(block, pending=True)
        store.update(duty["id"], state="cancelled", cleanup="complete", expected_phases={"exit-requested"},
                     observation={"phase": "cancelled", "reason": declined})
        return finish(declined)
    try:
        lock = _retire_source_lock(duty["intent"]["identity"], wait=0) if duty else contextlib.nullcontext()
        with lock:
            if duty:
                current = store.get(duty["id"]) if store is not None else duty
                if not current or current.get("state") not in peer_obligations._PENDING_STATES:
                    return finish("retire-duty-changed", pending=True)
                if wait := _handoff_retire_deferral(current):
                    return finish(wait, pending=True)
            _dialog_send(pane, "send-text", "1")
            current_tasks, screen_block = observed_dialog()
            if current_tasks is None:
                return finish(screen_block or "agent-still-running", pending=True)
            _dialog_send(pane, "send-keys", "enter")
    except BlockingIOError:
        return finish("handoff-context-busy", pending=True)
    except (OSError, subprocess.SubprocessError):
        return finish("exit-send-failed", pending=True)
    deadline = time.monotonic() + _RETIRE_SECONDS
    while time.monotonic() < deadline:
        info = _retire_pane_info(pane, timeout=max(.1, deadline - time.monotonic()))
        if info is None:
            return finish("shell-return-unverified", pending=True)
        if _retire_shell_returned(info, identity):
            plan = _tidy_plan(pane, duty)  # read before the last shell check, never between it and the close
            if not _retire_shell_returned(_retire_pane_info(pane), identity):
                return finish("shell-changed", pending=True)
            handover = _retire_handover(duty) if duty is not None else _seat_handover(ident, own_sid, own_harness)
            if not _close_pane(pane):
                return finish("pane-close-failed", handover=handover, pending=True)
            done = finish("normal-exit", True, handover=handover,
                          detail=(f"background-stopped:{stopped.strip()}") if stopped else None)
            _tidy_closed(plan)
            return done
        time.sleep(min(.1, max(0, deadline - time.monotonic())))
    current_tasks, screen_block = observed_dialog()
    if current_tasks is None:
        return finish(screen_block or "agent-still-running", pending=True)
    return finish(stay() or declined, pending=True)
_WATCH_WAKE_FD = None


_CLOSED_PROCESS = {"session-ended", "steward-exited"}  # ends a watch can come back from (`_goes_on_reopened`)


def _watch_ending(paths, reason=None):
    """An end request (read first: its receipt precedes its removal) or a receipt, of
    ``reason`` when one is given."""
    pending = _read_json(paths.observation) or {}
    if pending.get("state") == "terminal_pending" and reason in (None, pending.get("reason")):
        return True
    return paths.receipt.exists() and reason in (None, (_read_json(paths.receipt) or {}).get("reason"))


def _watch_wakeup_signal(_signum, _frame):
    fd = _WATCH_WAKE_FD
    if fd is not None:
        with contextlib.suppress(OSError):
            os.write(fd, b"w")


def _kept_native_wait(paths):
    """The recorded native wait a terminal request must keep for its settlement, and the target's last seen status."""
    current = _read_json(paths.observation) or {}
    return {key: current[key] for key, kind in (("native_wait", dict), ("observed_status", str))
            if isinstance(current.get(key), kind)}


def _write_terminal_watch_receipt(watch_id, arm, reason, *, watcher=None):
    """Settle one exact watch after its observer has the watch lock."""
    paths = _watch_paths(watch_id)
    if paths.receipt.exists():
        with contextlib.suppress(OSError, ValueError):
            shared_readiness.clear_watch_transition(
                peer_obligations.ObligationStore().root, watch_id)
        return _read_json(paths.receipt)
    agent = dict((arm or {}).get("agent") or {})
    server = (arm or {}).get("server") or "default"
    successor = {}
    if reason in {"session-replaced", "session-ended", "pane-exited", "normal-exit", "completed-retire"}:
        import dispatch_seat_handover as handover

        if reason == "session-replaced":
            observation = _read_json(paths.observation) or {}
            native = observation.get("native_wait") or {}
            if native.get("successor_session_id"):
                successor = {key: native[key] for key in ("successor_session_id", "successor_harness")
                             if native.get(key)}
        if not successor:
            current = handover.resolve_recipient(
                "watch-target" if reason in {"session-replaced", "session-ended"} else "cross-harness-successor",
                harness=agent.get("harness"), session=agent.get("session_id"))
            if current.state == "confirmed":
                successor = {"successor_session_id": current.session_id, "successor_harness": current.harness}
                reason = "session-replaced"
    terminal_state = {
        "watch-deadline": "timeout", "wait-timeout": "timeout",
        "steward-exited": "steward-exited", "steward-replaced": "superseded",
        "session-ended": "session-ended", "session-replaced": "session-replaced",
        "herdr-unavailable": "herdr-unavailable", _TARGET_RELEASED: "released",
    }.get(reason, "pane-exited")
    seen = _kept_native_wait(paths)
    receipt = {
        "schema_version": _WATCH_SCHEMA, "watch_id": watch_id,
        "target": (arm or {}).get("target", "-"),
        "server": server,
        "steward": (arm or {}).get("steward") or {},
        "armed_ts": (arm or {}).get("armed_ts", ""), "done_ts": _utc_now(),
        "state": terminal_state, "agent": agent,
        "watcher": watcher or {"pid": os.getpid(), "pid_start": process_start_ticks(os.getpid()) or ""},
        "rearmed_from": (arm or {}).get("rearmed_from"),
        "refs": list((arm or {}).get("refs") or []),
        "observer_generation": (arm or {}).get("observer_generation", 1),
        "reason": reason, **successor,
        **({"observed_status": seen["observed_status"]} if "observed_status" in seen
           and (seen.get("native_wait") or {}).get("state") != "result" else {}),  # a result is a turn not told yet
    }
    _write_json_atomic(paths.receipt, receipt)
    with contextlib.suppress(OSError, ValueError):
        shared_readiness.clear_watch_transition(
            peer_obligations.ObligationStore().root, watch_id)
    # A dead observer leaves its native wait running; once the watch is settled
    # nothing tracks it. Stop only that exact recorded wait (pid + start ticks).
    wait_record = _kept_native_wait(paths).get("native_wait") or {}
    if wait_record.get("state") == "started":
        _stop_watch_wait(None, wait_record.get("pid"), wait_record.get("pid_start"))
    try:
        paths.observation.unlink()
    except FileNotFoundError:
        pass
    if reason == _TARGET_RELEASED:  # the steward's own act: its `unwatch` or panel already said so
        import dispatch_seat_handover as handover
        steward = receipt["steward"]
        # A watch inherited through the steward's own /clear is held by its confirmed successor, not
        # the ID that armed it: acknowledge as that holder when `_confirmed_watch_successor` (the same
        # judgment `_follow_successor` uses) uniquely resolves it, else as the arming steward as before.
        # `acknowledge_watch` still revalidates the recipient itself; insufficient evidence keeps the
        # not-recipient/unknown path and the notice below.
        holder = ((_confirmed_watch_successor(watch_id, arm, include_acked=True) or {}).get("holder") or {})
        ack_harness = holder.get("harness") or steward.get("harness")
        ack_sid = holder.get("sid") or steward.get("session_id")
        # Bounded like the release's own seat lock; not acknowledged in time, the notice goes out as before.
        if handover.acknowledge_watch(watch_id, ack_harness, ack_sid,
                                      "steward-release", wait=1.0) in ("created", "already"):
            return receipt
    with contextlib.suppress(Exception):  # the receipt stands whatever the return meets
        if _goes_on_reopened(watch_id, arm, receipt):
            return receipt
    _prepare_watch_notice(watch_id, arm, receipt)
    if receipt.get("successor_session_id"):
        with contextlib.suppress(Exception):  # the receipt stands whatever the follow meets
            _follow_successor(watch_id, arm, receipt, again=arm.get("again"))
    return receipt


_ARMING = []  # the seat claims this process's `watch` holds now: a follow set off there would wait on its own


def _live_keys(harness, lineage=None):
    """The rows the screen draws for ``harness``, read once (Fleet's `_projection_sessions`: Herdr's, or the
    registry's alone when Herdr does not answer), each with the IDs it joins and its lineage's end then (`row_keys`,
    on ``lineage``: the pass's one read)."""
    fleet = peer_message._fleet_steward()
    return fleet.row_keys(harness, fleet._projection_sessions(), lineage or fleet.Lineage()) if fleet else {}


def _follow_successor(watch_id, arm, receipt, again=None, told=None):
    """A watch ended by a confirmed successor goes on at the end of
    its lineage, armed for the living steward holding it now (after the steward's own /clear, its
    successor) with the same until, wake and seat, while that steward still names its new ID or an
    old one with no row of its own (Fleet's `own_row`); that entry moves to the new ID. Asked again
    under the grant lock: a release first refuses it, and the new watch ends released. A hook
    wake rides the courier, as a panel watch's does. A panel watch's second notice (`again`)
    takes the same way, its "successor" the target it watched, armed as its first notice ``told``
    it. 0 when a watch stands."""
    import dispatch_seat_handover as handover
    from peer_read_context import PeerReadContext
    agent, steward = arm.get("agent") or {}, arm.get("steward") or {}
    origin = (agent.get("harness"), agent.get("session_id"))
    named = (receipt.get("successor_harness") or origin[0], receipt["successor_session_id"])
    seat = arm.get("steward_seat")

    def current_target():
        context = PeerReadContext()
        with context.pinned_lineage():
            current = handover.resolve_recipient("watch-target", harness=origin[0], session=origin[1],
                                                 read_context=context)
            if current.state == "unreadable":
                return None
            source = origin
            if current.state == "no-handover" and named != origin:
                # A native in-place observation can name a same-harness
                # session without a booked succession row.
                if named[0] != origin[0]:
                    return None
                source = named
                current = handover.resolve_recipient("watch-target", harness=named[0], session=named[1],
                                                     read_context=context)
            if current.state == "unreadable":
                return None
            crossed = current.state == "confirmed" and handover.resolve_recipient(
                "cross-harness-successor", harness=source[0], session=source[1], read_context=context).state == "confirmed"
            return (current.harness, current.session_id), crossed

    target = current_target()
    if target is None:
        return
    successor_key, crossed = target
    harness, successor = successor_key
    holder = (_confirmed_watch_successor(watch_id, arm, include_acked=True) or {}).get("holder") or {
        "harness": steward.get("harness"), "sid": steward.get("session_id")}
    endpoints = {origin, named, successor_key}
    rows = functools.cache(lambda: _live_keys(harness))
    lineage = functools.cache(lambda sid: named[1] if (end := handover.chain_end(harness, sid)[0]) == sid == origin[1]
                              and named[1] in rows().get(sid, ((),))[0] else end)

    own_row = getattr(peer_message._fleet_steward(), "own_row", None) or (lambda *_: False)  # no Fleet: no row drawn

    def holds(*, recheck=True):  # the holder's marker keys or inherited role entries with their original times
        if recheck and current_target() != target:
            return []

        def mine(entry):
            key = (entry.get("harness"), entry.get("session_id"))
            return key in endpoints and (crossed or key == successor_key
                                        or not own_row(rows(), harness, lineage, key[1]))

        marker = _read_json(peer_message.steward_marker_path(holder["harness"], holder["sid"])) or {}
        evidence = {id(entry) for entry in peer_message.steward_evidence_targets(marker)}
        keys = [key for key, entry in (marker.get("targets") or {}).items() if id(entry) in evidence and mine(entry)]
        return keys or [entry for row in peer_message.open_roles_of(holder["harness"], holder["sid"])
                        if row.get("holder") == holder for entry in row.get("targets") or () if mine(entry)]
    root = _watch_root()
    wanted = (harness, successor, holder["harness"], holder["sid"], sorted(arm.get("until") or []))
    if (native_lifetime(holder["harness"], holder["sid"]) == "ended"
            or (seat and _seat_claim_path(root, arm.get("server") or "default", seat) in _ARMING) or any((
                (other.get("agent") or {}).get("harness"), (other.get("agent") or {}).get("session_id"),
                (other.get("steward") or {}).get("harness"), (other.get("steward") or {}).get("session_id"),
                sorted(other.get("until") or [])) == wanted and not _watch_ending(_watch_paths(other_id, root))
                for other_id, other in _watch_entries(root) if isinstance(other, dict))  # or watched so already
            or rows() is None or not holds(recheck=False)):  # the screen is read before the grant lock
        return
    wake = ("none", "auto") if arm.get("wake") == "hook" else (arm.get("wake") or "none", arm.get("wake_requested"))
    with open(os.devnull, "w") as quiet, contextlib.redirect_stdout(quiet), contextlib.redirect_stderr(quiet):
        return cmd_watch(SimpleNamespace(
            target=f"{harness}:{successor}", until=list(arm.get("until") or []), timeout=arm.get("timeout"),
            ref=list(arm.get("refs") or []), wake=wake[0], wake_requested=wake[1], rearmed_from=None, rearm_count=0,
            followed_from=watch_id, steward_identity=(holder["sid"], holder["harness"], steward.get("project")),
            steward_seat=seat, steward_server=arm.get("steward_server"), admit=holds, again=again, told=told))


def _arm_again(watch_id, arm, heir, seat):
    """``heir``'s own watch in place of this one: same target, baseline, until and deadline. Its id.

    Written from the arm itself, with no look at the target: one that cannot be read right now loses
    nothing, and a turn or a target that ended meanwhile is told to the heir by the ordinary checks
    against the baseline carried here. A wake belongs to the harness and process it was armed in, so
    the courier brings this one's. A rerun, or a heir that watches the target already, adds none."""
    root, server = _watch_root(), arm.get("server") or "default"
    agent, until, steward = arm.get("agent") or {}, list(arm.get("until") or []), arm.get("steward") or {}
    new_id = _new_watch_id(heir["sid"], arm.get("target"), arm.get("armed_ts"), watch_id)
    paths = _watch_paths(new_id, root)
    if paths.arm.exists():
        return new_id
    for other_id, other in _watch_entries(root):
        if (_watch_arm_matches(other, server, heir["sid"], until, agent)
                and not _watch_ending(_watch_paths(other_id, root))):
            return other_id
    quiet = arm.get("wake") == arm.get("wake_requested") == "none"
    kept = {key: value for key, value in arm.items()
            if key not in {"origin", "rearmed_from", "notice_transfer_ref", "notice_lines"}}
    _write_json_atomic(paths.arm, {
        **kept, "watch_id": new_id, "followed_from": watch_id, "steward_seat": seat,
        "steward": {**steward, "harness": heir["harness"], "session_id": heir["sid"]},
        "claim_key": _logical_watch_claim_key(heir["sid"], agent, until, server),
        "wake": "none", "wake_requested": "none" if quiet else "auto",
        "watcher": {}, "observer_generation": 1, "rearm_count": 0})
    _record(to_harness=agent.get("harness") or "unknown", to_name=arm.get("target"), kind="watch",
            ref=arm.get("refs") or (), receipt=new_id,
            from_identity=(heir["sid"], heir["harness"], steward.get("project")))
    return new_id


def _seat_of_now(harness, sid):
    """The seat of the window this session is open in, keyed as that window's own hooks key it; None: none is seen."""
    import peer_address
    import session_tidy as tidy
    from peer_steward_native import _own_window_value
    for row in peer_address.native_sessions():
        if (row["harness"], row["sid"]) == (harness, sid) and (pane := _own_window_value(peer_address, row, row["pid"])):
            seat = tidy._pane_seat_of(pane, endpoint=tidy._env_endpoint_scope(row.get("env") or {}))
            return {**seat.as_dict(), "harness": harness}
    return None


def _goes_on_reopened(watch_id, arm, receipt):
    """A watch that ended only because its target's or its steward's process did (a reboot, a move to another
    server, a closed window) goes on once both sessions are open again and its steward of now holds the target.

    A target last seen idle is watched from now and its watch's end is no news: True, for the caller to tell
    nothing. Any other keeps the turn it was armed at, and the end is told: its work was cut. The runner's next
    pass attaches the observer."""
    import dispatch_seat_handover as handover
    agent, steward = arm.get("agent") or {}, arm.get("steward") or {}
    target = (agent.get("harness"), agent.get("session_id"))
    if receipt.get("reason") not in _CLOSED_PROCESS:
        return False
    live = ((native_agent(*target) or {}).get("result") or {}).get("agent")
    holder = (_confirmed_watch_successor(watch_id, arm, include_acked=True) or {}).get("holder") or {
        "harness": steward.get("harness"), "sid": steward.get("session_id")}
    held_by = (holder["harness"], holder["sid"])
    if not live or native_lifetime(*held_by) != "live":
        return False
    held = [*peer_message.steward_evidence_targets(_read_json(peer_message.steward_marker_path(*held_by)) or {}),
            *(entry for row in peer_message.open_roles_of(*held_by) if row.get("holder") == holder
              for entry in row.get("targets") or ())]  # as `_follow_successor` reads what a holder names
    if target not in {(entry.get("harness"), entry.get("session_id")) for entry in held}:
        return False
    now = {**{key: live[key] for key in ("pid", "pid_start", "pid_namespace")}, "pane": live["pane_id"]}
    kept = {key: value for key, value in arm.items() if key not in {"foreground_identity", "pane_identity"}}
    quiet = receipt.get("observed_status") in {"idle", "done"} and live.get("turn_mark") is not None
    if quiet:
        kept.update(initial_turn=live["turn_mark"], initial_state=live.get("agent_status"))
    _arm_again(watch_id, {**kept, "target": ":".join(target), "agent": {**agent, **now}}, holder,
               arm.get("steward_seat") or _seat_of_now(*held_by))
    if quiet and handover.acknowledge_watch(watch_id, *held_by, "session-reopened", wait=1.0) in ("created", "already"):
        peer_message.settle_watch_transfers(watch_id, *held_by)
    peer_obligations.ensure_normal_runner(reconciliation_required=True)
    return quiet


def _cut_watches(harness, sid):
    """Each watch this session is one side of, as the target or as the steward of now, that only a closed process
    ended, no later one of the pair having ended otherwise: ``(target, steward, watch_id, arm, receipt)``."""
    import dispatch_seat_handover as handover
    graph = handover.lineage_graph()  # a steward's /clear hands its watches on
    entries = [(watch_id, arm) for watch_id, arm in _watch_entries(_watch_root()) if isinstance(arm, dict)]
    followed, pairs = {arm.get("followed_from") for _watch_id, arm in entries}, {}
    for watch_id, arm in entries:
        target, steward = (((arm.get(side) or {}).get("harness"), (arm.get(side) or {}).get("session_id"))
                           for side in ("agent", "steward"))
        end = (steward[0], handover._chain_end(graph, *steward)[0])
        if watch_id in followed or (harness, sid) not in (target, steward, end):
            continue
        if end != steward:  # its own seat says whose it is: an old ID may run on beside its successor
            holder = (_confirmed_watch_successor(watch_id, arm, include_acked=True) or {}).get("holder")
            steward = (holder["harness"], holder["sid"]) if holder else end
        if (harness, sid) in (target, steward):
            pairs.setdefault((target, steward), []).append((arm.get("armed_ts") or "", watch_id))
    for (target, steward), watches in pairs.items():
        for _armed, watch_id in sorted(watches, reverse=True):
            paths = _watch_paths(watch_id)
            receipt = _read_json(paths.receipt) or {}
            if receipt.get("reason") not in _CLOSED_PROCESS:
                break
            yield target, steward, watch_id, _read_json(paths.arm) or {}, receipt


def session_reopened(harness, sid):
    """This session is open again: each watch it is one side of goes on if a closed process ended it
    (`_cut_watches`). Called once an opening (`session_route_resume`)."""
    for _target, _steward, watch_id, arm, receipt in _cut_watches(harness, sid):
        with contextlib.suppress(Exception):  # one that cannot go on keeps none of the others
            _goes_on_reopened(watch_id, arm, receipt)


def hand_over_role(predecessor, successor, seat):
    """An accepted handoff carries the predecessor's supervision: its role, and its open watches
    whether or not it holds one.

    Each watch ends here only once the successor's own stands, so it is always on one side; a failure
    raises and the acceptance runs this again. A result the predecessor has not read yet goes to the
    successor too, once: its own copy is acknowledged unread."""
    import dispatch_seat_handover as handover
    old = (predecessor["harness"], predecessor["session_id"])
    heir = {"harness": successor["harness"], "sid": successor["session_id"]}
    peer_message.hand_over_steward(*old, heir["harness"], heir["sid"], seat=seat)
    for reference in handover.resolved_watch_references(*old, strict=True):
        watch_id, agent = reference["watch_id"], reference.get("agent") or {}
        paths = _watch_paths(watch_id)
        arm = _read_json(paths.arm)
        if not isinstance(arm, dict):
            continue  # under another state root, which this seat's close leaves alone too
        carried = None
        if ((agent.get("harness"), agent.get("session_id")) != (heir["harness"], heir["sid"])
                and not any(_watch_ending(paths, reason) for reason in (_TARGET_RELEASED, "steward-replaced"))):
            carried = _arm_again(watch_id, arm, heir, seat.as_dict())
        # Ended as this steward's own act: no notice wakes a session that is about to close.
        if not settle_steward_exited_watch(watch_id, reason=_TARGET_RELEASED):
            raise OSError("watch-not-settled")
        if (_read_json(paths.receipt) or {}).get("reason") != _TARGET_RELEASED and paths.receipt.exists():
            if handover.acknowledge_watch(watch_id, *old, "steward-release", wait=1.0) not in ("created", "already"):
                raise OSError("watch-not-acknowledged")
            peer_message.settle_watch_transfers(watch_id, *old)
        if carried:  # one not attached now is attached by the runner's next pass
            _spawn_watch_observer(carried, _read_json(_watch_paths(carried).arm))
    peer_message.release_closed_session(*old, reason="handed-over", settle_watch=functools.partial(
        settle_steward_exited_watch, reason=_TARGET_RELEASED))


def _named_among(others):
    """Which of ``others``, each ``(harness, session id)``, an entry or a watch's agent names now, or None: the one with
    its very ID, else one it is an earlier ID of, as the screen tells (`_aims_at`), the end of its lineage first."""
    import dispatch_seat_handover as handover
    graph, screens = handover.lineage_graph(), {}
    aims = {other: _aims_at(*other, screens, release=True, whole=False) for other in sorted(others)}

    def named(entry):
        own = entry.get("harness"), entry.get("session_id")
        if own in aims:
            return own
        found = [other for other, aimed in aims.items() if aimed(entry)]
        end = (own[0], handover._chain_end(graph, *own)[0]) if len(found) > 1 else None
        return end if end in found else found[0] if found else None
    return named


def supervision_of(steward, others):
    """What ``steward`` supervises of ``others``, each ``(harness, session id)`` and closed here, for the one server all
    of them went to (`supervision_arrives`); None when there is nothing.

    Its own entry as a steward goes too, each target under its ID of now and without its window here, and each
    watch that only the closed windows ended. What cannot be read, or has not ended yet, raises."""
    import dispatch_seat_handover as handover
    named, targets, watches, repository = _named_among(others), {}, [], None
    for role in handover.resolved_steward_relations(*steward, strict=True):
        origin = role.get("origin") or {}
        origin = _read_json(peer_message.steward_marker_path(origin.get("harness"), origin.get("sid"))) or {}
        repository = repository or origin.get("repository")
        for entry in role.get("targets") or ():
            who = named(entry)
            if who or peer_message._has_explicit_self_entry({"targets": {"-": entry}}):
                entry = {key: value for key, value in entry.items()
                         if key not in ("pane", "server", "namespace", "start_process")}
                if (entry.get("ts") or "") >= (targets.get(who, {}).get("ts") or ""):
                    targets[who] = {**entry, **(dict(zip(("harness", "session_id"), who)) if who else {})}
    for reference in handover.resolved_watch_references(*steward, strict=True):
        paths = _watch_paths(reference["watch_id"])
        if paths.arm.exists() and named(_watch_agent(reference)):
            settle_steward_exited_watch(reference["watch_id"])
            deadline = time.monotonic() + _RETIRE_SECONDS
            while time.monotonic() < deadline:
                if paths.receipt.exists():
                    break
                time.sleep(0.1)  # a live observer writes it
            else:
                raise OSError("watch-not-settled")
    here = {"watcher": {}, "steward_seat": None, "server": "default", "steward_server": "default"}  # each is this server's own
    for target, holder, _watch_id, arm, receipt in _cut_watches(*steward):
        who = named(_watch_agent(arm)) if holder == tuple(steward) else None
        if who:
            arm = {**arm, **here, "steward": {**arm["steward"], "session_id": steward[1]}}
            if who != target:  # it cleared, and no watch had followed yet: watched as it is found there, as a follow does
                arm.update(target=":".join(who), agent={**arm["agent"], "harness": who[0], "session_id": who[1]})
                receipt = {**receipt, "observed_status": "idle"}
            watches.append([arm, receipt])
    # The file of a role that was let go already is what a `supervision_left` that was cut off had still to remove.
    left = peer_message.steward_marker_path(*steward).exists() and not peer_message.open_roles_of(*steward)
    return {"steward": list(steward), "targets": list(targets.values()), "repository": repository,
            "watches": watches} if targets or watches or left else None


def supervision_arrives(role):
    """Take up here what `supervision_of` gave on the server its steward and targets came from. A watch lies here as
    it ended there, and goes on like any that a closed window ended, once both sessions are open. Asked again, it
    adds nothing."""
    steward = tuple(role["steward"])
    for arm, receipt in role["watches"]:
        if not re.fullmatch(r"\w+", arm["watch_id"]):  # it names files
            raise ValueError("watch")
        paths = _watch_paths(arm["watch_id"])
        if not paths.arm.exists():
            paths.arm.parent.mkdir(parents=True, exist_ok=True)
            _write_json_atomic(paths.receipt, receipt)  # an arm without one would be watched at once
            paths.ack.unlink(missing_ok=True)  # it went from here before (`supervision_left`)
            _write_json_atomic(paths.arm, arm)
    if role["targets"]:
        with peer_message._steward_grant_lock():
            peer_message._take_targets(*steward, role["targets"], repository=role["repository"])
    session_reopened(*steward)


def supervision_left(role):
    """The other server holds what `supervision_of` gave, so it ends here: the watches, of which only the
    acknowledgement stays, then these targets, and the role with its last one. In this order: while a watch is left
    here, the role still names whose it is, so that the same command run again finds it."""
    import dispatch_seat_handover as handover
    steward = tuple(role["steward"])
    for watch_id in (arm["watch_id"] for arm, _receipt in role["watches"]):
        chain = []  # with the ones it followed: without it, an older one would be the one to go on here
        while watch_id and (arm := _read_json(_watch_paths(watch_id).arm)):
            chain.append(watch_id)
            watch_id = arm.get("followed_from")
        for watch_id in reversed(chain):
            holder = (handover.resolve_watch(watch_id, include_acked=True) or {}).get("holder")
            if holder:
                holder = holder["harness"], holder["sid"]
                if handover.acknowledge_watch(watch_id, *holder, "steward-release", wait=1.0) not in ("created", "already"):
                    raise OSError("watch-not-acknowledged")
                peer_message.settle_watch_transfers(watch_id, *holder)
            paths = _watch_paths(watch_id)
            paths.arm.unlink()  # destructive-ok: reason=the server its two sessions went to holds it; boundary=<dispatch-state-root>/peer-watches/<watch_id>.json
            paths.receipt.unlink(missing_ok=True)  # destructive-ok: reason=as its arm just above; boundary=<dispatch-state-root>/peer-watches/<watch_id>.receipt.json
    gone = {(entry["harness"], entry["session_id"]) for entry in role["targets"] if entry["session_id"]}
    named, held = _named_among(gone), [entry for one in handover.resolved_steward_relations(*steward, strict=True)
                                       for entry in one.get("targets") or ()]
    if any(not named(entry) and not peer_message._has_explicit_self_entry({"targets": {"-": entry}}) for entry in held):
        for target in gone:
            released = release_steward_target(*steward, *target, whole=False)  # not a later ID's, which stays here
            if released["status"] == "failed":
                raise OSError(released["reason"])
    elif peer_message.steward_marker_path(*steward).exists() or held:
        with open(os.devnull, "w") as quiet, contextlib.redirect_stdout(quiet):
            if peer_message.cmd_release(argparse.Namespace(harness=steward[0], session_id=steward[1])):
                raise OSError("steward-not-released")


def _settle_terminal_watch_if_unobserved(watch_id, arm, root=None,
                                        reason_override=None):
    paths = _watch_paths(watch_id, root)
    if paths.receipt.exists():
        return True
    expected = dict((arm or {}).get("agent") or {})
    server = (arm or {}).get("server") or "default"
    reason = reason_override or _terminal_watch_request(paths, expected, server)
    if reason is None:
        return False
    fd = _open_lock(paths.lock)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            _wake_watch_observer(arm)
            return True
        if paths.receipt.exists():
            return True
        _write_terminal_watch_receipt(watch_id, arm, reason)
        return True
    finally:
        os.close(fd)


def _settle_ended_seatless_recipient(watch_id, arm, root=None, *, census=None,
                                      lock_held=False):
    """Settle a legacy seat-less arm only when native lifetime proves it ended."""
    paths = _watch_paths(watch_id, root)
    if paths.receipt.exists() or not isinstance(arm, dict) or arm.get("watch_id") != watch_id:
        return bool(paths.receipt.exists())
    seat = arm.get("steward_seat")
    steward = arm.get("steward") or {}
    harness, sid = steward.get("harness"), steward.get("session_id")
    if (("steward_seat" in arm and seat is not None)
            or not peer_message.usable_session_id(sid)):
        return False
    from peer_steward_native import native_lifetime
    if native_lifetime(harness, sid) != "ended":
        return False
    current = _read_json(paths.arm)
    current_steward = (current or {}).get("steward") or {}
    if (not isinstance(current, dict) or current.get("watch_id") != watch_id
            or current.get("steward_seat") is not None
            or current_steward.get("harness") != harness
            or current_steward.get("session_id") != sid):
        return False
    expected = dict(current.get("agent") or {})
    _publish_observation(paths, {
        "schema_version": _WATCH_SCHEMA, "watch_id": watch_id,
        **_kept_native_wait(paths), "state": "terminal_pending",
        "reason": "steward-exited", "server": current.get("server") or "default",
        "agent": {key: expected.get(key, "-") for key in ("harness", "session_id", "pane")},
    })
    if lock_held:
        _write_terminal_watch_receipt(watch_id, current, "steward-exited")
        return True
    return _settle_terminal_watch_if_unobserved(
        watch_id, current, root, reason_override="steward-exited")


def settle_steward_exited_watch(watch_id, *, reason="steward-exited", settle=True):
    """End one exact watch whose supervisor session is closed (idempotent).

    The same ``terminal_pending`` request a retire uses: a live observer is woken to
    settle it, otherwise the receipt is written here (not ``settle``: the request alone, made
    under a lock and settled after it). ``True`` once the watch has (or is being given) its
    receipt; ``False`` when the arm is not readable."""
    paths = _watch_paths(watch_id)
    if paths.receipt.exists():
        return True
    arm = _read_json(paths.arm)
    if not isinstance(arm, dict) or arm.get("watch_id") != watch_id:
        return False
    expected = dict(arm.get("agent") or {})
    _publish_observation(paths, {
        "schema_version": _WATCH_SCHEMA, "watch_id": watch_id,
        **_kept_native_wait(paths),
        "state": "terminal_pending", "reason": reason,
        "server": arm.get("server") or "default",
        "agent": {key: expected.get(key, "-") for key in ("harness", "session_id", "pane")},
    })
    return _settle_terminal_watch_if_unobserved(watch_id, arm, reason_override=reason) if settle else True


def _settle_closed_watch(watch_id, arm, root=None, *, evidence=None, lock_held=False):
    """End a watch whose supervisor closed or whose target was replaced, before it is
    re-armed. Never needs the herdr socket; unknown evidence leaves the watch alone."""
    if not isinstance(evidence, _WatchCloseEvidence):
        evidence = _WatchCloseEvidence(evidence)
    if _settle_ended_seatless_recipient(
            watch_id, arm, root, lock_held=lock_held):
        return True
    paths = _watch_paths(watch_id, root)
    if paths.receipt.exists():
        return True
    if not isinstance(arm, dict) or arm.get("watch_id") != watch_id:
        return False
    try:
        reason = _watch_close_reason(watch_id, arm, evidence)
    except Exception:
        reason = None
    if reason is None:
        return False
    current = _read_json(paths.arm)
    if (not isinstance(current, dict) or current.get("watch_id") != watch_id
            or current.get("agent") != arm.get("agent")
            or current.get("steward") != arm.get("steward")
            or (current.get("server") or "default") != (arm.get("server") or "default")):
        return False
    expected = dict(current.get("agent") or {})
    _publish_observation(paths, {
        "schema_version": _WATCH_SCHEMA, "watch_id": watch_id,
        **_kept_native_wait(paths),
        "state": "terminal_pending", "reason": reason,
        "server": current.get("server") or "default",
        "agent": {key: expected.get(key, "-") for key in ("harness", "session_id", "pane")},
    })
    if lock_held:
        _write_terminal_watch_receipt(watch_id, current, reason)
        return True
    return _settle_terminal_watch_if_unobserved(
        watch_id, current, root, reason_override=reason)


def _request_watch_terminal(identity, reason):
    """Ask matching observers to settle on their next bounded wake."""
    if not isinstance(identity, dict):
        return None
    server = identity.get("server") or "default"
    pane, harness, sid = identity.get("pane"), identity.get("harness"), identity.get("session_id")
    if not all(isinstance(value, str) and value and value != "-"
               for value in (pane, harness, sid)):
        return None
    root = _watch_root()
    count = 0
    for watch_id, arm in _watch_entries(root):
        if not isinstance(arm, dict) or _watch_paths(watch_id, root).receipt.exists():
            continue
        agent = arm.get("agent") or {}
        if ((arm.get("server") or "default") != server
                or any(agent.get(key) != value for key, value in (
                    ("pane", pane), ("harness", harness), ("session_id", sid)))):
            continue
        saved = arm.get("foreground_identity")
        foreground = identity.get("foreground")
        if (isinstance(saved, dict) and isinstance(foreground, dict)
                and (saved.get("pid"), saved.get("start")) !=
                    (foreground.get("pid"), foreground.get("start"))):
            continue
        paths = _watch_paths(watch_id, root)
        _publish_observation(paths, {
            "schema_version": _WATCH_SCHEMA, "watch_id": watch_id,
            **_kept_native_wait(paths),
            "state": "terminal_pending", "reason": reason, "server": server,
            "agent": {key: agent.get(key, "-") for key in ("harness", "session_id", "pane")},
            "observed_ts": _utc_now(),
        })
        _wake_watch_observer(arm)
        _settle_terminal_watch_if_unobserved(watch_id, arm, root)
        count += 1
    return count


def _run_herdr_get(target, *, server=None):
    if terminal_surface.is_tmux_pane(target):
        tmux = _tmux_surface(target)
        return tmux.agent(target) if tmux else None
    if server is None:
        argv = _herdr_argv("agent", "get", target)
        env = None
    else:
        selected = server or "default"
        argv = (["herdr"] + ([] if selected == "default"
                              else ["--session", selected])
                + ["agent", "get", target])
        env = _herdr_env_for_server(selected)
    try:
        proc = subprocess.run(
            argv, capture_output=True, text=True, env=env,
            timeout=_herdr_get_timeout(),   # a wedged socket is `herdr-unavailable`, not a hang (M3)
        )
    except (OSError, subprocess.SubprocessError):
        return None
    for stream in (proc.stdout, proc.stderr):
        try:
            payload = json.loads(stream)
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(payload, dict):
            if _interpret_payload(payload, target)[0] == "agent-not-found":
                slug = _slug_name_target(target)
                if slug:
                    return _run_herdr_get(slug, server=server)
            return _shell_seat_turn(payload, target) if server is None else payload
    return None


def _shell_seat_turn(payload, target):
    """Where Herdr cannot read a wrapped runtime's turn, the shell host's lifecycle
    state for that same seat stands in (as tmux does); a known state is kept."""
    agent = ((payload.get("result") or {}).get("agent")
             if isinstance(payload.get("result"), dict) else None)
    if not isinstance(agent, dict) or agent.get("agent_status") not in (None, "", "unknown"):
        return payload
    seat = _shell_seat(target, agent.get("agent"))
    if seat is None:
        return payload
    state = terminal_surface.shell_turn(seat)
    if state == "unknown":
        return payload
    return {**payload, "result": {**payload["result"], "agent": {**agent, "agent_status": state}}}


def _codex_queue_present():
    """The Codex steward's App Server queue socket exists (the carrier `wake=queue` names)."""
    try:
        from codex_queue_dispatch import queue_endpoint_present
        return queue_endpoint_present()
    except Exception:  # noqa: BLE001 - unknown is not a carrier
        return False


def _opencode_carrier_present():
    """This OpenCode session's plugin can wake it with its watch receipts: that plugin puts
    ``AGENT_STEWARD_WATCH_WAKE=opencode`` on its tool commands (beside the completion carrier
    value an older plugin sets too, which says nothing of a watch wake). Unset is no carrier:
    the watch prints the bounded wait, as before."""
    return os.environ.get("AGENT_STEWARD_WATCH_WAKE", "") == "opencode"


def _codex_turn_in_progress(thread_id):
    """The thread's latest native turn is running (App Server ``thread/turns/list``).

    Unknown (no socket, an RPC error) is not running: the courier keeps its
    existing path.
    """
    try:
        from codex_queue_dispatch import resolve_queue_socket
        import codex_queue_delivery
        return codex_queue_delivery._latest_turn_status(
            resolve_queue_socket(), thread_id, timeout=2.0) == "inProgress"
    except Exception:  # noqa: BLE001
        return False


def _shell_window(agent):
    """A watch target with no window value of its own is named by the Hearting shell window it runs
    in, when that shell reads its turn. The window's terminal owner names it (kept across a host
    hand-over), so a new session there replaces the old watch as in a pane."""
    if agent.get("pane") not in {None, "", "-"}:
        return agent
    try:
        import session_shell
        binding, _reason = session_shell.exact_binding(agent.get("harness"), agent.get("session_id"))
    except Exception:  # noqa: BLE001 - an optional reader keeps the refusal
        return agent
    if (binding is None or binding.get("native_pid") != agent.get("pid")
            or terminal_surface.shell_turn(binding) == "unknown"):
        return agent
    owner = "broker" if "broker_pid" in binding else "host"
    return {**agent, "pane": f"{_SHELL_WINDOW}{binding[owner + '_pid']}.{binding[owner + '_start']}"}


_SHELL_WINDOW = "shell:"       # never a Herdr or tmux pane id: nothing is asked of either for it


def cmd_watch(args):
    root = _watch_root()
    root.mkdir(parents=True, exist_ok=True)
    identity = getattr(args, "steward_identity", None)
    if identity:
        # `rearm` (possibly running inside a hook whose environment carries no
        # session id) must keep the ORIGINAL steward identity: the dedupe key,
        # the receipt's `steward.session_id` and the sweep's `--undelivered`
        # filter all hang off it (review M1).
        steward_sid, steward_harness, steward_project = identity
    else:
        steward_sid, steward_harness = _current_session_identity()
        steward_project = _project_of(os.getcwd())
    steward_seat = (args.steward_seat if hasattr(args, "steward_seat")  # a followed watch keeps its seat
                    else _steward_seat(steward_harness, steward_sid, getattr(args, "steward_caller", None)))
    target = args.target
    until = list(args.until or [])
    wake = args.wake
    if wake == "auto":
        # `queue` rides a receipt notice, and a notice needs the steward's proven seat
        # (`_prepare_watch_notice`). Without one no wake can come, so the line must not
        # promise it: `wake=none` prints the bounded wait instead of `end-turn`.
        wake = "hook" if _caller_is_claude() else (
            "queue" if (steward_harness == "codex" and steward_seat is not None
                        and _codex_queue_present()) else
            "opencode" if (steward_harness == "opencode" and steward_seat is not None
                           and _opencode_carrier_present()) else "none")

    server = _HERDR_SESSION or "default"
    # Resolve names and pane aliases from Hearting's native session records.
    # The resolved SID is the immutable target; display names remain labels only.
    try:
        resolved, resolve_reason = _resolve_address_name(target, server=server)
        payload = (native_agent(
            resolved.get("harness"), resolved.get("session_id"),
            pane=resolved.get("pane"), server=server) if isinstance(resolved, dict) else None)
    except Exception:
        resolved, resolve_reason, payload = None, "target-observation-unavailable", None
    native_agent_row = (payload or {}).get("result", {}).get("agent") if isinstance(payload, dict) else None
    if not isinstance(resolved, dict) or not isinstance(native_agent_row, dict):
        return _unavailable("native-target-" + str(resolve_reason or "unresolved"))
    state = native_agent_row.get("agent_status") or "unknown"
    agent = _shell_window({
        "harness": resolved.get("harness"), "session_id": resolved.get("session_id"),
        "name": native_agent_row.get("name") or target,
        "pane": native_agent_row.get("pane_id") or resolved.get("pane") or "-",
        "pid": native_agent_row.get("pid"), "pid_start": native_agent_row.get("pid_start"),
        "pid_namespace": native_agent_row.get("pid_namespace")})
    if not peer_message.usable_session_id(agent.get("session_id")):
        return _unavailable("native-session-unresolved")
    # An unbound fresh pane is still a valid target. Its pane lock also serializes
    # the later transition from pane identity to the first native session.
    if agent.get("harness") in {None, "", "-"}:
        return _unavailable("watch-identity-unverified")
    if agent.get("pane") in {None, "", "-"}:
        # The session is exact, but its process carries no window value (HERDR_PANE_ID
        # or TMUX_PANE) to lock the watch on: say that, and the fallback, in one line.
        return _unavailable("watch-target-window-unknown")

    seat_fd = None
    if steward_seat is not None:
        seat_claim = _seat_claim_path(root, server, steward_seat)
        try:
            seat_fd = _open_lock(seat_claim)
        except OSError as exc:
            return _unavailable(f"watch-seat-claim-failed-{exc.errno}")
        if not _acquire_bounded(seat_fd, _CLAIM_TIMEOUT_MS):
            os.close(seat_fd)
            return _unavailable("watch-seat-claim-contended")

    # The pane-scoped lock covers aliases, authoritative target revalidation,
    # and the unbound-pane -> bound-session transition. Lock order is steward
    # seat -> pane alias -> logical claim -> raw claim. Observer binding starts
    # at the same pane alias lock and then takes its arm's logical or legacy raw
    # claim, so old arms follow the same order.
    alias_claim = root / f"{_watch_alias_lock_key(steward_sid, agent, until, server)}.lock"
    try:
        alias_fd = _open_lock(alias_claim)
    except OSError as exc:
        if seat_fd is not None:
            os.close(seat_fd)
        return _unavailable(f"watch-alias-claim-failed-{exc.errno}")
    if not _acquire_bounded(alias_fd, _CLAIM_TIMEOUT_MS):
        os.close(alias_fd)
        if seat_fd is not None:
            os.close(seat_fd)
        return _unavailable("watch-alias-claim-contended")

    # The first get only selects a pane lock. It cannot authorize admission:
    # the pane may have been reused while this call waited for that lock.
    if (_HERDR_SESSION or "default") != server:
        os.close(alias_fd)
        if seat_fd is not None:
            os.close(seat_fd)
        return _unavailable("watch-endpoint-changed")
    try:
        current_identity, current_reason = _resolve_address_name(target, server=server)
        current_payload = (native_agent(
            current_identity.get("harness"), current_identity.get("session_id"),
            pane=current_identity.get("pane"), server=server)
            if isinstance(current_identity, dict) else None)
        current_row = ((current_payload or {}).get("result") or {}).get("agent")
    except Exception:
        current_identity, current_reason, current_row = None, "target-observation-unavailable", None
    if not isinstance(current_identity, dict) or not isinstance(current_row, dict):
        os.close(alias_fd)
        if seat_fd is not None:
            os.close(seat_fd)
        return _unavailable("native-target-" + str(current_reason or "unresolved"))
    current_agent = _shell_window({
        "harness": current_identity.get("harness"),
        "session_id": current_identity.get("session_id"),
        "name": current_row.get("name") or target,
        "pane": current_row.get("pane_id") or current_identity.get("pane") or "-",
        "pid": current_row.get("pid"), "pid_start": current_row.get("pid_start"),
        "pid_namespace": current_row.get("pid_namespace")})
    if (_HERDR_SESSION or "default") != server:
        os.close(alias_fd)
        if seat_fd is not None:
            os.close(seat_fd)
        return _unavailable("watch-endpoint-changed")
    if any(current_agent.get(key) in {None, "", "-"} for key in ("harness", "pane")):
        os.close(alias_fd)
        if seat_fd is not None:
            os.close(seat_fd)
        return _unavailable("watch-identity-unverified" if current_agent.get("harness") in {None, "", "-"}
                            else "watch-target-window-unknown")
    if any(current_agent.get(key) != agent.get(key) for key in ("harness", "pane")):
        os.close(alias_fd)
        if seat_fd is not None:
            os.close(seat_fd)
        return _unavailable("watch-target-pane-changed")
    agent = current_agent
    # A shell window is no terminal's pane: a supervision record keeps none, so no Herdr or tmux
    # window list is asked whether it closed.
    marked_pane = None if agent["pane"].startswith(_SHELL_WINDOW) else agent["pane"]

    logical_key = _logical_watch_claim_key(steward_sid, agent, until, server)
    logical_claim = root / f"{logical_key}.arm"

    # Inspect active obligations before taking this request's logical/raw
    # claims. An unbound candidate may own a legacy raw claim; reconciling it
    # here preserves the global alias -> arm-claim order without holding a
    # second, unrelated claim lock.
    claim = root / f"{_dedupe_key(steward_sid, target, until, server)}.arm"
    candidate_ids = []
    for candidate_claim in (logical_claim, claim):
        try:
            candidate_id = candidate_claim.read_text(encoding="utf-8").strip()
        except OSError:
            candidate_id = ""
        if candidate_id and candidate_id not in candidate_ids:
            candidate_ids.append(candidate_id)
    entries = _watch_entries(root)
    by_id = {watch_id: arm for watch_id, arm in entries}
    ordered_ids = candidate_ids + [watch_id for watch_id, _arm in entries
                                   if watch_id not in candidate_ids]
    existing_match = None
    requested_sid = agent.get("session_id")
    for existing_id in ordered_ids:
        existing_arm = by_id.get(existing_id)
        existing_paths = _watch_paths(existing_id, root)
        if (existing_paths.receipt.exists()
                or not _watch_arm_scope_matches(
                    existing_arm, server, steward_sid, until, agent)
                or _watch_ending(existing_paths)):  # an ending watch is never handed back
            continue
        existing_agent = existing_arm.get("agent") or {}
        existing_sid = existing_agent.get("session_id")
        evidence, evidence_sid, wait_result = _watch_native_binding_evidence(
            existing_paths, existing_arm)
        if evidence == "bound":
            if existing_sid not in {None, "", "-"} and existing_sid != evidence_sid:
                _preserve_watch_native_result_unknown(
                    existing_paths, existing_arm, wait_result,
                    "target-identity-conflict")
                continue
            if existing_sid in {None, "", "-"}:
                _bound, updated_arm = _persist_watch_session_under_alias_lock(
                    existing_paths, server, evidence_sid)
                if not _bound:
                    _preserve_watch_native_result_unknown(
                        existing_paths, existing_arm, wait_result,
                        "target-identity-unverified")
                    continue
                existing_arm = updated_arm or _read_json(existing_paths.arm)
                by_id[existing_id] = existing_arm
            if not _record_watch_native_result(existing_paths, existing_arm, wait_result):
                continue
        elif evidence == "sidless":
            if (existing_sid not in {None, "", "-"}
                    and evidence_sid != existing_sid):
                _preserve_watch_native_result_unknown(
                    existing_paths, existing_arm, wait_result,
                    "target-identity-conflict")
                continue
            if not _record_watch_native_result(existing_paths, existing_arm, wait_result):
                continue
        elif evidence == "conflict":
            _preserve_watch_native_result_unknown(
                existing_paths, existing_arm, wait_result,
                "target-identity-conflict")
            continue
        elif (existing_sid in {None, "", "-"}
              and requested_sid not in {None, "", "-"} and evidence == "none"):
            _bound, updated_arm = _persist_watch_session_under_alias_lock(
                existing_paths, server, requested_sid)
            existing_arm = updated_arm or _read_json(existing_paths.arm)
            by_id[existing_id] = existing_arm
        if _watch_arm_matches(existing_arm, server, steward_sid, until, agent):
            existing_match = (existing_id, existing_arm, existing_paths)
            break

    try:
        logical_fd = _open_lock(logical_claim)
    except OSError as exc:
        os.close(alias_fd)
        if seat_fd is not None:
            os.close(seat_fd)
        return _unavailable(f"watch-claim-failed-{exc.errno}")
    if not _acquire_bounded(logical_fd, _CLAIM_TIMEOUT_MS):
        os.close(logical_fd)
        os.close(alias_fd)
        if seat_fd is not None:
            os.close(seat_fd)
        return _unavailable("watch-claim-contended")

    claim_fd = None
    try:
        claim_fd = _open_lock(claim)
    except OSError as exc:
        os.close(logical_fd)
        os.close(alias_fd)
        if seat_fd is not None:
            os.close(seat_fd)
        return _unavailable(f"watch-claim-failed-{exc.errno}")
    try:
        _ARMING.append(seat_fd is not None and seat_claim)
        if not _acquire_bounded(claim_fd, _CLAIM_TIMEOUT_MS):
            return _unavailable("watch-claim-contended")

        follows = getattr(args, "admit", None)  # a follow's: the entries it continues (their times kept), else refused
        if existing_match is not None:
            existing_id, existing_arm, existing_paths = existing_match
            if not _watcher_present(existing_arm):
                _spawn_watch_observer(existing_id, existing_arm, claim_held=(
                    _watch_claim_path_for_arm(existing_paths, existing_arm, server)
                    in {logical_claim, claim}))
                existing_arm = _read_json(existing_paths.arm) or existing_arm
            _write_watch_claim(logical_fd, existing_id)
            _write_watch_claim(claim_fd, existing_id)
            # Asked again under the grant lock: a release that ended this watch since the
            # scan above refuses the entry, and a fresh watch is armed below instead. A follow
            # its holder refuses (no longer naming the target) arms nothing: this watch stands.
            refused = []
            marked = _mark_observed(agent["harness"], agent["session_id"], agent.get("name") or target,
                                    from_identity=(steward_sid, steward_harness), pane=marked_pane,
                                    target_cwd=native_agent_row.get("cwd"), steward_seat=steward_seat,
                                    server=native_agent_row.get("server") or server,
                                    admit=lambda: not _watch_ending(existing_paths) and (
                                        not follows or follows() or refused.append(True)))
            if (marked or {}).get("reason") != "admission-withdrawn" or refused:
                if (wake in STEWARD_WAKES and existing_arm.get("wake") == "none"
                        and existing_arm.get("wake_requested") == "auto"):
                    # One that went on by itself rides the courier; its steward, asking again, brings its own carrier.
                    existing_arm = {**(_read_json(existing_paths.arm) or existing_arm), "wake": wake}
                    _write_json_atomic(existing_paths.arm, existing_arm)
                print(_already_armed_line(existing_id, existing_arm, existing_paths))
                return 0

        # A new native session in the same proven seat replaces its previous
        # watch only after the new observer is durably armed. Until-set identity
        # remains exact, and a different seat is never folded into this one.
        superseded = []
        retired_targets = []
        for old_id, old_arm in _watch_entries(root):
            if (not isinstance(old_arm, dict)
                    or _watch_paths(old_id, root).receipt.exists()
                    or (old_arm.get("server") or "default") != server):
                continue
            old_agent = old_arm.get("agent") or {}
            old_session = old_agent.get("session_id")
            if (old_agent.get("pane") == agent.get("pane")
                    and isinstance(old_session, str) and old_session not in {"", "-"}
                    and old_session != agent.get("session_id")):
                retired_targets.append((old_id, old_arm))
        if isinstance(steward_seat, dict):
            wanted_until = tuple(sorted(until))
            for old_id, old_arm in _watch_entries(root):
                if (not isinstance(old_arm, dict)
                        or _watch_paths(old_id, root).receipt.exists()
                        or (old_arm.get("server") or "default") != server
                        or (old_arm.get("steward") or {}).get("session_id") == steward_sid
                        or (old_arm.get("steward_seat") or {}).get("key") != steward_seat.get("key")
                        or tuple(sorted(old_arm.get("until") or [])) != wanted_until):
                    continue
                old_agent = old_arm.get("agent") or {}
                if all(old_agent.get(key) == agent.get(key)
                       for key in ("pane", "harness", "session_id")):
                    # A role successor or an unconfirmed callback never retires
                    # the predecessor's accepted duty. Same-seat transfer is
                    # settled by the original watch and its shared resolver.
                    continue

        foreground_identity = {"pid": agent["pid"], "start": agent["pid_start"],
                               "pid_namespace": agent["pid_namespace"]}
        pane_identity = {"native_pid": agent["pid"], "native_start": agent["pid_start"],
                         "pid_namespace": agent["pid_namespace"]}
        armed_ts = _utc_now()
        deadline = _watch_deadline(args.timeout)
        watch_id = _new_watch_id(steward_sid, target, armed_ts, os.urandom(8).hex())
        paths = _watch_paths(watch_id, root)
        log_fd = os.open(str(paths.log), os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)

        # Take the watch lock here, before the spawn, and hand the open file
        # description to the watcher. A flock belongs to the description, not the
        # fd, so the child keeps holding it after this process closes its copy,
        # and the lock is held continuously from before `watch` prints its armed
        # line. Letting the watcher take its own lock leaves a spawn-latency
        # window in which a `join` wins the lock first, sees no receipt, and
        # reports a healthy watch as timed out or dead.
        lock_fd = _open_lock(paths.lock)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(lock_fd)
            os.close(log_fd)
            return _unavailable("watch-lock-contended")
        os.set_inheritable(lock_fd, True)

        told = getattr(args, "told", None)
        arm = {
            "schema_version": _WATCH_SCHEMA,
            "watch_id": watch_id,
            "target": target,
            "claim_key": logical_key,
            "until": until,
            "timeout": args.timeout,
            "refs": list(args.ref or []),
            "server": server,
            "steward_server": getattr(args, "steward_server", None) or server,
            "readiness_endpoint": "native:" + str(server),
            # The exact native process birth rides with the target: the runner's
            # readiness pass and the observer's lifetime check compare it, and a
            # watch armed without it can never be told apart from a replacement.
            "agent": {**{key: agent.get(key, "-") for key in ("harness", "session_id", "name", "pane")},
                      **{key: agent.get(key) for key in ("pid", "pid_start", "pid_namespace")}},
            # A panel watch's second (`told`): armed as its first notice found the target, which is told already.
            "initial_state": (told or {}).get("state", state),
            "initial_turn": (told or {"turn": native_agent_row.get("turn_mark")})["turn"],  # its latest turn, as armed
            **({"told": True} if told else {}),
            "steward": {
                "harness": steward_harness,
                "session_id": steward_sid,
                "project": steward_project,
            },
            "steward_seat": steward_seat,
            "armed_ts": armed_ts,
            "deadline": deadline,
            "observer_protocol": 3,
            "wake": wake,
            "wake_requested": getattr(args, "wake_requested", args.wake),
            **({"followed_from": args.followed_from} if getattr(args, "followed_from", None) else {}),
            **({"again": True} if getattr(args, "again", None) else {}),  # one more notice after the first (panel)
            "watcher": {},
            "rearmed_from": getattr(args, "rearmed_from", None) or None,
            "rearm_count": int(args.rearm_count or 0),
            "observer_generation": 1,
            "foreground_identity": foreground_identity,
            "pane_identity": pane_identity,
        }
        argv = [sys.executable, str(Path(__file__).resolve()), *_watch_observer_duty_argv(
            watch_id, arm, rearm_generation=args.rearm_count or 0,
            lock_fd=lock_fd, timeout_before_refs=True)]
        _write_json_atomic(paths.arm, arm)
        # Acceptance and the stable claim precede the observer side effect.
        _write_watch_claim(logical_fd, watch_id)
        _write_watch_claim(claim_fd, watch_id)

        try:
            watcher_signal_mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGUSR1})
            # Re-exec, never fork: a fork inherits the caller's process group,
            # file descriptors and interpreter state, which is precisely the
            # coupling this contract removes.
            try:
                proc = subprocess.Popen(
                    argv, stdin=subprocess.DEVNULL, stdout=log_fd, stderr=subprocess.STDOUT,
                    start_new_session=True, close_fds=True, pass_fds=(lock_fd,), cwd=str(root),
                    env=_herdr_env_for_server(server),
                )
                end_with_test(proc)
            finally:
                signal.pthread_sigmask(signal.SIG_SETMASK, watcher_signal_mask)
        except (OSError, subprocess.SubprocessError) as exc:
            os.close(log_fd)
            os.close(lock_fd)
            return _unavailable(f"watcher-spawn-failed-{getattr(exc, 'errno', 'unknown')}")
        os.close(log_fd)
        # Closing this copy does not release the flock: the child still holds a
        # descriptor for the same open file description.
        os.close(lock_fd)

        arm["watcher"] = {"pid": proc.pid, "pid_start": process_start_ticks(proc.pid) or ""}
        _write_json_atomic(paths.arm, arm)

        for old_id, old_arm in superseded:
            old_paths = _watch_paths(old_id, root)
            old_observation = _read_json(old_paths.observation) or {}
            _publish_observation(old_paths, {
                **old_observation,
                "schema_version": _WATCH_SCHEMA, "watch_id": old_id,
                "state": "terminal_pending", "reason": "steward-replaced",
                "server": server,
                "agent": {key: (old_arm.get("agent") or {}).get(key, "-")
                          for key in ("harness", "session_id", "pane")},
                "observed_ts": _utc_now(),
            })
            _wake_watch_observer(old_arm)
            _settle_terminal_watch_if_unobserved(old_id, old_arm, root)

        for old_id, old_arm in retired_targets:
            old_paths = _watch_paths(old_id, root)
            old_observation = _read_json(old_paths.observation) or {}
            _publish_observation(old_paths, {
                **old_observation,
                "schema_version": _WATCH_SCHEMA, "watch_id": old_id,
                "state": "terminal_pending", "reason": "session-replaced",
                "server": server,
                "agent": {key: (old_arm.get("agent") or {}).get(key, "-")
                          for key in ("harness", "session_id", "pane")},
                "observed_ts": _utc_now(),
            })
            _wake_watch_observer(old_arm)
            _settle_terminal_watch_if_unobserved(old_id, old_arm, root)

        # Publish the winning watch_id into the claim while still holding it.
        _write_watch_claim(logical_fd, watch_id)
        _write_watch_claim(claim_fd, watch_id)

        # `receipt=<watch_id>` is what distinguishes this `kind=watch` row from
        # (9) `wait`'s, which carries no receipt. Written while the claim is
        # still held so a caller killed after the spawn cannot leave a live
        # watcher with no arm row (review n4).
        _record(
            to_harness=agent["harness"] if agent["harness"] != "-" else "unknown",
            to_name=target, kind="watch", ref=args.ref, receipt=watch_id,
            from_identity=(steward_sid, steward_harness, steward_project),
        )
        # The watcher is armed on a target herdr resolved above: steward evidence. Only a
        # release refuses it (a follow's holder too); a watch already settled keeps its entry.
        resolved_name = agent["name"] if agent["name"] != "-" else target
        marked = _mark_observed(agent["harness"], agent["session_id"], resolved_name,
                                from_identity=(steward_sid, steward_harness), pane=marked_pane,
                                target_cwd=native_agent_row.get("cwd"), steward_seat=steward_seat,
                                server=native_agent_row.get("server") or server,
                                admit=lambda: not _watch_ending(paths, _TARGET_RELEASED) and (not follows or follows()))
        if follows and (marked or {}).get("reason") == "admission-withdrawn":
            settle_steward_exited_watch(watch_id, reason=_TARGET_RELEASED)
    finally:
        _ARMING.pop()
        if claim_fd is not None:
            os.close(claim_fd)
        os.close(logical_fd)
        os.close(alias_fd)
        if seat_fd is not None:
            os.close(seat_fd)

    print(_armed_line(arm, paths))
    return 0


def cmd_watch_run(args):
    """The detached watcher. Reached only by re-exec from `cmd_watch`."""
    root = _watch_root()
    paths = _watch_paths(args.watch_id, root)
    if args.lock_fd is not None and args.lock_fd >= 0:
        lock_fd = args.lock_fd            # already flocked by the caller
    else:
        lock_fd = _open_lock(paths.lock)  # direct invocation fallback
        fcntl.flock(lock_fd, fcntl.LOCK_EX)

    global _HERDR_SESSION
    server = getattr(args, "server", "default") or "default"
    _HERDR_SESSION = None if server == "default" else server
    expected = {
        "harness": getattr(args, "expected_harness", "-"),
        "session_id": getattr(args, "expected_session_id", "-"),
        "pane": getattr(args, "expected_pane", "-"),
    }
    arm = _read_json(paths.arm) or {}
    terminal_reason = None
    expected_agent = dict(arm.get("agent") or {
        "harness": expected["harness"], "session_id": expected["session_id"],
        "name": args.target, "pane": expected["pane"],
    })
    observation = _read_json(paths.observation) or {}
    wait_record = observation.get("native_wait") if isinstance(observation, dict) else None
    remaining_ms, deadline_state = _watch_timeout_remaining_ms(arm)
    deadline = _watch_monotonic_deadline(arm)
    if deadline_state == "unknown":
        wait_record = {"state": "unknown", "reason": "watch-timeout-deadline-unverifiable"}
        _write_watch_observation(paths, {
            **observation, "schema_version": _WATCH_SCHEMA, "watch_id": args.watch_id,
            "state": "unknown", "reason": "watch-timeout-deadline-unverifiable",
            "native_wait": wait_record,
            "observed_ts": _utc_now(),
        })
    if deadline_state == "expired":
        if isinstance(wait_record, dict) and wait_record.get("state") == "started":
            _stop_watch_wait(None, wait_record.get("pid"), wait_record.get("pid_start"))
        terminal_reason = "watch-deadline"
        state, agent = "timeout", expected_agent
        _write_terminal_watch_receipt(args.watch_id, arm, terminal_reason)
        os._exit(0)

    event_transport = None
    wait_pidfd = None
    target_pidfd = None
    steward_pidfd = None
    wake_read = wake_write = None
    previous_usr1 = None
    previous_wakeup = None
    wait_proc = None
    wait_pid = wait_start = None
    wait_log = paths.log
    try:
        requested_terminal = _terminal_watch_request(paths, expected, server)
        if requested_terminal:
            _write_terminal_watch_receipt(args.watch_id, arm, requested_terminal)
            os._exit(0)
        # The private wake pipe makes a confirmed handover/retire request an
        # event to this controller without polling the watch directory.
        wake_read, wake_write = os.pipe()
        os.set_blocking(wake_read, False)
        os.set_blocking(wake_write, False)
        global _WATCH_WAKE_FD
        _WATCH_WAKE_FD = wake_write
        previous_usr1 = signal.signal(signal.SIGUSR1, _watch_wakeup_signal)
        # Write the signal number from C as it arrives: a signal just before
        # `select` cannot be left as pending bookkeeping with a lost pipe write.
        previous_wakeup = None
        try:
            previous_wakeup = signal.set_wakeup_fd(wake_write)
        except (ValueError, OSError):
            pass
        # The parent blocks SIGUSR1 across spawn, so a retirement arriving
        # before this handler exists stays pending and wakes us after install.
        signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGUSR1})
        # Only after the wake handler exists: naming ourselves lets the runner
        # signal this process.
        arm = _record_own_watch_identity(args.watch_id, paths, server) or arm
        # A result the runner published before this observer was named in its arm
        # could not wake it; take up whatever the observation holds now.
        latest_observation = _read_json(paths.observation)
        if isinstance(latest_observation, dict):
            observation = latest_observation
            if isinstance(latest_observation.get("native_wait"), dict):
                wait_record = latest_observation["native_wait"]

        steward_seat = arm.get("steward_seat") or {}
        if int(arm.get("observer_protocol", 0) or 0) >= 3:
            # The shared runner reads the native state this watch waits on; an
            # armed watch with no runner would stay silent forever. Starting it
            # is the same existing producer call every other duty makes.
            try:
                peer_obligations.ensure_normal_runner(reconciliation_required=True)
            except Exception:
                pass
            from peer_steward_native import native_lifetime
            target_pid = expected_agent.get("pid")
            target_start = expected_agent.get("pid_start")
            target_ns = expected_agent.get("pid_namespace")
            if (type(target_pid) is int and target_start and target_ns
                    and target_ns == process_namespace_identity()):
                if native_lifetime(expected_agent.get("harness"),
                                   expected_agent.get("session_id"),
                                   pid=target_pid, pid_start=target_start,
                                   pid_namespace=target_ns) == "ended":
                    terminal_reason = "session-ended"
                    state, agent = "session-ended", expected_agent
                else:
                    try:
                        if process_start_ticks(target_pid) == str(target_start):
                            target_pidfd = pidfd_open(target_pid, 0)
                    except (OSError, TypeError, ValueError):
                        target_pidfd = None
            steward = arm.get("steward") or {}
            steward_sid = steward.get("session_id")
            if steward.get("harness") and steward_sid:
                steward_life = native_lifetime(steward["harness"], steward_sid)
                if steward_life == "ended" and _steward_session_gone(watch_id, arm):
                    terminal_reason = "steward-exited"
                elif steward_life == "live" and isinstance(steward_seat.get("native"), dict):
                    native = steward_seat["native"]
                    try:
                        steward_pid = int(native.get("pid"))
                        if process_start_ticks(steward_pid) == str(native.get("start")):
                            steward_pidfd = pidfd_open(steward_pid, 0)
                    except (OSError, TypeError, ValueError):
                        steward_pidfd = None
        else:
            # Legacy arms have no sealed native PID birth. Preserve them as unknown;
            # never repeat the historical Herdr wait or infer loss from a pane.
            wait_record = {"state": "unknown", "reason": "legacy-watch-native-identity-unavailable"}
            observation = {**observation, "state": "unknown",
                           "reason": wait_record["reason"], "native_wait": wait_record}
            _write_watch_observation(paths, observation)

        if terminal_reason:
            _write_terminal_watch_receipt(args.watch_id, arm, terminal_reason)
            os._exit(0)

        # Older admission code could persist a conflicting SID as a normal
        # result. Reattachment must check every such record against the arm
        # before allowing it into the settlement path.
        if (isinstance(wait_record, dict) and wait_record.get("state") == "result"
                and not terminal_reason):
            identity, result_sid, identity_reason = _watch_native_result_identity(
                arm, wait_record)
            if identity == "unbound" and result_sid is not None:
                bound = _persist_watch_session(args, paths, server, result_sid)
                arm = _read_json(paths.arm) or arm
                expected_agent = dict(arm.get("agent") or expected_agent)
                expected.update({key: expected_agent.get(key, "-")
                                 for key in ("harness", "session_id", "pane")})
                identity, _result_sid, identity_reason = _watch_native_result_identity(
                    arm, wait_record)
                if identity == "unbound" and not bound:
                    identity_reason = "target-identity-unverified"
                    identity = "unknown"
            if identity not in {"match", "terminal", "unbound", "sidless"}:
                _preserve_watch_native_result_unknown(
                    paths, arm, wait_record,
                    identity_reason or "target-identity-unverified")
                os._exit(0)

        if isinstance(wait_record, dict):
            if wait_record.get("state") == "result":
                state = wait_record.get("agent_state", "unknown")
                agent = wait_record.get("agent") or expected_agent
                terminal_reason = wait_record.get("terminal_reason")
            elif wait_record.get("state") == "started":
                wait_pid = wait_record.get("pid")
                wait_start = wait_record.get("pid_start")
                wait_identity_live = (
                    isinstance(wait_start, str) and bool(wait_start)
                    and _pid_identity_ok(wait_pid, wait_start)
                )
                if wait_identity_live:
                    try:
                        wait_pidfd = pidfd_open(int(wait_pid), 0)
                    except OSError:
                        wait_pidfd = None
            elif wait_record.get("state") == "launching":
                _write_watch_observation(paths, {
                    **observation, "schema_version": _WATCH_SCHEMA,
                    "watch_id": args.watch_id, "state": "unknown",
                    "reason": "native-wait-launch-uncertain",
                    "native_wait": wait_record, "observed_ts": _utc_now(),
                })
                wait_record = {"state": "unknown", "reason": "native-wait-launch-uncertain"}
        else:
            protocol = int(arm.get("observer_protocol", 0) or 0)
            if protocol < 3:
                wait_record = {"state": "unknown", "reason": "legacy-watch-native-identity-unavailable"}
                observation = {**observation, "schema_version": _WATCH_SCHEMA,
                               "watch_id": args.watch_id, "state": "unknown",
                               "reason": wait_record["reason"],
                               "native_wait": wait_record, "observed_ts": _utc_now()}
                _write_watch_observation(paths, observation)
            else:
                # The runner may have published a result since this observer read its
                # observation; announcing "armed" over it would lose the change.
                published = _read_json(paths.observation)
                published_wait = (published or {}).get("native_wait")
                if isinstance(published_wait, dict) and published_wait.get("state") == "result":
                    observation, wait_record = published, published_wait
                else:
                    # An end/replacement request that landed while this observer was starting
                    # stays stored (`_publish_observation`); the loop below settles it first.
                    wait_record = {"state": "armed", "started_ts": _utc_now()}
                    observation = _write_watch_observation(paths, {
                        **observation, "schema_version": _WATCH_SCHEMA,
                        "watch_id": args.watch_id, "state": "waiting",
                        "reason": "native-watch-runner-owned",
                        "server": server, "agent": expected_agent,
                        "native_wait": wait_record, "observed_ts": _utc_now()})

        if terminal_reason:
            _write_terminal_watch_receipt(args.watch_id, arm, terminal_reason)
            os._exit(0)

        def read_wait_result():
            global _LAST_HERDR_EXIT
            nonlocal arm, expected_agent
            if wait_proc is not None:
                try:
                    _LAST_HERDR_EXIT = wait_proc.wait(timeout=0)
                except subprocess.TimeoutExpired:
                    _LAST_HERDR_EXIT = None
            payload = None
            try:
                raw = wait_log.read_text(encoding="utf-8")
                try:
                    payload = json.loads(raw)
                except (json.JSONDecodeError, TypeError):
                    for line in reversed(raw.splitlines()):
                        try:
                            candidate = json.loads(line)
                        except (json.JSONDecodeError, TypeError):
                            continue
                        if isinstance(candidate, dict):
                            payload = candidate
                            break
            except OSError:
                pass
            if not isinstance(payload, dict):
                return None
            result_state, result_agent, _code, result_reason = _observe_target(
                payload, args.target, server=server)
            if result_state not in {"timeout", "agent-not-found", "herdr-unavailable"}:
                result = {"agent_state": result_state, "agent": result_agent,
                          "reason": result_reason}
                identity, observed_sid, identity_reason = _watch_native_result_identity(
                    arm, result)
                if identity == "unbound" and observed_sid is not None:
                    bound = _persist_watch_session(args, paths, server, observed_sid)
                    arm = _read_json(paths.arm) or arm
                    expected_agent = dict(arm.get("agent") or expected_agent)
                    expected.update({key: expected_agent.get(key, "-")
                                     for key in ("harness", "session_id", "pane")})
                    identity, _observed_sid, identity_reason = _watch_native_result_identity(
                        arm, result)
                    if identity == "unbound" and not bound:
                        identity_reason = "target-identity-unverified"
                        identity = "unknown"
                if identity not in {"match", "unbound", "sidless"}:
                    return {"unverified": identity_reason or "target-identity-unverified",
                            "agent": result_agent, "agent_state": result_state,
                            "reason": result_reason}
            return {"agent_state": result_state, "agent": result_agent,
                    "reason": result_reason}

        def preserve_unknown_wait(reason, wait_result=None):
            """Mark identity unresolved while retaining durable native evidence."""
            return _preserve_watch_native_result_unknown(
                paths, arm, wait_result, reason)

        # Reattached observers may start after the single native waiter has
        # already exited. Its exact stdout log is the durable result; settle it
        # before classifying the vanished PID as an unknown obligation.
        if ((wait_record or {}).get("state") == "started"
                and not _pid_identity_ok(wait_pid, wait_start)):
            wait_result = read_wait_result()
            if wait_result is None:
                wait_record, observation = preserve_unknown_wait(
                    "native-wait-result-unavailable")
            elif wait_result.get("terminal_reason"):
                terminal_reason = wait_result["terminal_reason"]
                state, agent = "pane-exited", expected_agent
            elif wait_result.get("unverified"):
                wait_record, observation = preserve_unknown_wait(
                    wait_result["unverified"], wait_result)
            else:
                state, agent = wait_result["agent_state"], wait_result["agent"]
                reason = wait_result["reason"] or state
                wait_record = {"state": "result", "agent_state": state,
                               "agent": agent, "reason": reason,
                               "terminal_reason": None, "done_ts": _utc_now()}
                observation = {**(_read_json(paths.observation) or observation),
                               "state": "waiting", "reason": reason,
                               "native_wait": wait_record, "observed_ts": _utc_now()}
                _write_watch_observation(paths, observation)

        if terminal_reason:
            _write_terminal_watch_receipt(args.watch_id, arm, terminal_reason,
                                          watcher={"pid": os.getpid(),
                                                   "pid_start": process_start_ticks(os.getpid()) or ""})
            os._exit(0)

        if not terminal_reason and (wait_record or {}).get("state") == "started":
            if (wait_pidfd is None and event_transport is None and remaining_ms is None
                    and steward_pidfd is None):
                # The only non-pidfd fallback remains event driven where a
                # Herdr subscription is available; no short sleep loop is used.
                if event_transport is None and remaining_ms is None and steward_pidfd is None:
                    _write_watch_observation(paths, {
                        **observation, "state": "unknown",
                        "reason": "native-wait-exit-event-unavailable",
                        "native_wait": wait_record, "observed_ts": _utc_now(),
                    })
                    os._exit(0)

        if not terminal_reason:
            check_readiness = True
            checked_readiness = False
            receipt = None
            receipt_published = False
            receipt_rejected = False
            readiness_transition_pending = False

            def publish_ready_result(result_state, result_agent):
                nonlocal state, agent, receipt, receipt_published
                nonlocal receipt_rejected, readiness_transition_pending, terminal_reason
                state, agent = result_state, result_agent
                pid = os.getpid()
                receipt = {
                    "schema_version": _WATCH_SCHEMA,
                    "watch_id": args.watch_id,
                    "target": args.target,
                    "server": server,
                    "steward": {
                        "harness": args.steward_harness,
                        "session_id": args.steward_session_id,
                        "project": args.steward_project,
                    },
                    "armed_ts": args.armed_ts,
                    "done_ts": _utc_now(),
                    "state": state,
                    "agent": agent,
                    "watcher": {"pid": pid, "pid_start": process_start_ticks(pid) or ""},
                    "rearmed_from": args.rearmed_from or None,
                    "refs": list(args.ref or []),
                    "observer_generation": getattr(args, "rearm_count", 0) + 1,
                }
                if state == "blocked":
                    receipt.update(_watch_receipt_question_fields(state, agent))
                    _write_json_atomic(paths.receipt, receipt)
                    receipt_published = True
                    return "published"
                result = _watch_publish_ready_receipt(
                    args.target, state, arm, expected, server, args.watch_id,
                    paths, receipt, deadline=deadline)
                if result is True:
                    receipt_published = True
                    return "published"
                if result == _WATCH_RECEIPT_EXPIRED:
                    terminal_reason = "watch-deadline"
                    state, agent = "timeout", expected_agent
                    return "expired"
                readiness_transition_pending = True
                if result in {_WATCH_RECEIPT_CONTENDED, _WATCH_RECEIPT_PENDING}:
                    return "retry"
                receipt_rejected = True
                return "rejected"

            while True:
                terminal_reason = _terminal_watch_request(paths, expected, server)
                if terminal_reason:
                    break
                if steward_pidfd is not None:
                    ready, _, _ = select.select([steward_pidfd], [], [], 0)
                    if ready:
                        terminal_reason = "steward-exited"
                        break
                if deadline is not None and time.monotonic() >= deadline:
                    terminal_reason = "watch-deadline"
                    state, agent = "timeout", expected_agent
                    break
                if (wait_record or {}).get("state") == "result":
                    result_state = wait_record.get("agent_state", "unknown")
                    if wait_record.get("terminal_reason") == "session-ended":
                        terminal_reason = "session-ended"
                        state, agent = "session-ended", wait_record.get("agent") or expected_agent
                        break
                    if wait_record.get("terminal_reason") == "session-replaced":
                        terminal_reason = "session-replaced"
                        state, agent = "session-replaced", wait_record.get("agent") or expected_agent
                        break
                    if result_state in {"idle", "done"} and check_readiness:
                        check_readiness = False
                        first_check = not checked_readiness
                        checked_readiness = True
                        readiness = _watch_transition_readiness(
                            args.target, result_state, arm, expected, server,
                            args.watch_id, paths, deadline=deadline)
                        if readiness.state == _WATCH_RECEIPT_EXPIRED:
                            terminal_reason = "watch-deadline"
                            state, agent = "timeout", expected_agent
                            break
                        if readiness.state == "ready":
                            action = publish_ready_result(
                                result_state, wait_record.get("agent") or expected_agent)
                            if action == "retry":
                                continue
                            break
                        observation = {**observation, "state": "pending",
                                       "reason": readiness.reason or result_state,
                                       "native_wait": wait_record, "observed_ts": _utc_now()}
                        _write_watch_observation(paths, observation)
                        # A pending cached result needs one runner wake when no
                        # refresh already sent one. Startup and signal delivery
                        # both take this path.
                        if first_check and readiness.reason != "shared-readiness-revalidating":
                            _wake_shared_runner(peer_obligations.ObligationStore().root)
                    elif result_state == "blocked":
                        action = publish_ready_result(
                            result_state, wait_record.get("agent") or expected_agent)
                        if action == "retry":
                            continue
                        break
                    elif result_state in {"working", "unknown"}:
                        observation = {**observation, "state": result_state,
                                       "reason": "native-state-no-notice",
                                       "native_wait": wait_record, "observed_ts": _utc_now()}
                        _write_watch_observation(paths, observation)

                fds = [wake_read]
                if target_pidfd is not None:
                    fds.append(target_pidfd)
                if steward_pidfd is not None:
                    fds.append(steward_pidfd)
                timeout = None if deadline is None else max(0, deadline - time.monotonic())
                ready, _, _ = select.select(fds, [], [], timeout)
                if wake_read in ready:
                    with contextlib.suppress(OSError):
                        os.read(wake_read, 4096)
                    terminal_reason = _terminal_watch_request(paths, expected, server)
                    if terminal_reason:
                        break
                    # The runner publishes a meaningful native change into this
                    # watch's observation and wakes it; take that result up.
                    latest = _read_json(paths.observation)
                    latest_wait = latest.get("native_wait") if isinstance(latest, dict) else None
                    if isinstance(latest_wait, dict) and latest_wait.get("state") == "result":
                        identity, _sid, _why = _watch_native_result_identity(arm, latest_wait)
                        if identity in {"match", "terminal", "unbound", "sidless"}:
                            observation, wait_record = latest, latest_wait
                    check_readiness = True
                if steward_pidfd is not None and steward_pidfd in ready:
                    terminal_reason = "steward-exited"
                    break
                if target_pidfd is not None and target_pidfd in ready:
                    # The receipt writer resolves the current target before
                    # committing this exact process exit as the watch's end.
                    terminal_reason = "session-ended"
                    state, agent = terminal_reason, expected_agent
                    break


        if terminal_reason:
            _stop_watch_wait(wait_proc, wait_pid, wait_start)
            _write_terminal_watch_receipt(args.watch_id, arm, terminal_reason,
                                          watcher={"pid": os.getpid(),
                                                   "pid_start": process_start_ticks(os.getpid()) or ""})
            os._exit(0)

        if ((wait_record or {}).get("state") == "result"
                and not receipt_published and not readiness_transition_pending):
            _write_watch_observation(paths, {
                **observation, "state": "settled", "reason": "native-wait-result-consumed",
                "native_wait": wait_record, "observed_ts": _utc_now(),
            })
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        if wait_proc is not None:
            _stop_watch_wait(wait_proc, wait_proc.pid, process_start_ticks(wait_proc.pid))
        latest = _read_json(paths.observation) or observation
        _write_watch_observation(paths, {
            **latest,
            "schema_version": _WATCH_SCHEMA, "watch_id": args.watch_id,
            "state": "unknown", "reason": "watch-observer-unavailable",
            **({"native_wait": wait_record} if isinstance(wait_record, dict) else {}),
            "observed_ts": _utc_now(),
        })
        os._exit(0)
    finally:
        # A wake the runner sends late stays pending to the exit, as before the handler: with the
        # default action back it would kill this observer before its receipt notice (12-07).
        signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGUSR1})
        if previous_wakeup is not None:
            with contextlib.suppress(ValueError, OSError):
                signal.set_wakeup_fd(previous_wakeup)
        for fd in (wait_pidfd, target_pidfd, steward_pidfd, wake_read, wake_write):
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.close(fd)
        _WATCH_WAKE_FD = None
        if previous_usr1 is not None:
            with contextlib.suppress(ValueError):
                signal.signal(signal.SIGUSR1, previous_usr1)

    if receipt_rejected:
        os._exit(0)

    if receipt is None:
        pid = os.getpid()
        receipt = {
            "schema_version": _WATCH_SCHEMA,
            "watch_id": args.watch_id,
            "target": args.target,
            "server": server,
            "steward": {
                "harness": args.steward_harness,
                "session_id": args.steward_session_id,
                "project": args.steward_project,
            },
            "armed_ts": args.armed_ts,
            "done_ts": _utc_now(),
            "state": state,
            "agent": agent,
            "watcher": {"pid": pid, "pid_start": process_start_ticks(pid) or ""},
            "rearmed_from": args.rearmed_from or None,
            "refs": list(args.ref or []),
            "observer_generation": getattr(args, "rearm_count", 0) + 1,
        }
    if state in {"idle", "done"}:
        if not receipt_published:
            os._exit(0)
    else:
        _write_json_atomic(paths.receipt, receipt)
    with contextlib.suppress(OSError, ValueError):
        shared_readiness.clear_watch_transition(
            peer_obligations.ObligationStore().root, args.watch_id)
    try:
        paths.observation.unlink()
    except FileNotFoundError:
        pass

    more = False
    if arm.get("again") and state in {"idle", "done", "blocked"}:  # a panel watch: armed again once, as told now
        with contextlib.suppress(Exception):
            more = 0 == _follow_successor(args.watch_id, arm, {**receipt, "successor_session_id": arm["agent"][
                "session_id"]}, told={"state": state, "turn": agent.get("turn_mark")})
    _prepare_watch_notice(args.watch_id, arm, receipt, more=more)

    _record(
        to_harness=agent.get("harness", "unknown"),
        to_name=args.target, kind="notice", ref=args.ref, receipt=args.watch_id,
        status="received",
        summary_text=f"[notice] watch {args.watch_id} state={state} target={args.target}",
        from_identity=(args.steward_session_id, args.steward_harness, args.steward_project),
    )
    os._exit(0)


def _spawn_watch_observer(watch_id, arm, *, service_current=None,
                          recipient_census=None, claim_held=False):
    """Reattach and publish under the same short-lived claim as admission."""
    if not isinstance(arm, dict) or arm.get("watch_id") != watch_id:
        return False
    paths = _watch_paths(watch_id)
    if paths.receipt.exists():
        return True
    if not claim_held:
        claim = _watch_claim_path_for_arm(paths, arm, arm.get("server") or "default")
        if claim is not None:
            claim_fd = None
            try:
                claim_fd = _open_lock(claim)
                if not _acquire_bounded(claim_fd, _CLAIM_TIMEOUT_MS):
                    return False
                return _spawn_watch_observer(
                    watch_id, arm, service_current=service_current,
                    recipient_census=recipient_census, claim_held=True)
            except (OSError, TypeError, ValueError):
                return False
            finally:
                if claim_fd is not None:
                    os.close(claim_fd)
        # Older accepted arms may have no steward/claim identity. Retain their
        # lifetime-lock recovery without inventing a claim or reporting a
        # contended lock as proof of a published observer.
    current_arm = _read_json(paths.arm)
    if (not isinstance(current_arm, dict) or current_arm.get("watch_id") != watch_id
            or (current_arm.get("steward") or {}).get("session_id") !=
                (arm.get("steward") or {}).get("session_id")):
        return False
    arm = current_arm
    if not isinstance(recipient_census, _WatchCloseEvidence):
        recipient_census = _WatchCloseEvidence(recipient_census)
    if _settle_closed_watch(watch_id, arm, evidence=recipient_census):
        return True
    if _watcher_present(arm):
        return True
    prior_observation = _read_json(paths.observation) or {}
    if _settle_terminal_watch_if_unobserved(watch_id, arm):
        return True
    agent = arm.get("agent") or {}
    if (any(not isinstance(agent.get(key), str) or agent.get(key) in {"", "-"}
            for key in ("harness", "pane"))
            or not isinstance(agent.get("session_id"), str) or not agent["session_id"]):
        _publish_observation(paths, {
            "schema_version": _WATCH_SCHEMA, "watch_id": watch_id,
            "state": "unknown", "reason": "legacy-watch-identity-unavailable",
            "observed_ts": _utc_now(),
        })
        return False
    lock_fd = _open_lock(paths.lock)
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            # A held lifetime lock can precede publication of a replacement.
            # It proves attachment only with a receipt or a recorded live PID.
            return paths.receipt.exists() or _watcher_present(_read_json(paths.arm))
        current_arm = _read_json(paths.arm)
        if (not isinstance(current_arm, dict) or current_arm.get("watch_id") != watch_id
                or (current_arm.get("steward") or {}).get("session_id") !=
                    (arm.get("steward") or {}).get("session_id")):
            return False
        if _settle_closed_watch(
                watch_id, current_arm, evidence=recipient_census, lock_held=True):
            return True
        arm = current_arm
        os.set_inheritable(lock_fd, True)
        server = arm.get("server") or "default"
        import peer_obligations
        env = _herdr_env_for_server(server)
        script, child_env, binding = peer_obligations.service_script(
            "utilities/peer-steward.py", service_current, environ=env)
        argv = [sys.executable, str(script), *_watch_observer_duty_argv(
            watch_id, arm, rearm_generation=int(arm.get("observer_generation", 1)),
            lock_fd=lock_fd, service_current=binding)]
        if child_env is not None:
            env = child_env
        # Record the generation this observer will run under before it exists.
        # A spawner killed right after the spawn then leaves only the watcher
        # identity unwritten, and the observer names itself; the arm still
        # matches the argv a later release takeover expects.
        ledger = dict(arm)
        ledger["observer_generation"] = int(arm.get("observer_generation", 1)) + 1
        ledger["rearm_count"] = int(arm.get("rearm_count", 0)) + 1
        # A reattached watch keeps its protocol: lowering a native (3) arm to 2 would
        # make every later observer read it as a legacy arm and stay unknown forever.
        ledger["observer_protocol"] = max(2, int(arm.get("observer_protocol", 0) or 0))
        _write_json_atomic(paths.arm, ledger)
        # Opened last: nothing that can fail before the spawn holds it open.
        log_fd = os.open(str(paths.log), os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
        try:
            # As in `cmd_watch`: a wake sent before the observer installs its
            # handler stays pending instead of killing it.
            watcher_signal_mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGUSR1})
            try:
                proc = subprocess.Popen(
                    argv, stdin=subprocess.DEVNULL, stdout=log_fd, stderr=subprocess.STDOUT,
                    start_new_session=True, close_fds=True, pass_fds=(lock_fd,),
                    cwd=str(paths.arm.parent), env=env,
                )
                end_with_test(proc)
            finally:
                signal.pthread_sigmask(signal.SIG_SETMASK, watcher_signal_mask)
        finally:
            os.close(log_fd)
        # Re-read: the observer may have written the session it took meanwhile.
        current_arm = _read_json(paths.arm)
        updated = dict(current_arm if isinstance(current_arm, dict) else ledger)
        updated["watcher"] = {"pid": proc.pid, "pid_start": process_start_ticks(proc.pid) or ""}
        _write_json_atomic(paths.arm, updated)
        return True
    except (OSError, TypeError, ValueError, subprocess.SubprocessError):
        return False
    finally:
        os.close(lock_fd)


def _ensure_watch_observers(*, service_current=None, entries=None):
    root = _watch_root()
    recipient_census = _WatchCloseEvidence()
    try:
        for watch_id, _snapshot_arm in (_watch_entries(root) if entries is None else entries):
            paths = _watch_paths(watch_id, root)
            if paths.receipt.exists():
                continue
            # The pass snapshot selects work only. Re-read the current arm so
            # replacement and reattachment use the latest sealed watch intent.
            arm = _read_json(paths.arm)
            if not isinstance(arm, dict) or arm.get("watch_id") != watch_id:
                continue
            if paths.receipt.exists():
                continue
            if _settle_closed_watch(watch_id, arm, root, evidence=recipient_census):
                continue
            if _settle_terminal_watch_if_unobserved(watch_id, arm, root):
                continue
            if _watcher_present(arm):
                binding = peer_obligations.validate_service_binding(service_current)
                watcher = arm.get("watcher") or {}
                agent = arm.get("agent") or {}
                if not binding or not watcher.get("pid_start"):
                    continue
                accepted_argvs = _watch_observer_takeover_argvs(watch_id, arm)
                if not accepted_argvs:
                    continue
                replaced = peer_obligations.replace_managed_observer(
                    watcher.get("pid"), watcher.get("pid_start"),
                    _watch_paths(watch_id, root).lock,
                    "utilities/peer-steward.py",
                    accepted_argvs[0],
                    binding, lock_fd_option="--lock-fd",
                    exact_arguments=True, argument_variants=accepted_argvs[1:],
                )
                if replaced != "replaced":
                    continue
            if not _watcher_present(arm):
                _spawn_watch_observer(watch_id, arm, service_current=service_current,
                                      recipient_census=recipient_census)
    finally:
        pass


def undelivered_watch_rows(entries=None, root=None, *, deadline=None):
    """This session's watch receipts that nobody acknowledged and no queued
    exact notice carries: `status --undelivered` and the Claude prompt sweep.

    Only watches with a receipt whose recipient can be this session reach the
    per-watch status read (`_receipt_watch_entries`), and each seat ledger is
    parsed once per call, so the cost follows this session's watches instead
    of every session's.

    ``deadline`` (``time.monotonic()``) bounds a hook. Watches it did not reach
    stay un-acked for the next prompt, the Stop path and the asyncRewake hook;
    when it cuts the queued-notice read short nothing is listed, because an
    unproven notice could show the same receipt twice.
    """
    root = root or _watch_root()
    sid, harness = _current_session_identity()
    rows, seat_holders = [], {}
    try:
        import session_tidy
        one_ledger_read = session_tidy.seat_ledger_read_scope()
    except Exception:  # noqa: BLE001 - without the shared cache each read happens as before
        one_ledger_read = contextlib.nullcontext()
    with one_ledger_read:
        if entries is None:
            entries = _receipt_watch_entries(root, sid, harness, seat_holders)
        for watch_id, arm in entries:  # newest arm first
            if deadline is not None and time.monotonic() >= deadline:
                break
            if not _watch_may_reach(watch_id, arm, sid, harness, seat_holders):
                continue
            row = _status_entry(watch_id, arm, root)
            recipient = row.get("recipient") or {}
            if (row["state"] == "receipt" and recipient.get("session_id") == sid
                    and recipient.get("harness") == harness and not _notice_deciding(watch_id, arm, root)):
                rows.append(_with_notice_head(row, arm))
    if not rows:
        return rows
    # A queued exact native notice owns the display/ACK path for its receipt.
    # One read of this recipient's queued rows instead of one per receipt.
    try:
        queued = {ref for pending in peer_message._pending_rows(
                      recipient={"harness": harness, "session_id": sid}, deadline=deadline)
                  for ref in pending.get("refs") or () if isinstance(ref, str)}
    except Exception:  # noqa: BLE001 - as before: an unreadable queue never hides a receipt
        queued = set()
    if deadline is not None and time.monotonic() >= deadline:
        return []
    return [row for row in rows if f"peer-watch:{row['watch_id']}" not in queued]


def _with_notice_head(row, arm):
    """The status row of a watch with its notice's first line, for a carrier that shows this receipt."""
    if row["state"] == "receipt":
        row["notice_head"] = watch_head_line(arm, {"state": row.get("receipt_state"), "agent": row.get("agent")})
    return row


def _notice_deciding(watch_id, arm, root):
    """A panel watch's first receipt whose observer is still arming its second watch, so what its notice adds is not
    written yet (`notice_lines`): the OpenCode sweep lists it a pass later, never later than half a minute on."""
    if not (isinstance(arm, dict) and arm.get("wake") == "opencode" and arm.get("again") and "notice_lines" not in arm):
        return False
    done = str((_read_json(_watch_paths(watch_id, root).receipt) or {}).get("done_ts") or "")
    try:
        return time.time() - calendar.timegm(time.strptime(done, "%Y-%m-%dT%H:%M:%SZ")) < 30
    except ValueError:
        return False


def cmd_status(args):
    root = _watch_root()
    if args.undelivered and not args.watch:
        # The same bounded read as the prompt sweep; not every arm.
        entries = None
    else:
        entries = _watch_entries(root)
    if args.watch:
        entries = [(w, a) for w, a in entries if w == args.watch]
    if args.undelivered:
        rows = undelivered_watch_rows(entries, root)
    else:
        rows = [_status_entry(w, a, root) for w, a in entries]
        if args.watch:  # one watch, asked by the carrier that shows its receipt
            rows = [_with_notice_head(row, arm) for row, (_w, arm) in zip(rows, entries)]
    peer_rows, peer_omitted, peer_error = [], 0, None
    if not args.watch:
        try:
            sid, harness = _current_session_identity()
            peer_rows, peer_omitted = _peer_status_rows(sid, harness)
        except Exception as exc:  # noqa: BLE001 - peer facts never break watch output
            peer_rows, peer_omitted, peer_error = [], 0, type(exc).__name__
    if args.json:
        payload = {"watch_root": str(root), "watches": rows}
        if not args.watch:
            payload["peer_messages"] = peer_rows
            payload["peer_messages_omitted"] = peer_omitted
            if peer_error is not None:
                payload["peer_messages_error"] = peer_error
        print(json.dumps(payload, ensure_ascii=False))
        return 0
    for row in rows:
        agent = row["agent"] or {}
        print(
            _typed_line(
                row["receipt_state"] or row["state"], agent.get("harness", "-"),
                agent.get("session_id", "-"), agent.get("name", row["target"]),
                agent.get("pane", "-"),
            )
            + f" watch_id={row['watch_id']} receipt={row['receipt']}"
        )
    for entry in peer_rows:
        print(_peer_status_line(entry))
    if peer_omitted:
        print(f"peer-message omitted={peer_omitted}")
    return 0


def cmd_rearm(args):
    root = _watch_root()
    watch_id = args.watch_id
    paths = _watch_paths(watch_id, root)
    arm = _read_json(paths.arm)
    if arm is None and not paths.receipt.exists():
        print(f"watch_id={watch_id} state=unknown receipt={paths.receipt}")
        return 0
    # No claim bookkeeping here: `cmd_watch` holds the dedupe lock, sees that the
    # claimed watch is dead with no receipt, and reclaims the key itself.
    alive = paths.receipt.exists() or _watcher_present(arm)
    observer = alive or _spawn_watch_observer(watch_id, arm)
    pending = _read_json(paths.observation) or {}
    if paths.receipt.exists():
        state = "already-done"
    elif pending.get("state") == "terminal_pending":
        # An ending watch (any reason) only settles; its observer, live or restarted, ends it.
        state = f"pending reason={pending.get('reason')}"
    elif not observer:
        state = "pending reason=observer-restart-unavailable"
    else:
        # Restore execution first; relation bookkeeping must not delay recovery.
        arm = _read_json(paths.arm) or arm
        _restore_watch_role(watch_id, arm)
        print(_already_armed_line(watch_id, arm, paths).replace(
            "state=already-armed", "state=alive" if alive else "state=rearmed"))
        return 0
    print(f"watch_id={watch_id} state={state} receipt={paths.receipt}")
    return 0


def cmd_join(args):
    """Print the watch's receipt; the steward that received it here has it delivered.

    The undelivered sweep (`status --undelivered` and the Claude/Codex/OpenCode callers of
    it) lists receipts nobody acknowledged. A receipt the steward read through its own
    `join` is acknowledged by the same exact-recipient ACK, silently, so the next turn does
    not hand the same change over again. A caller that is not the recipient changes nothing.
    The rewake hook passes `--no-ack`: it joins on the steward's behalf and acks only after
    its own display, so a receipt it could not show stays for the sweep.
    """
    args.joined_receipt = False
    rc = _watch_cmd_join(args)
    if getattr(args, "joined_receipt", False) and not getattr(args, "no_ack", False):
        try:
            session_id, harness = _current_session_identity()
            import dispatch_seat_handover as handover
            if handover.acknowledge_watch(args.watch_id, harness, session_id, "join") in {
                    "created", "already"}:
                peer_message.settle_watch_transfers(args.watch_id, harness, session_id)
        except Exception:  # noqa: BLE001 - an unproven ACK leaves the receipt for the sweep
            pass
    return rc


def cmd_ack(args):
    """Publish or validate the shared exact-recipient ACK before settling its ref."""
    session_id, harness = _current_session_identity()
    import dispatch_seat_handover as handover
    outcome = handover.acknowledge_watch(args.watch_id, harness, session_id, args.carrier)
    if outcome == "created":
        peer_message.settle_watch_transfers(args.watch_id, harness, session_id)
        print(f"watch_id={args.watch_id} ack=created carrier={args.carrier}")
    elif outcome == "already":
        peer_message.settle_watch_transfers(args.watch_id, harness, session_id)
        print(f"watch_id={args.watch_id} ack=already")
    elif outcome == "not-recipient":
        print(f"watch_id={args.watch_id} ack=not-recipient")
    else:
        print(f"watch_id={args.watch_id} ack=failed reason=unresolved-recipient", file=sys.stderr)
    return 0


def _agent_state(target):
    """(9) state word and pane id for `target` via one `herdr agent get`
    (never raises). The pane is what the ledger keeps: herdr's own server log
    records `cli:agent:prompt` with no target and no caller (measured
    2026-09-06, 324 such rows), so the wrapper's row is the only attribution."""
    state, agent, _code, _reason = _interpret_payload(_run_herdr_get(target), target)
    pane = agent.get("pane") if isinstance(agent, dict) else None
    return state, (pane if pane and pane != "-" else None)


def _herdr_prompt(target, text, *, wait, timeout_ms, start_aware=False):
    """One external herdr prompt write.

    With `start_aware`, an `execve` failure is reported as `herdr-not-started`
    (nothing reached the pane, so its carrier may retry); every later failure,
    including a timeout, may already have typed and stays ambiguous. Only the
    ordinary native-submission call sites ask for that distinction; the plain
    call keeps the existing single-shot contract for every other caller.
    """
    if terminal_surface.is_tmux_pane(target):
        return _tmux_prompt(target, text, wait=wait, timeout_ms=timeout_ms, start_aware=start_aware)
    cmd = _herdr_argv("agent", "prompt", target, text)
    if wait:
        cmd += ["--wait", "--until", "working", "--timeout", str(timeout_ms)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=timeout_ms / 1000 + 15)
    except subprocess.TimeoutExpired:
        return None, None
    except OSError as exc:
        if start_aware and exc.errno in _EXEC_NEVER_STARTED_ERRNOS:
            return None, {"error": {"code": "herdr-not-started"}}
        return None, None
    except subprocess.SubprocessError:
        return None, None
    return proc.returncode, _herdr_prompt_payload(proc.stdout, proc.stderr)


def _prompt_foreground(pane, harness, *, info=None):
    """Prompt-only foreground lifetime, including a native child of a group wrapper.

    The agent may be the pane's root process (tmux ``new-session "claude"``), so it
    can be the same pid as ``shell_pid``; the argv basename already rules out a shell."""
    info = info if info is not None else _retire_pane_info(pane)
    if not isinstance(info, dict):
        return None
    wrapped, observed = _wrapped_foreground(pane, harness, info)
    if observed:
        return wrapped
    found = []
    for process in info.get("foreground_processes", ()):
        pid = process.get("pid") if isinstance(process, dict) else None
        actual = _retire_process_record(pid) if type(pid) is int and pid > 0 else None
        argv = (actual or {}).get("argv") or []
        if (actual and argv and os.path.basename(argv[0]) == harness
                and actual.get("group") == info.get("foreground_process_group_id")):
            found.append({"pid": pid, **actual, "shell_pid": info.get("shell_pid"),
                          "shell_start": _proc_start_ticks(info.get("shell_pid"))})
    return found[0] if len(found) == 1 else None


def _prompt_foreground_proof(pane, harness, expected_sid):
    info = _retire_pane_info(pane)
    foreground = _prompt_foreground(pane, harness, info=info)
    if not foreground:
        return None
    attachment = foreground.get("attachment")
    # The shared wrapped foreground already checked native selection and the
    # final attachment. Keep that one result through the existing effect guard.
    if (foreground.get("session_id") != expected_sid if attachment else
            _prompt_process_session(pane, harness, info) != (expected_sid, None)):
        return None
    pid, start = foreground["pid"], foreground["start"]
    if _proc_start_ticks(pid) != start:
        return None
    namespace = process_namespace_identity(pid)
    try:
        if (not namespace or namespace != process_namespace_identity()
                or _proc_start_ticks(pid) != start
                or not attachment and _prompt_process_session(pane, harness, info) != (expected_sid, None)):
            return None
    except OSError:
        return None
    proof = {"pid": pid, "start": start, "pid_namespace": namespace, "session_id": expected_sid}
    if attachment:
        proof["attachment"] = dict(attachment)
    return proof


def _native_idle_prompt_guard(target, harness, expected_sid, expected_pane,
                              expected_foreground=None, fresh_ok=False):
    """Prove the exact idle Claude/OpenCode TUI and empty composer before one prompt send."""
    state, ident, _code, reason = _retire_target(target)
    if (reason or ident.get("harness") != harness
            or ident.get("pane") != expected_pane):
        return reason or "target-identity-changed", None
    current, identity_error = _prompt_current_candidate(
        expected_pane, expected_harness=harness, expected_sid=expected_sid,
        require_process_session=True, target_observation=(state, ident))
    if current is None:
        return identity_error or "target-identity-unverified", None
    from session_tidy_clear import peer_input_state
    state, _source = _effective_retire_state(state, ident)
    state = peer_input_state(harness, expected_sid, expected_pane, state)
    # A Codex thread with no first turn has no state yet; its empty composer,
    # checked below, is the evidence that it is waiting for input.
    settled = ("idle", "done", "unknown") if fresh_ok else ("idle", "done")
    if state not in settled:
        return "native-state-" + str(state), None
    current_state, current_pane = _agent_state(target)
    current_state, _source = _effective_retire_state(current_state, ident)
    current_state = peer_input_state(harness, expected_sid, expected_pane, current_state)
    if current_state not in settled or current_pane != expected_pane:
        return "target-state-changed", None
    if current_state == "unknown":
        current_state, state = "idle", "idle"
    readiness = _pane_readiness(target, current_state, expected_harness=harness,
                                expected_sid=expected_sid, expected_pane=expected_pane,
                                purpose="input", target_observation=(current_state, ident),
                                native_session_id=current["_native_session_id"])
    if readiness.state != "ready":
        return readiness.reason or "target-identity-unverified", None
    proof = _prompt_foreground_proof(expected_pane, harness, expected_sid)
    if proof is None:
        return "foreground-unverified", None
    if expected_foreground is not None and proof != expected_foreground:
        return "target-process-changed", None
    refusal = _tmux_input_refusal(expected_pane)
    if refusal:
        return refusal, None
    lines = _read_screen(expected_pane)
    if lines is None:
        return "screen-unavailable", None
    screen_reason = _screen_ready(harness, lines)
    if screen_reason:
        return screen_reason, None
    return None, proof


def _form_open(target):
    """Compatibility wrapper for the shared observed-harness screen classifier."""
    harness, _sid, _name = _resolve_target(target)
    return _blocking_screen_for_target(target, harness) is not None


def _blocking_screen_for_target(target, harness, *, window=15):
    if terminal_surface.is_tmux_pane(target):
        tmux = _tmux_surface(target)
        return _blocking_screen(harness, _screen_lines((tmux.read_visible(target) if tmux else "") or ""),
                                window=window)
    try:
        proc = subprocess.run(_herdr_argv("agent", "read", target, "--source", "visible"),
                              capture_output=True, text=True, timeout=_herdr_get_timeout())
    except (OSError, subprocess.SubprocessError):
        return None
    return _blocking_screen(harness, _screen_lines(proc.stdout or ""), window=window)


def _bottom_form_tokens(target, window=15):
    """Compatibility wrapper for the shared classifier's trailing-row window."""
    harness, _sid, _name = _resolve_target(target)
    return _blocking_screen_for_target(target, harness, window=window) is not None


def _pane_readiness(target, state, *, expected_harness=None, expected_sid=None, expected_pane=None,
                    purpose="completion", target_observation=None, pane_info=None,
                    native_session_id=None, registry_append_only=False, read_context=None,
                    server=None, authority_out=None, selected_authority=None,
                    unselected_seat=None, stays=None):
    """Use the shared projection with exact native identity and registered bindings.

    Before a harness's first input herdr reports no session, and for a Codex TUI
    on the shared app-server it may never report one. The session the pane's
    foreground process proves is then the pane's own (Codex 0.162 opens its
    thread at start) and keeps the bound-work checks; a pane with neither is
    exact by pane and shell birth: nothing can be bound to it, so its native
    turn decides. A caller holding a session needs that proof to name it.

    ``unselected_seat`` is a retire's booked foreground when it booked an unselected
    seat (:func:`_unselected_seat`). Re-read now, that same seat in the same shell
    birth still has had no turn, so its ``unknown`` is no turn here too; a selected
    seat's ``unknown`` and the bound-work checks stay as they are.

    ``stays`` (a list), for a window that goes on on another server: it takes the bound
    work that goes on here without the window (``peer_obligations.without_window``),
    and that work holds the window no more."""
    try:
        if authority_out is not None:
            authority_out.update(rows=[], handover_keys=[])
        if target_observation is None:
            observed_state, ident, _code, _reason = _retire_target(target)
        else:
            observed_state, ident = target_observation
        harness, sid, pane = ident.get("harness"), ident.get("session_id"), ident.get("pane")
        native_pid, native_start = ident.get("native_pid"), ident.get("native_start")
        native_exact = (type(native_pid) is int and native_pid > 1
                        and isinstance(native_start, str) and bool(native_start))
        if pane_info is not None:
            info = pane_info
        elif native_exact:
            info = {"shell_pid": native_pid,
                    "foreground_processes": [{"pid": native_pid}]}
        else:
            info = _retire_pane_info(pane) if pane and pane != "-" else None
        if sid == "-" and native_session_id is None and isinstance(info, dict):
            proven = _proven_session(info["foreground_processes"], harness)
            if proven and expected_sid in {None, "-", proven}:
                sid, expected_sid = proven, None
        if isinstance(native_session_id, str) and peer_message.usable_session_id(native_session_id):
            sid = native_session_id
        if (observed_state == "unknown" and sid == ident.get("session_id") and isinstance(info, dict)
                and _unselected_seat(ident, unselected_seat)
                and info.get("shell_pid") == unselected_seat.get("shell_pid")
                and _proc_start_ticks(info.get("shell_pid")) == unselected_seat.get("shell_start")):
            observed_state = "idle"
        foreground = ({"pid": native_pid, "start": native_start, "session_id": sid}
                      if native_exact else
                      _prompt_foreground(pane, harness, info=info)
                      if native_session_id is not None and isinstance(info, dict) else None)
        native_source = "herdr-corroboration"
        native_turn = observed_state
        if native_session_id is not None:
            native_source = "native-foreground-identity"
        native_ident = {"server": server or _HERDR_SESSION or "default",
                        "pane": pane, "harness": harness, "session_id": sid}
        native = (_native_opencode_turn(native_ident) if native_session_id is None else
                  _native_opencode_turn(native_ident, foreground=foreground)
                  if foreground is not None else None)
        if isinstance(native, dict) and native.get("status") in {"idle", "working", "blocked"}:
            native_turn = native["status"]
            native_source = "opencode-session-status"
        unbound = sid == "-" and expected_sid in {None, "-"} and isinstance(info, dict)
        shell_start = (native_start if native_exact else
                       _proc_start_ticks(info.get("shell_pid"))
                       if isinstance(info, dict) else None)
        birth = (f"{info['shell_pid']}:{shell_start}"
                 if isinstance(info, dict) and shell_start else "")
        exact = (
            observed_state not in {"herdr-unavailable", "agent-not-found", "unknown"}
            and harness in {"claude", "codex", "opencode"}
            and (unbound or (isinstance(sid, str) and sid and sid != "-"))
            and isinstance(pane, str) and pane and pane != "-"
            and bool(birth)
            and (native_session_id is None or foreground is not None)
            and (not foreground or foreground.get("session_id", sid) == sid)
            and (expected_harness is None or harness == expected_harness)
            and (expected_sid is None or sid == expected_sid)
            and (expected_pane is None or pane == expected_pane)
        )
        execution_ids = peer_obligations.execution_attempts_for_processes(
            info.get("foreground_processes", ()) if isinstance(info, dict) else ())
        bound, binding_state = (), "observed"
        if not unbound or execution_ids:
            registry_append_only = registry_append_only or bool(
                read_context and read_context.registry_append_only)
            if read_context is None:
                from peer_read_context import PeerReadContext
                read_context = PeerReadContext(registry_append_only=registry_append_only)
            # One answer is one look: every row of it follows its holder through the same lineage
            # observation and reads the same /proc walk. The next answer looks again.
            with read_context.pinned_lineage(), _observation_process_scope():
                bound, binding_state = peer_obligations.bound_work_for_pane(
                    pane or "", harness or "", sid or "",
                    execution_attempt_ids=execution_ids,
                    include_parent=purpose != "input",
                    retiring=purpose == "retire",
                    read_context=read_context,
                    registry_append_only=registry_append_only,
                    authority_out=authority_out,
                    selected_rows=(selected_authority.get("rows")
                                   if isinstance(selected_authority, dict) else None),
                    expected_handover_keys=(selected_authority.get("handover_keys")
                                            if isinstance(selected_authority, dict)
                                            else None))
            if stays is not None:
                bound, stays[:] = peer_obligations.without_window(bound)
        return peer_obligations.pane_readiness(
            server=server or _HERDR_SESSION or "default", pane=pane or "",
            harness=harness or "", session_id="" if unbound else sid or "", pid_birth=birth,
            identity_verified=exact, native_turn=native_turn,
            bound_work=bound, bindings_state=binding_state,
            provenance=(("target", target), ("observed_state", observed_state),
                        ("native_status_source", native_source)),
            purpose=purpose,
        )
    except Exception:
        return peer_obligations.pane_readiness(
            server=server or _HERDR_SESSION or "default", pane="", harness="",
            session_id="", pid_birth="", identity_verified=False,
            native_turn="unknown", bindings_state="unknown",
            provenance=(("target", target),))


def _watch_shared_readiness(target, native_state, arm, expected, server):
    """Consume a cached runner result and recheck only current target lineage."""
    identity = _watch_readiness_identity(arm, native_state)
    if identity is None:
        return SimpleNamespace(state="unknown", reason="shared-readiness-identity-unavailable")
    try:
        result = shared_readiness.target_result(
            peer_obligations.ObligationStore().root, identity)
    except (OSError, ValueError, RuntimeError):
        result = None
    if result is None:
        return SimpleNamespace(state="unknown", reason="shared-readiness-unavailable")
    return _watch_readiness_result(target, native_state, identity, result, server)


def _watch_readiness_result(target, native_state, identity, result, server, *,
                            require_authority=False, authority_lock_held=False,
                            deadline=None):
    """Recheck readiness against the same exact native PID birth and SID."""
    state = result.get("state", "unknown")
    reason = result.get("reason", "shared-readiness-pending")
    if state != "ready":
        return SimpleNamespace(state=state, reason=reason)
    expected_pid = identity.get("shell_pid")
    expected_start = str(identity.get("shell_start") or "")
    try:
        payload = native_agent(identity.get("harness"), identity.get("session_id"),
                               pane=identity.get("pane"), server=server)
        current = (payload or {}).get("result", {}).get("agent") if isinstance(payload, dict) else None
    except Exception:
        current = None
    if (not isinstance(current, dict) or current.get("agent_status") not in {"idle", "done"}
            or current.get("agent") != identity.get("harness")
            or (current.get("agent_session") or {}).get("value") != identity.get("session_id")
            or current.get("pane_id") not in {identity.get("pane"), "-"}
            or current.get("pid") != expected_pid
            or str(current.get("pid_start") or "") != expected_start
            or current.get("pid_namespace") != process_namespace_identity()):
        return SimpleNamespace(state="unknown", reason="shared-readiness-native-identity-changed")
    native_identity = {
        "harness": identity["harness"], "session_id": identity["session_id"],
        "pane": identity["pane"], "native_pid": expected_pid,
        "native_start": expected_start, "pid": expected_pid,
        "pid_start": expected_start, "pid_namespace": current.get("pid_namespace"),
    }
    current_identity = {
        "server": server, "pane": identity["pane"],
        "harness": identity["harness"], "session_id": identity["session_id"],
        "pid_birth": f"{expected_pid}:{expected_start}",
    }
    from peer_read_context import PeerReadContext
    authority = result.get("authority") if require_authority else None
    if require_authority and not shared_readiness.valid_watch_authority(authority):
        return SimpleNamespace(state="unknown", reason="shared-readiness-authority-unavailable")

    def classify(selected=None):
        readiness = _pane_readiness(
            target, native_state, expected_harness=identity["harness"],
            expected_sid=identity["session_id"], expected_pane=identity["pane"],
            target_observation=(current["agent_status"], native_identity),
            native_session_id=identity["session_id"], registry_append_only=True,
            read_context=PeerReadContext(registry_append_only=True),
            selected_authority=selected, server=server)
        readiness_identity = dict(getattr(readiness, "identity", ()) or ())
        if readiness_identity and not _watch_readiness_fields_match(
                current_identity, readiness_identity):
            return SimpleNamespace(state="unknown", reason="shared-readiness-identity-changed")
        return SimpleNamespace(state=readiness.state, reason=readiness.reason,
                               identity=tuple(current_identity.items()))

    if not require_authority:
        return classify()
    if authority_lock_held:
        return classify(authority)
    try:
        with _watch_transition_authority_lock(identity, server, deadline=deadline):
            return classify(authority)
    except (_WatchDeadlineExpired, _WatchTransitionLockBusy):
        raise
    except (OSError, ValueError, RuntimeError):
        return SimpleNamespace(state="unknown", reason="shared-readiness-authority-lock-unavailable")


def _watch_transition_readiness(target, native_state, arm, expected, server,
                                watch_id, paths, *, authority_lock_held=False,
                                deadline=None):
    """Require a fresh runner authority read before this watch can publish ready.

    The long-lived target projection is only a trigger. The observer writes a
    token into its existing observation, while still owning the watch lock;
    the existing runner returns a separate small response after re-reading
    bound work and its mutable completion evidence in the shared pass.
    """
    identity = _watch_readiness_identity(arm, native_state)
    if identity is None:
        return SimpleNamespace(state="unknown", reason="shared-readiness-identity-unavailable")
    root = peer_obligations.ObligationStore().root
    observation = _read_json(paths.observation) or {}
    native = observation.get("native_wait") or {}
    if (native.get("state") != "result"
            or native.get("agent_state") != native_state):
        return SimpleNamespace(state="unknown", reason="shared-readiness-native-result-changed")
    request = observation.get("readiness_transition")
    consumer_start = process_start_ticks(os.getpid())
    consumer = {"pid": os.getpid(), "pid_start": str(consumer_start or "")}
    if not consumer["pid_start"]:
        return SimpleNamespace(state="unknown", reason="shared-readiness-consumer-unverified")

    def request_refresh():
        token = os.urandom(16).hex()
        request = {"token": token, "identity": identity, "consumer": consumer,
                   "requested_at": time.time()}
        updated = {**observation, "readiness_transition": request}
        updated.pop("readiness_contention", None)
        try:
            shared_readiness.clear_watch_transition(root, watch_id)
        except (OSError, ValueError):
            return SimpleNamespace(state="unknown",
                                   reason="shared-readiness-refresh-unavailable")
        _publish_observation(paths, updated)
        # A missing response stays pending and reuses this exact request.
        _wake_shared_runner(root)
        return SimpleNamespace(state="pending", reason="shared-readiness-revalidating")

    if (isinstance(request, dict) and request.get("identity") == identity
            and request.get("consumer") == consumer
            and isinstance(request.get("token"), str) and request.get("token")):
        fresh = shared_readiness.watch_transition_result(
            root, watch_id, identity, request["token"])
        if fresh is None:
            return SimpleNamespace(state="pending", reason="shared-readiness-revalidating")
        try:
            result = _watch_readiness_result(
                target, native_state, identity, fresh, server,
                require_authority=True, authority_lock_held=authority_lock_held,
                deadline=deadline)
        except _WatchDeadlineExpired:
            return SimpleNamespace(state=_WATCH_RECEIPT_EXPIRED,
                                   reason="watch-deadline")
        except _WatchTransitionLockBusy:
            if deadline is not None and time.monotonic() >= deadline:
                return SimpleNamespace(state=_WATCH_RECEIPT_EXPIRED,
                                       reason="watch-deadline")
            _watch_note_transition_lock_contention(root, watch_id, paths)
            return SimpleNamespace(state="pending",
                                   reason="shared-readiness-authority-lock-busy")
        if deadline is not None and time.monotonic() >= deadline:
            return SimpleNamespace(state=_WATCH_RECEIPT_EXPIRED,
                                   reason="watch-deadline")
        return result

    cached = _watch_shared_readiness(target, native_state, arm, expected, server)
    if cached.state != "ready":
        if cached.reason == "shared-readiness-unavailable":
            # A fresh native result can be the first accepted readiness duty
            # in this state root. Carry this watcher's selected endpoint and
            # identity into the existing runner's first classification pass.
            return request_refresh()
        return cached
    return request_refresh()


def _watch_publish_ready_receipt(target, native_state, arm, expected, server,
                                 watch_id, paths, receipt, *, deadline=None):
    """Refresh mutable authority and publish the receipt under its writer locks."""
    reason = "shared-readiness-authority-lock-unavailable"
    readiness_pending = False
    if deadline is not None and time.monotonic() >= deadline:
        return _WATCH_RECEIPT_EXPIRED
    try:
        identity = _watch_readiness_identity(arm, native_state)
        if identity is None:
            reason = "shared-readiness-identity-unavailable"
            raise ValueError(reason)
        with _watch_transition_authority_lock(identity, server, deadline=deadline):
            if deadline is not None and time.monotonic() >= deadline:
                return _WATCH_RECEIPT_EXPIRED
            readiness = _watch_transition_readiness(
                target, native_state, arm, expected, server,
                watch_id, paths, authority_lock_held=True, deadline=deadline)
            if deadline is not None and time.monotonic() >= deadline:
                return _WATCH_RECEIPT_EXPIRED
            if readiness.state != "ready":
                reason = readiness.reason or "shared-readiness-pending"
                readiness_pending = readiness.state == "pending"
            else:
                if deadline is not None and time.monotonic() >= deadline:
                    return _WATCH_RECEIPT_EXPIRED
                _write_json_atomic(paths.receipt, receipt)
                return True
    except _WatchDeadlineExpired:
        return _WATCH_RECEIPT_EXPIRED
    except _WatchTransitionLockBusy:
        if deadline is not None and time.monotonic() >= deadline:
            return _WATCH_RECEIPT_EXPIRED
        _watch_note_transition_lock_contention(
            peer_obligations.ObligationStore().root, watch_id, paths)
        return _WATCH_RECEIPT_CONTENDED
    except (OSError, ValueError, RuntimeError):
        if deadline is not None and time.monotonic() >= deadline:
            return _WATCH_RECEIPT_EXPIRED
    _write_watch_observation(paths, {
        **(_read_json(paths.observation) or {}),
        "state": "pending", "reason": reason, "observed_ts": _utc_now(),
    })
    return _WATCH_RECEIPT_PENDING if readiness_pending else False


def _schedule_message_obligation(row, target, pane=None, *, delay_notice_for=None, handoff_acceptance=False,
                                 delivery_ended=False):
    """Persist exact transport ownership without copying the sealed message body."""
    sender = row.get("from") or {}
    binding = peer_message.pending_delivery_binding(row)
    recipient = (binding or {}).get("recipient") or row.get("to") or {}
    sid = recipient.get("session_id")
    harness = recipient.get("harness")
    identity = {"server": _herdr_session() or "default", "pane": pane or "",
                "harness": harness or "", "session_id": sid or ""}
    pane_bound = peer_message._valid_pane_bound_endpoint(row.get("to"))
    if harness == "codex" or pane_bound or peer_message._unresolved_target(recipient):
        import peer_address
        address = row.get("original_target") or recipient.get("name")
        # An explicit pane the caller proved for this recipient wins over the
        # row's original address; both are fail-closed at delivery time.
        effective = pane if peer_address.is_pane_address(pane) else address
        if peer_address.is_pane_address(effective):
            identity.update(pane=effective, server=row.get("server") or identity["server"])
            if peer_address.is_herdr_pane_address(effective):
                identity["namespace"] = row.get("namespace") or peer_address.caller_endpoint(
                    server=_herdr_session(), namespace=_peer_namespace())["socket"]
    intent = {"ref": row.get("ref"), "body_digest": row.get("body_sha256"),
              "target": target, "from": sender,
              # A row that went on to a background session still names the old id: the duty
              # keeps the row's own target, and its receipt names who took it.
              "to": (row.get("to") if ((binding or {}).get("parked_from") or pane_bound and not handoff_acceptance)
                     else recipient),
              "refs": list(row.get("refs") or []),
              "delay_notice_for": delay_notice_for or ""}
    if delivery_ended:
        intent["delivery_ended"] = True
    if row.get("producer_binding") is not None:
        intent["producer_binding"] = dict(row["producer_binding"])
    if handoff_acceptance:
        intent["handoff_acceptance"] = True
    try:
        duty = peer_obligations.ObligationStore().create(
            _message_obligation_id(row["ref"] + ("-accept" if handoff_acceptance else "")), "message", identity, intent)
        peer_obligations.ensure_normal_runner()
        return duty
    except (OSError, ValueError, peer_obligations.ObligationError):
        return None


def _sender_notice_target(row):
    """The sender a "not delivered" notice about ``row`` can address, else None."""
    refs = row.get("refs") or []
    if (not isinstance(row.get("ref"), str) or
            any(isinstance(value, str) and value.startswith("delay-notice:")
                for value in refs)):
        return None
    if peer_message._is_self_watch_notice(row):
        # The steward's own watch receipt: a sender notice to itself would be a
        # second message about the same event. Its delivery duty is untouched.
        return None
    sender = row.get("from") or {}
    if not (peer_message._valid_transfer_endpoint(sender)
            or peer_message._valid_pane_bound_endpoint(sender)):
        # A sender with no address (runtime, unknown) cannot receive a notice.
        # The original duty stays with the runner; its settlement is the result.
        return None
    return sender


def _undelivered_notice_body(closed):
    import notice_text
    why = {
        "recipient-never-found": notice_text.text(
            "notice.peer.undelivered_nobody", "no session was found at that address"),
        "recipient-ended-with-successor": notice_text.text(
            "notice.peer.undelivered_successor",
            "that session ended, and the session that followed it was not sent this"),
        "recipient-conversation-gone": notice_text.text(
            "notice.peer.undelivered_gone", "that conversation is no longer on this server"),
    }
    lines = []
    for row, kind in closed:
        to = row.get("to") or {}
        sent_at = datetime.datetime.fromtimestamp(
            float(row.get("created") or time.time()), tz=datetime.timezone.utc)
        lines.append("- ref %s → %s (%s): %s" % (
            row["ref"], to.get("name") or to.get("session_id") or row.get("original_target") or "?",
            sent_at.strftime("%Y-%m-%d %H:%M UTC"), why[kind]))
    return notice_text.text(
        "notice.peer.undelivered",
        "[notice] These peer messages you sent could not be delivered within 30 days. They are "
        "closed and will not be sent again:\n{messages}",
        messages="\n".join(lines))


def _mark_senders_told(refs):
    """Note on each message that its sender has a notice, so that the sender's own hook does not
    warn about it as well. False when one of them is held by another writer now."""
    for ref in refs:
        try:
            with peer_message.pending_lock(ref):
                row = peer_message._read_pending(ref)
                if row and not row.get("sender_notice_at"):
                    peer_message._save_pending(dict(row, sender_notice_at=time.time(),
                                                    sender_notice_receipt="delay-enqueued"))
        except ValueError:
            continue  # A damaged row is no hook's to warn about.
        except OSError:
            return False
    return True


def _ensure_sender_delay_notice(row, store=None, *, due_only=False, closed=()):
    """Persist and enqueue one normal peer message for an overdue original ref.

    ``closed`` (``row`` first) are ``(row, kind)`` of this one sender's messages that just
    closed as undeliverable: the one notice, kept under ``row``'s ref, names them all.
    ``store`` is the runner's own store, inside its read pass. Only the branch that
    writes nothing (the notice already exists) uses it, so its runner check reads the
    pass's shared active list; every branch that creates a duty keeps a fresh store
    and reads the records its own write produced."""
    original_ref, recipient = row.get("ref"), row.get("to") or {}
    sender = _sender_notice_target(row)
    if sender is None:
        return None
    notice_id = "delay-" + original_ref
    identity = {"server": _HERDR_SESSION or "default",
                "recipient_harness": sender.get("harness", ""),
                "recipient_session_id": sender.get("session_id", "")}
    try:
        default_store = peer_obligations.ObligationStore()
        existing = default_store.get(notice_id)
        if not existing:
            if row.get("sender_notice_at"):
                return None
            # The hook may have claimed the warning during the duty lookup.
            try:
                latest = peer_message._read_pending(original_ref)
            except (OSError, ValueError):
                latest = None
            if (latest or {}).get("sender_notice_at"):
                return None
            with peer_message.pending_lock(original_ref):
                try:
                    current = peer_message._read_pending(original_ref)
                except (OSError, ValueError):
                    current = None
                if (current or {}).get("state") == "received" or peer_message.handoff_message_settled(current):
                    return None
                existing = default_store.get(notice_id)
                if not existing:
                    if due_only and current is None and row.get("state"):
                        return None  # The previously read row no longer confirms the delay.
                    row = current or row
                    if row.get("sender_notice_at") or (due_only and not _sender_delay_notice_due(row)):
                        return None
                    import peer_request
                    if peer_request.suppress_sender_delay_notice(current, overdue=due_only):
                        return None
                    created = float(row.get("created") or time.time())
                    sent_at = datetime.datetime.fromtimestamp(
                        created, tz=datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
                    body = _undelivered_notice_body(closed) if closed else (
                        f"[notice] Your peer message ref {original_ref} is still pending "
                        f"delivery; it was sent at {sent_at}.")
                    held = "" if closed else peer_request.hold_words(row)
                    if held:
                        body += f" {held}."
                    if sender.get("server"):
                        # Its session is on another registered server: one bounded call takes the
                        # notice there. No duty here could deliver it, and it is not tried again.
                        if current is None:
                            return None  # Nowhere to note that it was told: every pass would tell it again.
                        row = dict(row, sender_notice_at=time.time(), sender_notice_receipt="server-notice-started")
                        peer_message._save_pending(row)
                        import peer_servers
                        peer_servers.tell_sender(_this_module(), row, body)
                        return row
                    duty = default_store.create(
                        notice_id, "message", identity,
                        {"delay_notice_for": original_ref, "target": sender.get("name") or sender.get("session_id"),
                         "body_digest": hashlib.sha256(body.encode("utf-8")).hexdigest(),
                         "body": body, "from": recipient, "to": sender,
                         # Without ``due_only`` the caller has just cancelled the delivery.
                         **({} if due_only else {"delivery_ended": True}),
                         **({"closing": [named["ref"] for named, _kind in closed]} if closed else {})})
                    # Remember the courier's claim even after its terminal duty is pruned.
                    if current and current["ref"] == original_ref:
                        peer_message._save_pending(dict(current, sender_notice_at=time.time(),
                                                        sender_notice_receipt="delay-enqueued"))
        if existing:
            shared = (store if store is not None
                      and store.state_root == default_store.state_root else None)
            if shared is None:
                peer_obligations.ensure_normal_runner()
            else:
                peer_obligations.ensure_normal_runner(_store=shared)
            return existing
        _text, notice_ref = peer_message.prepare_peer_message(
            body, recipient, sender, defer=True,
            refs=["delay-notice:" + original_ref, original_ref],
            receipt="sender-delay-notice")
        observation = dict(duty.get("observation") or {}, transfer_ref=notice_ref)
        peer_obligations.ObligationStore().update(notice_id, observation=observation)
        pending = peer_message._read_pending(notice_ref)
        if pending:
            _schedule_message_obligation(
                pending, sender.get("name") or sender.get("session_id"),
                delay_notice_for=original_ref, delivery_ended=not due_only)
        peer_obligations.ensure_normal_runner()
        return duty
    except (OSError, ValueError, OverflowError, peer_obligations.ObligationError):
        return None


def _sender_delay_s(row):
    """How long after it was made this message's sender is told that it still waits."""
    from peer_request import codex_queue_hold
    return 5 * 60 if codex_queue_hold(row) else _FLUSH_STUCK_HOURS * 3600


def _sender_delay_notice_due(row):
    seconds = _sender_delay_s(row)
    try:
        return time.time() - float(row.get("created") or time.time()) >= seconds
    except (TypeError, ValueError):
        return False


def _ensure_sender_delay_notice_if_due(row, store=None):
    if _sender_delay_notice_due(row):
        return _ensure_sender_delay_notice(row, store, due_only=True)
    return None


@contextlib.contextmanager
def _duty_endpoint(duty):
    """Address windows on the server and namespace this message duty was first made on."""
    global _HERDR_SESSION, _PEER_NAMESPACE
    old_server, old_namespace = _HERDR_SESSION, _PEER_NAMESPACE
    identity = (duty.get("intent") or {}).get("identity") or {}
    server = identity.get("server") or "default"
    _HERDR_SESSION = None if server == "default" else server
    _PEER_NAMESPACE = identity.get("namespace") or None
    try:
        yield
    finally:
        _HERDR_SESSION, _PEER_NAMESPACE = old_server, old_namespace


def _resume_message_obligation(duty, store, *, read_context=None):
    """Observe and deliver on the duty's endpoint, including unresolved addresses.

    Returns ``(duty, row, evidence)`` for a message nobody is left to take after thirty
    days, which the pass closes with its others (``_close_undeliverable``), and the same
    without evidence for one that closed but whose sender has still to be told; else None."""
    with _duty_endpoint(duty):
        return _resume_message_obligation_scoped(duty, store, read_context=read_context)


def _pass_lifetime(harness, sid, read_context):
    """``native_lifetime`` from this pass's one reading of the live sessions."""
    from peer_steward_native import end_observation, native_lifetime
    return native_lifetime(harness, sid, observation=(
        read_context.end_observation(end_observation) if read_context is not None else None))


def _pass_gone(harness, sid, read_context):
    """``native_gone`` from the same reading."""
    from peer_steward_native import end_observation, native_gone
    return native_gone(harness, sid, observation=(
        read_context.end_observation(end_observation) if read_context is not None else None))


def _closed_message(duty):
    """What a closed duty's sender is told about: its message as it is now, else as the duty sealed it."""
    intent, observation = duty["intent"], duty["observation"]
    ref = intent.get("ref") or observation.get("transfer_ref") or observation.get("ref")
    if isinstance(ref, str):
        with contextlib.suppress(OSError, ValueError):
            if row := peer_message._read_pending(ref):
                return row
    delayed = intent.get("delay_notice_for")
    return {"ref": ref, "refs": ["delay-notice:" + delayed] if delayed else intent.get("refs") or [],
            "from": intent.get("from") or {}, "to": intent.get("to") or {}, "created": duty.get("accepted_at")}


def _end_closed_duty(duty, store):
    store.update_message_checkpoint(duty["id"], expected_revision=duty.get("revision"),
                                    state="cancelled", cleanup="complete")


def _close_undeliverable(items, store, *, read_context=None):
    """Close as not delivered the messages of one pass that nobody is left to take.

    ``items`` are what ``_resume_message_obligation`` returned. The cancellation reads the row,
    the duty's age and the evidence again; what it refuses is seen again by the next pass. From
    there on no session takes the message, and its duty is open only for its sender: the next
    pass brings it here again until that sender has been told, or cannot be. What goes wrong
    with one duty or one sender stays with it."""
    closed = []
    for duty, row, evidence in items:
        with contextlib.suppress(Exception):
            identity = duty["intent"].get("identity") or {}
            if evidence is None or peer_message.cancel_message_obligation(
                    row["ref"], duty_id=duty["id"], expected_revision=duty.get("revision"),
                    identity=identity, message=row,
                    evidence={"server": identity.get("server") or "default", **evidence}) == "cancelled":
                closed.append(duty["id"])
    # A wake brings only some duties, and a notice is kept under only one of the messages it
    # names: all closed duties still open are looked at, so that each of them finds its notice.
    closed += [duty["id"] for duty in store.list(kinds={"message"})
               if peer_obligations.closed_as_undeliverable(duty)]
    senders = {}
    for duty_id in dict.fromkeys(closed):
        with contextlib.suppress(Exception):
            duty = store.get(duty_id)
            if duty["state"] in {"complete", "cancelled"}:
                continue
            row = _closed_message(duty)
            sender = _sender_notice_target(row)
            if sender is None:
                _end_closed_duty(duty, store)  # A notice itself, or nobody who could be told.
                continue
            address = (sender.get("harness"), sender.get("session_id"), sender.get("pane_id"), sender.get("server"))
            senders.setdefault(address, []).append((duty, row))
    for (harness, sid, _pane, server), group in senders.items():
        with contextlib.suppress(Exception):
            # A sender on another server is asked for there, not in this server's sessions.
            _finish_undeliverable(group, store, reachable=bool(server) or
                                  _pass_lifetime(harness, sid, read_context) != "ended"
                                  and not _pass_gone(harness, sid, read_context))


def _finish_undeliverable(group, store, *, reachable):
    """Tell one sender once which of its messages closed, then end their duties.

    A message already told of, by a notice (which names its messages in ``closing``) or by the
    sender's own hook, is left out. No duty ends before every message of the group's notices is
    marked, so whatever stops this pass, the next one makes no second notice."""
    from peer_request import suppress_sender_delay_notice
    named = {ref for _duty, row in group if (notice := store.get("delay-" + row["ref"]))
             for ref in notice["intent"].get("closing") or [row["ref"]]}
    untold = [(row, duty["observation"]["reason"]) for duty, row in group
              if row["ref"] not in named and not row.get("sender_notice_at")
              and row.get("state") != "received" and not suppress_sender_delay_notice(row)]
    if untold and reachable:
        with _duty_endpoint(group[0][0]):
            if _ensure_sender_delay_notice(untold[0][0], closed=untold) is None:
                return
        named.update(row["ref"] for row, _reason in untold)
    if not _mark_senders_told(named):
        return
    for duty, _row in group:
        _end_closed_duty(duty, store)


def _resume_message_obligation_scoped(duty, store, *, read_context=None):
    if peer_obligations.closed_as_undeliverable(duty):
        return duty, None, None
    intent = duty.get("intent") or {}
    observation = duty.get("observation") or {}
    duty_id = duty["id"]

    def checkpoint(**changes):
        nonlocal duty
        # This duty came from the current read pass. If the requested checkpoint
        # is already present, skip the lock and record reread as well as the write.
        # The message-specific CAS preserves concurrent receipts and terminal rows.
        if all(duty.get(key) == value for key, value in changes.items()):
            return duty
        duty = store.update_message_checkpoint(
            duty_id, expected_revision=duty.get("revision"),
            skip_unchanged=True, **changes)
        return duty

    target = intent.get("target")
    # Later checkpoints replace the observation but carry the minted delay
    # notice ref as "ref"; reading it keeps one notice per overdue message.
    ref = intent.get("ref") or observation.get("transfer_ref") or observation.get("ref")
    delay_for = intent.get("delay_notice_for") or ""
    if delay_for and not intent.get("delivery_ended"):
        # A delay notice follows its original duty: once that duty is settled
        # (complete or cancelled) nothing more is owed. An open, unreadable, or
        # missing original settles nothing. The notice of a cancelled delivery
        # reports that settlement, so it stays owed; so does the one whose original
        # closed as undeliverable before its sender received it.
        original = store.get(_message_obligation_id(delay_for))
        if (peer_message.handoff_delay_settled(delay_for)
                or original and original.get("state") in {"complete", "cancelled"}
                and (original.get("observation") or {}).get("reason")
                not in peer_obligations.UNDELIVERABLE_REASONS):
            checkpoint(state="complete", delivery="not-required", cleanup="complete",
                       observation={"ref": ref or "", "reason": "delay-original-settled",
                                    "original_state": original["state"]})
            return
    if delay_for and not ref:
        body = intent.get("body")
        sender, recipient = intent.get("from") or {}, intent.get("to") or {}
        if not isinstance(body, str) or not body:
            checkpoint(state="unknown", observation={"reason": "delay-notice-body-unavailable"})
            return
        try:
            _text, ref = peer_message.prepare_peer_message(
                body, sender, recipient, defer=True,
                refs=["delay-notice:" + delay_for, delay_for],
                receipt="sender-delay-notice")
            observation = {**observation, "transfer_ref": ref}
            duty = checkpoint(observation=observation)
        except (OSError, ValueError):
            checkpoint(state="unknown", observation={"reason": "delay-notice-payload-unavailable"})
            return
    if not isinstance(ref, str) or not ref:
        checkpoint(state="unknown", observation={"reason": "message-ref-unavailable"})
        return

    roots = (read_context.transfer_roots(peer_message.steward_marker_roots)
             if read_context is not None else None)

    def read_pending():
        return (peer_message._read_pending(ref, roots=roots) if roots is not None
                else peer_message._read_pending(ref))

    try:
        row = read_pending()
    except (OSError, ValueError):
        # The duty keeps the sealed request; its own record still dates the sender notice.
        if not delay_for:
            _ensure_sender_delay_notice_if_due({
                "ref": ref, "refs": intent.get("refs") or [], "from": intent.get("from") or {},
                "to": intent.get("to") or {}, "created": duty.get("accepted_at")}, store)
        checkpoint(state="unknown", observation={"ref": ref, "reason": "pending-row-unreadable"})
        return
    if row is None:
        if not intent.get("handoff_acceptance"):
            recovered = peer_message.recover_missing_pending_receipt(
                ref, intent, roots=roots, read_context=read_context)
            if recovered is not None:
                received, recipient = recovered
                if store.acknowledge_message_receipt(duty_id, received, recipient):
                    return
                checkpoint(state="unknown", observation={"ref": ref, "reason": "pending-row-missing"})
                return
        if peer_obligations.undeliverable_due(duty.get("accepted_at")):
            # With no row there is nothing left to send, and nothing to tell its sender about.
            checkpoint(state="cancelled", delivery="failed", cleanup="complete",
                       observation={"ref": ref, "reason": "pending-row-missing"})
            return
        checkpoint(state="unknown", observation={"ref": ref, "reason": "pending-row-missing"})
        return
    if peer_message.handoff_message_settled(row):
        checkpoint(state="complete", delivery="not-required", cleanup="complete",
                   observation={"ref": ref, "reason": row["handoff_settlement"]})
        return
    if peer_message._request_withdrawn(row):
        # The sender superseded or cancelled this request revision before it was
        # delivered. Close the delivery attempt; no sender notice is owed for it.
        status = peer_message.cancel_message_obligation(
            ref, duty_id=duty_id, expected_revision=duty.get("revision"),
            identity=intent.get("identity") or {}, message=row,
            evidence={"kind": "request-withdrawn",
                      "server": (intent.get("identity") or {}).get("server") or "default"})
        if status == "cancelled":
            checkpoint(state="cancelled", delivery="failed", cleanup="complete",
                       observation={"ref": ref, "reason": "request-withdrawn"})
            return

    expired = (peer_obligations.undeliverable_due(duty.get("accepted_at"))
               and not intent.get("handoff_acceptance"))

    def no_session(reason, **looked_up):
        """This address is no session: the sender's one-hour notice is owed, and after
        thirty days the duty closes. ``looked_up`` is the address to ask again then."""
        if expired:
            return duty, row, {"kind": "recipient-never-found", **looked_up}
        _ensure_sender_delay_notice_if_due(row, store)
        checkpoint(state="unknown", observation={"ref": ref, "reason": reason})
        return None

    if peer_message._unresolved_target(row.get("to")) and not row.get("bound_to"):
        if row.get("receipt") == "target-identity-changed" or "ambiguous" in row.get("receipt", ""):
            # Delivery stays refused; the sender's one-hour notice is still owed.
            return no_session(row["receipt"])
        import peer_address
        name = (row.get("to") or {}).get("name")
        namespace = globals()["_PEER_NAMESPACE"] or row.get("namespace")
        if peer_address.is_herdr_pane_address(name) and not namespace:
            # An older window request never recorded where it was made; the
            # runner's own Herdr namespace is no evidence of it. It stays refused.
            return no_session("target-namespace-unrecorded")
        # This pass's one table answers a name nobody holds; a found one is read again now.
        shared = _pass_native_sessions(read_context)
        current, error = peer_address.resolve(name, server=globals()["_HERDR_SESSION"],
                                              namespace=namespace, sessions=shared)
        if current and shared is not None:
            current, error = peer_address.resolve(name, server=globals()["_HERDR_SESSION"],
                                                  namespace=namespace)
        if peer_address.nobody_at(current, error):
            return no_session(error, address=name, namespace=namespace)
        if not current or not peer_message.usable_session_id(current.get("session_id")):
            # Someone is at this address but not named yet, or the sessions could not be read.
            _ensure_sender_delay_notice_if_due(row, store)
            checkpoint(state="unknown", observation={"ref": ref, "reason": error or "target-identity-unverified"})
            return
        row = peer_message.bind_unresolved_pending_recipient(ref, {
            "harness": current["harness"], "session_id": current["session_id"]})
        if row is None:
            checkpoint(state="unknown", observation={"ref": ref, "reason": "target-binding-changed"})
            return
    if intent.get("handoff_acceptance"):
        accepted = row.get("acceptance") or {}
        if not accepted.get("read_and_accepted"):
            checkpoint(state="pending", observation={"reason": "awaiting-agent-acceptance"})
            return
        import session_tidy_runner as runner
        context = row.get("handoff") or {}
        successor = context.get("successor") or {}
        global _HERDR_SESSION
        old_server = _HERDR_SESSION
        _HERDR_SESSION = None if successor.get("server") == "default" else successor.get("server")
        try:
            # Even old settled=true rows are replayed through the existing
            # ledger writer; this repairs acceptance-before-ledger crashes
            # without asking the current pane to reassert the same identity.
            settlement = runner.resume_handoff_acceptance(ref, steward=sys.modules[__name__])
        except (OSError, ValueError, KeyError, TypeError):
            if duty.get("state") == "complete":
                return
            checkpoint(state="pending", observation={"reason": "handoff-acceptance-unsettled"})
            return
        finally:
            _HERDR_SESSION = old_server
        if (not settlement.get("settled") or not (settlement.get("retire_id")
                or settlement.get("retire_result") == "target-already-gone")):
            checkpoint(state="pending", cleanup="pending", observation={"ref": ref,
                "reason": settlement.get("retire_reason", "handoff-retire-unsettled")})
            return
        _HANDOFF_ACCEPTANCE_REPLAYED.add((str(store.root.resolve(strict=False)), duty_id))
        if len(_HANDOFF_ACCEPTANCE_REPLAYED) > 4096:
            _HANDOFF_ACCEPTANCE_REPLAYED.clear()
        if duty.get("state") == "complete":
            return
        checkpoint(state="complete", result="accepted", delivery="scheduled", cleanup="complete",
                   observation={"ref": ref, "reason": "handoff-acceptance-settled"})
        return
    if peer_obligations.registered_delivery_settled(row):
        checkpoint(state="complete", delivery="not-required", cleanup="complete",
                   observation={"ref": ref, "reason": "dispatch-notice-consumed"})
        return
    if row.get("state") == "received":
        peer_message.acknowledge_message_obligations(row)
        current = store.get(duty_id)
        if current and current.get("state") in {"complete", "cancelled"}:
            return
        checkpoint(state="unknown", observation={
            "ref": ref, "reason": "received-binding-unverified"})
        return
    native_recipient = peer_message.pending_delivery_recipient(row)
    first_input = peer_message.pending_first_input_process(row)
    window_handoff = first_input is not None and isinstance(row.get("handoff"), dict)
    window_error = None
    if window_handoff and not native_recipient:
        current, window_error = _handoff_window_candidate(row, first_input)
        if (current and current.get("session_id") and first_input["harness"] != "opencode"
                and row.get("state") == "pending" and not row.get("rpc_claim")):
            # Claude and Codex can publish their SID before the host submits the
            # first input. Bind this unsent row under the same birth to use the
            # ordinary native carrier. An in-flight input binds by its receipt.
            bound = peer_message.bind_pending_recipient(ref, {
                "harness": current["harness"], "session_id": current["session_id"],
                "pane_id": current["pane"]}, process_proof=first_input, unsubmitted=True)
            if bound is not None:
                row, native_recipient = bound, peer_message.pending_delivery_recipient(bound)
    if not native_recipient and first_input is not None and (
            first_input["harness"] == "opencode" or window_handoff or row.get("start_input")):
        import session_shell
        result = ({"reason": window_error} if window_error else
                  session_shell.deliver_pending(ref, first_input["harness"], None) or {})
        if result.get("reason") == session_shell.FIRST_INPUT_CLOSED:
            # Its home round ended without it: closed, never delivered. Its duty ends once its sender
            # was told; a notice that did not go is tried again here, and meanwhile the row's own
            # delay notice stays open (as it does when a closing pass never recorded its notice).
            try:
                current = read_pending() or row
            except (OSError, ValueError):
                current = row
            outcome = session_shell.first_input_close_outcome(current)
            if outcome == "send-failed":
                outcome = session_shell.tell_first_input_closed(current)
            if outcome in peer_message.WINDOW_CLOSE_TOLD:
                checkpoint(state="cancelled", delivery="failed", cleanup="complete",
                           observation={"ref": ref, "reason": session_shell.FIRST_INPUT_CLOSED})
                return
            closed_at = (current.get("first_input_closed") or {}).get("at")
            if outcome == "send-failed" or type(closed_at) in (int, float) and time.time() - closed_at > 300:
                _ensure_sender_delay_notice_if_due(current, store)
            checkpoint(state="pending", observation={"ref": ref, "reason": "first-input-close-untold"})
            return
        if result.get("reason") == "target-process-changed" and _first_input_native_dead(row):
            # The native that held the window ended before a first input made its session: no
            # process can take this row. Its duty closes on the existing proof, a request with it
            # (its requester told), and the sender of a plain message gets its notice.
            status = peer_message.cancel_message_obligation(
                ref, duty_id=duty_id, expected_revision=duty.get("revision"),
                identity=intent.get("identity") or {}, message=row,
                evidence={"kind": "first-input-process-dead",
                          "server": (intent.get("identity") or {}).get("server") or "default",
                          "process": peer_message.pending_first_input_process(row),
                          "process_disposition": "dead"})
            if status == "cancelled":
                import peer_request
                requests = [item["id"] for item in peer_request.delivery_ref_refs(row)
                            if item["role"] == "request"]
                for request_id in requests:
                    peer_request.close_unreceived(request_id)
                if not requests:
                    _ensure_sender_delay_notice(row, store)
                checkpoint(state="cancelled", delivery="failed", cleanup="complete",
                           observation={"ref": ref, "reason": "first-input-process-dead"})
                return
        if row.get("state") == "pending":
            try:
                peer_message.note_pending_hold(ref, "" if result.get("ok") else str(result.get("hold") or ""),
                                               result.get("held"))
            except (OSError, ValueError):
                pass
        _ensure_sender_delay_notice_if_due(row, store)
        checkpoint(state="pending", observation={"ref": ref, "state": row.get("state"),
                                                 "reason": result.get("reason") or "awaiting-exact-receiver-ref"})
        return
    if not native_recipient:
        # A window-bound row without a session id (first input to a fresh window)
        # has no Hearting record to deliver through. It is never typed.
        if first_input is None or _first_input_native_dead(row):
            return no_session("target-session-unresolved")
        _ensure_sender_delay_notice_if_due(row, store)
        checkpoint(state="unknown", observation={"ref": ref, "reason": "target-session-unresolved"})
        return
    import session_shell
    harness, sid = native_recipient["harness"], native_recipient["session_id"]
    if expired and _pass_gone(harness, sid, read_context):
        return duty, row, {
            "kind": "recipient-conversation-gone", "harness": harness, "session_id": sid,
            "recipient_binding": peer_message.pending_delivery_binding(row, include_acked=True)}
    if window_handoff and not peer_message._first_input_process_is_current(first_input, sid):
        _ensure_sender_delay_notice_if_due(row, store)
        checkpoint(state="unknown", observation={"ref": ref, "reason": "target-process-changed"})
        return
    attachment, attachment_reason = _current_shell_binding(harness, sid)
    if (window_handoff and attachment is not None
            and (attachment["native_pid"], attachment["native_start"]) != (first_input["pid"], first_input["start"])):
        attachment_reason = "target-identity-changed"
    if attachment_reason == "target-identity-changed":
        # Identity protection refuses delivery; the sender's one-hour notice still applies.
        _ensure_sender_delay_notice_if_due(row, store)
        checkpoint(state="unknown", observation={"ref": ref, "reason": attachment_reason})
        return
    if attachment is None:
        from peer_steward_native import letter_lifetime
        lifetime = letter_lifetime(row, harness, sid, _pass_lifetime(harness, sid, read_context))
        if lifetime == "ended":
            import dispatch_seat_handover
            peer_message.look_again(harness, sid)
            binding = peer_message.pending_delivery_binding(row, include_acked=True)
            if not peer_message._same_transfer_session((binding or {}).get("recipient"), native_recipient):
                checkpoint(state="pending", observation={"ref": ref, "reason": "recipient-moved"})
                return
            if expired and dispatch_seat_handover.chain_end(
                    harness, sid, read_context=read_context)[1] == "successor":
                return duty, row, {
                    "kind": "recipient-ended-with-successor", "harness": harness, "session_id": sid,
                    "lifetime": "ended", "recipient_binding": binding}
            evidence = {
                "kind": "recipient-session-ended", "server": intent.get("identity", {}).get("server") or "default",
                "harness": harness, "session_id": sid, "lifetime": "ended",
                "recipient_binding": binding,
            }
            status = peer_message.cancel_message_obligation(
                ref, duty_id=duty_id, expected_revision=duty.get("revision"),
                identity=intent.get("identity") or {}, message=row, evidence=evidence)
            if status == "cancelled":
                _ensure_sender_delay_notice(row, store)
                checkpoint(state="cancelled", delivery="failed", cleanup="complete",
                           observation={"ref": ref, "reason": "recipient-session-ended",
                                        "session_id": sid, "harness": harness})
                return
            if status in {"received", "changed"}:
                # A concurrent receive or a newly confirmed watch binding wins.
                fresh = read_pending()
                if fresh and fresh.get("state") == "received":
                    peer_message.acknowledge_message_obligations(fresh)
                    return
            checkpoint(state="unknown" if status == "unknown" else "pending",
                       observation={"ref": ref, "reason": "recipient-end-unsettled",
                                    "lifetime": lifetime})
            return
    held_codex_restart = (
        harness == "codex" and row.get("state") == "queued"
        and str(row.get("receipt") or "").startswith("native-queue-held-interrupted"))
    reason = "awaiting-native-receiver"
    notice_row = None
    if row.get("state") == "pending" and harness in {"claude", "opencode"}:
        reason, hold = _offer_to_window(ref, row, harness, sid, attachment)
        if hold:
            row = dict(row, held={"reason": hold})
    elif harness == "codex" and (row.get("state") == "pending" or held_codex_restart):
        outcome = _offer_to_codex(
            ref, sid, attachment, (intent.get("identity") or {}).get("pane") or row.get("original_target"),
            sessions=_pass_native_sessions(read_context))
        if not held_codex_restart and outcome and outcome.get("status") == "queued":
            notice_row = dict(row, state="queued", receipt=outcome.get("reason"))
    elif row.get("state") in {"queued", "unverified"}:
        recorded = duty.get("observation") or {}
        if recorded.get("ref") == ref and recorded.get("transport_state") == row["state"]:
            _ensure_sender_delay_notice_if_due(row, store)
            return  # The recorded acceptance evidence is unchanged; nothing is rewritten.
    _ensure_sender_delay_notice_if_due(notice_row or row, store)
    checkpoint(state="pending", observation={"ref": ref, "state": row.get("state"),
                                             "reason": reason})


def _offer_to_window(ref, row, harness, sid, attachment):
    """Offer one unsent transfer to its Claude or OpenCode window; ``(reason, hold)``.

    The row's own reservation lets one process write it: the runner's message duty and its
    notice process may both offer the same transfer."""
    import session_shell
    # The sender's record says why the window keeps it: the receiving host's word, or a
    # window outside the shell (taken at the next prompt typed there). An OpenCode row never
    # waits on a window: its plugin callback takes it, attached or not.
    reason, hold, detail = "awaiting-native-receiver", "no-shell", None
    if harness == "opencode" and session_shell.peer_text_row(row):
        reason = hold = "awaiting-native-callback"
    elif attachment is not None:
        result = session_shell.deliver_pending(ref, harness, sid) or {}
        reason = result.get("reason") or "awaiting-exact-receiver-ref"
        hold = "" if result.get("ok") else str(result.get("hold") or "")
        detail = result.get("held")
    try:
        peer_message.note_pending_hold(ref, hold, detail)
    except (OSError, ValueError):
        pass
    return reason, hold


def _offer_to_codex(ref, sid, attachment, pane, *, sessions=None):
    """Offer one transfer to its Codex thread's exact queue, under the same reservation rule."""
    import peer_address
    if not peer_address.is_pane_address(pane):
        # Rows sealed through a name/tag/sid address carry no pane. Prove the
        # pinned session's pane now so the retry can take the first-input
        # gate; the row and duty identity are left as sealed.
        pane = _proven_pane("codex", sid, sessions=sessions) or pane
    return peer_message.deliver_pending_codex(
        ref, timeout=0.25, start_interrupted=_codex_shell_start_gate(attachment),
        **_codex_submission(sid, attachment, pane))


def _resume_ordinary_notice_obligation(duty, store):
    """Compatibility entry for one canonical duty; the normal courier owns notices."""
    _resume_session_notice_obligations([duty], store)


def _pass_native_sessions(read_context):
    """This read pass's one native-session table for ``presence``, else None.

    None (no pass context, or an unreadable table) lets ``presence`` read for
    itself, exactly as before. The table is a live-process observation of one
    pass; whoever acts on absence still proves the recorded process's death."""
    if read_context is None:
        return None
    try:
        import peer_address
        return read_context.native_sessions(lambda: peer_address.native_sessions())
    except Exception:
        return None


def _registered_runtime_disposition(metadata):
    """`live`, `dead` or `unresolved` for the parent runtime an owner row names; None without PID/start."""
    try:
        pid = int(metadata.get("parent_runtime_pid", ""))
    except (TypeError, ValueError):
        return None
    start = metadata.get("parent_runtime_pid_start", "")
    if pid <= 0 or not start:
        return None
    from dispatch_contract import process_identity_disposition
    try:
        return process_identity_disposition(pid, start)
    except (ValueError, OSError):
        return None


def _sent_by_another_duty(record, owner, store, recipient):
    """Whether another duty of this same completion already sent it to ``recipient`` and that transfer is still on its
    way. Each session that held the job may have left a duty; the lease of one says nothing about its transfer."""
    sender = str(record.get("claim_owner") or "")
    if record.get("state") != "sent-ambiguous" or not sender.startswith("retained-rewake:") or sender == owner:
        return False
    ref = ((store.get(sender.removeprefix("retained-rewake:")) or {}).get("observation") or {}).get("transfer_ref")
    transfer = (peer_message._read_pending(ref) if ref else None) or {}
    to = transfer.get("to") or {}
    return ((to.get("harness"), to.get("session_id")) == recipient
            and transfer.get("state") in {"pending", "queued", "unverified"})


def _gate_was_told(jobs, storage, row, record):
    """Whether a session that held the job was already given this question, by its hook, courier, plugin or the runner:
    a courier's own fence on the record says so for a Codex queue, and the native record of each such session for the
    rest, which settles it. What cannot be looked up proves nothing."""
    import dispatch_pending_delivery as pending
    from dispatch_seat_handover import job_sessions
    fence = pending.read_submission_fence(jobs.parent, storage, record["delivery_id"])
    if fence and fence["state"] != "not-accepted":
        return True
    for harness, sid in job_sessions(row.metadata, jobs) if record.get("attempts") else ():
        with contextlib.suppress(OSError, ValueError, TypeError, KeyError, RuntimeError):
            if _has_completion(jobs.parent, storage, row, record, jobs, harness, sid):
                return True
    return False


def _rewake_module():
    spec = importlib.util.spec_from_file_location(
        "_retained_rewake", _UTILITIES_DIR.parent / "hooks/dispatch-owner-rewake.py")
    rewake = sys.modules.get(spec.name)
    if rewake is None:
        rewake = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = rewake
        spec.loader.exec_module(rewake)
    return rewake


# What the consumer of a registered duty says of a session that runs here and could not take it yet.
_HELD_HERE = "held-here"


def _resume_registered_obligation(duty, store, *, read_context=None):
    """Wake an exact restored recipient through the existing durable peer courier.

    Returns the ``(harness, session id)`` this waits for when that session does not run on this server
    now, ``_HELD_HERE`` when it runs and could not take what there is for it, else None."""
    intent = duty.get("intent") or {}
    from harness_capabilities import parent_completion
    identity = intent["identity"]
    harness = identity.get("harness")
    if intent.get("carrier") != parent_completion(harness)["carrier"]:
        return
    jobs = Path(identity["jobs"])
    from dispatch_completion_join import current_attempt_row
    from dispatch_notice_state import keep_claim
    import dispatch_pending_delivery as pending
    from dispatch_seat_handover import _effective, completion_recipient, lineage_effect_lock, supervised_from
    from dispatch_session_sweep import (
        IDENTITY_KEY, STORAGE_KEY, addressed_records, delivery_context, delivery_display_text,
        is_human_gate_record,
    )
    rewake = _rewake_module()
    arm = rewake._read_arm(rewake.arm_path(jobs, identity["attempt_id"]))
    holder = (arm or {}).get("holder") or (duty.get("observation") or {}).get("holder")
    row = current_attempt_row(jobs, identity["attempt_id"], read_context=read_context)
    if row is None:
        return
    observation = duty.get("observation") or {}
    # The duty follows confirmed handover; the signed queue stays under the
    # registered parent, even when its current recipient is a successor.
    # A completion whose recipient has ended with no successor goes to that session's one supervisor.
    ended = "" if intent.get("notice_delivery_id") else row.status
    held_by = _effective(row.metadata, jobs, read_context=read_context)
    recipient_sid, recipient_harness = completion_recipient(row.metadata, jobs, status=ended, holder=held_by,
                                                            read_context=read_context)
    recipient_harness = recipient_harness or harness
    storage_recipient = row.metadata.get("parent_sid", "")
    if ended == "done" and recipient_sid != held_by[0]:
        from dispatch_replacement import release_unchanged_failure
        release_unchanged_failure(jobs, row.attempt_id)

    def to_current(message):
        to = message.get("to") or {}
        return (to.get("harness"), to.get("session_id")) == (recipient_harness, recipient_sid)

    transfer_ref = observation.get("transfer_ref")
    transferred = None
    if transfer_ref:
        transferred = peer_message._read_pending(transfer_ref)
        if transferred and transferred.get("state") == "received":
            bound_received = peer_obligations.acknowledge_registered_delivery(
                transferred, roots=[jobs.parent])
        if transferred and peer_obligations.registered_delivery_settled(
                transferred, roots=[jobs.parent], read_context=read_context):
            transferred = None
        elif transferred and transferred.get("state") == "received" and (
                to_current(transferred) or not bound_received):
            # The exact recipient receipt is durable even when this ACK write
            # failed or the model has not replied yet. Keep the existing duty/ref for
            # the next natural retry; preparing another transfer would duplicate a known
            # receipt. One an earlier recipient's model never answered is the current one's.
            store.update(duty["id"], observation={**observation,
                "reason": ("received-delivery-ack-pending" if bound_received else
                           "received-delivery-identity-unresolved")}, skip_unchanged=True)
            return
    # A native hook belongs to the runtime that started it: the arm names it,
    # and an older arm without that field belongs to the row's launch-time
    # runtime. A live holder cannot wake a replacement process after its own
    # runtime died; a holder armed again inside a resumed runtime can, so the
    # retained wake waits for it. Unknown identity stays protected.
    armed_runtime = (arm or {}).get("runtime")
    parent = (list(armed_runtime) if isinstance(armed_runtime, list) and len(armed_runtime) == 3
              else [row.metadata.get(key, "") for key in
                    ("parent_runtime_pid", "parent_runtime_pid_start", "parent_runtime_ns")])
    # Transfers are immutable. A transfer reserved for an earlier recipient
    # cannot hold the current duty open or be redirected; the current recipient
    # receives a fresh transfer through the normal path below.
    transferred_is_current = bool(transferred and to_current(transferred))
    if transferred and not transferred_is_current:
        transferred = None
    identity_fields = ("parent_sid", "parent_harness", "parent_completion_delivery",
                       "delivery_id", "delivery_receipt_digest", "delivery_row_revision",
                       "delivery_intent", "route_id", "route_hash", "route_node",
                       "owner_route_id", "owner_route_hash", "owner_route_node")

    def fresh_recipient_row():
        from peer_read_context import PeerReadContext
        fresh = current_attempt_row(jobs, identity["attempt_id"], registry_append_only=True)
        # A context of its own looks at the seats anew, and reads again only the ledgers that changed.
        fresh_pair = (completion_recipient(fresh.metadata, jobs, status=ended,
                                           read_context=PeerReadContext(registry_append_only=True))
                      if fresh is not None else ("", ""))
        fresh_pair = (fresh_pair[0], fresh_pair[1] or harness)
        if (fresh is None or fresh.status != row.status
                or fresh_pair != (recipient_sid, recipient_harness)
                or any(fresh.metadata.get(key) != row.metadata.get(key)
                       for key in identity_fields)):
            return None
        return fresh

    if row.status not in {"open", "running", "done"}:
        return
    notice_id = intent.get("notice_delivery_id")
    record = None
    if notice_id:
        # A fresh handover is independent of the original completion ACK. Its
        # exact pending record already carries revision, lineage and authority.
        record = pending.read(jobs.parent, storage_recipient, notice_id)
        if not record or record.get("receipt_digest") != intent.get("notice_digest"):
            return
        from dispatch_supervision import validate as validate_notice
        notice = validate_notice(record.get("receipt"), expected_thread=storage_recipient)
        pending.received_ack_identity(record, storage_recipient, notice_id)
        if (notice["owner_attempt_id"] != row.attempt_id
                or notice["job_registry"] != str(jobs)
                or notice["sealed_batch_id"] != row.metadata.get("managed_sealed_batch_id", "")
                or record.get("recipient_kind") != intent["carrier"]):
            return
        delivery_id = notice_id
        if record.get("state") in {"acked", "rejected", "expired"}:
            store.update(duty["id"], state="complete", delivery=record["state"], cleanup="complete")
            return
        from dispatch_supervision import notice_is_current
        # A stalled attempt's processes are looked for in the whole process table, twice a notice.
        with read_context.process_scan() if read_context is not None else contextlib.nullcontext():
            current = notice_is_current(record)
        if not current:
            owner = "retained-rewake:" + duty["id"]
            if record["state"] != "pending":  # a carrier that died with it, before a reboot too
                pending.reclaim(jobs.parent, storage_recipient, notice_id, now_ns=time.monotonic_ns())
            claimed = pending.claim(jobs.parent, storage_recipient, notice_id,
                claim_owner=owner, lease_seconds=30, require_generation_proof=False, jobs=jobs)
            keep_claim(jobs.parent, storage_recipient, notice_id, claimed, owner, jobs=jobs)
            latest = pending.read(jobs.parent, storage_recipient, notice_id)
            if latest and latest.get("state") == "rejected":
                store.update(duty["id"], state="complete", delivery="not-required", cleanup="complete")
            return
    elif row.status == "done":
        if row.metadata.get("delivery_intent") != "1":
            store.update(duty["id"], state="complete", delivery="not-required", cleanup="complete")
            return
        delivery_id = row.metadata.get("delivery_id", "")
        record = pending.read(jobs.parent, storage_recipient, delivery_id)
        record_wait_reason = None
        if record is None:
            terminal_state = peer_obligations._registered_terminal_state(
                jobs.parent, storage_recipient, delivery_id, row.attempt_id,
                row.metadata, intent["carrier"])
            if terminal_state is not None:
                store.update(duty["id"], state="complete", delivery=terminal_state,
                             cleanup="complete")
                return
            # A missing record is the waiting carrier's to make. While the
            # armed hook watches the row it is that carrier and this pass leaves
            # the row to it; once the hook is gone, or has ended this row's arm
            # and lives on for another row, this retained duty is its successor
            # and makes the record through the same shared creator.
            if (holder and (arm or {}).get("state") not in {"lapsed", "ended"}
                    and rewake._holder_alive(holder) and rewake._holder_alive(parent)):
                return
            from dispatch_completion_join import ensure_completion_record
            memo_key = (str(jobs), row.attempt_id)
            made = ensure_completion_record(
                jobs, row.attempt_id, _RETAINED_RECORD_MEMO.setdefault(memo_key, {}),
                interval=_RETAINED_RECORD_INTERVAL_SECONDS)
            if made.path is not None or not made.wait:
                _RETAINED_RECORD_MEMO.pop(memo_key, None)
            record_wait_reason = None if made.path is not None else made.reason
            record = pending.read(jobs.parent, storage_recipient, delivery_id)
            expected_digest = row.metadata.get("delivery_receipt_digest")
            expected_revision = row.metadata.get("delivery_row_revision")
            try:
                if record is not None:
                    pending.received_ack_identity(record, storage_recipient, delivery_id)
            except (OSError, ValueError, RuntimeError, TypeError, KeyError):
                record = None
            if (record is None
                    or record.get("recipient_kind") != intent["carrier"]
                    or row.attempt_id not in (record.get("attempt_ids") or [])
                    or not expected_digest
                    or record.get("receipt_digest") != expected_digest
                    or not expected_revision
                    or (record.get("row_revisions") or {}).get(row.attempt_id)
                        != expected_revision):
                store.update(duty["id"], state="unknown",
                             observation={**observation,
                                          "reason": "completion-delivery-record-unavailable",
                                          **({"waiting_for": record_wait_reason}
                                             if record_wait_reason else {}),
                                          "delivery_id": delivery_id},
                             skip_unchanged=True)
                return
        if record and record.get("state") in {"acked", "rejected", "expired"}:
            if record.get("state") == "acked" and _resume_native_receiving_turn(
                    duty, store, row, record, recipient_sid, storage_recipient):
                return
            # Every session that held the job may have left a duty for this one record.
            successor_ended = (record.get("expiry_reason") == "recipient-session-gone"
                               and recipient_sid not in {"", storage_recipient})
            store.update(duty["id"], state="complete", delivery=record["state"], cleanup="complete",
                         observation=({**observation, "reason": "successor-session-ended",
                                       "session_id": recipient_sid} if successor_ended else None))
            return
    if transferred_is_current and transferred and transferred.get("state") in {"queued", "unverified"}:
        return  # The existing message courier owns this accepted/ambiguous send.
    if (not notice_id and intent["carrier"] == "codex-native-queue" and recipient_harness == "codex"
            and recipient_sid == held_by[0]):      # (a supervisor is this runner's to tell)
        import dispatch_batch_obligations
        if dispatch_batch_obligations.courier_open(jobs, row.attempt_id):
            return  # Its courier follows a Codex receiver itself; two senders would queue two copies.
    # A `lapsed` or `ended` arm is not watched, even while its holder carries another row's wake.
    if (not notice_id and holder and (arm or {}).get("state") not in {"lapsed", "ended"}
            and rewake._holder_alive(holder) and rewake._holder_alive(parent)):
        return
    old_server = _HERDR_SESSION
    globals()["_HERDR_SESSION"] = None if identity["server"] == "default" else identity["server"]
    try:
        import peer_address
        # The parent's presence comes from Hearting's own records (shell attachment,
        # native process); positive death is still proven by the expiry rule below.
        presence = peer_address.presence(recipient_harness, recipient_sid,
                                         sessions=_pass_native_sessions(read_context))
        if (presence == "absent" and _window_moves(recipient_harness, recipient_sid)
                and not (record and peer_obligations.undeliverable_due(pending.made_at(record)))):
            # Its window went on to another server, where the notice process brings this (_follow_moved_windows).
            return recipient_harness, recipient_sid
        if presence != "present":
            fresh = fresh_recipient_row()
            if fresh is None:
                return
            row = fresh
            original_sid = str(row.metadata.get("parent_sid") or "")
            if (presence == "absent" and (recipient_harness, recipient_sid) == (harness, original_sid)
                    and row.status == "done"):
                with lineage_effect_lock(row.metadata, jobs, recipient_sid) as current_owner:
                    final_row = current_attempt_row(jobs, identity["attempt_id"], registry_append_only=True)
                    if (not current_owner or final_row is None or final_row.status != "done"
                            or any(final_row.metadata.get(key) != row.metadata.get(key)
                                   for key in identity_fields)):
                        return recipient_harness, recipient_sid
                    closed = _closed_registered_route_outcome(final_row, jobs)
                    if closed is not None:
                        # A closed route alone does not settle a completion that is still open:
                        # a plain `/clear` leaves the registered parent runtime alive under a new
                        # session id, and the record would otherwise vanish unseen. Only a runtime
                        # with no PID/start evidence, or one this host cannot observe, keeps the
                        # route-closed settlement. A dead runtime expires the record below first.
                        # Only the owner's completion record is held open, and only for a Claude
                        # recipient: its next session's prompt hook is the one path that shows and
                        # settles it. A supervision or gate notice (`notice_id`), and a Codex or
                        # OpenCode recipient, have no such path, so they keep settling as
                        # route-closed.
                        open_record = (not notice_id and recipient_harness == "claude"
                                       and isinstance(record, dict)
                                       and record.get("state") in pending.OPEN_STATES)
                        runtime = _registered_runtime_disposition(final_row.metadata) if open_record else None
                        if open_record and runtime == "live":
                            store.update(duty["id"], observation={**observation,
                                "reason": "completion-undelivered", **closed,
                                "recipient_sid": recipient_sid,
                                "recipient_pid": final_row.metadata.get("parent_runtime_pid", ""),
                                "recipient_pid_start": final_row.metadata.get(
                                    "parent_runtime_pid_start", "")}, skip_unchanged=True)
                            return recipient_harness, recipient_sid
                        # Dropping or expiring the notice rests on the parent's absence alone,
                        # and the pass's session table can be a pass old: re-read it fresh here.
                        # A held duty returned above, so it never pays for this fresh read.
                        if peer_address.presence(recipient_harness, recipient_sid) != "absent":
                            return
                        if not (open_record and runtime == "dead"):
                            store.update(duty["id"], state="complete", delivery="not-required",
                                cleanup="complete", observation={**observation, "reason": "route-closed",
                                    **closed, "recipient_sid": recipient_sid}, skip_unchanged=True)
                            return
                if isinstance(record, dict):
                    from dispatch_completion_join import expire_pending_for_dead_recipient
                    expiry = expire_pending_for_dead_recipient(
                        jobs, row.metadata, record, attempt_id=row.attempt_id)
                    if expiry == "expired":
                        store.update(duty["id"], observation={**observation,
                            "reason": "recipient-session-gone", "session_id": recipient_sid,
                            "recipient_pid": row.metadata.get("parent_runtime_pid", ""),
                            "recipient_pid_start": row.metadata.get("parent_runtime_pid_start", "")},
                            skip_unchanged=True)
                        return
            # The rule above is about the launch-time parent. A job that was handed over waits
            # for its last confirmed holder; with that session ended too, thirty days are enough.
            # The duty can be as old as the job: they count from the completion itself.
            if (presence == "absent" and recipient_sid != original_sid and row.status == "done"
                    and not notice_id and peer_obligations.undeliverable_due(
                        max(duty["accepted_at"], pending.made_at(record) or 0))
                    and (_pass_lifetime(recipient_harness, recipient_sid, read_context) == "ended"
                         or _pass_gone(recipient_harness, recipient_sid, read_context))):
                from dispatch_completion_join import expire_pending_for_ended_successor
                if expire_pending_for_ended_successor(
                        jobs, row.metadata, record, attempt_id=row.attempt_id,
                        successor=(recipient_harness, recipient_sid)) == "expired":
                    store.update(duty["id"], state="complete", delivery="expired", cleanup="complete",
                                 observation={**observation, "reason": "successor-session-ended",
                                              "session_id": recipient_sid})
                    return
            store.update(duty["id"], observation={"reason": "recipient-unavailable",
                                                  "session_id": recipient_sid},
                         skip_unchanged=True)
            return (recipient_harness, recipient_sid) if presence == "absent" else None
        pane = recipient_harness + ":" + recipient_sid
        if transferred_is_current and transferred and transferred.get("state") == "pending":
            sending = peer_obligations.ObligationStore().get(_message_obligation_id(transfer_ref))
            if sending and sending.get("state") not in {"complete", "cancelled"}:
                return  # Its own open duty sends it.
            if fresh_recipient_row() is None:
                return _HELD_HERE
            _schedule_message_obligation(transferred, pane)
            return
        if not notice_id and row.status in {"open", "running"}:
            carrier = parent_completion(recipient_harness)["carrier"]
            read = functools.partial(addressed_records, jobs.parent, carrier, recipient_sid, read_context=read_context)
            if read_context is not None:
                # One listing, from the seats the pass has read, serves every running job of this session; what is
                # sent is read again first.
                read = functools.partial(
                    read_context.recipient_census, f"listing:{jobs.parent}:{carrier}:{recipient_sid}", read)
            records, _ = read()
            # A question first: a notice this pass cannot send must not keep it waiting.
            records = sorted(records, key=lambda r: not is_human_gate_record(r))
            record = next((r for r in records if row.attempt_id in (r.get("attempt_ids") or [])
                           and (is_human_gate_record(r) or
                                r.get("receipt", {}).get("kind") == "supervision")), None)
            if record is None:
                return
            storage_recipient = record.get("_storage_key") or storage_recipient
            delivery_id = record["delivery_id"]
        if (record and recipient_harness == "claude"
                and _settle_claude_native_dispatch_receipt(
                    jobs.parent, storage_recipient, row, recipient_sid, record)):
            return
        gate = is_human_gate_record(record)
        if gate and _gate_was_told(jobs, storage_recipient, row, record):
            return
        # Read-pass snapshots save parsing only. The exact identity and
        # recipient are read again immediately before claiming the delivery.
        fresh_row = fresh_recipient_row()
        if fresh_row is None:
            return _HELD_HERE
        row = fresh_row
        if ((gate or record and (record.get("receipt") or {}).get("kind") == "supervision")
                and recipient_harness == "codex" and _codex_turn_in_progress(recipient_sid)):
            # A gate's queue would show the question after this turn, answered or not; the rest that
            # follows gets it. A supervision notice may settle before the turn ends, so it is not
            # put into the turn either.
            return _HELD_HERE
        if recipient_harness == "claude" and (gate or not notice_id and row.status == "done"):
            # A Claude completion or gate is injected only through a resting shell. Anywhere
            # else the record stays pending: holding it under this 30 s claim would
            # keep the turn's Stop and the next input from carrying it.
            import session_shell
            shell, _reason = _current_shell_binding("claude", recipient_sid)
            status = session_shell.control(shell, "status") if shell is not None else {}
            if not (status.get("ok") and status.get("state") == "idle" and status.get("empty")):
                return _HELD_HERE
        owner = "retained-rewake:" + duty["id"]
        if record and _sent_by_another_duty(record, owner, store, (recipient_harness, recipient_sid)):
            return
        if record and record.get("state") in {"claimed", "sent-ambiguous"}:
            pending.reclaim(jobs.parent, storage_recipient, delivery_id,
                            now_ns=time.monotonic_ns())
        claim_owner = owner
        try:
            claimed_members = pending.claim_ready_batch(
                jobs.parent, storage_recipient, delivery_id, claim_owner=claim_owner,
                lease_seconds=30, jobs=jobs, require_generation_proof=False,
                retry_context=f"{recipient_harness}:{recipient_sid}:{pane}:{duty['id']}")
        except pending.PendingDeliveryError:
            # Positive holds and claims owned by another carrier leave every
            # obligation open for the runner's existing retry/backoff.
            return _HELD_HERE
        from dispatch_recipient_receipt import release_unsubmitted_claim
        def release_members():
            for acquired in claimed_members:
                release_unsubmitted_claim(jobs.parent, storage_recipient, acquired,
                                          claim_owner, recipient_sid)

        member_context = []
        transfer_members = []
        for claimed in claimed_members:
            member_id = claimed["delivery_id"]
            stored_member = pending.read(jobs.parent, storage_recipient, member_id)
            expected_identity = pending.received_ack_identity(claimed, storage_recipient, member_id)
            # keep_claim may project the outward receipt in memory. First-write
            # guards and safe release still bind the original stored identity.
            claimed[IDENTITY_KEY] = expected_identity
            if (stored_member is None or pending.received_ack_identity(
                    stored_member, storage_recipient, member_id) != expected_identity or not keep_claim(
                    jobs.parent, storage_recipient, member_id, claimed, claim_owner, jobs=jobs)):
                release_members()
                return _HELD_HERE
            member_receipt = (stored_member.get("receipt") or {})
            stall_notice = (member_receipt.get("kind") == "supervision"
                            and member_receipt.get("reason") == "attempt-stalled")
            if stall_notice:
                from dispatch_supervision import notice_is_current
                if not notice_is_current(stored_member):
                    for acquired in claimed_members:
                        pending.release_claim(jobs.parent, storage_recipient,
                            acquired["delivery_id"], claim_owner=claim_owner)
                    return _HELD_HERE
            attempt_ids = list(stored_member.get("attempt_ids") or [])
            if not attempt_ids and member_id == delivery_id:
                attempt_ids = [row.attempt_id]
            matching_rows = ([row] if len(claimed_members) == 1 and member_id == delivery_id
                             else [current_attempt_row(jobs, aid, read_context=read_context)
                                   for aid in attempt_ids])
            seed_notice = bool(notice_id and len(claimed_members) == 1
                               and member_id == delivery_id)
            if stall_notice or is_human_gate_record(stored_member):
                matching_rows = [candidate for candidate in matching_rows
                    if candidate is not None and candidate.status in {"open", "running"}
                    and (not stall_notice or candidate.attempt_id == member_receipt.get("owner_attempt_id"))]
            else:
                matching_rows = [candidate for candidate in matching_rows
                    if candidate is not None and candidate.status == "done"
                    and (seed_notice or candidate.metadata.get("delivery_id") == member_id)]
            if len(matching_rows) != 1:
                release_members()
                return _HELD_HERE
            member_row = matching_rows[0]
            if len(claimed_members) == 1 and member_id == delivery_id:
                member_duty_id, member_duty = duty["id"], duty
            else:
                member_identity = {"jobs": str(jobs.resolve()),
                    "attempt_id": member_row.attempt_id, "session_id": held_by[0],
                    "harness": harness, "server": identity.get("server") or "default"}
                member_duty_id = peer_obligations.stable_duty_id(
                    "registered-batch", member_identity)
                member_duty = store.get(member_duty_id)
            if (member_duty is None or (member_duty.get("intent") or {}).get("carrier")
                    != intent["carrier"]):
                release_members()
                return _HELD_HERE
            context_item = {**claimed, STORAGE_KEY: storage_recipient, IDENTITY_KEY: expected_identity,
                            **(supervised_from(member_row.metadata, jobs, (recipient_harness, recipient_sid))
                               if ended == "done" else {})}
            member_context.append(context_item)
            transfer_members.append({"duty_id": member_duty_id, "jobs": str(jobs),
                "attempt_id": member_row.attempt_id,
                "carrier": member_duty["intent"]["carrier"],
                "recipient_sid": recipient_sid, "delivery_id": member_id,
                "storage_recipient": storage_recipient, "claim_owner": claim_owner,
                "receipt_digest": stored_member.get("receipt_digest"),
                "row": member_row, "duty": member_duty, "record": stored_member})
        if not transfer_members:
            release_members()
            return _HELD_HERE
        if (recipient_harness == "claude" and len(transfer_members) == 1
                and _settle_claude_native_dispatch_receipt(
                    jobs.parent, storage_recipient, transfer_members[0]["row"],
                    recipient_sid, transfer_members[0]["record"])):
            return
        from dispatch_supervision import CONTINUED_KEY, continue_for_parent
        for index, member in enumerate(transfer_members):
            continued = continue_for_parent(member["record"], session_id=recipient_sid,
                                            recipient_kind=member["carrier"])
            if continued:
                member_context[index][CONTINUED_KEY] = continued
        message = delivery_context([(jobs.parent, member_context)])
        # The person's window gets a short line when every record has one; the agent keeps `message`.
        display_line = delivery_display_text([(jobs.parent, member_context)])
        from dispatch_recipient_receipt import claimed_send_current
        if not all(claimed_send_current(jobs.parent, storage_recipient, member,
                claim_owner, recipient_harness, recipient_sid, jobs=jobs)
                for member in claimed_members):
            release_members()
            return _HELD_HERE
        first_member = transfer_members[0]
        producer_binding = {
            "schema": peer_message._RUNTIME_PRODUCER_SCHEMA,
            "duty_id": first_member["duty_id"], "jobs": str(jobs),
            "attempt_id": first_member["attempt_id"],
            "carrier": first_member["carrier"],
            "delivery_id": first_member["delivery_id"],
            "receipt_digest": first_member["receipt_digest"],
            "recipient": {"harness": recipient_harness, "session_id": recipient_sid},
            "route_id": str(first_member["row"].metadata.get("route_id") or ""),
            "route_node": str(first_member["row"].metadata.get("route_node") or ""),
        }
        if len(transfer_members) > 1:
            producer_binding["dispatch_notices"] = [
                {key: member[key] for key in ("duty_id", "attempt_id", "delivery_id",
                    "storage_recipient", "receipt_digest", "claim_owner")}
                for member in transfer_members]
        runtime_sender = {"harness": "runtime", "session_id": None, "name": "Hearting runtime"}
        transfer_refs = [value for member in transfer_members for value in (
            member["duty_id"], member["attempt_id"], member["delivery_id"])]
        if not peer_message._valid_runtime_producer_binding(
                producer_binding, runtime_sender, producer_binding["recipient"], transfer_refs):
            release_members()
            return _HELD_HERE
        # The normal prompt command seals the body, checks the recipient again,
        # and retains it through forms, busy turns and sender/observer exit (#446).
        prepared = []
        def bind_transfer(ref):
            bindings = [{key: member[key] for key in (
                "duty_id", "jobs", "attempt_id", "carrier", "recipient_sid",
                "delivery_id", "storage_recipient", "claim_owner", "receipt_digest")}
                for member in transfer_members]
            peer_message.bind_dispatch_notice(ref, bindings if len(bindings) > 1 else bindings[0])
            for member in transfer_members:
                member_observation = member["duty"].get("observation") or {}
                store.update(member["duty_id"], observation={**member_observation,
                    "transfer_ref": ref, "delivery_id": member["delivery_id"],
                    "storage_recipient": storage_recipient, "recipient_sid": recipient_sid,
                    "claim_owner": claim_owner, "producer_binding": producer_binding})
            prepared.append(ref)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8") as body:
            body.write(message)
            body.flush()
            args = build_parser().parse_args(["prompt", pane, "--body-file", body.name,
                *[item for member in transfer_members for item in (
                    "--ref", member["duty_id"], "--ref", member["attempt_id"],
                    "--ref", member["delivery_id"]) ]])
            from dispatch_supervision import notice_is_current
            from dispatch_seat_handover import effective_parent
            for member in transfer_members:
                receipt = (member["record"].get("receipt") or {})
                if receipt.get("kind") == "supervision" and receipt.get("reason") == "attempt-stalled":
                    latest_row = current_attempt_row(jobs, member["attempt_id"],
                                                     read_context=read_context)
                    if (not notice_is_current(member["record"]) or latest_row is None
                            or latest_row.status not in {"open", "running"}
                            or effective_parent(latest_row.metadata, jobs) != recipient_sid):
                        for pending_member in transfer_members:
                            pending.release_claim(jobs.parent, storage_recipient,
                                pending_member["delivery_id"], claim_owner=claim_owner)
                        return _HELD_HERE
            code = cmd_prompt(args, expected_recipient=(recipient_harness, recipient_sid),
                              on_prepared=bind_transfer, producer_binding=producer_binding,
                              **({"display_line": display_line} if display_line else {}))
        current = [pending.read(jobs.parent, storage_recipient, member["delivery_id"])
                   for member in transfer_members]
        if current and all(item and item.get("state") == "acked" for item in current):
            return
        if prepared or code in {0, 3}:
            for member in transfer_members:
                pending.mark_sent_ambiguous(jobs.parent, storage_recipient,
                    member["delivery_id"], claim_owner=claim_owner,
                    expected_identity=pending.received_ack_identity(
                        member["record"], storage_recipient, member["delivery_id"]))
                store.update(member["duty_id"], state="pending",
                             delivery="peer-courier", cleanup="pending")
        else:
            release_members()
            return _HELD_HERE
    finally:
        globals()["_HERDR_SESSION"] = old_server


_DISPATCH_READY_API = None


def _dispatch_ready_api():
    global _DISPATCH_READY_API
    if _DISPATCH_READY_API is None:
        path = _UTILITIES_DIR / "dispatch-attempt-ready.py"
        spec = importlib.util.spec_from_file_location("_dispatch_attempt_ready", path)
        if spec is None or spec.loader is None:
            raise ImportError("dispatch-attempt-readiness-unavailable")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _DISPATCH_READY_API = module
    return _DISPATCH_READY_API


def _readiness_projection_still_fresh(observation, projection, result):
    """Whether the stored projection already says the same thing and is young.

    Readers accept a projection up to ``MAX_AGE_SECONDS`` old; refreshing
    an unchanged one at a third of that keeps every reader's view current
    while the readiness thread stops rewriting the record every second.
    """
    previous = observation.get("shared_readiness")
    if (not isinstance(previous, dict)
            or observation.get("readiness_state") != result.get("state", "unknown")
            or observation.get("reason") != result.get("reason", "")):
        return False
    try:
        age = float(projection["observed_at"]) - float(previous.get("observed_at"))
    except (KeyError, TypeError, ValueError):
        return False
    if not 0 <= age < shared_readiness.MAX_AGE_SECONDS / 3:
        return False
    same = {key: value for key, value in previous.items() if key != "observed_at"}
    return same == {key: value for key, value in projection.items() if key != "observed_at"}


def _reconcile_readiness_observations(store, duties, *, read_context,
                                      observation_context, incarnation):
    """Publish one bounded classification per exact selection for live consumers."""
    groups = {}
    for duty in duties:
        intent = duty.get("intent") or {}
        if intent.get("kind") != shared_readiness.DUTY_KIND:
            continue
        identity = intent.get("identity")
        if not isinstance(identity, dict) or not shared_readiness.consumer_is_current(identity):
            try:
                store.update(duty["id"], state="complete", result="consumer-exited",
                             cleanup="complete")
            except (OSError, ValueError, RuntimeError):
                pass
            continue
        selection = identity.get("selection")
        jobs = identity.get("jobs")
        if (not isinstance(selection, dict) or not isinstance(jobs, str)
                or not selection.get("attempt_id")):
            try:
                store.update(duty["id"], observation={"readiness_state": "unknown",
                             "reason": "readiness-request-invalid"})
            except (OSError, ValueError, RuntimeError):
                pass
            continue
        key = (jobs, selection.get("attempt_id", ""), selection.get("parent", ""),
               selection.get("slug", ""))
        groups.setdefault(key, []).append((duty, identity))

    if not groups:
        return
    api = _dispatch_ready_api()
    producer_start = process_start_ticks(os.getpid()) or ""
    for (jobs_text, attempt_id, parent, slug), requests in groups.items():
        jobs = Path(jobs_text)
        try:
            if not jobs.is_file():
                raise FileNotFoundError(str(jobs))
            rows = api.selected_rows(jobs, parent=parent, slug=slug,
                                    attempt_id=attempt_id, read_context=read_context,
                                    append_only=True)
            result = api.classify_selection(
                jobs, rows, settle=False, observation_context=observation_context,
                registry_append_only=True)
            view = read_context.registry_view(jobs, append_only=True)
            generation = list(view.signature) if view is not None else None
        except FileNotFoundError:
            result, generation = {"state": "unknown", "reason": "registry-missing", "children": []}, None
        except OSError:
            result, generation = {"state": "unknown", "reason": "registry-unreadable", "children": []}, None
        except Exception as exc:
            result, generation = {"state": "contract-error", "reason": type(exc).__name__,
                                  "children": []}, None
        for duty, identity in requests:
            projection = shared_readiness.make_projection(
                identity, result, producer_pid=os.getpid(), producer_start=producer_start,
                incarnation=incarnation, generation=generation)
            observation = dict(duty.get("observation") or {})
            if _readiness_projection_still_fresh(observation, projection, result):
                # Same result, same producer, recent enough for every reader's
                # max age: skip rewriting the record only to move observed_at.
                continue
            observation.update(shared_readiness=projection,
                               readiness_state=result.get("state", "unknown"),
                               reason=result.get("reason", ""))
            try:
                store.update(duty["id"], observation=observation)
            except (OSError, ValueError, RuntimeError):
                continue


# A retained Claude completion duty whose record is still missing asks the shared creator
# at most this often, and backs off from there (one memo per attempt, in this process).
_RETAINED_RECORD_INTERVAL_SECONDS = 30.0
_RETAINED_RECORD_MEMO: dict = {}


_RUNNER_READINESS_TRANSPORTS = {}


def _runner_readiness_transport(server, endpoint=None):
    """Compatibility stub: native watch readiness uses no external transport."""
    return None


def _runner_readiness_fds():
    return []


def _watch_open_question_id(agent):
    """Return one exact still-open native question for this session, if present."""
    if not isinstance(agent, dict):
        return None
    harness, sid = agent.get("harness"), agent.get("session_id")
    if not harness or not isinstance(sid, str) or not sid:
        return None
    try:
        import human_wait_state
        ids = {signal.get("question_id") for signal in
               human_wait_state.read_signals(now=time.time())
               if signal.get("harness") == harness and signal.get("session_id") == sid
               and not signal.get("stale")
               and isinstance(signal.get("question_id"), str)
               and signal.get("question_id")}
        return next(iter(ids)) if len(ids) == 1 else None
    except Exception:
        return None


def _watch_receipt_question_fields(state, agent):
    """Blocked receipts carry their one exact open native question id when available."""
    question_id = _watch_open_question_id(agent) if state == "blocked" else None
    return {"question_id": question_id} if question_id else {}


def _steward_session_gone(watch_id, arm):
    """A watch's steward session is ended; its watch ends only if no live holder took over.

    After the steward's `/clear` or a handover, the sid the watch was armed under is
    ended while the seat's current holder is alive; the seat relation is read first, as
    `_watch_close_reason` does. An unreadable relation keeps the plain ended judgment."""
    seat = (arm or {}).get("steward_seat") or {}
    if not seat.get("key"):
        return True
    try:
        import dispatch_seat_handover as handover
        relation = handover.resolve_watch(watch_id, seat_key=seat["key"])
        holder = (relation or {}).get("holder") or {}
        harness, sid = holder.get("harness"), holder.get("sid")
        if (relation and isinstance(harness, str) and harness and isinstance(sid, str) and sid
                and native_lifetime(harness, sid) != "ended"):
            return False
    except Exception:  # noqa: BLE001 - an unreadable relation keeps the ended judgment
        pass
    return True


def _steward_marker_names():
    """{steward (harness, sid): the (harness, sid) its evidence names} over every marker root; None if one is unreadable."""
    names, pm = {}, peer_message
    for harness, path, data in (row for root in pm.steward_marker_roots()[0] for row in pm._iter_marker_files(root)):
        if data is None:  # no marker: skipped, as the screen and the check skip it, unless it cannot be read at all
            try:
                path.read_bytes()
            except OSError as error:  # unreadable, unless it went meanwhile
                if not isinstance(error, FileNotFoundError):
                    return None
        elif pm.is_steward_marker(data):
            names.setdefault((harness, str(data.get("session_id"))), set()).update(
                (entry.get("harness"), entry.get("session_id")) for entry in pm.steward_evidence_targets(data))
    return names


def _session_changed_in_place(harness, sid, expected, pane=None, *, census=None, steward=None, markers=None):
    """The armed process (same pid and birth) still alive runs another session: ``(its ID, None)`` when the screen joins
    ``sid`` to it (a person's /clear, a `/resume`, an OpenCode switch): its window value is ``pane``, its window's ledger
    joins them (Fleet's `_join_pane_aliases`), no OpenCode child, no other process proves it, it ends its lineage and is in
    no steward's lineage nor a target's (``steward``'s, every marker's); else ``(None, why)``; ``(None, None)``: no change."""
    try:
        import dispatch_seat_handover as handover
        import peer_address
        import session_tidy as tidy
        from peer_steward_native import _own_window_value
        pid = expected.get("pid")
        if type(pid) is not int or pid <= 1:
            return None, None
        for row in (rows := (census or peer_address.native_sessions)()):
            new = row.get("sid")
            if row.get("pid") != pid or row.get("harness") != harness or not new or new == sid:
                continue
            if native_lifetime(harness, sid, pid=pid, pid_start=expected.get("pid_start"),
                               pid_namespace=expected.get("pid_namespace")) == "ended":
                return None, None
            if not pane or _own_window_value(peer_address, row, pid) != pane:
                return None, "window"
            if any((other.get("harness"), other.get("sid")) == (harness, new) and other.get("pid") != pid for other in rows):
                return None, "shared"
            window = tidy._pane_seat_of(pane, endpoint=tidy._env_endpoint_scope(row.get("env") or {}))
            cwd = tidy.session_summary(window).get((harness, new), {}).get("cwd")
            if not cwd or sid not in tidy.pane_session_aliases(harness, new, pane, cwd, endpoint=window.endpoint):
                return None, "unjoined"
            if harness == "opencode":  # a child session the TUI shows is the same work, not a successor
                import opencode_runtime
                seen = opencode_runtime.read_session_observation(new, shell_after_seq=None)
                if seen.get("state") != "observed" or (seen.get("session") or {}).get("parent_id"):
                    return None, "child"
            if (names := (markers or _steward_marker_names)()) is None:
                return None, "marker-unreadable"
            graph = handover.lineage_graph()  # an old ID's follow would go to its end: the window does not run that
            if (how := handover._chain_end(graph, harness, new)[1]) != "self":
                return None, "old-id" if how == "successor" else "lineage-unreadable"
            held = {((steward or {}).get("harness"), (steward or {}).get("session_id")), *names, *set().union(*names.values())}
            if (harness, new) in held | {(h, handover._chain_end(graph, h, s)[0]) for h, s in held}:
                return None, "supervised"
            return new, None
    except Exception:  # noqa: BLE001 - an unreadable census says nothing
        return None, None
    return None, None


def _publish_watch_readiness(store, snapshot, *, read_context, incarnation, seats=None, agents=None):
    """Read each armed native target once per runner pass and wake its observer.

    ``seats`` keeps where each target's seat went on to, for a caller that knows nothing moved since;
    ``agents`` holds the targets a caller has just read, by watch id."""
    root = snapshot.get("watch_root") if isinstance(snapshot, dict) else None
    entries = snapshot.get("watches") if isinstance(snapshot, dict) else None
    if root is None or entries is None:
        return False
    groups = {}
    for watch_id, arm in entries:
        if not isinstance(arm, dict) or int(arm.get("observer_protocol", 0) or 0) < 3:
            continue
        paths = _watch_paths(watch_id, root)
        if paths.receipt.exists():
            continue
        agent = arm.get("agent") or {}
        key = (arm.get("server") or "default", agent.get("harness"),
               agent.get("session_id"), agent.get("pane"))
        groups.setdefault(key, []).append((watch_id, arm, paths))
    if not groups:
        return False
    producer_start = process_start_ticks(os.getpid()) or ""
    try:
        jobs_path = _watch_selected_jobs_path()
        if read_context is None:
            from peer_read_context import PeerReadContext
            read_context = PeerReadContext(registry_append_only=True)
        registry_view = read_context.registry_view(jobs_path, append_only=True)
        registry_generation = shared_readiness.registry_generation(
            jobs_path, registry_view, selected=True)
    except (OSError, ValueError, RuntimeError, AttributeError):
        registry_generation = None
    import dispatch_seat_handover as handover
    import peer_address
    changed, readiness_cache = False, {}
    census, markers = (functools.partial(read_context.native_sessions, peer_address.native_sessions),
                       functools.cache(_steward_marker_names))  # once a pass

    seats = {} if seats is None else seats

    def current_target(harness, sid, exact):
        found = seats.get((harness, sid, exact))
        if found is None:
            found = handover.resolve_recipient(
                "cross-harness-successor" if exact else "watch-target",
                harness=harness, session=sid, read_context=read_context)
            if found.state in {"confirmed", "no-handover"}:
                seats[harness, sid, exact] = found
        return found

    for (server, harness, sid, pane), watches in groups.items():
        try:
            payload = (agents or {}).get(watches[0][0]) or native_agent(
                harness, sid, pane=pane, server=server, census=census)
            observed = (payload or {}).get("result", {}).get("agent") if isinstance(payload, dict) else None
        except Exception:
            observed = None
        for watch_id, arm, paths in watches:
            expected = dict(arm.get("agent") or {})
            previous = _read_json(paths.observation) or {}
            if previous.get("state") == "terminal_pending":
                continue
            previous_wait = previous.get("native_wait") or {}
            current_pid, current_start = (observed.get("pid"), observed.get("pid_start")) if isinstance(observed, dict) else (None, None)
            exact = (isinstance(observed, dict) and observed.get("agent") == harness
                     and (observed.get("agent_session") or {}).get("value") == sid
                     and observed.get("pane_id") in {pane, "-"}
                     and current_pid == expected.get("pid")
                     and str(current_start or "") == str(expected.get("pid_start") or "")
                     and observed.get("pid_namespace") == expected.get("pid_namespace"))
            current = current_target(harness, sid, exact)
            terminal_reason = None
            successor = {}
            if current.state == "confirmed":
                terminal_reason = "session-replaced"
                successor = {"successor_harness": current.harness, "successor_session_id": current.session_id}
            elif not isinstance(observed, dict):
                if native_lifetime(harness, sid, pid=expected.get("pid"), pid_start=expected.get("pid_start"),
                                   pid_namespace=expected.get("pid_namespace")) == "ended":
                    terminal_reason = "session-ended"
                elif current.state == "no-handover":
                    # The window's ledger may name an in-place successor a pass late.
                    moved, why = _session_changed_in_place(harness, sid, expected, pane, census=census,
                                                           steward=arm.get("steward"), markers=markers)
                    if moved:
                        terminal_reason = "session-replaced"
                        successor = {"successor_harness": harness, "successor_session_id": moved}
                    elif why and (previous.get("reason"), previous.get("unconfirmed")) != (
                            "target-session-changed-unconfirmed", why):
                        _publish_observation(paths, {
                            **previous, "schema_version": _WATCH_SCHEMA, "watch_id": watch_id,
                            "reason": "target-session-changed-unconfirmed", "unconfirmed": why, "server": server,
                            "observed_ts": _utc_now()})
                        changed = True
            if terminal_reason:
                _publish_observation(paths, {
                    **previous, "schema_version": _WATCH_SCHEMA, "watch_id": watch_id,
                    "state": "terminal_pending", "reason": terminal_reason, "server": server, "agent": expected,
                    "native_wait": {"state": "result", "terminal_reason": terminal_reason,
                                    **successor, "agent": expected, "done_ts": _utc_now()},
                    "observed_ts": _utc_now()})
                _wake_watch_observer(_read_json(paths.arm) or arm)
                changed = True
                continue
            if not exact:
                continue
            state = observed.get("agent_status") or "unknown"
            if state not in {"idle", "done", "blocked", "working", "unknown"}:
                state = "unknown"
            identity_agent = {"harness": harness, "session_id": sid, "pane": pane,
                              "turn_mark": observed.get("turn_mark"),   # its first notice's, for `told`
                              "pid": current_pid, "pid_start": str(current_start),
                              "pid_namespace": observed.get("pid_namespace"),
                              "name": observed.get("name") or expected.get("name") or sid[:8]}
            # Only an accepted result counts as "already reported": an unknown record
            # keeps the state it could not attribute and must not mask the real change.
            previous_state = (previous_wait.get("agent_state")
                              if previous_wait.get("state") == "result" else None)
            initial_state, until = arm.get("initial_state"), set(arm.get("until") or ())
            # A turn ended since the arm moves its record's mark, even one no pass saw working; not with `until`.
            mark, armed_mark = observed.get("turn_mark"), arm.get("initial_turn")
            turn_ended = not until and None not in (mark, armed_mark) and mark != armed_mark
            if arm.get("told") and mark == armed_mark:   # a panel watch's second: what its first told is no news
                previous_state = previous_state or initial_state
            trigger = (state == "blocked" and previous_state != "blocked") or (
                state in {"idle", "done"} and (
                    state in until or ((turn_ended or initial_state not in {None, "unknown", state})
                                       and previous_state != state)))
            # Recheck an accepted idle/done result while its watch is pending,
            # including before the observer has a reason to request fresh authority.
            recheck = (state in {"idle", "done"} and previous_state == state
                       and (previous.get("state") == "pending"
                            or isinstance(previous.get("readiness_transition"), dict)))
            if not trigger and not recheck:
                # A no-notice observation never replaces a pending end request
                # (`_publish_observation`); that request waits for its watcher.
                if previous_wait.get("state") != "result":
                    _publish_observation(paths, {
                        **previous, "schema_version": _WATCH_SCHEMA, "watch_id": watch_id,
                        "state": "working" if state == "working" else "unknown",
                        "reason": "native-state-no-notice", "server": server,
                        "observed_status": state, "observed_ts": _utc_now()})
                continue
            result = {"agent_state": state, "agent": identity_agent,
                      "reason": "native-turn-" + state}
            if not _record_watch_native_result(paths, arm, result):
                continue
            observation = _read_json(paths.observation) or {}
            identity = _watch_readiness_identity(arm, state)
            if identity is not None and state in {"idle", "done"}:
                cache_key = (server, harness, sid, pane, current_pid, str(current_start), state)
                cached = readiness_cache.get(cache_key)
                if cached is None:
                    ident = {**identity_agent, "native_pid": current_pid,
                             "native_start": str(current_start)}
                    authority = {"rows": [], "handover_keys": []}
                    readiness = _pane_readiness(
                        arm.get("target") or sid, state,
                        expected_harness=harness, expected_sid=sid, expected_pane=pane,
                        target_observation=(state, ident), native_session_id=sid,
                        registry_append_only=True, read_context=read_context,
                        server=server, authority_out=authority)
                    if registry_generation is None:
                        projection = {"state": "unknown",
                                      "reason": "shared-readiness-registry-generation-unavailable"}
                    else:
                        projection = {"state": readiness.state, "reason": readiness.reason}
                    lineage = {"shell_pid": current_pid, "shell_start": str(current_start)}
                    cached = (projection, lineage, authority, registry_generation)
                    readiness_cache[cache_key] = cached
                projection, lineage, authority, generation = cached
                shared_readiness.publish_target_projection(
                    store.root, identity, projection, producer_pid=os.getpid(),
                    producer_start=producer_start, incarnation=incarnation,
                    generation=generation, lineage=lineage)
                transition = observation.get("readiness_transition")
                if (isinstance(transition, dict) and transition.get("identity") == identity
                        and shared_readiness.consumer_is_current(
                            {"consumer": transition.get("consumer")})):
                    shared_readiness.publish_watch_transition(
                        store.root, watch_id, identity, transition.get("token"),
                        projection, producer_pid=os.getpid(), producer_start=producer_start,
                        incarnation=incarnation, generation=generation, lineage=lineage,
                        authority=authority)
            _wake_watch_observer(_read_json(paths.arm) or arm)
            changed = True
    return changed


def _open_watches():
    """The external snapshot's watches without the ones that are over: what a wake asks about."""
    root = _watch_root()
    try:
        names = {entry.name for entry in os.scandir(root)}
    except FileNotFoundError:
        names = ()
    ids = [name[:-len(".json")] for name in names if name.endswith(".json") and not name.startswith(".")
           and not name.endswith((".receipt.json", ".ack.json", ".observation.json"))]
    return {"watch_root": root, "watches": tuple(
        (watch_id, _read_json(_watch_paths(watch_id, root).arm)) for watch_id in sorted(ids)
        if watch_id + ".receipt.json" not in names)}


def _watches_as_read(snapshot, facts, read_context):
    """What publishing the armed watches would read now, to publish again only when it changed.

    None when it must be read anyway: a target that is not seen ends, and bound work a result waits
    on ends, without a change here."""
    import peer_address
    root, read = snapshot["watch_root"], []
    if facts is None or _watch_readiness_pending(snapshot):
        return None
    for watch_id, arm in snapshot["watches"]:
        if not isinstance(arm, dict) or (paths := _watch_paths(watch_id, root)).receipt.exists():
            continue
        agent = arm.get("agent") or {}
        observed = native_agent(
            agent.get("harness"), agent.get("session_id"), pane=agent.get("pane"),
            server=arm.get("server") or "default",
            census=functools.partial(read_context.native_sessions, peer_address.native_sessions))
        if not isinstance(observed, dict):
            return None
        written = dict(_read_json(paths.observation) or {}, observed_ts=None)
        read.append((watch_id, arm, written, observed))
    return facts, read


@contextlib.contextmanager
def _runner_watch_registry_scope(snapshot):
    """Pin the runner's append-only observation for one watch publish pass.

    Other registry scopes retain their digest-verified contract. The runner's
    own writer-protocol assertion allows this one observation to reuse an
    unchanged view or its appended suffix. Keep a duplicate descriptor open
    until the scope exits: another reader may evict the cached view meanwhile,
    and an unpinned inode must never validate a replacement by reused stat.
    """
    import dispatch_registry_cache as cache
    from peer_read_context import PeerReadContext

    view = None
    held_fd = None
    if (isinstance(snapshot, dict) and snapshot.get("watch_root") is not None
            and snapshot.get("watches")):
        try:
            jobs = _watch_selected_jobs_path()
            observed = PeerReadContext(registry_append_only=True).registry_snapshot(jobs)
            if observed is not None:
                candidate = observed.view
                with cache._LOCK:
                    if (candidate._fd >= 0 and candidate._prefix_reuse_eligible
                            and not candidate.has_invalid_utf8):
                        held_fd = os.dup(candidate._fd)
                        if cache._path_matches_fd(jobs, candidate.resolved_path,
                                                  tuple(candidate.signature), held_fd):
                            view = candidate
        except (OSError, ValueError, RuntimeError, AttributeError):
            pass  # The ordinary scope re-observes; unavailable is never a cache hit.
    try:
        with cache.registry_read_scope(pinned=view):
            yield
    finally:
        if held_fd is not None:
            os.close(held_fd)


_NOTICE_KINDS = frozenset({"session-notice", "run-notice"})


def _runner_duties(store, duties=None):
    if duties is None:
        duties = store.list()
    selected = [duty for duty in duties
                if (duty.get("intent", {}).get("kind") in {"message", "retire", "registered-batch",
                                                             "session-notice", "run-notice", "steward-check",
                                                             shared_readiness.DUTY_KIND}
                    or duty.get("id", "").startswith(("message-", "delay-")))]
    seen = {duty.get("id") for duty in selected}
    root = str(store.root.resolve(strict=False))
    for duty in store.list(states={"complete"}, kinds={"message"}, cached_terminal=True):
        intent = duty.get("intent") or {}
        key = (root, duty.get("id", ""))
        if (duty.get("id") in seen or key in _HANDOFF_ACCEPTANCE_REPLAYED
                or not intent.get("handoff_acceptance")):
            continue
        ref = intent.get("ref")
        if not isinstance(ref, str) or not ref:
            continue
        try:
            row = peer_message._read_pending(ref)
            acceptance = (row or {}).get("acceptance") or {}
            import session_tidy_runner as tidy_runner
            context, predecessor, _successor, _requester, target = \
                tidy_runner._handoff_context(row, peer=peer_message)
            retire_id = acceptance.get("retire_id")
            retire = store.get(retire_id) if isinstance(retire_id, str) else None
            retired_identity = ((retire or {}).get("intent") or {}).get("identity") or {}
            if (acceptance.get("read_and_accepted") is not True
                    or not isinstance(retire, dict)
                    or (retire.get("intent") or {}).get("kind") != "retire"
                    or retire.get("state") in {"cancelled", "failed"}
                    or (retired_identity.get("server"), retired_identity.get("pane"),
                        retired_identity.get("harness"), retired_identity.get("session_id"))
                       != (predecessor.get("server"), predecessor.get("pane"),
                           predecessor.get("harness"), predecessor.get("session_id"))
                    or context.get("target") != target):
                continue
        except (OSError, ValueError, KeyError, TypeError):
            continue
        selected.append(duty)
        seen.add(duty.get("id"))
    return selected


def _reconcile_external_obligations(store, *, service_current=None, snapshot=None,
                                    settlement_context=None, handled=frozenset()):
    """Reconnect independent recovery owners from the existing lifecycle callback."""
    watches = None if snapshot is None else snapshot.get("watches")
    try:
        if snapshot is None:
            needs_watch = _watch_reconciliation_needed(service_current=service_current)
        else:
            needs_watch = _watch_reconciliation_needed(
                service_current=service_current, entries=watches)
    except Exception:
        needs_watch = True
    if needs_watch:
        try:
            if snapshot is None:
                _ensure_watch_observers(service_current=service_current)
            else:
                _ensure_watch_observers(service_current=service_current, entries=watches)
        except Exception:
            pass
    for duty in store.list(states={"complete"}, kinds={"retire"},
                           cached_terminal=True):
        if duty.get("id") in handled:
            continue  # this pass's duty loop already ran it
        try:
            _resume_retire_obligation(duty, store)
        except Exception:
            pass
    try:
        needs_batch = snapshot is not None or bool(service_current) or dispatch_batch_obligations.has_unowned_work()
    except Exception:
        needs_batch = True
    if needs_batch:
        try:
            if snapshot is None:
                dispatch_batch_obligations.ensure_observers(service_current=service_current)
            else:
                dispatch_batch_obligations.ensure_observers(
                    service_current=service_current,
                    observer_snapshot=snapshot.get("batches"),
                    settlement_context=settlement_context)
        except Exception:
            pass


def _active_index_generation(store):
    """The obligation active index's inode and mtime; None when unreadable."""
    try:
        info = os.stat(store.root / "active", follow_symlinks=False)
    except OSError:
        return None
    return (info.st_dev, info.st_ino, info.st_mtime_ns)


def _round_end_observation(read_context):
    """The round's one reading of the live session holders (`read_context`), or None.

    Every steward check of a round asks whether a session ended; they share this
    reading instead of each walking ``/proc``. It lives in the round's read context and
    is dropped with it, so the next round reads the process table again."""
    if read_context is None:
        return None
    try:
        from peer_steward_native import end_observation
        return read_context.end_observation(end_observation)
    except Exception:  # noqa: BLE001 - without it each check takes its own reading
        return None


class _RecipientFacts(typing.NamedTuple):
    """What decides who an open duty goes to and whether that session runs here."""

    running: frozenset      # the sessions that run on this server now
    generation: int         # the mark every seat hand-over moves
    markers: tuple          # the folders of the steward markers
    messages: Path          # where the open messages lie


def _recipient_facts(store, read_context):
    """``_RecipientFacts`` as they are now, or None when the live sessions cannot all be read: nobody
    is then known to be away. Taken before the seats themselves are read, so what changes in between
    shows as a change the next time."""
    sessions = _pass_native_sessions(read_context)
    if sessions is None or getattr(sessions, "unread", ()):
        return None
    import dispatch_recipient_inbox as inbox
    try:
        roots = read_context.transfer_roots(peer_message.steward_marker_roots)
        return _RecipientFacts(
            frozenset((row.get("harness"), row.get("sid")) for row in sessions if row.get("sid")),
            inbox.read_edge_generation(store.root.parents[1].resolve()),
            tuple(dispatch_batch_obligations._directory_stamp(Path(root) / "peer-steward" / harness)
                  for root in roots for harness in ("claude", "codex", "opencode")),
            peer_message._pending_dir())
    except (OSError, ValueError, TypeError, IndexError):
        return None


def _duty_transfer(duty):
    """The message an open duty sends or waits on, else None."""
    intent, observation = duty.get("intent") or {}, duty.get("observation") or {}
    ref = intent.get("ref") or observation.get("transfer_ref") or observation.get("ref")
    return ref if isinstance(ref, str) and ref else None


def _file_digest(path):
    """A small record as it is now: rewriting the same words changes nothing."""
    try:
        with open(path, "rb") as stream:
            return hashlib.sha256(stream.read()).digest()
    except FileNotFoundError:
        return None


def _file_stamp(path):
    """Which writing of a small record is there (each one is a new file), without opening it."""
    try:
        info = os.stat(path)
    except FileNotFoundError:
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


# Each open message's record as last read (``records``: its writing and the row), and who it goes to
# (``rows``), kept while neither that writing nor ``_recipient_facts`` changes.
_MESSAGE_RECIPIENTS = {"facts": (), "since": -math.inf, "records": {}, "rows": {}}
# Which sessions ended is itself read once in five seconds (``peer-message._moved_seats``), so nothing
# read sooner than this after a change is relied on.
RECIPIENT_FACTS_SETTLE_S = 6.0
# How long before its minute is over a duty goes with a pass that runs anyway (twice that, with others).
RETRY_EARLY_S = 15.0


def _facts_stand(facts):
    """Whether what is read now follows from these facts: they are known and have stood long enough."""
    kept = _MESSAGE_RECIPIENTS
    if facts != kept["facts"]:
        kept.update(facts=facts, since=time.monotonic() if kept["facts"] != () else -math.inf, rows={})
    return facts is not None and time.monotonic() - kept["since"] >= RECIPIENT_FACTS_SETTLE_S


def _message_record(ref, facts):
    """``(writing, row)`` of an open message, opened again only when it was written since; the row is None
    for a record that is gone. One that cannot be read raises and is read again the next time: what it is
    checked against (its seal, its body) can come back without a new writing."""
    folder = facts.messages if facts is not None else peer_message._pending_dir()
    stamp, kept = _file_stamp(folder / (ref + ".json")), _MESSAGE_RECIPIENTS["records"]
    held = kept.get(ref)
    if held is None or held[0] != stamp:
        held = kept[ref] = stamp, peer_message._read_pending(ref) if stamp is not None else None
    return held


def _message_recipient(duty, facts, read_context):
    """``((harness, session id), state)`` of an open message's current recipient and its row,
    ``(None, None)`` when there is none or it cannot be read."""
    ref, stand, kept = _duty_transfer(duty), _facts_stand(facts), _MESSAGE_RECIPIENTS
    if ref is None:
        return None, None
    try:
        stamp, row = _message_record(ref, facts)
        if row is None:
            return None, None
        if stand and (held := kept["rows"].get(ref)) and held[0] == stamp:
            return held[1]
        to = peer_message.pending_delivery_recipient(row, read_context=read_context) or {}
    except Exception:  # noqa: BLE001 - a row that cannot be read waits for the next pass
        return None, None
    found = (to.get("harness"), to.get("session_id")) if to.get("session_id") else None, row.get("state")
    if stand and found[0] is not None and _seats_read(read_context):
        kept["rows"][ref] = stamp, found
    return found


def _unknown_look(duty, facts):
    """What an unknown duty is tried again for: itself, and for a message whose address found nobody
    the sessions that run here."""
    message = (duty.get("intent") or {}).get("kind") == "message"
    return _obligation_retry_fingerprint(duty), facts if message else None


def _away_look(duty, facts, read_context):
    """Everything a duty whose recipient does not run here is tried again for: the duty, its message
    or completion record, its job's registry row and ``facts``. None when one cannot be read."""
    fingerprint = _obligation_retry_fingerprint(duty)
    if facts is None or fingerprint is None:
        return None
    intent, ref, records = duty.get("intent") or {}, _duty_transfer(duty), []
    try:
        if intent.get("kind") == "registered-batch":
            import dispatch_pending_delivery as pending
            jobs = Path(intent["identity"]["jobs"])
            row, _error = read_context.registry_view(jobs).completion_attempt(intent["identity"]["attempt_id"])
            job = row.completion_metadata()
            delivery_id = intent.get("notice_delivery_id") or job.get("delivery_id")
            records += [row.raw, _file_digest(pending.record_path(
                jobs.parent, job.get("parent_sid", ""), delivery_id)) if delivery_id else None]
        records.append(_file_digest(facts.messages / (ref + ".json")) if ref else None)
    except Exception:  # noqa: BLE001 - what cannot be read is looked at by every pass
        return None
    return fingerprint, tuple(records), facts


def _until_its_time(duty, facts, read_context):
    """Seconds until time alone brings this duty on: its sender is told that it waits, or its thirty
    days are over and it may close. ``inf`` when neither is still to come."""
    intent, month = duty.get("intent") or {}, peer_obligations._UNDELIVERABLE_NS / 1e9
    if intent.get("kind") == "registered-batch":
        import dispatch_pending_delivery as pending
        jobs = Path(intent["identity"]["jobs"])
        row = read_context.registry_view(jobs).completion_attempt(intent["identity"]["attempt_id"])[0]
        job = row.completion_metadata()
        delivery_id = intent.get("notice_delivery_id") or job.get("delivery_id")
        record = pending.read(jobs.parent, job.get("parent_sid", ""), delivery_id) if delivery_id else None
        ends = [since + month for since in (duty["accepted_at"], pending.made_at(record or {})) if since is not None]
    else:
        _stamp, row = _message_record(_duty_transfer(duty), facts)
        ends = [duty["accepted_at"] + month, row["created"] + _sender_delay_s(row)]
    now = time.time()
    return min((end - now for end in ends if end > now), default=math.inf)


def _seats_read(read_context):
    """Whether the seats can be read in this look: whose recipient is asked while they cannot be
    stays with the session it names, which says nothing of where it goes."""
    import dispatch_seat_handover as handover

    def read():
        try:
            handover._pass_lineage_graph(read_context)
            return True
        except Exception:  # noqa: BLE001 - whatever keeps them from being read
            return False
    return read_context.recipient_census("listing:seats-read", read)


def _waits_for_one_away(duty, away, facts, read_context):
    """Whether this duty, just tried, waits only for a session that does not run here now.
    ``away``: whom the consumer of a registered duty found so."""
    if (not _facts_stand(facts) or duty.get("state") not in {"pending", "unknown"}
            or not _seats_read(read_context)):
        return False
    intent = duty.get("intent") or {}
    if intent.get("kind") == "registered-batch":
        return isinstance(away, tuple) and away not in facts.running
    if (intent.get("kind") != "message" or duty["state"] != "pending" or intent.get("handoff_acceptance")
            or peer_obligations.closed_as_undeliverable(duty)):
        return False   # (a closed one waits for its sender to be told)
    recipient, _state = _message_recipient(duty, facts, read_context)
    return recipient is not None and recipient not in facts.running


def _reconcile_obligations(store, duties=None, *, read_context=None, retry_state=None,
                           notice_selection=None, runner_incarnation=None,
                           settlement_context=None):
    """Advance only the accepted duties owned by this runner.

    Returns the ids of the retire duties it ran; one it left (an older runner
    holds ``runner.lock``) is not among them.
    """
    ran_retires = set()
    undeliverable = []
    if duties is None:
        duties = _runner_duties(store, store.list())
    retry_state = {} if retry_state is None else retry_state
    notice_duties = [duty for duty in duties
                     if (duty.get("intent") or {}).get("kind") in _NOTICE_KINDS]
    # Accepted delivery and receipt settlement must not wait for an unrelated
    # message, batch, retirement or role check to finish. The existing consumer
    # still owns all currentness/claim checks and its bounded recipient cursor.
    if notice_duties:
        try:
            _publish_run_states(store, notice_duties)
        except (OSError, ValueError, KeyError, TypeError, RuntimeError):
            pass
        try:
            _resume_session_notice_obligations(
                notice_duties, store, read_context=read_context,
                selection=notice_selection, runner_incarnation=runner_incarnation)
        except Exception as exc:
            # Class name only: a message carries paths and ids that change per pass.
            cause = "observer-unavailable:" + type(exc).__name__
            for duty in notice_duties:
                try:
                    store.update(duty["id"], observer_error=cause)
                except Exception:
                    pass
    facts = _recipient_facts(store, read_context) if len(notice_duties) < len(duties) else None
    # What has come down to once a minute goes together: with the pass shortly before one's time, and so
    # do those that would need a pass of their own soon after it.
    soonest = min((due for _look, due, tries in retry_state.values() if tries > 6), default=math.inf)
    early = 2 * RETRY_EARLY_S if soonest - time.monotonic() <= RETRY_EARLY_S else 0.0
    # Recover an accepted card onto a legacy retire before that duty can send
    # keys. This uses the handoff replays already selected for this pass.
    for duty in sorted(duties, key=lambda row: not (row.get("intent") or {}).get("handoff_acceptance")):
        duty_id = duty.get("id", "")
        kind = (duty.get("intent") or {}).get("kind")
        if kind in _NOTICE_KINDS:
            retry_state.pop(duty_id, None)
            continue
        # These duties observe authority outside their own bytes: registry rows
        # for batches, and confirmed lineage/current recipients for notices.
        # Their bounded consumers must see that authority on every runner pass, but for one
        # whose recipient does not run here: that authority is part of its look (_away_look).
        retryable = (duty.get("state") == "unknown" and kind != "registered-batch"
                     and _obligation_retry_fingerprint(duty) is not None)
        prior = retry_state.get(duty_id)
        tried = (_unknown_look(duty, facts) if retryable else
                 _away_look(duty, facts, read_context) if kind in {"message", "registered-batch"} else None)
        if prior is not None and tried is not None and prior[0] == tried:
            if time.monotonic() < prior[1] - (early if prior[2] > 6 else 0.0):
                continue
        away = None
        try:
            if kind == "message" or duty.get("id", "").startswith(("message-", "delay-")):
                closing = _resume_message_obligation(duty, store, read_context=read_context)
                if closing is not None:
                    undeliverable.append(closing)
            elif kind == "retire":
                with peer_obligations.legacy_runner_lock(store) as acquired:
                    if acquired:
                        ran_retires.add(duty_id)
                        _resume_retire_obligation(
                            duty, store, read_context=read_context,
                            persist_followup=True, runner_lock_held=True)
            elif kind == "registered-batch":
                away = _resume_registered_obligation(duty, store, read_context=read_context)
            elif kind == "steward-check":
                observation = _round_end_observation(read_context)
                if observation is None:
                    _steward_check_module().advance(duty, store)
                else:
                    _steward_check_module().advance(duty, store, end_observation=observation)
        except Exception as exc:
            try:
                store.update(duty["id"],
                             observer_error="observer-unavailable:" + type(exc).__name__)
            except Exception:
                pass
        _release_freed_memory()
        look = None
        if retryable or facts is not None and kind in {"message", "registered-batch"}:
            try:
                latest = store.get(duty_id)
            except Exception:
                latest = None
            if latest and retryable and latest.get("state") == "unknown":
                look = _unknown_look(latest, facts)
            elif latest and _waits_for_one_away(latest, away, facts, read_context):
                # Put off only as the try itself saw it: what was written meanwhile, by it or by
                # another carrier, is for the next pass to look at.
                look = tried if _away_look(latest, facts, read_context) == tried else None
        moment = math.inf
        if look is not None and kind in {"message", "registered-batch"}:
            try:
                moment = _until_its_time(latest, facts, read_context)
            except Exception:  # noqa: BLE001 - an away one whose time cannot be told is every pass's
                look = look if retryable else None
        if away == _HELD_HERE:
            retry_state[duty_id] = None, time.monotonic(), 0   # its next try is due at once
        elif look is None:
            retry_state.pop(duty_id, None)
        else:
            # A look at one whose recipient is away names all that could change its answer, and what time
            # brings (its hour, its thirty days) has its moment: the first pass after it tries again.
            attempts = prior[2] if prior is not None and prior[0] == look else (0 if retryable else 6)
            wait = min(60.0, 2.0 ** min(attempts, 6), moment)
            retry_state[duty_id] = look, time.monotonic() + wait, attempts + 1
    if undeliverable:
        try:
            _close_undeliverable(undeliverable, store, read_context=read_context)
        except Exception:  # noqa: BLE001 - what stays open is seen again by the next pass
            pass
    return ran_retires


# A group that sends nothing on its turn (its recipient away, its transfer still
# waiting on a receipt, its window or courier refusing) does not end the pass: the
# same pass tries the next group, at most this many in all. Without this, one
# blocked group took every pass (11-11: gone sessions' backlog held a question
# answer; 12-11: other sessions' unsendable answers and completions held a
# steward's panel notice).
NOTICE_SWEEP_LIMIT = 8
# How long the runner goes without asking again whether a session is gone whose month-old notice it
# could not close: each asking reads the process table, and there is no hurry.
LEFT_BEHIND_LOOK_S = 600.0


def _resume_session_notice_obligations(duties, store, *, read_context=None,
                                       selection=None, runner_incarnation=None):
    try:
        return _resume_session_notice_pass(duties, store, read_context=read_context,
            selection=selection, runner_incarnation=runner_incarnation)
    finally:
        # Source completion may have recovered from an earlier failed write.
        # Queue its decision after carrier and source/selected locks are gone.
        import human_wait_state
        human_wait_state.flush_message_decisions()


def _codex_queue_holds(harness, sid, ref, message, *, runner_gone=bool):
    """Whether a Codex transfer still sits in that thread's native queue (unknown: it does).

    An item added behind an interrupted turn stays queued while the person's own turns come and
    go; a later answer started before it would run first. Started or steered input is no longer
    queued; any other ``native-queue-*`` receipt is checked against ``thread/queue/list``, within
    a second for all of its pages, and not at all once the runner has ended."""
    receipt = (message or {}).get("receipt")
    if (harness != "codex" or not isinstance(receipt, str) or not receipt.startswith("native-queue-")
            or receipt == "native-queue-started"):
        return False
    try:
        import codex_queue_delivery as queue
        from codex_queue_dispatch import resolve_queue_socket
        socket_path = resolve_queue_socket()
        if runner_gone():
            return True
        items = queue.list_queue(socket_path, sid, timeout=1.0, deadline=time.monotonic() + 1.0)
        return bool(queue._pending_item(items, "delivery-peer-" + ref)[0])
    except Exception:  # noqa: BLE001 - an unreadable queue keeps the wait
        return True


def _prompted_since(harness, sid, since):
    """Whether this native session took a prompt after ``since`` (a ``time.time()`` value).

    Read from the prompt boundary every prompt of the session writes (``session_tidy``
    ``prompt-seq``); unknown or unreadable is ``False``, so nothing is set aside on a guess."""
    if type(since) not in (int, float) or not math.isfinite(since):
        return False
    try:
        import session_tidy
        key = session_tidy._native_session_key(harness, sid)
        if not key:
            return False
        turn = session_tidy.read_json(session_tidy.state_root() / "prompt-seq" / (key + ".json"))
    except (OSError, ValueError, TypeError, AttributeError):
        return False
    at = turn.get("at") if isinstance(turn, dict) else None
    return bool(isinstance(turn, dict) and turn.get("harness") == harness and turn.get("sid") == sid
                and type(at) in (int, float) and math.isfinite(at) and at > since)


def _resume_session_notice_pass(duties, store, *, read_context=None,
                               selection=None, runner_incarnation=None):
    """Deliver notices through one verified attachment and the existing peer courier."""
    import dispatch_pending_delivery as pending
    from dispatch_notice_state import keep_claim
    from dispatch_seat_handover import record_recipient_binding
    from dispatch_session_sweep import (STORAGE_KEY, IDENTITY_KEY, delivery_context, delivery_display_text,
                                        delivery_holds_secret_answer, fit)
    from dispatch_recipient_receipt import claimed_send_current, release_unsubmitted_claim
    from peer_read_context import PeerReadContext
    import human_wait_state
    import session_notice

    root = store.root.parent.parent.resolve()
    jobs = root / "jobs.log"
    candidates = []
    looks = {}   # duty id -> what a look for an answer already typed into its window found (`again`, `waiting`)
    read_context = read_context or PeerReadContext(registry_append_only=True)
    not_ended = {} if selection is None else selection.setdefault("not_ended", {})
    runner_gone = (selection or {}).get("runner_gone", bool)
    closed = False
    with read_context.pinned_lineage():
        for duty in duties:
            if runner_gone():
                return   # what is owed from here on is the next runner's
            intent = duty.get("intent") or {}
            identity = intent.get("identity") or {}
            source = peer_obligations._notice_duty_source(duty, root)
            if source is None:
                continue
            source_harness, storage_sid, delivery_id, source_jobs = source
            if not source_harness or not storage_sid or not delivery_id:
                continue
            try:
                record = pending.read(root, storage_sid, delivery_id)
                if (not record or not peer_obligations._notice_duty_matches(
                        duty, record, root, storage_sid, delivery_id, source_jobs)):
                    continue
                if record.get("state") in {"acked", "rejected", "expired"}:
                    if record.get("state") == "acked" and "answer_binding" in (record.get("receipt") or {}):
                        ref = (duty.get("observation") or {}).get("transfer_ref")
                        message = peer_message._read_pending(ref, roots=[root], state_root=root) if ref else None
                        if message and message.get("state") == "received":
                            peer_obligations.acknowledge_session_notice_delivery(message, roots=[root])
                        else:
                            peer_obligations.close_received_answer(store, duty, record)
                        continue
                    # An answer that ended without arriving, here or by an older release's
                    # courier, is the person's to give again before its duty retires.
                    session_notice.release_undelivered_answer(record)
                    store.update(duty["id"], state="complete", delivery=record["state"], cleanup="complete",
                                 expected_phases={(duty.get("observation") or {}).get("phase", "waiting")})
                    continue
                if record.get("state") not in pending.OPEN_STATES:
                    continue
                session_notice.validate_pending_record(record)
                pair = record_recipient_binding(record, storage_sid, harness=source_harness,
                                                jobs=source_jobs, read_context=read_context)
                if pair is None:
                    ref = (duty.get("observation") or {}).get("transfer_ref")
                    if ref:
                        message = peer_message._read_pending(ref, roots=[root], state_root=root)
                        if message and message.get("state") == "received":
                            peer_obligations.acknowledge_session_notice_delivery(message, roots=[root])
                            continue
                    # A lease whose deadline passed cannot deliver either; the
                    # same reclaim the send stage uses returns the record to
                    # pending so the notice TTL can end it like any other.
                    if (record.get("state") == "claimed"
                            and type(record.get("claim_deadline_ns")) is int
                            and not pending.claim_is_live(record)):
                        try:
                            pending.reclaim(root, storage_sid, record["delivery_id"],
                                            now_ns=time.monotonic_ns())
                        except (pending.PendingDeliveryError, OSError, ValueError):
                            pass
                    store.update(duty["id"], state="pending", observation={
                        **(duty.get("observation") or {}), "reason": "recipient-lineage-unavailable"},
                        expected_phases={(duty.get("observation") or {}).get("phase", "waiting")},
                        skip_unchanged=True)
                    continue
                harness, recipient_sid = pair
                if selection is not None:
                    selection.setdefault("recipients", {})[duty["id"]] = pair
                look = (peer_obligations.settle_handed_answer(
                            store, duty, record, storage_sid, holder=pair,
                            lifetime=functools.partial(_pass_lifetime, read_context=read_context),
                            runner_gone=runner_gone)
                        if "answer_binding" in (record.get("receipt") or {}) else "")
                if look == "closed":
                    continue
                # SessionEnd can be followed by a resume of the same session, so its notices stay
                # parked for the existing undeliverable grace period. A pass closes one: what was
                # read for it says nothing of the next.
                if (not closed and peer_obligations.undeliverable_due(duty.get("accepted_at"))
                        and time.monotonic() >= not_ended.get(pair, 0.0)):
                    closed = _close_left_behind(store, duty, source, pair, read_context)
                    if closed:
                        continue
                    not_ended[pair] = time.monotonic() + LEFT_BEHIND_LOOK_S
                if look:
                    looks[duty["id"]] = look
                elif (harness != "codex" and record.get("claim_authority") in pending.CLAIM_AUTHORITIES
                        and _has_completion(root, storage_sid, None, record, source_jobs, harness, recipient_sid)):
                    continue   # In that conversation already: the model's reply closes it, and the rest go on.
                elif harness == "codex" and pending.read_submission_fence(root, storage_sid, delivery_id):
                    # The completion courier put it into the window's own queue, as it did before this runner
                    # sent every notice. It never goes twice: the conversation closes it, and until then it
                    # waits by itself while the window's other notices go on.
                    settle_queued_notice(root, storage_sid, record, recipient_sid)
                    continue
                import session_resume
                resume_notice = session_resume.is_resume(record)
                if resume_notice:
                    try:
                        session_resume.current(record)
                    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
                        store.update(duty["id"], state="pending", observation={
                            **(duty.get("observation") or {}), "reason": "resume-source-pending"},
                            skip_unchanged=True)
                        continue
                if (intent.get("kind") == "run-notice" and pair == ("opencode", storage_sid)
                        and not resume_notice
                        and "answer_binding" not in (record.get("receipt") or {})):
                    store.update(duty["id"], state="pending", observation={
                        **(duty.get("observation") or {}), "reason": "native-opencode-carrier-owns-notice"},
                        expected_phases={(duty.get("observation") or {}).get("phase", "waiting")},
                        skip_unchanged=True)
                    continue
                candidates.append((duty, harness, storage_sid, recipient_sid, record))
            except (OSError, ValueError, KeyError, TypeError, RuntimeError):
                continue
    if not candidates:
        return
    # A pass sends one bounded body to one exact recipient. Keep only a
    # runner-local selection cursor so an open first group cannot starve later
    # recipients. It carries no delivery or authorization evidence; candidates
    # and every record/target are re-read through the normal path each pass.
    # d6: attention (a failure, a new attention), then terminal (completion)
    # notices go first, both in group order and inside the batch; progress and
    # routine notices share the batch or wait one pass. A question answer is the
    # person's own reply: it ranks with attention, and a group's answers keep the
    # order the person gave them (`session_notice.in_answered_order`).
    ranks = {}

    def _terminal_rank(item):
        key = id(item[4])
        if key not in ranks:
            try:
                receipt = item[4].get("receipt")
                if isinstance(receipt, dict) and "answer_binding" in receipt:
                    ranks[key] = 0
                else:
                    kind = session_notice.classify(receipt)
                    ranks[key] = (0 if kind == session_notice.ATTENTION
                                  else 1 if kind == session_notice.TERMINAL else 2)
            except (TypeError, ValueError, AttributeError):
                ranks[key] = 2
        return ranks[key]

    import session_resume
    candidates.sort(key=lambda item: (item[1], item[3], _terminal_rank(item),
                                      session_resume.is_resume(item[4]), item[4]["delivery_id"]))
    groups = {}
    for item in candidates:
        groups.setdefault((item[1], item[3]), []).append(item)
    for key in groups:
        groups[key] = session_notice.in_answered_order(groups[key], lambda item: item[4])
    # A quiet routine notice to the supervisor of the run's owner (a short or metric-less
    # normal end, a metric-less checkpoint) starts no turn of its own: a recipient whose
    # every open notice is such waits, and they ride its next delivery or next input.
    def _waits(item):
        source = peer_obligations._notice_duty_source(item[0], root)
        return bool(source) and session_notice.waits_for_next_delivery(
            item[4], source[0], source[1], source[3])

    for key in list(groups):
        if all(_waits(item) for item in groups[key]):
            del groups[key]
    if not groups:
        return
    group_keys = sorted(groups)
    state_root = str(root.resolve())
    if selection is not None:
        if (selection.get("state_root") != state_root
                or selection.get("runner_incarnation") != runner_incarnation):
            selection.clear()
            selection.update(state_root=state_root,
                              runner_incarnation=runner_incarnation,
                              last_group=None)
    # A group that sent nothing on its last turn gives up its attention/terminal
    # priority until its notices change, and goes after the groups that may send:
    # however many groups are blocked, none holds another (12-11). Runner memory
    # only, like the cursor; every group still gets its turn.
    held = {} if selection is None else selection.setdefault("held_groups", {})

    def _members(key):
        return tuple(sorted(item[0]["id"] for item in groups[key]))

    blocked = {key for key in group_keys if held.get(key) == _members(key)}
    terminal_groups = {key for key in group_keys if key not in blocked
                       and any(_terminal_rank(item) < 2 for item in groups[key])}
    # A group whose every notice already found its recipient unavailable stays
    # a candidate (the session may come back), but it gets every other pass
    # only: a backlog for gone sessions must not hold a fresh notice, such as
    # a question answer, behind it (2026-11-11: 22 such groups starved one).
    def _parked(key):
        return all((item[0].get("observation") or {}).get("reason") == "recipient-unavailable"
                   for item in groups[key])

    live_keys = [key for key in group_keys if not _parked(key)]
    parked_keys = [key for key in group_keys if key not in live_keys]
    parked_turn = bool(parked_keys) and (
        not live_keys or (selection is not None and selection.get("parked_turn") is True))

    def _order(pool, cursor_name):
        # Attention/terminal groups first, then the rest, then the blocked ones,
        # each from where the last pass left off.
        last = None if selection is None else selection.get(cursor_name)
        if last is None and selection is not None and cursor_name == "last_live_group":
            last = selection.get("last_group")
        if not (isinstance(last, tuple) and len(last) == 2
                and all(isinstance(value, str) for value in last)):
            last = None
        order = []
        for keys in ([key for key in pool if key in terminal_groups],
                     [key for key in pool if key not in terminal_groups and key not in blocked],
                     [key for key in pool if key in blocked]):
            start = next((index for index, key in enumerate(keys)
                          if last is not None and key > last), 0)
            order += [(key, cursor_name) for key in keys[start:] + keys[:start]]
        return order

    # A parked turn gives one parked group the first try; the live groups follow.
    order = ((_order(parked_keys, "last_parked_group")[:1] if parked_turn else [])
             + _order(live_keys, "last_live_group"))
    if selection is not None:
        selection["parked_turn"] = bool(parked_keys) and not parked_turn
    for group_key, cursor_name in order[:NOTICE_SWEEP_LIMIT]:
        if runner_gone():
            return
        if selection is not None:
            selection[cursor_name] = group_key
            selection["last_group"] = group_key
        # Held until it sends, so a try that fails outright also yields its place.
        held[group_key] = _members(group_key)
        if _send_notice_group(store, root, jobs, group_key, groups[group_key], read_context, looks,
                              runner_gone=runner_gone):
            held.pop(group_key, None)
            return


def _close_left_behind(store, duty, source, holder, read_context):
    """Close a month-old notice whose recipient ended with no successor; whether it did.

    The record of an end can outlive it (a session opened again keeps its id), and a seat can go
    on at any time. So whether anybody is there to take the notice is read anew, for this one
    notice, right before its duty is written, and never again from here for another."""
    import dispatch_pending_delivery as pending
    from dispatch_seat_handover import record_recipient_binding, seat_way
    from peer_address import presence
    from peer_steward_native import native_lifetime
    harness, sid = holder
    source_harness, storage_sid, delivery_id, jobs = source
    root, observation = store.root.parent.parent.resolve(), duty.get("observation") or {}
    try:
        if _pass_lifetime(harness, sid, read_context) != "ended":
            return False
        record, ref = pending.read(root, storage_sid, delivery_id), observation.get("transfer_ref")
        if ((record or {}).get("state") not in pending.OPEN_STATES
                or ref and (peer_message._read_pending(ref, roots=[root], state_root=root) or {}).get(
                    "state") == "received"   # its receipt settles it
                or native_lifetime(harness, sid) != "ended" or presence(harness, sid) != "absent"
                or record_recipient_binding(record, storage_sid, harness=source_harness, jobs=jobs) != holder
                or len(seat_way(sid, harness) or ()) != 1):
            return False
    except Exception:  # noqa: BLE001 - what cannot be read proves no end
        return False
    answer = (record.get("receipt") or {}).get("answer_binding")
    store.update(duty["id"], state="complete", delivery="not-required", cleanup="complete",
        expected_phases={observation.get("phase", "waiting")},
        observation={**observation, "recipient_sid": sid,
                     "reason": "recipient-session-ended-" + ("answer" if answer else "notice") + "-preserved",
                     **({"answer_binding": dict(answer)} if answer else {})})
    return True


def _send_notice_group(store, root, jobs, group_key, group, read_context, looks, *, runner_gone=bool):
    """Try one recipient's group; True once a transfer was prepared or handed to its courier.

    ``runner_gone`` is asked right before each question to a window or a native queue and before
    the claims of a new transfer: none is begun once the runner has ended."""
    import dispatch_pending_delivery as pending
    from dispatch_notice_state import keep_claim
    from dispatch_seat_handover import record_recipient_binding
    from dispatch_session_sweep import (STORAGE_KEY, IDENTITY_KEY, delivery_context, delivery_display_text,
                                        delivery_holds_secret_answer, fit)
    from dispatch_recipient_receipt import claimed_send_current, release_unsubmitted_claim
    from peer_read_context import PeerReadContext
    import human_wait_state
    import session_notice
    import session_resume

    harness, recipient_sid = group_key
    # A notice whose prepared transfer was handed over but not yet confirmed (``queued`` or
    # ``unverified``), or cannot be read, is never redirected or resent, and the recipient's next
    # notices wait for its receipt (one transfer at a time, a person's answers in their order).
    # Once that session has taken a prompt after the hand-over (the handed-over prompt itself, or
    # anything after it, already ran), its receipt is no longer on its way: the transfer is set
    # aside, still never resent, and the rest go on (12-11: two Fleet answers waited a day unclaimed
    # behind an earlier answer whose pasted transfer never confirmed). A Codex item still in its
    # native queue (held behind an interrupted turn) is still on its way, whatever ran since.
    # A person's answer typed into a Claude window is looked for in that conversation first
    # (``settle_handed_answer``): one that never arrived goes ``again``, once, like a first delivery,
    # and one not told yet (``waiting``) steps aside the same way but keeps its duty.
    transfers, awaiting = {}, {}
    for item in group:
        obs = item[0].get("observation") or {}
        ref = obs.get("transfer_ref")
        if not ref or looks.get(item[0]["id"]) == "again":
            continue
        # One read per prepared transfer and pass: the loop below uses the same reading.
        message = transfers[item[0]["id"]] = peer_message._read_pending(ref, roots=[root], state_root=root)
        state = (message or {}).get("state")
        if state == "received":
            break   # the loop below settles it first
        if message and state not in {"queued", "unverified"}:
            continue
        since = peer_obligations.handed_over_at(harness, message, obs)
        if (not _prompted_since(harness, recipient_sid, since)
                or _codex_queue_holds(harness, recipient_sid, ref, message, runner_gone=runner_gone)):
            awaiting = {}
            break
        awaiting[item[0]["id"]] = since
    for duty_id, since in awaiting.items():
        try:
            # A set-aside transfer is never sent again, so its duty has nothing left to do: it ends
            # here, with why and the hand-over moment, instead of staying a candidate and an open
            # duty for good (12-11: two answers set aside the day before were still open). Its
            # receipt, if it comes, still settles the notice through the transfer's own receive
            # path (`acknowledge_session_notice_delivery`), and the notice record is left as it is.
            # A ``waiting`` answer's duty goes on (thirty days at most), so that the next pass looks again. So does
            # one that a window took on for a closed one: should that window close too without it, the question goes
            # back to the open windows (``settle_handed_answer``), and nobody else would look.
            current, record = next((item[0], item[4]) for item in group if item[0]["id"] == duty_id)
            obs = current.get("observation") or {}
            ends = (looks.get(duty_id) != "waiting" and not session_notice.answer_taker(record)
                    or peer_obligations.undeliverable_due(current.get("accepted_at")))
            store.update(duty_id, **({"state": "complete", "delivery": "handed-over", "cleanup": "complete"} if ends else {}),
                observation={**obs, "transfer_handed_over_at": since,
                             "reason": "transfer-awaiting-receipt" if transfers.get(duty_id)
                             else "transfer-unavailable"},
                expected_phases={obs.get("phase", "waiting")}, skip_unchanged=True)
        except (OSError, ValueError, RuntimeError, peer_obligations.ObligationError):
            pass

    def handed_over(item):
        """Whether a courier put it into a native queue itself, for this holder or an earlier one, and was never told
        that the queue took it. It is not sent again and takes no other's place."""
        try:
            return not (item[0].get("observation") or {}).get("transfer_ref") and pending.read_submission_fence(
                root, item[2], item[4]["delivery_id"]) is not None
        except (OSError, pending.PendingDeliveryError):
            return False   # the claim below reads it again
    batch = [item for item in group if item[0]["id"] not in awaiting and not handed_over(item)][:NOTICE_BATCH_LIMIT]
    if not batch:
        return
    # Resume needs idle/empty; ordinary notices keep their existing steering
    # policy. An obsolete resume must not hold a useful completion behind it.
    resume_only = session_resume.is_resume(batch[0][4])
    batch = [item for item in batch if session_resume.is_resume(item[4]) == resume_only]
    if harness == "codex" and not resume_only:
        # While the Codex turn runs, its in-turn carrier (codex_turn_carrier)
        # shows the notice at the next tool boundary or Stop, as Claude gets it
        # mid-turn. Queued here it would only open the next turn (PG-45), and two
        # carriers would race for one notice. An unprepared ordinary notice waits
        # for the next pass; once the turn ends this courier queues it as before.
        deferred = [item for item in batch
                    if not (item[0].get("observation") or {}).get("transfer_ref")
                    and "answer_binding" not in (item[4].get("receipt") or {})]
        if deferred and runner_gone():
            return
        if deferred and _codex_turn_in_progress(recipient_sid):
            for item in deferred:
                store.update(item[0]["id"], state="pending", observation={
                    **(item[0].get("observation") or {}), "reason": "codex-turn-active-in-turn-carrier"},
                    expected_phases={(item[0].get("observation") or {}).get("phase", "waiting")},
                    skip_unchanged=True)
            batch = [item for item in batch if item not in deferred]
            if not batch:
                return
    import peer_address
    import session_shell
    attachment, attachment_reason = _current_shell_binding(harness, recipient_sid)
    away = (attachment is None and attachment_reason != "target-identity-changed" and peer_address.presence(
        harness, recipient_sid, sessions=_pass_native_sessions(read_context)) != "present")
    pending_transfers = {}   # one transfer may carry several notices of this batch
    retargeted = {}
    unread = set()
    folded = []
    for item in batch:
        obs = item[0].get("observation") or {}
        ref = obs.get("transfer_ref")
        if looks.get(item[0]["id"]) == "again":
            unread.add((item[2], item[4]["delivery_id"]))   # its conversation shows it never arrived
            continue
        if ref:
            # The scan above stops early (a receipt, a transfer that still holds); one it never
            # reached is read here, as before.
            message = (transfers[item[0]["id"]] if item[0]["id"] in transfers
                       else peer_message._read_pending(ref, roots=[root], state_root=root))
            if message and message.get("state") == "received":
                matched = peer_obligations.acknowledge_session_notice_delivery(message, roots=[root])
                to = message.get("to") or {}
                if (matched and not {"answer_binding", "resource_run_id"}.intersection(item[4].get("receipt") or {})
                        and (to.get("harness"), to.get("session_id")) != group_key):
                    unread.add((item[2], item[4]["delivery_id"]))   # an earlier holder's model never answered it
                    continue
                if not matched:
                    store.update(item[0]["id"], state="unknown", observation={**obs,
                        "reason": "received-notice-history-unbound"},
                        expected_phases={obs.get("phase", "waiting")}, skip_unchanged=True)
                return
            # Accepted and ambiguous transfers are never redirected or resent (set aside above;
            # one that changed since is left for the next pass).
            if message and message.get("state") in {"queued", "unverified"}:
                return
            if message and message.get("state") == "pending":
                if away:
                    continue   # whose it is now is read once somebody is here to take it
                target = message.get("to") or {}
                if ((target.get("harness"), target.get("session_id")) == (harness, recipient_sid)
                        and peer_obligations._current_session_notice_bindings(message)):
                    pending_transfers[ref] = message
                else:
                    # An exact unsent transfer for an earlier holder stays
                    # immutable. Its original identity can recover at today's
                    # holder after the existing same-owner lease expires.
                    originals = list(peer_obligations._session_notice_delivery_bindings(message, roots=[root]))
                    if (not originals or len(originals) != len(
                            (message.get("producer_binding") or {}).get("records") or [None])):
                        return
                    for _store, _duty, record, _root, storage, delivery_id in originals:
                        retargeted[(storage, delivery_id)] = (ref, record)
            elif not message:
                # An unavailable prepared transfer is not proof of no send.
                return
    _server = os.environ.get("AGENT_HERDR_SESSION") or "default"
    sending = _SENDING_SERVER.set("" if _server == "default" else _server)
    claimed, prepared = [], []
    submitted = False
    released = ""   # the check that let go of claimed notices before any transfer was made
    try:
        if attachment_reason == "target-identity-changed":
            return
        # Every notice (question answers and resume included) goes to the exact native
        # session: a shell attachment's host takes it only when idle and empty, Codex
        # uses its exact queue, and any other session receives it at its next callback.
        target = harness + ":" + recipient_sid
        if away:
            for duty, _, _, _, _record in batch:
                store.update(duty["id"], observer_error="recipient-unavailable",
                    observation={**(duty.get("observation") or {}), "recipient_sid": recipient_sid,
                                 "reason": "recipient-unavailable"}, skip_unchanged=True)
            return

        def recipient_current():
            if attachment is not None:
                current, _reason = session_shell.exact_binding(harness, recipient_sid)
                return current == attachment
            return session_shell.exact_binding(harness, recipient_sid)[0] is None

        import session_resume
        if pending_transfers:
            # Its message duty stays the runner's. This process offers its own transfer again
            # as well, or one a busy window turned away would wait for the runner.
            for message in pending_transfers.values():
                _schedule_message_obligation(message, target)
            for message in pending_transfers.values():
                if runner_gone():
                    return
                if harness == "codex":
                    _offer_to_codex(message["ref"], recipient_sid, attachment, message.get("original_target"),
                                    sessions=_pass_native_sessions(read_context))
                else:
                    _offer_to_window(message["ref"], message, harness, recipient_sid, attachment)
            return
        if runner_gone():
            return   # before the claims: a notice claimed is on its way, and is sent
        producer_records = []
        refs = []
        # A claim is an effect boundary: the group observes current lineage once,
        # on its own context, never the read-only loop's pin. The transport check
        # below still reads fresh authority for every member.
        effect_context = PeerReadContext()
        with effect_context.pinned_lineage():
            for item_duty, item_harness, storage_sid, item_sid, original in batch:
                source_jobs = peer_obligations._notice_duty_source(item_duty, root)[3]
                fresh = pending.read(root, storage_sid, original["delivery_id"])
                if (not fresh or fresh.get("receipt_digest") != original.get("receipt_digest")
                        or record_recipient_binding(fresh, storage_sid, harness=item_harness,
                                                    jobs=source_jobs, read_context=effect_context)
                        != (harness, item_sid)
                        or not recipient_current()):
                    return
                answer = (fresh.get("receipt") or {}).get("answer_binding")
                if (answer is not None
                        and not human_wait_state.message_answer_submission_current(answer)
                        and session_notice.notice_is_current(fresh)):
                    # The queue would refuse the whole transfer for this one answer (its window
                    # changed, or one read failed). It sits out this pass unclaimed and unchanged
                    # and the rest go; keep_claim below still refuses an obsolete answer.
                    continue
                owner = "retained-rewake:" + item_duty["id"]
                prior = retargeted.get((storage_sid, fresh["delivery_id"]))
                try:
                    with peer_message.pending_lock(prior[0]) if prior else contextlib.nullcontext():
                        if prior:
                            transfer = peer_message._read_pending(prior[0], roots=[root], state_root=root)
                            if transfer and transfer.get("state") == "received":
                                peer_obligations.acknowledge_session_notice_delivery(transfer, roots=[root])
                                return
                            if not transfer or transfer.get("state") != "pending":
                                return
                            originals = list(peer_obligations._session_notice_delivery_bindings(transfer, roots=[root]))
                            if len(originals) != len(transfer["producer_binding"].get("records") or [None]):
                                return
                            fresh = pending.read(root, storage_sid, original["delivery_id"])
                            if (not fresh or (fresh.get("claim_owner") != owner
                                    and not (fresh.get("state") == "pending" and fresh.get("claim_owner") is None))
                                    or pending.received_ack_identity(fresh, storage_sid, fresh["delivery_id"])
                                       != prior[1][IDENTITY_KEY]):
                                return
                        if pending.read_submission_fence(root, storage_sid, fresh["delivery_id"],
                                expected_identity=pending.submission_fence_identity(fresh, item_sid)) is not None:
                            continue   # handed to a native queue once, never told whether it took it: only this one stays
                        # Only a verified still-pending transfer, one an earlier holder took and
                        # never answered, or a missed answer explains a sent-ambiguous preparation;
                        # native ambiguity stays held, and the rest of the batch goes.
                        resend = prior or (storage_sid, fresh["delivery_id"]) in unread
                        if fresh.get("state") not in pending.OPEN_STATES or (
                                fresh.get("state") == "sent-ambiguous" and not resend):
                            continue
                        if fresh.get("state") in {"claimed", "sent-ambiguous"}:
                            if (type(fresh.get("claim_deadline_ns")) is not int
                                    or pending.claim_is_live(fresh)):
                                return
                            fresh = pending.reclaim(root, storage_sid, fresh["delivery_id"],
                                                    now_ns=time.monotonic_ns())
                        claim = pending.claim(root, storage_sid, fresh["delivery_id"], claim_owner=owner,
                            lease_seconds=30, require_generation_proof=False, jobs=source_jobs,
                            retry_context=f"{harness}:{recipient_sid}:{target}:{item_duty['id']}")
                        original_identity = (prior[1][IDENTITY_KEY] if prior else
                            pending.received_ack_identity(original, storage_sid, original["delivery_id"]))
                        if pending.received_ack_identity(claim, storage_sid, fresh["delivery_id"]) != original_identity:
                            release_unsubmitted_claim(root, storage_sid,
                                {**original, IDENTITY_KEY: original_identity}, owner, item_sid)
                            return
                    if not keep_claim(root, storage_sid, fresh["delivery_id"], claim, owner, jobs=source_jobs):
                        # d7: a run notice whose exact parent completion is already
                        # recorded is folded, not sent alone. It stays rejected (its
                        # replacement is that completion receipt); one summary line
                        # rides the body of the notices this pass does send.
                        # A rejected notice that cannot fold has no replacement, but
                        # it must not abandon members already claimed in this batch:
                        # keep them moving and leave this one rejected.
                        summary = session_notice.fold_summary(fresh)
                        if summary is None:
                            continue
                        folded.append(summary)
                        continue
                    stored = dict(claim)
                    identity = pending.received_ack_identity(stored, storage_sid, fresh["delivery_id"])
                    view = {**claim, STORAGE_KEY: storage_sid, IDENTITY_KEY: identity,
                            **session_notice.taken_over_question(fresh, (harness, recipient_sid))}
                    claimed.append((item_duty, storage_sid, fresh["delivery_id"], owner, stored, view))
                    producer_records.append({"duty_id": item_duty["id"], "storage_sid": storage_sid,
                        "delivery_id": fresh["delivery_id"], "receipt_digest": fresh["receipt_digest"]})
                    refs.extend((item_duty["id"], fresh["delivery_id"]))
                except (OSError, ValueError, RuntimeError):
                    return
        if not claimed:
            return
        body = delivery_context([(root, [entry[5] for entry in claimed])])
        # A secret answer's body never reaches the window: without its sealed `•••` line the
        # window gets a pointer to the private copy instead (peer-message `private_body`).
        private_body = delivery_holds_secret_answer([(root, [entry[5] for entry in claimed])])
        folded_block = ("\n\nfolded run notices (parent completion already received):\n"
                        + "\n".join(f"- {line}" for line in folded)) if folded else ""
        trailer = peer_message.peer_trailer("runtime", None, "Hearting runtime", transfer_ref="0" * 32)
        size = lambda text: len((text + folded_block + "\n\n" + trailer).encode("utf-8"))  # noqa: E731
        if (not private_body and size(body) > peer_message._PENDING_BYTES
                and _peer_reference_access_evidence(harness, recipient_sid, binding=attachment,
                    native_owner=None if attachment is not None or harness != "codex"
                    else _prompt_codex_native_owner(recipient_sid)) is None):
            # One transfer holds at most `_PENDING_BYTES` of inline text. The members whose whole
            # text fits, from the front of the order it shows them in, go now; the rest were never
            # prepared and wait, unclaimed, for the next pass (`fit`, as a hook context is fitted).
            body, chosen, _rest = fit([(root, [entry[5] for entry in claimed])], delivery_context,
                                      peer_message._PENDING_BYTES, measure=size)
            kept = {id(view) for _root, views in chosen for view in views}
            for _duty, storage_sid, _delivery_id, owner, stored, view in claimed:
                if id(view) not in kept:
                    release_unsubmitted_claim(root, storage_sid, stored, owner, recipient_sid)
            claimed = [entry for entry in claimed if id(entry[5]) in kept]
            going = {(entry[1], entry[2]) for entry in claimed}
            producer_records = [row for row in producer_records
                                if (row["storage_sid"], row["delivery_id"]) in going]
            refs = [value for entry in claimed for value in (entry[0]["id"], entry[2])]
        display_line = None if folded else delivery_display_text([(root, [entry[5] for entry in claimed])])
        if folded:
            body += folded_block
        producer = {"schema": peer_message._SESSION_NOTICE_PRODUCER_SCHEMA,
            "duty_id": claimed[0][0]["id"], "jobs": str(jobs.resolve()),
            "records": producer_records,
            "recipient": {"harness": harness, "session_id": recipient_sid}}
        sender = {"harness": "runtime", "session_id": None, "name": "Hearting runtime"}
        if not peer_message._valid_session_notice_producer_binding(producer, sender,
                producer["recipient"], refs):
            released = "producer-binding"
            return
        def bind_transfer(ref):
            prepared.append(ref)
            for item_duty, storage_sid, delivery_id, _owner, _stored, _view in claimed:
                previous = {key: value for key, value in (item_duty.get("observation") or {}).items()
                            if key != "transfer_handed_over_at"}   # an earlier transfer's moment
                bindings = {**(previous.get("transfer_bindings") or {}), ref: producer}
                store.update(item_duty["id"], observation={**previous, "transfer_ref": ref,
                    "transfer_bindings": bindings,
                    "storage_sid": storage_sid, "delivery_id": delivery_id,
                    "recipient_sid": recipient_sid, "producer_binding": producer},
                    expected_phases={previous.get("phase", "waiting")})
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8") as body_file:
            body_file.write(body)
            body_file.flush()
            # One going again names the transfer that was missed: a new one, not that one asked for again.
            refs += ["missed-transfer:" + entry[0]["observation"]["transfer_ref"] for entry in claimed
                     if looks.get(entry[0]["id"]) == "again"]
            ref_args = [arg for ref in dict.fromkeys(refs) for arg in ("--ref", ref)]
            args = build_parser().parse_args(["prompt", target, "--body-file", body_file.name,
                                               *ref_args])
            if any(not recipient_current() for _entry in claimed):
                released = "recipient-changed"
                return
            for _duty, storage_sid, delivery_id, owner, stored, _view in claimed:
                source_jobs = peer_obligations._notice_duty_source(_duty, root)[3]
                if not claimed_send_current(root, storage_sid, stored, owner, harness, recipient_sid,
                                            jobs=source_jobs):
                    released = "send-authority"
                    return
            if any(session_resume.is_resume(entry[4]) for entry in claimed):
                # Re-read input authority immediately before submission. The shell
                # host rechecks idle/empty input at its own inject boundary.
                released = "resume-input"
                try:
                    if any(not session_resume.current(entry[4], for_submission=True)
                           for entry in claimed if session_resume.is_resume(entry[4])):
                        return
                except (OSError, ValueError, KeyError, TypeError, RuntimeError):
                    return
            released = ""
            code = cmd_prompt(args, expected_recipient=(harness, recipient_sid),
                              on_prepared=bind_transfer, producer_binding=producer,
                              **({"display_line": display_line} if display_line else {}),
                              **({"private_body": True} if private_body else {}))
            submitted = code in {0, 3}
            released = "" if prepared or submitted else "courier-" + str(code)
            return bool(prepared) or submitted
    finally:
        _SENDING_SERVER.reset(sending)
        for item_duty, storage_sid, delivery_id, owner, stored, _view in claimed:
            try:
                current = pending.read(root, storage_sid, delivery_id)
                if current and current.get("state") == "acked":
                    continue
                if prepared or submitted:
                    pending.mark_sent_ambiguous(root, storage_sid, delivery_id, claim_owner=owner,
                        expected_identity=pending.received_ack_identity(stored, storage_sid, delivery_id))
                    store.update(item_duty["id"], state="pending", delivery="peer-courier", cleanup="pending",
                        expected_phases={(item_duty.get("observation") or {}).get("phase", "waiting")})
                else:
                    release_unsubmitted_claim(root, storage_sid, stored, owner, recipient_sid)
                    if released:
                        # Said on the duty (12-11: a steward's notice was let go of in 156 ms
                        # with no transfer and no word of which check did it).
                        previous = item_duty.get("observation") or {}
                        store.update(item_duty["id"], observation={
                            **previous, "reason": "released-before-transfer:" + released},
                            expected_phases={previous.get("phase", "waiting")}, skip_unchanged=True)
            except (OSError, ValueError, RuntimeError, peer_obligations.ObligationError):
                pass  # The original lease and prepared transfer remain recoverable.


def _component_proven_ended(component, process_cache=None, observation=None):
    """A lineage component is ended only when native lifetime proves every SID ended."""
    for harness, session_id in component:
        key = (harness, session_id)
        if process_cache is not None and key in process_cache:
            observed = process_cache[key]
        else:
            observed = native_lifetime(harness, session_id, observation=observation)
            if process_cache is not None:
                process_cache[key] = observed
        if observed != "ended":
            return False
    return True


def _retire_finished_lineage_bundles(store, *, now=None, deadline_ns=None):
    """Archive a finished lineage bundle after all five conditions hold."""
    import dispatch_recipient_inbox as inbox
    import session_tidy as tidy
    from dispatch_seat_handover import lineage_graph

    now = time.time() if now is None else float(now)
    root = store.root.parent.parent.resolve()
    jobs = root / "jobs.log"
    result = {"components": 0, "retired": 0, "ledgers": 0, "skipped": 0}
    try:
        graph = lineage_graph()
    except (OSError, ValueError, TypeError):
        return {**result, "skipped": 1}
    components = _lineage_components(graph)
    if not components:
        # No lineage bundle can be retired; do not ask herdr for a census.
        return result
    sessions = tidy.state_root() / "sessions"
    archive = tidy.state_root() / RETIRE_ARCHIVE_DIRECTORY
    process_cache = {}
    from peer_steward_native import end_observation
    pass_observation = end_observation()
    for component in components:
        if deadline_ns is not None and time.monotonic_ns() >= deadline_ns:
            result["skipped"] += 1
            break
        result["components"] += 1
        if any(vertex in graph.unresolved for vertex in component):
            result["skipped"] += 1
            continue
        ledgers = sorted({key for vertex in component
                          for key in graph.ledger_keys.get(vertex, ())})
        if not ledgers:
            result["skipped"] += 1
            continue
        if any(_sid_has_open_notice(root, sid) for _harness, sid in component):
            result["skipped"] += 1
            continue
        if _component_has_open_binding(graph, component, jobs):
            result["skipped"] += 1
            continue
        if _component_has_role_rows(graph, component, store):
            result["skipped"] += 1
            continue
        last = _component_last_activity(graph, component)
        if last is None or now - last < RETIRE_ACTIVITY_SECONDS:
            result["skipped"] += 1
            continue
        if not _component_proven_ended(component, process_cache, pass_observation):
            result["skipped"] += 1
            continue
        try:
            archive.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError:
            result["skipped"] += 1
            continue
        moved = 0
        for ledger_key in ledgers:
            source = sessions / (ledger_key + ".jsonl")
            if not source.is_file() or source.is_symlink():
                continue
            destination = archive / source.name
            placeholder = None
            if os.path.lexists(destination):
                # Never overwrite an archived ledger for a re-used key: keep
                # the earlier retirement under its own name and give this one
                # a unique sibling.
                try:
                    fd, unique = tempfile.mkstemp(prefix=f"{source.stem}.retired-",
                                                  suffix=".jsonl", dir=archive)
                except OSError:
                    continue
                os.close(fd)
                destination = Path(unique)
                placeholder = destination
            try:
                os.replace(source, destination)
            except OSError:
                if placeholder is not None:
                    with contextlib.suppress(OSError):
                        os.unlink(placeholder)
                continue
            # The source keeps its last-write mtime; retention counts from the
            # retirement, so stamp the moved ledger explicitly.
            with contextlib.suppress(OSError):
                os.utime(destination, None)
            moved += 1
        if moved:
            result["retired"] += 1
            result["ledgers"] += moved
            try:
                from dispatch_seat_handover import publish_lineage_rows
                publish_lineage_rows(inbox.dispatch_inbox_root())
            except (OSError, ValueError, TypeError):
                pass
            try:
                inbox.bump_edge_generation(inbox.dispatch_inbox_root())
            except (OSError, ValueError, TypeError):
                pass
        else:
            result["skipped"] += 1
    return result


# The last (pgid, log pass) whose group was seen still populated, and when: the
# group is looked at again at most once a minute, not on every runner tick.
_RETENTION_GROUP_SEEN: dict = {}


def _log_retention_follow_up_due(jobs, state):
    """Whether the log retirement left more to do and the previous start has settled.

    Read-only on the log retirement state. Anything unknown means no: the six-hour
    duty stays the fallback, so an unreadable state never turns into a tight loop.
    """
    try:
        import dispatch_log_retention
        from dispatch_contract import process_group_observation as observe_group

        pass_ns = dispatch_log_retention.follow_up_pass_ns(jobs)
        last = state.get("last_pass_ns") if isinstance(state, dict) else None
        if not pass_ns or type(last) is not int or last <= 0:
            return False
        # A log pass must have run since the previous start; otherwise a state that
        # cannot be written, or a pass that keeps finding the lock busy, would restart
        # the child every minute.
        if pass_ns <= last:
            return False
        if "child_pgid" not in state:
            # A start recorded before this rule (or a runner that died between its two
            # writes) names no group; one overlapping start is harmless because each
            # retention pass takes its own lock and an overlapping one returns busy.
            return True
        pgid = state["child_pgid"]
        if type(pgid) is not int or pgid <= 0:
            return False
        seen = _RETENTION_GROUP_SEEN.get("key") == (pgid, pass_ns) and (
            time.monotonic() - _RETENTION_GROUP_SEEN.get("at", 0.0)
            < dispatch_log_retention.BACKLOG_DUE_SECONDS)
        if seen:
            return False
        if observe_group(pgid).state == "empty":
            return True
        _RETENTION_GROUP_SEEN.update(key=(pgid, pass_ns), at=time.monotonic())
        return False
    except Exception:  # noqa: BLE001 -- unknown means the six-hour duty
        return False


def _runner_maintenance_pass(store):
    """Publish derived observations and run the bounded global cleanup duties."""
    import dispatch_recipient_inbox as inbox

    identity = store._state_root_identity
    if not store._state_root_identity_is_current():
        # The root that carries every duty below was removed or replaced (a
        # finished test's temporary home). Stop writing; the runner loop's
        # next lock check exits.
        return {}
    root = store.root.parent.parent.resolve()
    deadline_ns = time.monotonic_ns() + int(MAINTENANCE_TIME_BUDGET_S * 1_000_000_000)
    result = {}
    # The Stop header reads this file; publish before the cleanup duties so a
    # long reconcile backlog cannot starve it for hours.
    try:
        result["steward_relations"] = _publish_steward_relations(
            root, expected_root_identity=identity)
    except (OSError, ValueError, TypeError, RuntimeError):
        pass
    try:
        result["lineage_rows"] = _publish_lineage_rows_duty(
            root, deadline_ns=deadline_ns, expected_root_identity=identity)
    except (OSError, ValueError, TypeError, RuntimeError):
        pass
    # The peer history prune and the recipient index are what every prompt
    # and Stop hook reads; they run before the registry reconcile, each with
    # its own share of the budget, so a reconcile backlog cannot keep them
    # from ever running (2026-11-03: neither had run once and the pending
    # history held 4,138 received rows past the 7-day window).
    try:
        state = peer_obligations.read_runner_duty_state(root, "peer-history")
        if (peer_obligations.runner_duty_due(state, RECONCILE_DUE_SECONDS)
                and time.monotonic_ns() < deadline_ns):
            cursor = state.get("cursor")
            counts = _prune_received_peer_history(
                deadline_ns=min(deadline_ns, time.monotonic_ns()
                                + int(PEER_HISTORY_TIME_BUDGET_S * 1_000_000_000)),
                start_after=cursor if isinstance(cursor, str) else None)
            result["peer_history"] = counts
            # Peer requests on the same due pass: a confirmation a writer left after its
            # seal is finished from that seal, then requests closed (or never sealed) for
            # 14 days go; an open request is never removed for its age.
            try:
                import peer_request
                request_counts = peer_request.maintain()
                result["peer_requests_settled"] = request_counts["settled"]
                result["peer_requests_pruned"] = request_counts["pruned"]
            except (OSError, ValueError, ImportError):
                pass
            peer_obligations.write_runner_duty_state(
                root, "peer-history", {
                    "last_pass_ns": time.time_ns() if counts.get("complete", True) else 0,
                    "cursor": counts.get("cursor"),
                    "removed": counts["removed"],
                    "locks_removed": counts.get("locks_removed", 0)},
                expected_root_identity=identity)
    except (OSError, ValueError, RuntimeError):
        pass
    try:
        result["peer_index"] = _publish_peer_indexes(
            root, deadline_ns=deadline_ns, expected_root_identity=identity)
    except (OSError, ValueError, TypeError, RuntimeError):
        pass
    try:
        state = peer_obligations.read_runner_duty_state(root, "reconcile")
        if (peer_obligations.runner_duty_due(state, RECONCILE_DUE_SECONDS)
                and time.monotonic_ns() < deadline_ns):
            import dispatch_completion_join as join
            from peer_read_context import PeerReadContext
            jobs = root / "jobs.log"
            remaining = max(0.0, (deadline_ns - time.monotonic_ns()) / 1_000_000_000)
            cursor = state.get("cursor")
            registry_cursor = state.get("registry_cursor")
            # At most half of what is left, so the duties after it (retire,
            # inbox prefill) also run while a reconcile cycle spans many passes.
            counts = join.reconcile_pending_delivery(
                jobs, max_rows=RECONCILE_MAX_ROWS,
                time_budget_s=min(RECONCILE_TIME_BUDGET_S, remaining / 2),
                start_after=cursor if isinstance(cursor, str) else None,
                registry_start=(registry_cursor if isinstance(registry_cursor, int)
                                and not isinstance(registry_cursor, bool) else None),
                read_context=PeerReadContext(registry_append_only=True))
            result["reconcile"] = counts
            complete = (not counts.get("budget_exhausted") and counts.get("cursor") is None
                        and counts.get("registry_cursor") is None)
            peer_obligations.write_runner_duty_state(
                root, "reconcile", {
                    # An unfinished walk is due on the next pass, not in six hours,
                    # and resumes where it stopped: the first 2,575-record backlog
                    # then clears within hours.
                    "last_pass_ns": time.time_ns() if complete else 0,
                    "cursor": counts.get("cursor"),
                    "registry_cursor": counts.get("registry_cursor"),
                    "rows_read": counts.get("rows_read", 0),
                    "records_read": counts.get("records_read", 0),
                    "pruned_records": counts.get("pruned_records", 0),
                    "expired": counts.get("expired", 0),
                    "budget_exhausted": counts.get("budget_exhausted", 0)},
                expected_root_identity=identity)
    except (OSError, ValueError, RuntimeError):
        pass
    try:
        state = peer_obligations.read_runner_duty_state(root, "retire")
        if (peer_obligations.runner_duty_due(state, MAINTENANCE_DUE_SECONDS)
                and time.monotonic_ns() < deadline_ns):
            counts = _retire_finished_lineage_bundles(store, deadline_ns=deadline_ns)
            counts.update(_purge_retired_archives())
            result["retire"] = counts
            peer_obligations.write_runner_duty_state(
                root, "retire", {
                    "last_pass_ns": time.time_ns(), "retired": counts.get("retired", 0),
                    "ledgers": counts.get("ledgers", 0),
                    "purged": counts.get("removed", 0)},
                expected_root_identity=identity)
            if counts.get("retired"):
                # A retirement bumps the edge generation; republish in this
                # same pass rather than waiting for the next due check.
                try:
                    result["steward_relations"] = _publish_steward_relations(
                        root, expected_root_identity=identity)
                except (OSError, ValueError, TypeError, RuntimeError):
                    pass
    except (OSError, ValueError, RuntimeError):
        pass
    try:
        state = peer_obligations.read_runner_duty_state(root, "inbox-prefill")
        generation = inbox.read_edge_generation(root)
        # A fresh install has no confirmed edge writer yet (generation 0), but
        # a live OpenCode/carrier session still needs its first derived inbox;
        # the hooks of a session that never prompts own nothing. The first pass
        # publishes it and every later edge change or due window refreshes it.
        due = (state.get("edge_generation") != generation
               or peer_obligations.runner_duty_due(state, INBOX_PREFILL_DUE_SECONDS))
        if due and time.monotonic_ns() < deadline_ns:
            counts = _prefill_live_inboxes(
                root, deadline_ns=deadline_ns, expected_root_identity=identity)
            result["inbox"] = counts
            peer_obligations.write_runner_duty_state(
                root, "inbox-prefill", {
                    "last_pass_ns": time.time_ns(), "edge_generation": generation,
                    "written": counts["written"], "skipped": counts["skipped"]},
                expected_root_identity=identity)
    except (OSError, ValueError, RuntimeError):
        pass
    try:
        # The processes that watch compute and resource runs end with the server, and only an install attached
        # them again. The first pass of a boot does now, then one per due window; an end nobody watched is told.
        state, boot = peer_obligations.read_runner_duty_state(root, "run-watch"), _boot_id()
        from dispatch_contract import stable_state_root
        if (root == stable_state_root(os.environ).resolve()   # never a fixture's own root
                and (state.get("boot_id") != boot
                     or peer_obligations.runner_duty_due(state, MAINTENANCE_DUE_SECONDS))):
            peer_obligations.write_runner_duty_state(
                root, "run-watch", {"last_pass_ns": time.time_ns(), "boot_id": boot},
                expected_root_identity=identity)
            child = end_with_test(subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve().parent / "resource-observers.py")],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True, close_fds=True, cwd=str(root)))
            result["run_watch"] = {"started": child.pid}
    except (OSError, ValueError, RuntimeError):
        pass
    try:
        # The post-exit retention passes (worker homes, attempt logs, reusable runtimes,
        # the registry archive) otherwise run only when a dispatch's reap watch ends; with
        # nothing dispatched they never would. Each keeps its own due gate; they may take
        # longer than this pass's budget, so they run in their own short-lived process.
        state = peer_obligations.read_runner_duty_state(root, "retention")
        jobs = root / "jobs.log"
        from dispatch_contract import stable_state_root
        canonical = root == stable_state_root(os.environ).resolve()   # never a fixture's own root
        due = canonical and jobs.is_file() and peer_obligations.runner_duty_due(
            state, MAINTENANCE_DUE_SECONDS)
        follow = (canonical and jobs.is_file() and not due
                  and _log_retention_follow_up_due(jobs, state))
        if due or follow:
            # Recorded first: a start that fails is not retried before the next due window.
            launched = time.time_ns()
            peer_obligations.write_runner_duty_state(
                root, "retention", {"last_pass_ns": launched},
                expected_root_identity=identity)
            child = subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve().parent / "dispatch_registry_archive.py"),
                 "retention", "--jobs", str(jobs)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True, close_fds=True, cwd=str(root))
            # It forks the passes off and exits at once, so this wait is short and leaves no zombie.
            with contextlib.suppress(subprocess.TimeoutExpired):
                child.wait(timeout=10)
            # The child leads its own process group and the forked passes stay in it, so
            # its pid names the group the next follow-up checks for emptiness.
            with contextlib.suppress(OSError, ValueError, RuntimeError):
                peer_obligations.write_runner_duty_state(
                    root, "retention", {"last_pass_ns": launched, "child_pgid": child.pid},
                    expected_root_identity=identity)
            result["retention"] = {"started": child.pid}
            if follow:
                result["retention"]["follow_up"] = 1
    except (OSError, ValueError, RuntimeError):
        pass
    try:
        # Once a day, remove the worktrees Hearting made that nothing uses any more. One folder
        # takes seconds on a network drive, so it runs in its own process, one folder at a time.
        state = peer_obligations.read_runner_duty_state(root, "worktrees")
        jobs = root / "jobs.log"
        from dispatch_contract import stable_state_root
        if (root == stable_state_root(os.environ).resolve() and jobs.is_file()
                and peer_obligations.runner_duty_due(state, WORKTREE_DUE_SECONDS)):
            peer_obligations.write_runner_duty_state(
                root, "worktrees", {"last_pass_ns": time.time_ns()}, expected_root_identity=identity)
            child = subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve().parent / "worktree-cleanup.py"),
                 "_sweep", str(jobs)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True, close_fds=True, cwd=str(root))
            with contextlib.suppress(subprocess.TimeoutExpired):
                child.wait(timeout=10)   # it forks the pass off and exits at once
            result["worktrees"] = {"started": child.pid}
    except (OSError, ValueError, RuntimeError):
        pass
    return result


def _observation_process_scope():
    """One ``/proc`` walk shared by every read of an observe-only publish pass, taken
    only if a read needs it (an idle pass walks nothing)."""
    try:
        from dispatch_contract import process_table_scan_scope
        return process_table_scan_scope(lazy=True)
    except Exception:  # noqa: BLE001 - without it each read walks /proc itself, as before
        return contextlib.nullcontext()


def _release_freed_memory(*, min_interval=5.0):
    peer_obligations.release_freed_memory(min_interval=min_interval)


def _runner_settlement_context(store):
    """The runner's owner-settlement context: proofs kept across restarts, cold
    owner history proved a slice per pass."""
    context = dispatch_batch_obligations.OwnerSettlementReadContext()
    try:
        path = store.root.parent / "runner-duties" / "settled-owners.json"
        context.proof_path = path
        context.load_settled_proofs(path)
    except Exception:  # noqa: BLE001 - without it history is re-proved as before
        context.proof_path = None
    # Cold owner history is proved a slice per pass; the next pass resumes.
    limit = getattr(context, "limit_owner_scan", None)
    if callable(limit):
        limit(dispatch_batch_obligations.RUNNER_OWNER_SCAN_BUDGET_S)
    return context


def _shared_revision_pass():
    """One runner pass proves each immutable shared spec revision it reads once."""
    try:
        from artifact_producer_spec import shared_revision_read_scope
    except Exception:  # noqa: BLE001 - without it each read verifies as before
        return contextlib.nullcontext()
    return shared_revision_read_scope()


def _steward_relation_pass():
    """One runner pass resolves the steward role relations once per ledger generation."""
    try:
        return _steward_check_module().relation_pass()
    except Exception:  # noqa: BLE001 - without it each check resolves them as before
        return contextlib.nullcontext()


# The readiness thread rests this many times the CPU a look took, so that it takes no more than a tenth of a core: one
# finished attempt whose row stayed open cost it half a second a look, every second, for four days (12-31).
READINESS_REST = 9


def _runner_readiness_loop(state_root, lock_fd, incarnation, stop_event):
    """Keep attempt projections independent of slow obligation reconciliation."""
    from peer_read_context import PeerReadContext
    from runtime_observation import ObservationContext

    _trust_unchanged_ledgers()
    store = peer_obligations.ObligationStore(
        state_root, allow_state_root_creation=False)
    while not stop_event.is_set():
        if not _runner_lock_current(store, lock_fd):
            return
        began = time.thread_time()
        store.begin_read_pass()
        try:
            duties = store.list(kinds={shared_readiness.DUTY_KIND},
                                fast_active_only=True)
            if duties and incarnation:
                read_context = PeerReadContext(registry_append_only=True)
                observation_context = ObservationContext()
                try:
                    with _observation_process_scope():
                        _reconcile_readiness_observations(
                            store, duties, read_context=read_context,
                            observation_context=observation_context, incarnation=incarnation)
                except Exception:
                    pass
        except (OSError, ValueError, RuntimeError, peer_obligations.ObligationError):
            duties = ()
        finally:
            store.end_read_pass()
        # A dear look rests in proportion, within the age at which a projection is written again.
        stop_event.wait(max(1.0 if duties else 2.0, min(
            shared_readiness.MAX_AGE_SECONDS / 3, READINESS_REST * (time.thread_time() - began))))


def _follow_moved_windows(store, read_context, *, runner_gone=bool):
    """Send what registered work of this server has for a window that went on to another one (``session_move.left``):
    the end of a job, or what a job that still runs asks. Only the notice process does, so no settlement holds it up,
    and a child makes the call (``peer_servers.follow_window``), so no other notice waits for that server.
    ``runner_gone`` is asked before each job: the call on its way goes on, and the next runner makes the others."""
    left = {}
    for duty in store.list(kinds={"registered-batch"}, fast_active_only=True):
        sid = ((duty.get("intent") or {}).get("identity") or {}).get("session_id") or ""
        if sid not in left:
            left[sid] = any(_window_moves(harness, sid) for harness in ("claude", "codex"))
        if not left[sid]:
            continue
        if runner_gone():
            return
        try:
            _follow_moved_window(duty, store, read_context)
        except Exception as exc:  # noqa: BLE001 - the next round looks again
            with contextlib.suppress(Exception):
                store.update(duty["id"], observer_error="observer-unavailable:" + type(exc).__name__)


def _follow_moved_window(duty, store, read_context):
    """One job, one text at a time. Its first words stay on the duty until it is received, so that a try whose answer
    got lost is followed by the same message, whatever has changed in the language or the report since."""
    import dispatch_pending_delivery as pending
    import peer_address
    import peer_servers
    from dispatch_completion_join import current_attempt_row
    from dispatch_notice_state import keep_claim
    from dispatch_recipient_receipt import claimed_send_current, release_unsubmitted_claim
    from dispatch_seat_handover import completion_recipient
    from dispatch_session_sweep import (
        IDENTITY_KEY, STORAGE_KEY, addressed_records, is_completion_record, is_human_gate_record, moved_delivery_text)
    from dispatch_supervision import CONTINUED_KEY, continue_for_parent
    from harness_capabilities import parent_completion

    intent = duty["intent"]
    identity, notice_id = intent["identity"], intent.get("notice_delivery_id")
    jobs, attempt = Path(identity["jobs"]), identity["attempt_id"]
    root = jobs.parent
    row = current_attempt_row(jobs, attempt, read_context=read_context)
    if row is None or row.status not in {"open", "running", "done"}:
        return
    sid, harness = completion_recipient(row.metadata, jobs, status="" if notice_id else row.status,
                                        read_context=read_context)
    harness = harness or identity["harness"]
    if not _window_moves(harness, sid) or peer_address.presence(harness, sid) != "absent":
        return
    storage = row.metadata.get("parent_sid", "")
    if notice_id:
        record = pending.read(root, storage, notice_id)
    else:  # what this session would take at its next prompt, were it still here: a question first, then the end
        records = [one for one in addressed_records(root, parent_completion(harness)["carrier"], sid)[0]
                   if attempt in (one.get("attempt_ids") or []) and (one.get("receipt") or {}).get("kind") != "notice"
                   # (a Codex window's own courier says so as it stops with the window, which only moved)
                   and (one.get("receipt") or {}).get("reason") != "parent-session-ended"]
        record = min(records, key=lambda one: (not is_human_gate_record(one), not is_completion_record(one)), default=None)
    if (record is None or record["state"] not in pending.OPEN_STATES
            or peer_obligations.undeliverable_due(pending.made_at(record))):
        return  # (the runner's main thread makes a missing record, and ends what is over)
    storage, delivery_id = record.get(STORAGE_KEY) or storage, record["delivery_id"]
    owner = "follows-window:" + duty["id"]
    try:
        if record["state"] != "pending":
            pending.reclaim(root, storage, delivery_id, now_ns=time.monotonic_ns())
        claimed = pending.claim(root, storage, delivery_id, claim_owner=owner,
                                lease_seconds=peer_servers.FOLLOW_SECONDS)
    except pending.PendingDeliveryError:
        return  # a call is on its way, or it is another carrier's
    claimed[IDENTITY_KEY] = pending.received_ack_identity(claimed, storage, delivery_id)
    if not keep_claim(root, storage, delivery_id, claimed, owner, jobs=jobs):
        return
    if not claimed_send_current(root, storage, claimed, owner, harness, sid, jobs=jobs):
        release_unsubmitted_claim(root, storage, claimed, owner, sid)
        return
    texts = (duty.get("observation") or {}).get("follows") or {}
    if delivery_id not in texts:
        if continued := continue_for_parent(claimed, session_id=sid, recipient_kind=intent["carrier"]):
            claimed[CONTINUED_KEY] = continued
        texts = {one: text for one, text in texts.items()
                 if (pending.read(root, storage, one) or {}).get("state") in pending.OPEN_STATES}
        texts[delivery_id] = moved_delivery_text(root, {**claimed, STORAGE_KEY: storage}, peer_servers.own_name())
    store.update(duty["id"], skip_unchanged=True, observation={
        "reason": "recipient-on-another-server", "session_id": sid, "follows": texts})
    peer_servers.follow_window(peer_message, (harness, sid), texts[delivery_id], root, storage, claimed[IDENTITY_KEY])


def _notice_round(store, selection, tried=None):
    """Try the open notices once; the ids it tried, and the notices still open after it.

    ``tried`` names the ones tried before, for a round that a wake or a new notice asks for: of
    those it leaves out the ones whose recipient does not run on this server now, as they cannot
    go. One whose recipient could not be read yet is taken again, and with no readable table of
    the live sessions all are. ``selection`` learns when nobody here is owed any of them."""
    from peer_read_context import PeerReadContext

    read_context = PeerReadContext(registry_append_only=True)
    duties = still_open = store.list(kinds=_NOTICE_KINDS, fast_active_only=True)
    if tried and duties:
        sessions = _pass_native_sessions(read_context)
        if sessions is not None and not getattr(sessions, "unread", ()):
            running = {(row.get("harness"), row.get("sid")) for row in sessions}
            recipients = selection.get("recipients") or {}
            here = {duty["id"] for duty in duties
                    if duty["id"] not in tried or recipients.get(duty["id"]) in running}
            selection["nobody_here"] = not here
            duties = [duty for duty in duties if duty["id"] in here or duty["id"] not in recipients]
    trying = {duty["id"] for duty in duties}
    if duties:
        _reconcile_obligations(
            store, duties, read_context=read_context,
            notice_selection=selection, runner_incarnation=selection["runner_incarnation"])
        still_open = store.list(kinds=_NOTICE_KINDS, fast_active_only=True)
    if recipients := selection.get("recipients"):
        selection["recipients"] = {duty["id"]: recipients[duty["id"]] for duty in still_open
                                   if duty["id"] in recipients}
    if tried is None:
        _follow_moved_windows(store, PeerReadContext(registry_append_only=True),
                              runner_gone=selection.get("runner_gone", bool))
    return trying, still_open


def _runner_notice_loop(state_root, wake_fd):
    """Hand over notices and a person's answers whatever the runner is doing, in a process of its own.

    One settlement there can take minutes (12-30: an answer waited 232 seconds for one), and a
    thread beside it gets only the turns its computing leaves (12-30: 0.4 seconds of work took 7
    to 36). A new notice shows in one local stat. One that could not go is tried again when the
    runner is woken, which it says on ``wake_fd``, else after a wait that grows to 14 seconds
    while nothing about the open notices changes: with the round itself, what only a round for
    everything sends (``_follow_moved_windows``) goes within 15. The pipe closes when the runner
    ends, however it ends: the notice being sent is sent, and this ends too."""
    import dispatch_recipient_inbox as inbox

    _trust_unchanged_ledgers()
    store = peer_obligations.ObligationStore(
        state_root, allow_state_root_creation=False)
    root = store.root.parents[1].resolve()
    pipe = select.poll()
    pipe.register(wake_fd, select.POLLIN)

    def runner_gone():
        return any(event & ~select.POLLIN for _fd, event in pipe.poll(0))

    selection = {"state_root": str(root), "runner_incarnation": "notices", "last_group": None,
                 "runner_gone": runner_gone}
    generation, seats, tried, signature = None, None, set(), None
    delay, due, woken, rest = 1.0, 0.0, False, 0.0
    # Opened, not locked: it only tells whether the runner's lock file is still the state root's.
    lock_fd = os.open(store.root / peer_obligations.RUNNER_LOCK_NAME, os.O_RDONLY | os.O_CLOEXEC)
    try:
        while not runner_gone() and _runner_lock_current(store, lock_fd):
            # Read before the listing: a notice accepted after it is new.
            looked, held = _active_index_generation(store), inbox.read_edge_generation(root)
            changed, generation = looked != generation, looked
            # A seat that went on may have moved any notice to a session that runs here.
            every, seats = time.monotonic() >= due or held != seats, held
            try:
                if every or woken and time.monotonic() >= rest or (changed and any(
                        duty["id"] not in tried
                        for duty in store.list(kinds=_NOTICE_KINDS, fast_active_only=True))):
                    woken, began = False, time.process_time()
                    if every:
                        due = time.monotonic() + delay
                    trying, duties = _notice_round(store, selection, None if every else tried)
                    tried = trying if every else tried | trying
                    if selection.pop("nobody_here", False):
                        rest = time.monotonic() + RUNNER_NOTICE_REST * (time.process_time() - began)
                    now, at = _runner_duty_signature(duties), time.monotonic()
                    if now != signature:
                        # Sooner, never later: a stream of new notices does not hold back the rest.
                        signature, delay = now, 1.0
                        due = at + delay if every else min(due, at + delay)
                    elif every:
                        delay = min(14.0, delay * 1.7)
                        due = at + delay
            except Exception:  # noqa: BLE001 - the next look reads everything again
                pass
            if pipe.poll(RUNNER_NOTICE_LOOK_S * 1000):
                woken = bool(os.read(wake_fd, 4096)) or woken
    finally:
        os.close(lock_fd)


def cmd_obligation_notices(args):
    os.set_inheritable(args.wake_fd, False)   # a command started here must not hold the pipe
    _runner_notice_loop(args.state_root, args.wake_fd)
    return 0


def _start_notice_process(state_root):
    """``_runner_notice_loop`` in a child process: ``(process, the pipe that wakes it)``.

    It is not given the runner's lock: held there, it would keep the next runner out after this
    one died."""
    read_fd, write_fd = os.pipe()
    try:
        process = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "__obligation-notices",
             "--state-root", str(state_root), "--wake-fd", str(read_fd)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            close_fds=True, pass_fds=(read_fd,))
    except BaseException:
        os.close(write_fd)
        raise
    finally:
        os.close(read_fd)
    os.set_blocking(write_fd, False)
    return process, write_fd


def _trust_unchanged_ledgers():
    """The runner re-reads the same seat ledgers every pass; reuse unchanged ones."""
    try:
        import dispatch_seat_handover
        dispatch_seat_handover.trust_unchanged_ledgers()
    except Exception:  # noqa: BLE001 - without it every read is fresh, as before
        pass



# The longest rest a long pass earns, and the same while a watch's result waits on
# bound work: only a pass sees that work end, so no wake would cut the rest short.
RUNNER_REST_LIMIT_S = 30.0
RUNNER_WATCH_REST_LIMIT_S = 5.0
# After a pass that changed nothing the runner rests this many times as long as it worked, on the pass
# and on the wakes it answers meanwhile; past the pass's own length it looks this often by itself for
# what only a pass starts.
RUNNER_REST_SHARE = 3
RUNNER_REST_LOOK_S = 2.0
# How long a message with no session to go to counts as the first input of a window that is just opening.
NEW_WINDOW_S = 600.0
# How often the notice process looks for a new notice: one stat of a local folder.
RUNNER_NOTICE_LOOK_S = 0.25
# After a wake that found nobody here to take what is open, the next one waits this many times the
# CPU that look took. Wakes come every second or two (12-30), and each look reads the live
# sessions (30 ms): this way they never take more than 2% of a core.
RUNNER_NOTICE_REST = 50


def _completion_since(duty, since, read_context):
    """Whether this registered duty's attempt has ended and its completion record was written
    after ``since`` (``time.time()``): one lookup in the shared registry view and one stat."""
    import dispatch_pending_delivery as pending
    identity = (duty.get("intent") or {}).get("identity") or {}
    try:
        jobs = Path(identity["jobs"])
        row = read_context.current_attempt_row(jobs, identity["attempt_id"])
        return bool(row is not None and row.status == "done" and pending.record_path(
            jobs.parent, row.metadata["parent_sid"], row.metadata["delivery_id"]).stat().st_mtime >= since)
    except Exception:  # noqa: BLE001 - no record, or one that cannot be read, waits for the next pass
        return False


def _main_thread_duties(duties):
    """The runner's duties without the notices, which only its notice process hands over."""
    return [duty for duty in duties
            if (duty.get("intent") or {}).get("kind") not in _NOTICE_KINDS]


def _woken_duties(store, passed, since, read_context, retry_state=None):
    """The duties a wake between passes can be about; ``passed`` ran in the last pass,
    which began at ``since``, and ``retry_state`` holds those that wait for a session not here.

    A wake names no duty. It comes from the producer of a new duty, from the close that
    made an attempt's completion record, or for a message whose recipient may take it now.
    Any other duty the last pass ran waits for the next one."""
    duties = _main_thread_duties(_runner_duties(store, store.list(fast_active_only=True)))
    facts, sessions = _recipient_facts(store, read_context), _pass_native_sessions(read_context)
    running = None if sessions is None else {
        (row.get("harness"), row.get("sid")) for row in sessions}

    def may_go_now(duty):
        kind = (duty.get("intent") or {}).get("kind")
        if kind == "registered-batch":
            observation = duty.get("observation") or {}
            waited_for = observation.get("session_id") or observation.get("recipient_sid")
            return _completion_since(duty, since, read_context) or bool(
                waited_for and running and (retry_state or {}).get(duty["id"], (None,))[0]
                and any(sid == waited_for for _harness, sid in running))
        if kind != "message":
            return False
        recipient, state = _message_recipient(duty, facts, read_context)
        return bool(recipient and state == "pending" and (running is None or recipient in running))

    with read_context.pinned_lineage():
        woken = [duty for duty in duties if duty["id"] not in passed or may_go_now(duty)]
    open_refs = set(map(_duty_transfer, duties))
    for kept in (_MESSAGE_RECIPIENTS["records"], _MESSAGE_RECIPIENTS["rows"]):
        for closed in kept.keys() - open_refs:
            del kept[closed]
    return woken


def _only_a_pass_moves(duties, retry_state, facts):
    """Whether an open duty goes on only by the next pass: a retire's next step (or what follows its end), the first
    input of a new window that has no session yet, a message a Codex window keeps behind an interrupted turn, an
    accepted handoff not settled yet, or the end of a job that a session running here is not told yet by a message on
    its way. (What else a session running here could not take yet is due at once in ``retry_state``.) What waits for
    nobody here is not among them: a session that opens changes ``facts``, and one end left over for a session long
    gone would keep every rest short."""
    if facts is None:
        return True   # nobody is known to be away
    from dispatch_seat_handover import completion_recipient
    from peer_read_context import PeerReadContext
    from peer_request import codex_queue_hold
    read_context = PeerReadContext(registry_append_only=True)

    def next_step(duty):
        intent = duty.get("intent") or {}
        kind = intent.get("kind")
        if kind == "retire" or duty["id"] in retry_state:
            return kind == "retire"
        if kind not in {"message", "registered-batch"}:
            return False
        recipient, state = _message_recipient(duty, facts, read_context)
        if kind == "message":
            if duty.get("state") != "pending" or recipient is None:
                return duty.get("state") == "pending" and time.time() - duty["accepted_at"] < NEW_WINDOW_S
            _stamp, row = _message_record(_duty_transfer(duty), facts)
            return bool(codex_queue_hold(row) or intent.get("handoff_acceptance")
                        and (row.get("acceptance") or {}).get("read_and_accepted"))
        if state in {"pending", "queued", "unverified"}:
            return False
        jobs = Path(intent["identity"]["jobs"])
        row = read_context.current_attempt_row(jobs, intent["identity"]["attempt_id"])
        if row is None or row.status != "done":
            return False
        sid, harness = completion_recipient(
            row.metadata, jobs, status="" if intent.get("notice_delivery_id") else "done", read_context=read_context)
        return (harness or intent["identity"].get("harness"), sid) in facts.running

    with read_context.pinned_lineage():
        return any(next_step(duty) for duty in duties)


def _left_to_a_pass(snapshot, since, service_current=None):
    """What the pass that began at ``since`` leaves to the next one and no wake tells of, as a check that none of it
    came up: a registry row, a courier's record or a record for the parent of a running job (a question) was written,
    something that ran when ``snapshot`` was read has ended (an execution, a pass settles it; a watcher or a courier,
    it starts them again; the hook that carries a job's word to its parent, it carries that itself), or a new
    release was installed. Read before the pass settles and starts anything."""
    import dispatch_pending_delivery as pending
    from dispatch_contract import supervisor_lease_is_held
    from peer_read_context import PeerReadContext

    batches, checks = snapshot.get("batches") or {}, []
    registries = [Path(key) for key in snapshot.get("jobs_stamps") or {}]
    written = [*registries, *(batches.get("roots_by_jobs") or {}).values()]
    release, rewake = peer_obligations._code_root().resolve(), _rewake_module()
    view = PeerReadContext(registry_append_only=True).registry_view(registries[0]) if registries else None
    processes = [arm.get("watcher") for watch_id, arm in snapshot.get("watches") or ()
                 if isinstance(arm, dict) and not _watch_paths(watch_id, snapshot["watch_root"]).receipt.exists()]
    processes += [(_read_json(path) or {}).get("observer") for paths in (batches.get("paths_by_jobs") or {}).values()
                  for path in paths or ()]
    for record in view.records if view is not None else ():   # the one registry a pass settles
        if record.status not in {"open", "running"}:
            continue
        row = record.completion_metadata()
        if row.get("supervisor_lease_file"):
            checks.append(functools.partial(supervisor_lease_is_held, registries[0], row))
        processes.append(row)
        if row.get("parent_sid"):
            written.append(pending.record_directory(registries[0].parent, row["parent_sid"]))
        holder = (rewake._read_arm(rewake.arm_path(registries[0], row.get("attempt_id") or "-")) or {}).get("holder")
        for carrier in (holder, [row.get(key, "") for key in (
                "parent_runtime_pid", "parent_runtime_pid_start", "parent_runtime_ns")]):
            if isinstance(carrier, list) and all(carrier):
                checks.append(functools.partial(rewake._holder_alive, carrier))
    checks += [functools.partial(_pid_identity_ok, one.get("pid"), one.get("pid_start"))
               for one in processes if isinstance(one, dict)]
    running = [check for check in checks if check()]

    def untouched(path):
        try:
            return os.stat(path).st_mtime < since
        except FileNotFoundError:
            return True

    def nothing_new():
        try:
            return (all(untouched(path) for path in dict.fromkeys(written)) and all(check() for check in running)
                    and (not service_current
                         or peer_obligations.active_service_root(service_current) in (None, release)))
        except Exception:  # noqa: BLE001 - what cannot be read is the next pass's to say
            return False
    return nothing_new


def _owner_scan_proofs(settlement_context, owner_scan):
    """The proofs an unfinished owner scan has made so far, else None (a runner wait signal part)."""
    metrics = getattr(settlement_context, "metrics", None)
    if not owner_scan or not callable(metrics):
        return None
    return metrics().get("historical_checks")


class _RunnerHelpers:
    """The notice process and the readiness thread beside the runner's main loop; none outlives it."""

    def __init__(self, args):
        self._args, self._notices, self._readiness = args, None, None

    def start(self, incarnation):
        """Start each one that is not running."""
        if self._notices is None or self._notices[0].poll() is not None:
            self._end_notices()
            with contextlib.suppress(OSError):   # the next pass tries again
                self._notices = _start_notice_process(self._args.state_root)
        if incarnation and (self._readiness is None or not self._readiness[0].is_alive()):
            stop = threading.Event()
            thread = threading.Thread(
                target=_runner_readiness_loop, name="hearting-obligation-readiness", daemon=True,
                args=(self._args.state_root, self._args.lock_fd, incarnation, stop))
            self._readiness = thread, stop
            thread.start()

    def retry_notices(self):
        if self._notices is not None:
            with contextlib.suppress(OSError):   # full: it has wakes to read; closed: it is started again
                os.write(self._notices[1], b"\0")

    def _end_notices(self):
        if self._notices is not None:
            (process, wake_fd), self._notices = self._notices, None
            os.close(wake_fd)
            process.wait()

    def stop(self):
        """End both; a notice being sent is sent first."""
        if self._readiness is not None:
            self._readiness[1].set()
        self._end_notices()
        if self._readiness is not None:
            self._readiness[0].join()
            self._readiness = None


def cmd_obligation_runner(args):
    """Existing peer steward, scoped to accepted duties and stopped when they settle."""
    helpers = _RunnerHelpers(args)
    try:
        return _run_obligations(args, helpers)
    finally:
        helpers.stop()


def _run_obligations(args, helpers):
    _trust_unchanged_ledgers()
    store = peer_obligations.ObligationStore(
        args.state_root, allow_state_root_creation=False)
    try:
        lock_target = Path(os.path.realpath(descriptor_path(args.lock_fd) or ""))
        if lock_target != (store.root / peer_obligations.RUNNER_LOCK_NAME).resolve():
            return 70
        os.fstat(args.lock_fd)
    except (OSError, ValueError, TypeError):
        return 70
    helpers.start("")   # the notices first: what starts a runner is often one
    service_current = getattr(args, "service_current", None)
    delay = 1.0
    previous_signature = None
    runner_incarnation = f"{os.getpid()}:{process_start_ticks(os.getpid()) or ''}:{time.monotonic_ns()}"
    wake_fd = None
    if __name__ == "__main__":
        try:
            wake_fd = shared_readiness.open_runner_wake(store.root)
        except OSError:
            pass
    try:
        shared_readiness.publish_runner_incarnation(
            store.root, os.getpid(), process_start_ticks(os.getpid()) or "", runner_incarnation)
    except OSError:
        runner_incarnation = ""
    settlement_context = _runner_settlement_context(store)
    retired_for_exec = []

    def retire_for_service_exec():
        # A service replacement is about to exec this process. End its
        # helpers first so no old code runs beside the new process image or
        # is cut off in a send, and release the settlement watcher.
        retired_for_exec.append(True)
        helpers.stop()
        settlement_context.close()

    duty_retry_state, took = {}, 0.0
    # The recipient facts last read; what the last publish of the watches read (`_watches_as_read`), and
    # where their targets' seats went on to under those facts.
    facts_read, watches_read, watch_seats, state_roots = [None], [None], {}, [()]
    new_work = [False]   # whether an answer found work that no pass has seen

    def publish_watches(snapshot, sessions=None, agents=None):
        """One complete readiness pass over the armed watches; ``sessions`` is a wake's own table and
        ``agents`` the targets it has read. Whether it went through."""
        if not runner_incarnation:
            return False
        try:
            # Service work may have changed jobs.log. Pin this publish's own
            # generation before selecting rows so every owner gate in it sees
            # the same full view.
            readiness_context = PeerReadContext(registry_append_only=True)
            if sessions is None:
                watch_seats.clear()   # a pass reads all of it again
                watches_read[0] = None
            else:
                readiness_context.native_sessions(lambda: sessions)
            # One lineage observation serves every pane of this publish
            # pass (each pane otherwise re-stats every seat ledger).
            # ... and one /proc walk for the liveness of every pane's bound work
            # (publishing is observe-only; a walk per pane read ~1,400 pids each).
            with _runner_watch_registry_scope(snapshot), readiness_context.pinned_lineage(), \
                    _observation_process_scope():
                _publish_watch_readiness(
                    store, snapshot, read_context=readiness_context,
                    incarnation=runner_incarnation, seats=watch_seats, agents=agents)
            return True
        except Exception:  # noqa: BLE001 - the next wake or pass asks again
            return False

    def answer_wake(passed, since):
        """Run what a wake can be about, so that the rest it interrupted can go on.

        True when an armed watch's result now waits on bound work."""
        store.begin_read_pass()
        read_context = PeerReadContext(registry_append_only=True)
        if state_roots[0]:
            read_context.transfer_roots(lambda: (state_roots[0], "last-pass"))
        try:
            facts = _recipient_facts(store, read_context)
            if facts is None or facts != facts_read[0]:
                watch_seats.clear()
            facts_read[0] = facts
            woken = _woken_duties(store, passed, since, read_context, duty_retry_state)
            new_work[0] |= any(duty["id"] not in passed or (duty.get("intent") or {}).get("kind") != "message"
                               for duty in woken)
            if woken:
                _reconcile_obligations(
                    store, woken, read_context=read_context, retry_state=duty_retry_state)
        except Exception:  # noqa: BLE001 - the next pass reads everything again
            pass
        finally:
            store.end_read_pass()
        with contextlib.suppress(Exception):
            snapshot = _open_watches()
            read = _watches_as_read(snapshot, facts_read[0], read_context)
            if read is None or read != watches_read[0]:
                watches_read[0] = None
                agents = {watch_id: observed for watch_id, _arm, _written, observed in (read or (None, ()))[1]}
                if publish_watches(snapshot, _pass_native_sessions(read_context), agents):
                    watches_read[0] = read
            return _watch_readiness_pending(snapshot)
        return False

    terminal_handoff_scan = True
    terminal_handoff_duties = []
    recover_steward_roles = True
    from peer_read_context import PeerReadContext
    while True:
        pass_started, pass_began = time.monotonic(), time.time()
        helpers.start(runner_incarnation)
        if not _runner_lock_current(store, args.lock_fd):
            # Its state root was removed or replaced (e.g. a finished test's
            # temporary home): no producer can reach this runner any more.
            helpers.stop()
            settlement_context.close()
            if wake_fd is not None:
                os.close(wake_fd)
            return 0
        if recover_steward_roles:
            try:
                _steward_check_module().reconcile_all(store)
            except Exception:
                pass
            recover_steward_roles = False
        store.begin_read_pass()
        read_context = PeerReadContext(registry_append_only=True)
        notice_discovery_observed = _discover_session_notice_duties(store, read_context=read_context)
        duties = store.list()
        if (terminal_handoff_scan
                and any((duty.get("intent") or {}).get("kind") == "retire"
                         for duty in duties)):
            terminal_handoff_duties = _settled_handoff_acceptance_duties(store)
        terminal_handoff_scan = False
        for duty in terminal_handoff_duties:
            replay_key = (str(store.root.resolve(strict=False)), duty.get("id", ""))
            if replay_key not in _HANDOFF_ACCEPTANCE_REPLAYED:
                duties.append(duty)
        duties = _main_thread_duties(_runner_duties(store, duties))
        passed = {duty["id"] for duty in duties}
        pass_facts = facts_read[0] = _recipient_facts(store, read_context)
        # What comes down to its minute before the pass after this one could reach it goes with this one.
        reached = time.monotonic() + 3 * took
        for duty_id, (look, due, tries) in list(duty_retry_state.items()):
            if tries > 6 and due < reached:
                duty_retry_state[duty_id] = look, pass_started, tries
        state_roots[0] = () if pass_facts is None else read_context.transfer_roots(
            peer_message.steward_marker_roots)
        # One lineage observation serves every duty of this pass (each registered duty otherwise
        # re-stats every seat ledger). A seat handed over meanwhile is seen by the next pass; the
        # checks right before a send read lineage without this context.
        with _shared_revision_pass(), _steward_relation_pass(), read_context.pinned_lineage():
            ran_retires = _reconcile_obligations(
                store, duties, read_context=read_context,
                retry_state=duty_retry_state,
                settlement_context=settlement_context)
        with contextlib.suppress(Exception):
            # Owners an earlier release's supervisor bound: a send does not read their records (`_prompt_owner`).
            import dispatch_owner_input
            import dispatch_seat_handover
            dispatch_owner_input.index_owner_sessions(dispatch_seat_handover._default_jobs(), append_only=True)
        if service_current:
            retired_for_exec.clear()
            peer_obligations.exec_service_runner(
                args.lock_fd, store.root.parents[1], service_current,
                herdr_session=_HERDR_SESSION, before_exec=retire_for_service_exec,
            )
            if retired_for_exec:
                # The exec failed after the old context retired: continue on a
                # fresh context under the same lock.
                settlement_context = _runner_settlement_context(store)
                helpers.start(runner_incarnation)
        external_snapshot = _external_obligation_snapshot()
        nothing_new = None
        with contextlib.suppress(Exception):   # else the rest stays the pass's own length
            nothing_new = _left_to_a_pass(external_snapshot, pass_began, service_current)
        with _shared_revision_pass():
            _reconcile_external_obligations(
                store, service_current=service_current, snapshot=external_snapshot,
                settlement_context=settlement_context,
                handled=ran_retires)
        _release_freed_memory(min_interval=0.0)
        with contextlib.suppress(Exception):
            settlement_context.checkpoint_settled_proofs(min_interval=0.0)
        try:
            store.prune_terminal_obligations(time_budget=0.1)
        except (OSError, ValueError, RuntimeError, peer_obligations.ObligationError):
            pass
        publish_watches(external_snapshot)
        # Global cleanup and derived-observation publishing run on every pass
        # after its delivery work. Each duty keeps its own due check and the
        # shared maintenance budget, so a quiet pass costs only a small state
        # read per duty. A failure here never stops delivery work.
        try:
            _runner_maintenance_pass(store)
        except (OSError, ValueError, RuntimeError, peer_obligations.ObligationError):
            pass
        current_duties = store.list()
        external_signature = _external_obligation_signature(external_snapshot)
        owner_scan = getattr(settlement_context, "owner_scan_unfinished", None)
        owner_scan = owner_scan() if callable(owner_scan) else ()
        owner_scan = owner_scan if isinstance(owner_scan, tuple) else ()
        if (notice_discovery_observed and not _runner_duties(store, current_duties)
                and not any(external_signature) and not owner_scan):
            # A producer that saw our held lock may already have accepted work.
            # Release before the final read: later producers can start a runner,
            # and work accepted before release is either reclaimed here or owned
            # by the new lock holder.
            helpers.stop()
            fcntl.flock(args.lock_fd, fcntl.LOCK_UN)
            store.end_read_pass()
            latest_duties = store.list()
            latest_snapshot = external_snapshot
            if not _external_obligation_snapshot_unchanged(external_snapshot):
                latest_snapshot = _external_obligation_snapshot()
            latest_external = _external_obligation_signature(latest_snapshot)
            jobs_changed = any(dispatch_batch_obligations._registry_stamp(Path(key)) != stamp
                               for key, stamp in external_snapshot.get("jobs_stamps", {}).items())
            if (not _runner_duties(store, latest_duties) and not any(latest_external)
                    and not jobs_changed):
                settlement_context.close()
                if wake_fd is not None:
                    os.close(wake_fd)
                return 0
            try:
                fcntl.flock(args.lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                settlement_context.close()
                if wake_fd is not None:
                    os.close(wake_fd)
                return 0
            helpers.start(runner_incarnation)   # this runner goes on: so do they, through its rest
            # A newly accepted owner row can owe work without a sidecar. Keep
            # this runner for its next bounded pass. A settlement writer may
            # also have changed jobs itself; that must not create a busy loop.
            if _runner_duties(store, latest_duties):
                # The lock-free final read found newly accepted local work.
                # Process that work immediately; no-progress and external-only
                # passes fall through to the common bounded wait below.
                continue
            current_duties = latest_duties
            external_signature = latest_external
        # Unknown discovery is an observation, not proof of an empty backlog.
        # Keep the same owner and bounded wait even before legacy duty recovery.
        # An unfinished owner proof changes this signature on each pass, so it
        # resumes on the next short wait instead of the growing idle backoff.
        # While an owner scan is unfinished its row list is fixed; the proofs it has made so far
        # (historical_checks) are what moves, so they are part of the signature or a drain that
        # proves one owner per pass would back off to the 15 s wait instead of the short one.
        signature = (notice_discovery_observed,
                     _runner_duty_signature(current_duties), external_signature, owner_scan,
                     _owner_scan_proofs(settlement_context, owner_scan))
        settled = signature == previous_signature
        if not settled:
            delay = 1.0
        else:
            active_readiness = any(
                (duty.get("intent") or {}).get("kind") == shared_readiness.DUTY_KIND
                for duty in current_duties)
            active_readiness = active_readiness or _watch_readiness_pending(external_snapshot)
            delay = min(15.0, delay * 1.7)
            if active_readiness:
                delay = min(5.0, delay)
        previous_signature = signature
        _release_freed_memory(min_interval=0.0)
        readiness_fds = _runner_readiness_fds()
        wait_fds = ([wake_fd] if wake_fd is not None else []) + readiness_fds
        if wake_fd is not None:
            # Rest at least as long as this pass took: nearly all of a long pass finds
            # what the last one found. A wake during that share is answered by itself;
            # after it (at once, when the pass was short) a wake starts the next pass, unless
            # this one changed nothing: then wakes go on being answered (`RUNNER_REST_SHARE`),
            # and what no wake tells of still starts the next pass when it comes up.
            open_ids = {duty["id"] for duty in current_duties}
            for closed in duty_retry_state.keys() - open_ids:
                del duty_retry_state[closed]
            try:
                if not (settled and nothing_new and nothing_new()) or _only_a_pass_moves(
                        current_duties, duty_retry_state, pass_facts):
                    nothing_new = None
            except Exception:  # noqa: BLE001 - the rest stays the pass's own length
                nothing_new = None
            new_work[0] = False
            rested = time.monotonic()
            took = rested - pass_started
            # A rest is over in time for a pass as long as this one to try again what is due: for what
            # this pass put off, even one no longer than the pass (it took longer than the last one).
            in_time = max(0.0, min((due for _look, due, tries in duty_retry_state.values()
                                    if tries > 6 and pass_started < due < pass_started + 60.0),
                                   default=math.inf) - rested - took)
            share = rest = min(RUNNER_REST_LIMIT_S, took, in_time)
            limit = min([RUNNER_REST_LIMIT_S, *(due - rested - took for _look, due, _n in duty_retry_state.values())])
            idle = min([delay, *(max(1.0, due - rested - took)
                                 for look, due, _n in duty_retry_state.values() if look is not None)])
            if nothing_new is not None:
                rest = max(share, min(limit, RUNNER_REST_SHARE * took))
            # A watch's result that waits on bound work is asked again once the look below finds that something
            # came up (the end of that work does), so that a longer rest need not end for it.
            waits = _watch_readiness_pending(external_snapshot)
            if waits and nothing_new is None:
                share = rest = min(share, RUNNER_WATCH_REST_LIMIT_S)
            timeout, answered = max(min(idle, in_time), share), False
            if waits:
                timeout = min(timeout, RUNNER_WATCH_REST_LIMIT_S)
            share_until, rest_until = rested + share, rested + rest
            while True:
                ready_fds, _, _ = select.select(wait_fds, [], [], timeout)
                woken = wake_fd in ready_fds
                if woken:
                    with contextlib.suppress(OSError):
                        while os.read(wake_fd, 4096):
                            pass
                    helpers.retry_notices()
                elif ready_fds or not (answered or waits and nothing_new):
                    break   # a rest without a wake is over as soon as before
                began = time.monotonic()
                if began >= rest_until:
                    break
                if woken or nothing_new is None or not nothing_new():   # else it only looked, and there is no news
                    answered, waits = True, answer_wake(passed, pass_began)
                past = time.monotonic() >= share_until
                if past and (nothing_new is None or new_work[0] or facts_read[0] != pass_facts or not nothing_new()):
                    break
                now = time.monotonic()
                if nothing_new is not None:   # an answer is work too, and earns its own rest
                    rest_until = max(share_until, min(
                        rested + limit, rest_until + (1 + RUNNER_REST_SHARE) * (now - began)))
                elif waits:
                    rest_until = min(rest_until, now + RUNNER_WATCH_REST_LIMIT_S)
                timeout = max(0.0, (rest_until if past else min(share_until, rest_until)) - now)
                if past or waits and nothing_new:
                    timeout = min(timeout, RUNNER_REST_LOOK_S)
        elif wait_fds:
            select.select(wait_fds, [], [], delay)
        else:
            time.sleep(delay)


def receiver_booking(recipient, pane=None):
    """The booked session-tidy continuation for this receiver, else None (no pane read)."""
    import session_tidy as st
    import session_tidy_clear as clear
    harness, sid = recipient.get("harness"), recipient.get("session_id")
    seat = st.resolve_seat(harness, sid=sid)
    req = clear.read_reservation(seat.key)
    booked = (req and req.get("harness") == harness
              and (pane is None or (req.get("seat") or {}).get("pane") == pane)
              and req.get("status") == "cleared"
              and (req.get("continued") or {}).get("state") == "pending"
              and (harness != "claude" or req.get("new_session") == sid))
    return (seat, req) if booked else None


def receiver_idle(recipient, pane, *, peer=True):
    """One existing receiver callback on its exact pane/session; no wait or watcher.

    Peer rows are not typed here: a shell attachment's host and Codex's queue deliver
    them through the obligation runner, and any other session reads them at its own
    native callback. Only a booked session-tidy continuation uses this pane."""
    import session_tidy_clear as clear
    harness, sid = recipient["harness"], recipient["session_id"]
    booking = receiver_booking(recipient, pane)
    if booking is None:
        return
    seat, req = booking
    current_harness, current_sid, _name = _resolve_target(pane)
    state, _pane = _agent_state(pane)
    if (current_harness, current_sid) != (harness, sid) or state not in {"idle", "done"}:
        return
    readiness = _pane_readiness(pane, state, expected_harness=harness, expected_sid=sid,
                                purpose="input")
    if readiness.state != "ready":
        return
    with contextlib.redirect_stdout(sys.stderr):
        # Booking/card/new-user-input checks still own this ordinary retry.
        clear._continue(seat.key, req["nonce"], clear._run_continue)


def _pane_shell_binding_result(pane, harness, sid=None, *, expected=None, info=None, server=None,
                               allow_unselected=False):
    """Join a native attachment to this pane's exact current foreground owner."""
    import session_shell
    # The outer foreground is the retained PTY owner, not the native TUI on its
    # inner PTY. The seat is the one attachment joined to this endpoint's observed
    # foreground; a title, pane hint or registry age proves nothing.
    if sid is None:
        rows = session_shell.bindings(harness=harness)
    else:
        binding, _reason = session_shell.exact_binding(harness, sid)
        rows = [binding] if binding is not None else []
    if not rows:
        return None, None
    if info is None:
        info = (_retire_pane_info(pane) if server is None
                else _retire_pane_info(pane, server=server))
    if not info:
        return None, None
    binding = session_shell.pane_seat(info, harness, rows=rows, birth=_proc_start_ticks)
    if binding is None:
        return None, None
    if sid is None:
        # The joined seat is re-read as itself. An unselected seat ('-') shares that
        # name with every other just-started seat, so a lookup by session name would
        # call two fresh panes ambiguous; its own attachment record is the exact one.
        current = (session_shell.read_binding(session_shell.binding_path(
                       binding["harness"], binding["host_pid"]))
                   if binding["sid"] == _UNSELECTED_SEAT else
                   session_shell.exact_binding(binding["harness"], binding["sid"])[0])
        if current is None or any(current.get(k) != binding.get(k) for k in (
                "harness", "sid", "incarnation", "socket", "host_pid", "host_start",
                "native_pid", "native_start", "broker_pid", "broker_start")):
            return None, None
        binding = current
    identity = ("harness", "sid", "incarnation", "socket", "host_pid", "host_start",
                "native_pid", "native_start", "broker_pid", "broker_start")
    if expected is not None and any(binding.get(k) != expected.get(k) for k in identity):
        return None, None
    try:
        from fleet.process_identity import PROVEN, process_identity
    except ImportError:
        pass  # Optional reader absence preserves independent native fallback.
    else:
        native = process_identity(binding["native_pid"], binding["harness"])
        if (native.confidence == PROVEN and native.session_id
                and native.session_id != binding["sid"]):
            if _seat_claims_no_session(binding):
                # The host has not been told the session its native already proves: the
                # native's own record names it, as with no seat (peer_address.native_sessions).
                # A first-input handoff needs the born process, even while the SID is unsettled.
                return (binding if allow_unselected else None), None
            return None, "target-identity-changed"
    return binding, None


def _seat_claims_no_session(binding):
    """Whether a joined seat is a Codex or Claude seat published as '-' before its start hook.

    The host publishes a seat that starts with no session as '-' at once (host.cjs). For
    Codex (no thread before its first message) and Claude (until its start hook reaches
    the host) that seat claims no session: the native's own record still names one, read
    as with no seat. OpenCode's '-' is its home route, which has none; it stays as it is."""
    return binding.get("sid") == _UNSELECTED_SEAT and binding.get("harness") != "opencode"


def _prompt_codex_native_owner(sid):
    """Existing current-root proof for a full native address without an attachment."""
    import session_shell
    from fleet.collectors import codex, procscan
    try:
        owner = codex.process_for_thread(sid)
        if not owner:
            return None
        pid, birth = owner
        if (codex.session_id_of_process(pid, fresh=True) != sid
                or procscan.read_proc_start(pid) != birth):
            return None
        rows = session_shell.bindings(harness="codex")
    except (OSError, ValueError, RuntimeError):
        return None
    # An independently known attachment conflict is not an absent attachment. An unselected
    # seat ('-', a new Codex before its first message) names no session, so it conflicts with none.
    matches = [row for row in rows if row["native_pid"] == pid
               and row["native_start"] == birth]
    if len(matches) > 1 or any(row["sid"] not in (sid, _UNSELECTED_SEAT) for row in matches):
        return None
    return owner


def _current_shell_binding(harness, sid):
    """``(binding, reason)``: the exact shell attachment whose inner native still is ``sid``.

    The attachment names a session; the native process behind it is re-read through
    its own process identity. A proven different session is a changed identity."""
    import session_shell
    binding, reason = session_shell.exact_binding(harness, sid)
    if binding is None:
        return None, reason
    try:
        from fleet.process_identity import PROVEN, process_identity
    except ImportError:
        return binding, ""  # Optional reader absence keeps the attachment's own proof.
    pid = binding.get("native_pid")
    if type(pid) is not int or pid <= 1:
        return binding, ""
    native = process_identity(pid, binding.get("harness") or harness)
    if native.confidence == PROVEN and native.session_id and native.session_id != binding.get("sid"):
        return None, "target-identity-changed"
    return binding, ""


def _prompt_codex_owner_conflict(sid):
    """Whether a known shell attachment says this thread's own process is another session."""
    import session_shell
    from fleet.collectors import codex
    try:
        owner = codex.process_for_thread(sid)
        if not owner:
            return False
        rows = session_shell.bindings(harness="codex")
    except (OSError, ValueError, RuntimeError):
        return False
    matches = [row for row in rows if (row["native_pid"], row["native_start"]) == tuple(owner)]
    return len(matches) > 1 or any(row["sid"] not in (sid, _UNSELECTED_SEAT) for row in matches)


def _peer_reference_access_evidence(harness, sid, *, binding=None, native_owner=None):
    """Observe the one supported model-read path: this host's exact local Codex session.

    The session's own process (its shell attachment's native TUI, or the thread's
    proven owner) must be a live local PID in this namespace; the Codex adapter
    declaration supplies the read-everywhere contract. Anything else keeps the
    complete body inline."""
    recipient = {"harness": harness, "session_id": sid}
    if (harness != "codex" or not peer_message.usable_session_id(sid)
            or not peer_message._codex_model_read_access(recipient)):
        return None
    try:
        if binding is not None:
            pid, start = binding["native_pid"], binding["native_start"]
        elif native_owner is not None:
            pid, start = native_owner
        else:
            return None
        argv = [part.decode("utf-8", "replace") for part in process_row.argv(int(pid)) or () if part]
        evidence = {
            "schema": "peer-read-access-observation-v1",
            "observed_at": time.monotonic(),
            "recipient": {"harness": harness, "session_id": sid},
            "local_process": {"pid": int(pid), "start": str(start), "argv": argv,
                              "pid_namespace": process_namespace_identity(int(pid))},
        }
        return evidence if peer_message._reference_access_evidence_valid(evidence, recipient) else None
    except Exception:
        return None


def _codex_shell_start_gate(binding):
    """An interrupted Codex thread starts only from its shell's idle, empty, unfocused input.

    The shell host reads its own native screen (forms, drafts) for ``empty``; without a
    shell attachment there is no input evidence, so the thread stays queued."""
    if binding is None:
        return False
    try:
        import session_shell
        status = session_shell.control(binding, "status")
    except (OSError, ValueError):
        return False
    return bool(status.get("ok") and status.get("state") == "idle" and status.get("empty") is True
                and not status.get("focused"))


def _proven_pane(harness, sid, sessions=None):
    """The one pane a live native session provably sits in, else None.

    A name, tag or ``harness:sid`` address resolves the session but not its
    window, and the first-input gate needs the window. The session process's own
    environment names the pane it was given (Herdr first, tmux otherwise, as in
    `_verified_caller_pane`); the candidate is qualified against the caller's
    endpoint exactly as a pane address is and cross-checked to exactly one live
    row for that pane. No candidate, several candidates, or an unreadable table
    is None: callers fall back to the pre-proof behaviour rather than guess a
    window. The pane only reaches the first-input gate, which re-proves owner,
    root and empty input immediately before the add."""
    import peer_address
    try:
        snapshot = sessions if sessions is not None else peer_address.native_sessions()
        endpoint = peer_address.caller_endpoint(server=_herdr_session())
        candidates = set()
        for row in snapshot or ():
            if not isinstance(row, dict) or (row.get("harness"), row.get("sid")) != (harness, sid):
                continue
            env = row.get("env")
            if not isinstance(env, dict):
                continue
            if env.get("HERDR_PANE_ID"):
                server = peer_address._server_name(env)
                entry = {"pane": env["HERDR_PANE_ID"], "server": server,
                         "namespace": peer_address.herdr_namespace(env, server)}
            elif env.get("TMUX_PANE") and env.get("TMUX"):
                socket = peer_address._real(str(env["TMUX"]).split(",", 1)[0].strip())
                if not socket:
                    continue
                entry = {"pane": f"{env['TMUX_PANE']}@{socket}", "server": f"tmux:{socket}"}
            else:
                continue
            pane = peer_address.started_pane_address(entry, endpoint)
            if not pane:
                continue
            rows = peer_address.pane_sessions(pane, endpoint, sessions=snapshot)
            if len(rows) == 1 and (rows[0].get("harness"), rows[0].get("sid")) == (harness, sid):
                candidates.add(pane)
        return next(iter(candidates)) if len(candidates) == 1 else None
    except Exception:  # noqa: BLE001 - an unreadable table is no proof, never a guess
        return None


def _codex_submission(sid, binding, pane, native_owner=None):
    import peer_address
    from codex_queue_delivery import QueueDeliveryError

    def check_owner():
        if _prompt_codex_native_owner(sid) != native_owner:
            raise QueueDeliveryError("target-native-process-changed")

    def check_first():
        import session_shell
        from fleet.collectors import codex
        owner = codex.process_for_thread(sid, fresh=True)
        info = _retire_pane_info(pane)
        if not owner or not info or native_owner and owner != native_owner:
            raise QueueDeliveryError("target-native-process-changed")
        pid, birth = owner
        # The pane's seat. A shell-wrapped pane's foreground is its PTY owner (the broker), never
        # the Codex TUI, and a new Codex selects no thread before its first message: until then no
        # attachment is chosen by this SID, and the window's own seat ('-') is the one joined. Only
        # a bare pane, with no seat, is judged by its foreground processes.
        seat = session_shell.pane_seat(info, "codex")
        if binding:
            in_pane = owner == (binding["native_pid"], binding["native_start"]) and seat == binding
        elif seat:
            in_pane = owner == (seat["native_pid"], seat["native_start"])
        else:
            in_pane = any(isinstance(p, dict) and p.get("pid") == pid for p in info["foreground_processes"])
        if not in_pane or not session_shell._codex_current_root(pid, birth, sid):
            raise QueueDeliveryError("target-native-process-changed")
        # The seat's own native cells, never the framed pane with the shell's panel around them.
        if reason := _screen_ready("codex", _read_screen(pane, seat=binding or seat) or []):
            raise QueueDeliveryError(reason)
        if _retire_pane_info(pane, timeout=0.25) != info or _proc_start_ticks(pid) != birth:
            raise QueueDeliveryError("target-native-process-changed")

    options = {"before_submit": check_owner, "_promote_prior": False} if native_owner else {}
    if peer_address.is_pane_address(pane):
        options["before_first_add"] = check_first
    return options


def _first_input_native_dead(row):
    """Whether the native process a window row was sealed for has ended (same pid and birth)."""
    proof = peer_message.pending_first_input_process(row)
    if proof is None:
        return False
    try:
        from dispatch_contract import process_identity_disposition
        return process_identity_disposition(proof["pid"], proof["start"]) == "dead"
    except (OSError, ValueError, TypeError):
        return False


def _own_start_entries(harness, sid):
    """The caller's own steward entries (its starts among them), for a start name; else None."""
    if not peer_message.usable_session_id(sid):
        return None
    try:
        return peer_message.steward_evidence_targets(peer_message._steward_marker(harness, sid)) or None
    except Exception:  # noqa: BLE001 - an unread marker keeps the plain name lookup
        return None


def _window_first_input(identity):
    """The admission proof (``peer-first-input-process-v1``) of a window-bound identity, else None.

    ``peer_address`` gives an OpenCode home window as
    ``{harness, session_id: None, pane, seat: [native_pid, native_start][, round]}``. The row sealed
    for it carries that native's birth and home round. A typed handoff derives the same address
    from the pane's native foreground. Both use the same first input and exact receive binding."""
    seat, pane = identity.get("seat"), identity.get("pane")
    if identity.get("session_id") is not None or not isinstance(seat, list) or len(seat) != 2:
        return None
    try:
        namespace = process_namespace_identity(int(seat[0]))
    except (ValueError, TypeError):
        return None
    proof = {"schema": "peer-first-input-process-v1", "harness": identity.get("harness"),
             "pid": seat[0], "start": str(seat[1] or ""), "pid_namespace": namespace, "pane_id": pane}
    if type(identity.get("round")) is int:
        proof["home_round"] = identity["round"]  # the home round it was sealed in: its only first input
    return proof if peer_message._valid_first_input_process(proof) else None


def _handoff_successor_foreground(candidate):
    """Find the native lifetime even if the host has yet to publish its first SID."""
    pane, harness, info = candidate["pane"], candidate["harness"], candidate["_pane_info"]
    if not peer_message.usable_session_id(candidate.get("session_id")):
        wrapped, observed = _wrapped_foreground(pane, harness, info, allow_unselected=True)
        if observed:
            return wrapped
    return _retire_foreground(pane, harness, strict=False, info=info)


def _handoff_window_candidate(row, proof):
    """Observe the booked window again without resolving a replacement by name."""
    pane, harness = proof["pane_id"], proof["harness"]
    successor = row["handoff"].get("successor")
    booked = successor.get("foreground") if isinstance(successor, dict) else None
    if not _handoff_lifetime_valid(booked) or (booked["pid"], booked["start"]) != (proof["pid"], proof["start"]):
        return None, "target-identity-unverified"
    current, reason = _prompt_current_candidate(pane, expected_harness=harness)
    if current is None:
        return None, "target-process-changed" if reason in {"target-not-found", "target-identity-changed"} else reason
    foreground = _handoff_successor_foreground(current)
    if foreground is None:
        return None, "target-identity-unverified"
    if (foreground["pid"], foreground["start"]) != (proof["pid"], proof["start"]):
        return None, "target-process-changed"
    if any(foreground.get(key) != booked.get(key) for key in ("shell_pid", "shell_start")):
        return None, "target-process-changed"
    return current, None


def _cmd_prompt_native(args, body, harness, sid, *, from_identity, from_name,
                       expected_recipient=None, on_prepared=None, producer_binding=None, handoff=None,
                       binding=None, pane=None, native_owner=None, sender_row=None, request=None,
                       display_line=None, private_body=False, first_input=None, transfer_ref=None):
    """Native-session address using the existing sealed message and carrier.

    Delivery never types into a window: a shell attachment takes it through its host
    (``status`` -> ``inject``), Codex through its exact native queue, and any other
    session keeps the row pending for its next native callback (hook context, plugin).
    ``first_input`` is the admission proof of a window with no session yet (``sid`` None):
    the row is bound to that window and that native, and its host's first input makes the
    session (``session_shell.deliver_pending``)."""
    import peer_address
    import session_shell
    if expected_recipient is not None and (harness, sid) != expected_recipient:
        print("prompted=false reason=target-identity-changed")
        return 5
    sender_sid, sender_harness, _project = from_identity
    sender = sender_row or {"harness": sender_harness, "session_id": sender_sid, "name": from_name}
    recipient = {"harness": harness, "session_id": sid, "name": args.target}
    duty_target = f"{harness}:{sid}"
    if first_input is not None:
        recipient["pane_id"] = duty_target = first_input["pane_id"]
    started = time.monotonic()
    reference_evidence = None
    if len(body.encode("utf-8")) > peer_message._BODY_REFERENCE_THRESHOLD:
        reference_evidence = _peer_reference_access_evidence(
            harness, sid, binding=binding, native_owner=native_owner)
    prepared = []
    try:
        text, ref = peer_message.prepare_peer_message(body, sender, recipient,
            defer=True, refs=args.ref, receipt="native-pending",
            reference_evidence=reference_evidence,
            producer_binding=producer_binding, handoff=handoff,
            original_target=first_input["pane_id"] if first_input and handoff else args.target,
            server=_herdr_session() or "default",
            prepared=prepared,
            namespace=_peer_namespace(), request=request, display_line=display_line,
            private_body=private_body, first_input_process=first_input, transfer_ref=transfer_ref)
        if on_prepared is not None:
            on_prepared(ref)
    except (OSError, ValueError):
        if not prepared:
            print("prompted=unverified reason=peer-pending-unavailable")
            return 5
        return _prompt_sealed_unread(args, prepared[-1], producer_binding, duty_target)
    try:
        row = peer_message._read_pending(ref)
    except (OSError, ValueError):
        row = None
    if row is None and prepared and prepared[-1]["state"] == "received":
        row = prepared[-1]  # Retention can prune an already-verified receipt during preparation.
    if row is None:
        return _prompt_sealed_unread(args, prepared[-1] if prepared else None,
                                     producer_binding, duty_target, ref=ref)
    pinned = peer_message.pending_delivery_recipient(row)
    elsewhere = (pinned is not None and not peer_message._same_transfer_session(pinned, recipient)
                 and not (first_input is not None and peer_message.first_input_process_matches(
                     first_input, peer_message.pending_first_input_process(row))))
    if elsewhere and peer_message._same_transfer_session(
            (peer_message.pending_delivery_binding(row) or {}).get("parked_from"), recipient):
        # The very session asked for went on to another one meanwhile: that one takes the letter, by
        # its own callback or the runner, and the answer names it.
        harness, sid, binding, pane, native_owner = pinned["harness"], pinned["session_id"], None, None, None
        duty_target = f"{harness}:{sid}"
        args = argparse.Namespace(**{**vars(args), "target": duty_target})
    elif elsewhere:
        # The same retained request may outlive its original name association. Keep
        # its exact recipient and controller; a current namesake is no send authority.
        if producer_binding is None:
            # No pane here: this duty keeps the pinned recipient, so the current
            # namesake's pane must not be paired with it. The runner re-proves
            # the pinned session's pane at retry time.
            _schedule_message_obligation(row, row.get("original_target") or args.target)
        print(f"prompted=unverified reason=target-identity-changed ref={ref}")
        _prompt_carrier_note(ref, row.get("original_target") or args.target, "unverified")
        return 5
    try:
        if row.get("state") == "received":
            # An earlier send of this exact intent was received (a resent first input):
            # nothing is sent again, and the line says so instead of reading as a wait.
            result = {"ok": True, "state": "received", "reason": "already-received"}
        elif row.get("state") != "pending":
            result = {"ok": False, "reason": "awaiting-native-receiver"}
        elif (row.get("from") or {}).get("server"):
            # The sender's server waits for this answer, however slow the window is: the row is
            # held, and the runner delivers it from the duty scheduled below.
            result = {"ok": False, "reason": "held-for-delivery"}
        elif binding is not None and _current_shell_binding(harness, sid)[0] != binding:
            result = {"ok": False, "reason": "target-process-changed"}
        elif first_input is not None:
            # A window with no session yet: its host's first input makes one (same native only).
            error = _handoff_window_candidate(row, first_input)[1] if handoff is not None else None
            result = {"reason": error} if error else session_shell.deliver_pending(ref, harness, None)
            if not result.get("ok") and result.get("hold"):
                try:
                    peer_message.note_pending_hold(ref, str(result["hold"]), result.get("held"))
                except (OSError, ValueError):
                    pass
        elif harness == "codex":
            # Same exact native queue; shell display grants no start permission
            # beyond the host's own idle/empty/unfocused input observation.
            result = peer_message.deliver_pending_codex(
                ref, start_interrupted=_codex_shell_start_gate(binding),
                **_codex_submission(sid, binding, pane, native_owner))
        elif binding is not None:
            result = session_shell.deliver_pending(ref, harness, sid)
            if not result.get("ok") and result.get("hold"):
                # The first refusal says why too, as the courier's retries do (12-11: the reason the
                # first attempt was turned away was not kept, so its cause could not be told).
                try:
                    peer_message.note_pending_hold(ref, str(result["hold"]), result.get("held"))
                except (OSError, ValueError):
                    pass
        else:
            # No shell attachment: the session's own next callback receives it.
            result = {"ok": False, "reason": "awaiting-native-callback"}
        current = peer_message._read_pending(ref) or row
    except (OSError, ValueError) as exc:
        # The sealed row exists: it keeps its courier and ledger row like any other send.
        result = {"ok": False, "reason": "delivery-error:" + type(exc).__name__}
        try:
            current = peer_message._read_pending(ref) or {"ref": ref, "state": "unverified"}
        except (OSError, ValueError):
            current = {"ref": ref, "state": "unverified"}
    outcome = "true" if current.get("state") == "received" else (
        "queued" if current.get("state") in {"pending", "queued"} else "unverified")
    reason = result.get("reason") or "awaiting-exact-receiver-ref"
    if outcome != "true" and (producer_binding is None or (
            binding is not None and result.get("hold") and current.get("state") == "pending")):
        # A runtime row (a Fleet answer, a run notice, a completion) whose shell window turned it
        # away for a reason of its own (a popup, a draft, a turn) keeps its message duty from this
        # first refusal, as an ordinary send does: every runner pass then retries it, and the host's
        # wake when the window frees reaches it at once. Before, the duty waited for the next turn
        # over its source duty (12-11: two minutes). Any other outcome keeps the source duty's own
        # recovery.
        _schedule_message_obligation(current, duty_target, pane=pane)
    surface = "codex-queue" if harness == "codex" else harness + "-native"
    # The receipt/via names name the path actually taken, not the attachment
    # that exists: an OpenCode peer-text row with a shell attachment still leaves by the
    # native callback (`session_shell.deliver_pending` refuses the screen
    # inject), so it is not stamped session-shell; a runtime row (answer, notice) is.
    # A window's first input (no session yet) is the one OpenCode row its host takes.
    shell_path = first_input is not None or (
        binding is not None and not (harness == "opencode" and session_shell.peer_text_row(row)))
    elapsed_ms = int((time.monotonic() - started) * 1000)
    _record(to_harness=harness, to_name=args.target, kind=_prompt_message_kind(body, request),
            summary_text=text, to_session_id=sid, to_pane=None, ref=row.get("refs", args.ref),
            status=_PROMPT_LEDGER_STATUS[outcome],
            receipt=(("native-process:" if native_owner is not None else
                      "session-shell:" if shell_path else
                      "codex-queue:" if harness == "codex" else "native-callback:") + reason),
            from_identity=from_identity, from_name=from_name, transfer_ref=ref,
            surface=surface, producer_binding=producer_binding)
    load_token = ""
    try:
        import peer_request as _pr
        load_token = _pr.recipient_load(harness, sid)
    except Exception:  # noqa: BLE001 - a display token never costs the send
        load_token = ""
    alias = first_input["pane_id"] if first_input is not None else peer_message.peer_alias(harness, sid)
    print(f"prompted={outcome} target={args.target} to_harness={harness} "
          f"to_alias={alias} kind={_prompt_message_kind(body, request)} "
          f"ref={ref} via={'session-shell' if shell_path else surface} "
          f"ms={elapsed_ms} reason={reason}" + (f" {load_token}" if load_token else ""))
    _prompt_carrier_note(ref, args.target, outcome)
    return _PROMPT_EXIT[outcome]


def _prompt_sealed_unread(args, sealed, producer_binding, target, *, ref=None):
    """A sealed request whose row could not be read back still has its courier and ref.

    ``sealed`` is the authoritative row ``prepare_peer_message`` stored or reused; its
    recipient is never re-resolved from the current name."""
    ref = ref or (sealed or {}).get("ref")
    if sealed is not None and producer_binding is None:
        _schedule_message_obligation(sealed, target)
    if not ref:
        print("prompted=unverified reason=peer-pending-unavailable")
        return 5
    print(f"prompted=unverified reason=peer-pending-unavailable ref={ref}")
    _prompt_carrier_note(ref, args.target, "unverified")
    return 5


def _prompt_unresolved(args, body, reason, *, from_identity, from_name, from_harness, from_sid,
                       on_prepared=None, producer_binding=None, handoff=None, private_body=False):
    """An address Hearting's records cannot resolve: a named, retained refusal."""
    import peer_address
    _prompt_failure_ledger(args.target, reason, [], kind=_prompt_message_kind(body), ref=args.ref,
                           from_identity=from_identity, from_name=from_name)
    prepared = []
    try:
        _text, ref = peer_message.prepare_peer_message(
            body, {"harness": from_harness, "session_id": from_sid, "name": from_name},
            {"harness": "unknown", "session_id": None, "name": args.target},
            defer=True, refs=args.ref, receipt=reason,
            producer_binding=producer_binding, handoff=handoff,
            original_target=args.target, server=_herdr_session() or "default",
            prepared=prepared,
            namespace=_peer_namespace(), private_body=private_body)
        if on_prepared is not None:
            on_prepared(ref)
        row = peer_message._read_pending(ref)
        if row is None:
            raise OSError("peer-pending-unreadable")
        if producer_binding is None:
            _schedule_message_obligation(row, args.target)
        print(f"prompted=unverified reason={reason} ref={ref}")
        _prompt_carrier_note(ref, args.target, "unverified")
    except (OSError, ValueError):
        if prepared:
            return _prompt_sealed_unread(args, prepared[-1], producer_binding, args.target)
        print("prompted=unverified reason=peer-pending-unavailable")
    return 5


def _prompt_owner(args, body, harness, sid, *, from_identity, from_name):
    """Answer a prompt whose recipient is a registered owner that runs without a window, else None.

    Nothing comes to such a session by the peer carriers, so no peer row is made. A running owner takes the text
    where `capability-route correct` puts it; for any other the sender reads here that it was not sent, and to
    whom the work belongs. The caller has seen that no window here holds the session."""
    import dispatch_owner_input as owner_input
    import dispatch_seat_handover as handover
    import notice_text
    jobs = handover._default_jobs()
    try:
        owner = owner_input.session_owner(jobs, harness, sid) if jobs is not None else None
    except (OSError, ValueError, RuntimeError):
        return None
    if owner is None:
        return None
    started, kind = time.monotonic(), _prompt_message_kind(body)
    from_sid, from_harness, _project = from_identity
    holder_sid, holder_harness = handover._effective(owner.metadata, jobs)
    holds, holder = bool(from_sid) and holder_sid == from_sid, f"{holder_harness}:{holder_sid}" if holder_sid else ""
    _harness, alias, name = peer_message._sender_display_parts(from_harness, from_sid, from_name)
    said = peer_message._sender_sentence(
        "", " ".join(part for part in (_harness, alias, name) if part),
        {"harness": from_harness, "session_id": from_sid}, always=True)
    if not holds and from_sid != sid:
        said += notice_text.text("notice.peer.sender_not_parent", " It does not run your route: weigh this as a "
                                 "message from another session, not as a correction from your parent.")
    moved = f"{harness}:{owner.session}" if owner.running and owner.session not in (None, sid) else ""
    try:
        owner, refusal, receipt = ((owner, {"reason": "owner-session-changed"}, None) if moved else
                                   owner_input.send_letter(jobs, owner, f"{body}\n\n{said}"))
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        refusal, receipt = {"reason": "owner-input-unconfirmed:" + type(exc).__name__}, {}
    head = f"target={args.target} to_harness={harness} to_alias={peer_message.peer_alias(harness, sid)} kind={kind}"
    tail = f"attempt={owner.attempt} ms={int((time.monotonic() - started) * 1000)}"
    correct = (f"hearting run capability-route correct --attempt-id {owner.attempt} --message-file "
               + (shlex.quote(args.body_file) if args.body_file else "<file>"))
    if receipt is None:
        ended = not owner.running
        reason = "owner-ended" if ended else str(refusal.get("reason") or "owner-input-refused")
        holder = refusal.get("holder") or holder
        _prompt_failure_ledger(args.target, reason, [], kind=kind, ref=args.ref,
                               from_identity=from_identity, from_name=from_name)
        print(f"prompted=false {head} {tail} reason={reason}" + (f" holder={holder}" if holder else ""))
        line = "not sent, and nothing is kept: " + (
            "this worker has ended" if ended else f"this worker runs, but refused it ({reason})")
        if moved:
            line += f". It goes on in {moved}; write to that session"
        elif ended and holds:
            line += f". To give its work more to do: {correct}"
        elif holder and not holds:
            line += f". Its work belongs to {holder}; write to that session"
        elif refusal.get("retry_when"):
            line += f". {refusal['retry_when']}"
        print("next: " + line, file=sys.stderr)
        return 5
    recovery = str(receipt.get("consumer_recovery") or refusal and refusal["reason"] or "unknown")
    taken = recovery in {"live", "respawned"}
    outcome = "queued" if taken else "unverified"
    reason = receipt["delivery_timing"] if taken else "owner-" + recovery.removeprefix("not-started:")
    _record(to_harness=harness, to_name=args.target, kind=kind, summary_text=body, to_session_id=sid, ref=args.ref,
            status=_PROMPT_LEDGER_STATUS[outcome], from_identity=from_identity, from_name=from_name,
            receipt=f"owner-input:{receipt.get('request_id', '-')}:{reason}",
            surface="codex-queue" if harness == "codex" else harness + "-native")
    print(f"prompted={outcome} {head} request_id={receipt.get('request_id', '-')} via=owner-input {tail} reason={reason}")
    if taken:
        words = owner_input.TIMING_WORDS[reason] + (owner_input.ONE_SHOT_WORDS if receipt["one_shot"] else "")
        line = f"nothing to resend - this running worker takes it as a correction. {words}"
    else:
        line = ("not delivered yet - this worker is open, but nothing of it takes input now; its input keeps the text "
                "once. " + receipt["next_step"] if receipt else "not confirmed - look at its receipts before sending again.")
        line += " Receipts: " + correct.partition(" --message-file")[0]
    print("next: " + line, file=sys.stderr)
    return _PROMPT_EXIT[outcome]


def cmd_prompt(args, *, expected_recipient=None, on_prepared=None, producer_binding=None,
               handoff=None, resolved_recipient=None, sender=None, request=None, display_line=None,
               private_body=False, transfer_ref=None):
    """Seal a peer message and route it through the recipient's native carrier.

    ``sender`` is the observed predecessor identity for a supervisor-issued
    handoff: it supplies the sealed sender and its pane instead of
    ``_current_session_identity``. It is internal to the typed handoff path and
    is never a CLI flag.

    Every address resolves from Hearting's own records (``peer_address``) to one
    native session; no terminal multiplexer is asked. A shell attachment delivers
    through its host when idle and empty; Codex uses its exact thread queue (turn
    steer while active); any other session keeps the row pending for its next
    native callback (Claude hook context, OpenCode plugin). Queue acceptance or
    context emission remains queued; only an exact native receive is true.
    """
    import peer_address
    import session_shell
    if args.body_file:
        with open(args.body_file, encoding="utf-8", errors="replace", newline="") as handle:
            body = handle.read()
    elif args.body_stdin:
        body = sys.stdin.read()
    else:
        body = args.text or ""
    if not body.strip():
        print("prompted=false reason=empty-body")
        return 1

    if producer_binding is not None and sender is not None:
        raise ValueError("producer-binding-with-sender")
    if producer_binding is not None:
        from_sid, from_harness, from_name = None, "runtime", "Hearting runtime"
        from_identity = (None, "runtime", "")
    elif sender is not None and sender.get("server"):
        # A session on another registered server (`peer_servers.arrive`): its name, tag and
        # project are what its own server said; nothing here is looked up under its id.
        from_sid, from_harness = sender.get("session_id"), sender.get("harness")
        from_identity = (from_sid, from_harness, sender.get("project") or "")
        from_name = peer_message.server_sender_name(sender)
    elif sender is not None:
        from_sid, from_harness = sender.get("session_id"), sender.get("harness")
        from_identity = (from_sid, from_harness, _project_of(sender.get("cwd") or os.getcwd()))
        from_name = _from_name(from_harness, from_sid)
    else:
        from_sid, from_harness = _current_session_identity()
        if (from_sid and from_harness in _PROMPT_HARNESSES and args.target == f"{from_harness}:{from_sid}"
                and os.environ.get("HEARTING_RESOURCE_RUN_ID") and not args.ref
                and all(value is None for value in (expected_recipient, on_prepared, handoff,
                    resolved_recipient, request, display_line, transfer_ref)) and not private_body):
            import session_notice
            try:
                publication = session_notice.publish_resource_prompt(from_harness, from_sid, body)
            except (OSError, ValueError, RuntimeError):
                print("prompted=unverified reason=run-notice-unavailable")
                return 5
            if publication is not None:
                notice, created = publication
                address = f"target={args.target} via=run-notice ref={notice['delivery_id']}"
                if created:
                    print(f"prompted=queued {address} reason={notice['state']}")
                    return _PROMPT_EXIT["queued"]
                print(f"prompted=unverified {address} reason=run-notice-publication-ambiguous "
                      f"existing_state={notice['state']}")
                return _PROMPT_EXIT["unverified"]
        from_identity = (from_sid, from_harness, _project_of(os.getcwd()))
        from_name = _from_name(from_harness, from_sid)
    body = body.rstrip("\n")
    sender_row = {"harness": from_harness, "session_id": from_sid, "name": from_name}
    if (sender or {}).get("server"):
        sender_row.update(name=sender.get("name"), server=sender["server"], tag=sender.get("tag") or "")
    relay_pane = (sender or {}).get("pane") or ""
    if relay_pane:
        # The supervisor is not the sender; the observed predecessor's pane is what
        # the typed handoff context and the retire endpoint require.
        sender_row["pane_id"] = relay_pane
    unresolved = dict(from_identity=from_identity, from_name=from_name, from_harness=from_harness,
                      from_sid=from_sid, on_prepared=on_prepared,
                      producer_binding=producer_binding, handoff=handoff, private_body=private_body)
    unresolved_reply = _prompt_unresolved
    if request is not None:
        # A request is bound to one exact session; an unresolved address is
        # refused here and nothing is sealed or kept pending for it.
        def unresolved_reply(_args, _body, why, **_unused):
            print(f"prompted=false reason={why}")
            return 5

    # A person's or supervisor's own send (no expected recipient, no runtime producer, no relay)
    # may reach a window whose session its first input will make (`peer_address` ``unselected``).
    window = (None, "")
    first_input_send = expected_recipient is None and producer_binding is None and sender is None
    first_input = None
    if resolved_recipient is not None:
        identity = {"harness": resolved_recipient.get("harness"),
                    "session_id": peer_message.usable_session_id(resolved_recipient.get("session_id"))}
        if not identity["session_id"] and handoff is not None:
            successor = handoff["successor"]
            pane, harness = successor["pane"], successor["harness"]
            foreground = successor.get("foreground")
            if (expected_recipient == (harness, None) and pane == resolved_recipient.get("pane")
                    and harness == identity["harness"] and _handoff_lifetime_valid(foreground)):
                attachment = session_shell.pane_seat(resolved_recipient.get("_pane_info"), harness)
                first_input = _window_first_input({**identity, "pane": pane,
                    "seat": [foreground["pid"], foreground["start"]],
                    "round": (attachment or {}).get("round")})
            if first_input is None:
                print("prompted=false reason=target-identity-unverified")
                return 5
        elif first_input_send and not identity["session_id"]:
            first_input = _window_first_input(resolved_recipient)
        reason = None if identity["harness"] in _PROMPT_HARNESSES and (identity["session_id"] or first_input) else (
            "target-session-unresolved")
    else:
        identity, reason = _resolve_address_name(
            args.target, server=_herdr_session(),
            **({"unselected": True, "started": _own_start_entries(from_harness, from_sid)}
               if first_input_send else {}))
        if identity is not None and not reason and identity.get("session_id") is None:
            first_input = _window_first_input(identity)
            reason = None if first_input else "target-session-unresolved"
        if first_input_send and request is None:
            import peer_servers
            table = None
            if (identity is not None and not reason and identity.get("session_id")
                    and peer_servers.names_session(args.target)):
                # A session address alone does not say whether a window here holds it. An owner's session has none.
                window = _current_shell_binding(identity["harness"], identity["session_id"])
                if window[0] is None:
                    with contextlib.suppress(Exception):
                        table = peer_address.native_sessions()   # the one look at the processes; `place` takes it on
                    if table is not None and (identity["harness"], identity["session_id"]) not in {
                            (row["harness"], row["sid"]) for row in table}:
                        code = _prompt_owner(args, body, identity["harness"], identity["session_id"],
                                             from_identity=from_identity, from_name=from_name)
                        if code is not None:
                            return code
            if not getattr(args, "here", False):
                code = peer_servers.prompt(_this_module(), args, body, identity, reason, from_identity=from_identity,
                                           from_name=from_name, **({"sessions": table} if table is not None else {}))
                if code is not None:
                    return code
    if identity is None or reason:
        return unresolved_reply(args, body, reason or "target-observation-unavailable",
                                  **unresolved)
    t_harness, t_sid = identity["harness"], identity["session_id"]
    if first_input is not None:
        return _cmd_prompt_native(args, body, t_harness, None, pane=first_input["pane_id"],
            first_input=first_input, from_identity=from_identity, from_name=from_name,
            expected_recipient=expected_recipient, on_prepared=on_prepared, handoff=handoff,
            sender_row=sender_row, request=request,
            display_line=display_line, private_body=private_body)
    if expected_recipient is not None and (t_harness, t_sid) != expected_recipient:
        _prompt_failure_ledger(args.target, "target-identity-changed", [],
                               kind=_prompt_message_kind(body), ref=args.ref,
                               from_identity=from_identity, from_name=from_name)
        print("prompted=false reason=target-identity-changed")
        return 5
    if request is None and expected_recipient is None:
        # A letter to a session that has ended is written to the one its seat went on to, and the
        # answer names that one: the sender's next letter then goes to the same session.
        taker = peer_message._seat_recipient(
            {"state": "pending", "from": sender_row, "created": time.time(), "handoff": handoff,
             "producer_binding": producer_binding, "original_target": args.target}, identity, None, None)
        if taker is not identity:
            identity, t_harness, t_sid = taker, taker["harness"], taker["session_id"]
            args = argparse.Namespace(**{**vars(args), "target": f"{t_harness}:{t_sid}"})
    # The pane a first Codex input may use: the addressed window, else the pane
    # the resolved identity carries, else the one live row proving this exact
    # session's window. Codex only; None keeps the pre-proof behaviour.
    effective_pane = (args.target if peer_address.is_pane_address(args.target)
                      else identity.get("pane"))
    if not effective_pane and t_harness == "codex":
        effective_pane = _proven_pane(t_harness, t_sid)
    # (The attachment read above stands for the same session; the write below reads it again.)
    binding, binding_reason = (window if window[0] is not None and window[0].get("sid") == t_sid
                               else _current_shell_binding(t_harness, t_sid))
    if binding_reason in {"attachment-ambiguous", "target-identity-changed"}:
        return unresolved_reply(args, body, binding_reason, **unresolved)
    native_owner = None
    if binding is None and t_harness == "codex":
        native_owner = _prompt_codex_native_owner(t_sid)
        if native_owner is None and _prompt_codex_owner_conflict(t_sid):
            return unresolved_reply(args, body, "target-identity-changed", **unresolved)
    return _cmd_prompt_native(args, body, t_harness, t_sid, binding=binding,
        pane=effective_pane,
        native_owner=native_owner, from_identity=from_identity, from_name=from_name,
        expected_recipient=expected_recipient, on_prepared=on_prepared,
        producer_binding=producer_binding, handoff=handoff, sender_row=sender_row,
        request=request, display_line=display_line, private_body=private_body, transfer_ref=transfer_ref)


def _this_module():
    """This module's names for a sibling that calls back; a copy loaded by path is not in ``sys.modules``."""
    return SimpleNamespace(**globals())


def cmd_arrive(_args):
    import peer_servers
    return peer_servers.arrive(_this_module())


def cmd_server_notice(_args):
    import peer_servers
    return peer_servers.server_notice(_this_module())


def cmd_request(args):
    import peer_request_cmd
    return peer_request_cmd.request(args, sys.modules[__name__])


def cmd_report(args):
    import peer_request_cmd
    return peer_request_cmd.report(args, sys.modules[__name__])


def cmd_show(args):
    import peer_request_cmd
    return peer_request_cmd.show(args, sys.modules[__name__])


def _shell_seat(target, harness=None, info=None):
    """The session-shell attachment that is this pane's seat, else None."""
    try:
        import session_shell
        if not session_shell.bindings(harness=harness):
            return None
        info = _retire_pane_info(target) if info is None else info
        return session_shell.pane_seat(info, harness) if info else None
    except Exception:  # noqa: BLE001 - an optional reader never blocks the bare path
        return None


def _read_screen(target, *, seat=None, seen=None):
    """The visible pane (ANSI) as screen lines, or None when it could not be read.

    A shell seat's pane also shows the shell's frame and panel; its draft, form
    and footer judgments read the native cells instead (one shared source). Every
    judged key into a shell seat's pane reads here first: while the host says a
    shell editor holds the outer keys, or gives no answer, there is no screen to
    type into (None), never the framed pane read again as an empty box. ``seat``
    is an attachment the caller already holds for this pane (a retire's booking);
    ``seen`` receives that seat's screen ``epoch`` (``session_shell.native_screen_reason``)."""
    return _read_screen_reason(target, seat=seat, seen=seen)[0]


def _shell_screen_reason(target, *, seat=None):
    """Why a shell seat gave no screen (``shell-screen-large``, an open editor), else ``""``."""
    seat = seat or _shell_seat(target)
    if seat is None:
        return ""
    import session_shell
    lines, why = session_shell.native_screen_reason(seat)
    return why if lines is None else ""


def _read_screen_reason(target, *, seat=None, seen=None):
    """``(lines | None, reason)``: :func:`_read_screen` and, for a shell seat's None, why."""
    seat = seat or _shell_seat(target)
    if seat is not None:
        import session_shell
        lines, why = session_shell.native_screen_reason(seat, seen=seen)
        if lines != session_shell.PASSTHROUGH:
            return lines, why
    if terminal_surface.is_tmux_pane(target):
        tmux = _tmux_surface(target)
        text = tmux.read_visible(target, ansi=True) if tmux else None
        return (_screen_lines(text) if text and text.strip() else None), ""
    try:
        proc = subprocess.run(_herdr_argv("agent", "read", target, "--source", "visible", "--format", "ansi"),
                              capture_output=True, text=True, errors="replace", timeout=_herdr_get_timeout(),
                              env=_peer_pane_env())
    except (OSError, subprocess.SubprocessError):
        return None, ""
    if proc.returncode != 0 or not (proc.stdout or "").strip():
        return None, ""
    return _screen_lines(proc.stdout), ""


def _process_session(pane, harness):
    """The session the pane's foreground runtime process is on now, or None.

    Claude uses `sessions/<pid>.json`; Codex uses process_identity for the
    foreground TUI, with a visible footer as an optional mismatch check; OpenCode uses
    its TUI selection record. Tidy itself types only `/compact`, which keeps the
    session, so this is read before the send to confirm the booked session and never
    awaited afterwards. A person may still type `/clear` or `/new`: Herdr's own
    `agent_session` follows that only when its integration reports it (live panes
    2026-10-01), so the process record stays the proof. Shared Codex callers use
    CODEX_THREAD_ID; pane_ownership resolves that thread to its foreground TUI. A shell
    seat's session is its attachment's (the host follows the native start/select hooks)."""
    try:
        seat, conflict = _pane_shell_binding_result(pane, harness)
    except Exception:  # noqa: BLE001 - optional reader absence keeps the bare path
        seat, conflict = None, None
    if conflict:
        return None
    if seat is not None:
        if seat["harness"] == "codex":
            import session_shell
            # After a person's /new the attachment keeps the old SID until the next
            # start hook; tidy's /compact keeps the thread, so this matches then.
            if not session_shell._codex_current_root(
                    seat["native_pid"], seat["native_start"], seat["sid"]):
                return None
        return seat["sid"]
    try:
        if terminal_surface.is_tmux_pane(pane):
            processes = (_retire_pane_info(pane) or {}).get("foreground_processes") or []
        else:
            proc = subprocess.run(_herdr_argv("pane", "process-info", "--pane", pane),
                                  capture_output=True, text=True, timeout=_herdr_get_timeout())
            payload = json.loads(proc.stdout or "")
            processes = ((payload.get("result") or {}).get("process_info") or {}).get("foreground_processes") or []
    except Exception:
        return None
    if harness == "codex":
        from pane_ownership import current_codex_thread
        executable = shutil.which("herdr")
        for process in processes:
            try:
                current = current_codex_thread(
                    pane, int(process.get("pid")), executable=executable,
                    server=_HERDR_SESSION)
            except Exception:
                current = ""
            if current:
                return current
        return None
    return _proven_session(processes, harness)


def _continue_native_session(pane, harness, *, process_info):
    """Resolve the exact foreground TUI session for the continue action boundary."""
    if not isinstance(process_info, dict) or process_info.get("pane_id") != pane:
        return None
    foreground = _retire_foreground(pane, harness, strict=False, info=process_info)
    if not foreground:
        return None
    if harness == "codex" and foreground.get("attachment"):
        # A shell seat: its Codex TUI is the shell's child, not the pane's foreground, so
        # the attachment's thread is read by the same current-root reader the clear's looks use.
        session_id = _process_session(pane, harness)
    elif harness == "codex":
        try:
            from pane_ownership import current_codex_thread
            session_id = current_codex_thread(
                pane, foreground["pid"], executable=shutil.which("herdr"),
                server=_HERDR_SESSION)
        except Exception:
            return None
    else:
        session_id = _proven_session([{"pid": foreground["pid"]}], harness)
    if not peer_message.usable_session_id(session_id):
        return None
    latest = _retire_process_record(foreground["pid"])
    if not latest or latest.get("start") != foreground.get("start"):
        return None
    if harness != "codex" and _proven_session([{"pid": foreground["pid"]}], harness) != session_id:
        return None
    return session_id


def _clear_look(target, req):
    """One judgement of the target: `(None, agent, lines)` when it may be cleared, else
    `(reason, agent, lines)`.

    Identity (pane, harness, session), idle state, then the screen: no form open and an empty
    input box. Every doubt is a reason, never a guess."""
    state, agent, _code, unavailable = _interpret_payload(_run_herdr_get(target), target)
    if unavailable or state in ("agent-not-found", "timeout"):
        return (unavailable or "agent-not-found"), agent, None
    seat_pane = (req.get("seat") or {}).get("pane")
    if seat_pane and agent.get("pane") != seat_pane:
        return "target-changed", agent, None
    if agent.get("harness") != req.get("harness"):
        return "target-changed", agent, None
    if req.get("harness") in ("codex", "opencode"):
        # Metadata can retain an old selection. Reuse the exact current native
        # reader at both looks, including a wrapper's inner PTY and current root.
        current = _process_session(agent.get("pane") or target, req.get("harness"))
        if current != req.get("sid"):
            return "target-changed" if current else "session-identity-unknown", agent, None
    elif req.get("harness") == "claude" and agent.get("session_id") != req.get("sid"):
        # Codex/OpenCode already used this look's authoritative native judgment.
        # herdr's pane record can lag a person's /clear; the process itself is the proof, never a guess.
        # An unnamed session (`-`, empty) is not a confirmed match: only the process can vouch for it.
        if _process_session(agent.get("pane") or target, req.get("harness")) != req.get("sid") \
                and not _herdr_lags(req, agent.get("session_id")):
            return "target-changed", agent, None
    if state == "blocked":
        return "form-open", agent, None
    if state not in ("idle", "done"):
        return f"not-idle-{state}", agent, None
    refusal = _tmux_input_refusal(target)
    if refusal:
        return refusal, agent, None
    lines = _read_screen(target)
    if lines is None:
        # A shell seat says why (an older host, an open shell editor, no answer); the
        # tidy notice names that cause instead of one undifferentiated line.
        return _read_screen_reason(target)[1] or "screen-unknown", agent, None
    return _screen_ready(req.get("harness"), lines), agent, lines


def _native_tidy_command(args, req, *, continuing):
    """A booking with no pane to type into (Claude's exact job, or the Hearting shell window),
    under the same peer-steward judgement ledger."""
    action, word = ("continue", "continued") if continuing else ("clear", "cleared")
    harness, old = req.get("harness"), req.get("sid")
    started = time.monotonic()
    if req.get("transport") == "shell":
        import session_tidy_shell
        verify, target = "shell", session_tidy_shell.target_name(harness, old)
        verdict = session_tidy_shell.command(req, args.request, args.nonce, continuing=continuing)
    else:
        from session_tidy_native import command
        verify, target = "native", f"native:{req['seat']['native']['job']}"
        verdict = command(req, args.request, args.nonce, continuing=continuing, screen_ready=_screen_ready)
    outcome = verdict[word]
    new = verdict.get("new_session") or req.get("new_session")
    receipt = (f"action={action} {word}={outcome} harness={harness} old_session={old} "
               f"new_session={new or '-'} verify={verify} ms={int((time.monotonic() - started) * 1000)}"
               + (f" reason={verdict['reason']}" if verdict.get("reason") else "")
               + (f" detail={verdict['detail']}" if verdict.get("detail") else ""))
    try:
        _record(to_harness=harness, to_name=target, kind="notice",
                summary_text=f"[notice] action={action} {outcome}",
                to_session_id=new if continuing else old, to_pane=None, ref=[],
                status=_CLEAR_LEDGER_STATUS[outcome], receipt=receipt,
                from_identity=(old, harness, _project_of(req.get("cwd"))), from_name=_from_name(harness, old))
    except Exception:
        pass
    print(" ".join(f"{key}={value}" for key, value in verdict.items() if value))
    return _CLEAR_EXIT[outcome]


def cmd_clear(args):
    """session-tidy: type native `/compact` once into `target` (Claude, Codex and OpenCode).

    The last judgement and the only pane input of a tidy booking; the session, its number and
    its pending work stay. `--request` is the seat's booking (`session_tidy_clear.py`); the
    command is typed only when all of these hold now:

    * the booking is the current one (nonce), unexpired, no prompt was submitted since the card,
      the card is the booked generation;
    * the pane is the booked one, runs the booked harness (and session, where herdr names it),
      and is idle or done (never working, never blocked);
    * the visible screen shows no selection/permission form and the input box is read as empty
      (a Claude suggestion or a Codex placeholder is empty; anything undecidable is not).

    Both looks (`_clear_look`) are taken, the second immediately before the single
    `herdr agent prompt`; herdr offers no send conditional on the pane's revision, so a keystroke
    landing between that look and the send cannot be ruled out -- hence no trailer, no Enter
    retry, and nothing is ever re-sent after a doubtful result. Only a /compact the session
    provably dropped (`compact_preempted`: Codex disables it while a queued turn that started
    just before the keys runs) is typed again by the helper after that turn, and not at all
    when an earlier typing compacted after all.

    `cleared=true` only with the same session's compaction boundary in its native history
    (`compact_confirmed`); otherwise `unverified compact-pending` and the helper waits for it.
    A working session is `queued` (`not-idle-*`): nothing was typed and the booking holds, so
    the helper waits for that turn to end. Exit 0 true / 3 skipped or queued / 1 failed /
    5 unverified. One ledger row (`kind=notice`,
    `action=clear` in the receipt) per judgement.
    """
    import session_tidy_clear as clear
    booked = _read_json(Path(args.request)) or {}
    if booked.get("transport") == "shell":
        return _native_tidy_command(args, booked, continuing=False)
    req, why = clear.validate_request(args.request, args.nonce)
    if req and (req.get("seat") or {}).get("kind") == "native":
        return _native_tidy_command(args, req, continuing=False)
    if _surface_missing(args.target):
        print("cleared=failed reason=" + ("tmux-not-found" if terminal_surface.is_tmux_pane(args.target)
                                          else "herdr-not-found"))
        return _CLEAR_EXIT["failed"]
    req, why = clear.validate_request(args.request, args.nonce)
    if req is None:
        print(f"cleared=skipped reason={why}")
        return _CLEAR_EXIT["skipped"]
    if req.get("snapshot_state") == "deferred":
        print("cleared=skipped reason=snapshot-pending")    # an idle card not accepted yet
        return _CLEAR_EXIT["skipped"]
    harness, old_sid, target = req.get("harness"), req.get("sid"), args.target
    command = clear.COMPACT_COMMAND if harness in ("claude", "codex", "opencode") else None
    started = time.monotonic()
    new_session, pane = None, (req.get("seat") or {}).get("pane")

    def finish(outcome, reason=None, agent=None):
        nonlocal pane
        if isinstance(agent, dict) and agent.get("pane") not in (None, "-"):
            pane = agent.get("pane")
        elapsed_ms = int((time.monotonic() - started) * 1000)
        receipt = (f"action=clear cleared={outcome} harness={harness} old_session={old_sid} "
                   f"new_session={new_session or '-'} ms={elapsed_ms}" + (f" reason={reason}" if reason else ""))
        try:
            _record(to_harness=harness or "unknown", to_name=target, kind="notice",
                    summary_text=f"[notice] action=clear {outcome} {command or ''}".strip(),
                    to_session_id=old_sid, to_pane=pane, ref=[], status=_CLEAR_LEDGER_STATUS[outcome],
                    receipt=receipt, from_identity=(old_sid, harness, _project_of(req.get("cwd"))),
                    from_name=_from_name(harness, old_sid))
        except Exception:
            pass        # the verdict below is the result; a ledger hiccup must not change it
        line = (f"cleared={outcome} target={target} harness={harness} old_session={old_sid} "
                f"new_session={new_session or '-'}" + (f" reason={reason}" if reason else ""))
        print(line)
        return _CLEAR_EXIT[outcome]

    if not command:
        return finish("skipped", "unsupported-harness")
    reason, agent, _lines = _clear_look(target, req)
    if reason:
        return finish(_look_outcome(reason), reason, agent)
    req, why = clear.validate_request(args.request, args.nonce)
    if req is None:
        return finish("skipped", why, agent)
    lines = _lines

    def ready(current):
        nonlocal agent, lines
        reason, agent, lines = _clear_look(target, current)
        return reason

    # The final look and compact claim share the existing booking lock with
    # peer admission. No native I/O or receipt waits hold that lock.
    req, why = clear.claim_clear(args.request, args.nonce, ready=ready)
    if req is None:
        return finish(_look_outcome(why), why, agent)
    req, why = clear.recheck_idle_input(args.request, req)
    if req is None:
        return finish("skipped", why, agent)
    if "first_offset" in (req.get("clear_claim") or {}) and clear.compact_confirmed(req):
        # Typing again after a dropped /compact: an earlier typing compacted after all.
        new_session = old_sid
        return finish("true", None, agent)
    rc, payload = _herdr_prompt(target, command, wait=False, timeout_ms=_PROMPT_VERIFY_TIMEOUT_MS)
    if rc is None:
        return finish("failed", "herdr-invocation-failed", agent)
    if rc != 0:
        return finish("failed", _herdr_error_reason(payload, rc), agent)
    # The session id stays; the helper waits (bounded) for the compaction evidence.
    if clear.compact_confirmed(_read_json(Path(args.request)) or {}):
        new_session = old_sid
        return finish("true", None, agent)
    return finish("unverified", "compact-pending", agent)


def cmd_idle_card_request(args):
    """Prepare an idle card off-screen; retain old compact-origin prompt transport."""
    import session_tidy_clear as clear
    path = Path(args.request)
    req, why = clear.validate_idle_request(path, args.nonce)

    def finish(outcome, reason="", detail=""):
        harness = str((req or {}).get("harness") or "unknown")
        sid = str((req or {}).get("sid") or "")
        pane = (req or {}).get("seat", {}).get("pane")
        receipt = (f"action=idle-card-request accepted={outcome} harness={harness} session={sid}"
                   + (f" reason={reason}" if reason else "") + (f" detail={detail}" if detail else ""))
        try:
            if req and req.get("origin") != "idle":
                _record(to_harness=harness, to_name=args.target, kind="notice",
                        summary_text="[notice] session-tidy idle card request", to_session_id=sid,
                        to_pane=pane, ref=[], status="sent" if outcome == "true" else "unknown",
                        receipt=receipt, from_identity=(sid, harness, _project_of((req or {}).get("cwd"))),
                        from_name=_from_name(harness, sid))
        except Exception:
            pass
        print(f"accepted={outcome} target={args.target} harness={harness} session={sid}"
              + (f" reason={reason}" if reason else "") + (f" detail={detail}" if detail else ""))
        return 0 if outcome == "true" else (3 if outcome in ("queued", "skipped") else 5)

    if req is None:
        return finish("skipped", why)
    seat = req.get("seat") or {}
    if seat.get("kind") == "native":
        from session_tidy_native import idle_card_request
        verdict = idle_card_request(req, str(path), args.nonce, screen_ready=_screen_ready)
        return finish(verdict.get("accepted", "failed"), verdict.get("reason", ""), verdict.get("detail", ""))
    if _surface_missing(args.target):
        return finish("failed", "tmux-not-found" if terminal_surface.is_tmux_pane(args.target)
                      else "herdr-not-found")
    if seat.get("kind") != "pane" or seat.get("pane") != args.target:
        return finish("skipped", "target-changed")

    def exact_session(agent):
        if req.get("harness") != "opencode":
            return True
        if isinstance(agent, dict) and agent.get("session_id") not in (None, "", req.get("sid")):
            return False
        try:
            import session_tidy as st
            seat = st.seat_from_dict(req["seat"])
            latest = st.latest_session(seat, "opencode")
            return bool(latest and latest.get("sid") == req.get("sid"))
        except Exception:
            return False

    reason, agent, _lines = _clear_look(args.target, req)
    if not reason and not exact_session(agent):
        reason = "target-changed"
    if reason:
        queued = reason in {"draft", "draft-unknown", "form-open", *_SCREEN_WAIT, *_TMUX_INPUT_WAIT} \
            or reason.startswith("not-idle-")
        return finish("queued" if queued else _look_outcome(reason), reason)
    req, why = clear.validate_idle_request(path, args.nonce)
    if req is None:
        return finish("skipped", why)
    reason, agent, _lines = _clear_look(args.target, req)  # immediately before the one claimed send
    if not reason and not exact_session(agent):
        reason = "target-changed"
    if reason:
        queued = reason in {"draft", "draft-unknown", "form-open", *_SCREEN_WAIT, *_TMUX_INPUT_WAIT} \
            or reason.startswith("not-idle-")
        return finish("queued" if queued else _look_outcome(reason), reason)
    claim, why = clear.claim_idle_card_request(path, args.nonce)
    if claim is None:
        return finish("skipped", why)
    reason, agent, _lines = _clear_look(args.target, claim)
    if not reason and not exact_session(agent):
        reason = "target-changed"
    if reason:
        clear.release_unsent_idle_request(claim)
        queued = reason in {"draft", "draft-unknown", "form-open", *_SCREEN_WAIT, *_TMUX_INPUT_WAIT} \
            or reason.startswith("not-idle-")
        return finish("queued" if queued else _look_outcome(reason), reason)
    checked, why = clear.validate_idle_request(path, args.nonce, _sending_claim=claim.get("idle_request"))
    if checked is None:
        clear.release_unsent_idle_request(claim)
        return finish("skipped", why)
    if (claim.get("idle_request") or {}).get("source") == "memory-helper":
        import session_tidy_idle_card
        accepted, why = session_tidy_idle_card.enqueue(claim)
        return finish("true" if accepted else "skipped", why)
    text = clear.idle_card_request_text(claim)
    checked, why = clear.recheck_idle_input(path, checked)
    if checked is None:
        clear.release_unsent_idle_request(claim)
        return finish("skipped", why)
    rc, payload = _herdr_prompt(args.target, text, wait=True, timeout_ms=_PROMPT_VERIFY_TIMEOUT_MS)
    if rc != 0:
        reason = "herdr-invocation-failed" if rc is None else _herdr_error_reason(payload, rc)
        clear.finish_idle_card_request(claim, accepted=False, reason=reason)
        return finish("unverified", reason)
    if clear.finish_idle_card_request(claim, accepted=True):
        return finish("true")
    return finish("unverified", "arrival-not-observed")


# Screen doubts that pass on their own; an older shell host does not, so it is not waited for.
_SCREEN_WAIT = frozenset({"screen-unknown", "shell-editor-open", "shell-no-answer", "shell-screen-large"})


def _look_outcome(reason):
    if reason.startswith("not-idle-"):
        return "queued"    # a working session took no input and keeps its booking
    return "failed" if reason.startswith(("herdr-", "agent-not-found")) else "skipped"


# --- continue: the one prompt that lets the cleared window's new session carry on (session-tidy) ---

_CONTINUE_LOOK_ROUNDS = 12            # bounded re-looks while the new session settles to idle
_CONTINUE_SETTLE_MS = 1500


def _booked_seat(req):
    import session_tidy as st
    fields = req.get("seat") or {}
    return st, st.seat_from_dict(fields)


def _continue_card_reason(req):
    """Whether the booked card still waits for the session's next turn. Every harness's prompt
    hook hands it over with the first message after the compaction, which is normally this
    continue; when another automatic turn (a completion or result notice) took it first, the
    session already resumed with it (`card-taken`, final and quiet)."""
    import session_tidy_clear as clear
    return clear.continue_card_reason(req)


def _continue_look(target, req):
    """Check the exact booked session and native idle state without reading its composer."""
    harness, new = req.get("harness"), str(req.get("new_session") or "")
    state, ident, _code, reason = _retire_target(target)
    if reason or state in ("agent-not-found", "timeout", "unknown"):
        return reason or state
    pane = (req.get("seat") or {}).get("pane")
    if (ident.get("harness") != harness or not pane or ident.get("pane") != pane):
        return "target-changed"
    if not new or new == "-":
        return "new-session-unknown"
    # A card another turn already received is final, working or not: nothing is held for later.
    card = _continue_card_reason(req)
    if card:
        return card
    if state not in ("idle", "done"):
        return f"not-idle-{state}"
    info = _retire_pane_info(pane)
    if not isinstance(info, dict):
        return "target-identity-unknown"
    native_sid = _continue_native_session(pane, harness, process_info=info)
    if not peer_message.usable_session_id(native_sid):
        return "new-session-unknown"
    if native_sid != new:
        return "target-changed"
    # The continue is input to an idle session: work it dispatched (a supervisor's
    # owners) keeps running and must not hold the continue back.
    readiness = _pane_readiness(target, state, expected_harness=harness,
                                expected_sid=new, expected_pane=pane, purpose="input",
                                target_observation=(state, ident), pane_info=info,
                                native_session_id=native_sid)
    if readiness.state != "ready":
        return readiness.reason or "target-identity-unknown"
    return None


def _continue_composer_reason(target, harness="codex", *, seat=None):
    """Why a continue must not start a turn now: the input box holds the person's writing, a form
    is open, or the screen cannot be read; else None.

    Every harness reads the box here before the claim, so a draft holds the continue without a
    bound ref and the helper asks again. Claude's continue then types into the pane behind the
    same judgement once more (`_native_idle_prompt_guard`); Codex's goes through its native queue
    and OpenCode's through its idle plugin, which start the turn at the moment the session is
    idle (not by typing, so the writing is never overwritten, but never started over either), so
    for those two the box is read again after the claim, before the continue is bound."""
    refusal = _tmux_input_refusal(target)
    if refusal:
        return refusal
    lines, why = _read_screen_reason(target) if seat is None else _read_screen_reason(target, seat=seat)
    if lines is None:
        return why or "screen-unknown"
    return _screen_ready(harness, lines)


def cmd_continue(args):
    """Deliver the booked no-trailer continue to the exact native receiver."""
    import session_tidy_clear as clear
    booked = _read_json(Path(args.request)) or {}
    shell = booked.get("transport") == "shell"
    if shell and booked.get("harness") == "claude":
        # Claude's continue is typed; Codex's queue and OpenCode's plugin carry theirs below.
        return _native_tidy_command(args, booked, continuing=True)
    req, why = clear.validate_continue(args.request, args.nonce)
    if req and (req.get("seat") or {}).get("kind") == "native":
        return _native_tidy_command(args, req, continuing=True)
    if not shell and _surface_missing(args.target):
        print("continued=failed reason=" + ("tmux-not-found" if terminal_surface.is_tmux_pane(args.target)
                                            else "herdr-not-found"))
        return _CLEAR_EXIT["failed"]
    req, why = clear.validate_continue(args.request, args.nonce)
    if req is None:
        print(f"continued=skipped reason={why}")
        return _CLEAR_EXIT["skipped"]

    harness, old_sid = req.get("harness"), req.get("sid")
    new_sid, target = req.get("new_session"), args.target
    if shell:
        import session_tidy_shell
        target = session_tidy_shell.target_name(harness, new_sid)
    text = clear.followup_text(req)
    started = time.monotonic()
    verify = "private-pending"
    pane = (req.get("seat") or {}).get("pane") or None
    claim_id = None
    transfer_ref = (req.get("continued") or {}).get("transfer_ref")

    def finish(outcome, reason=None, *, native_ref=transfer_ref):
        elapsed_ms = int((time.monotonic() - started) * 1000)
        receipt = (f"action=continue continued={outcome} harness={harness} old_session={old_sid} "
                   f"new_session={new_sid or '-'} verify={verify} ms={elapsed_ms}"
                   + (f" reason={reason}" if reason else "")
                   + (f" claim_id={claim_id}" if claim_id else "")
                   + (f" transfer_ref={native_ref}" if native_ref else ""))
        try:
            _record(to_harness=harness or "unknown", to_name=target, kind="notice",
                    summary_text=f"[notice] action=continue {outcome} {text}",
                    to_session_id=new_sid if new_sid not in (None, "", "-") else None,
                    to_pane=pane, ref=[], status=_CLEAR_LEDGER_STATUS[outcome], receipt=receipt,
                    from_identity=(old_sid, harness, _project_of(req.get("cwd"))),
                    from_name=_from_name(harness, old_sid))
        except Exception:
            pass
        line = (f"continued={outcome} target={target} harness={harness} "
                f"new_session={new_sid or '-'} verify={verify}"
                + (f" reason={reason}" if reason else "")
                + (f" claim_id={claim_id}" if claim_id else "")
                + (f" transfer_ref={native_ref}" if native_ref else ""))
        print(line)
        return _CLEAR_EXIT[outcome]

    if transfer_ref:
        try:
            existing = peer_message._read_pending(transfer_ref)
        except (OSError, ValueError):
            return finish("unverified", "continue-transfer-unreadable")
        if (not existing or existing.get("no_trailer") is not True
                or existing.get("text") not in (None, text)
                or (existing.get("to") or {}).get("harness") != harness
                or (existing.get("to") or {}).get("session_id") != new_sid):
            return finish("unverified", "continue-transfer-mismatch")
        if existing.get("state") == "received":
            verify = existing.get("receipt") or "exact-native-history"
            return finish("true", native_ref=transfer_ref)

    def held(reason):
        # A busy receiver keeps its pending continue for its own idle callback, and a booking
        # without its new session waits for that session's first hook. A known new session the
        # pane does not prove has no later sender: it ends with the visible notice line.
        if reason.startswith("not-idle-") or reason == "new-session-unknown" and (
                transfer_ref or str(req.get("new_session") or "-") == "-"):
            return "queued"
        if clear.hold_continue_for_input(None, reason):
            return "queued"     # the writing in the box or a passing doubt; nothing was bound
        return _look_outcome(reason)

    def look():
        return session_tidy_shell.continue_reason(req) if shell else _continue_look(target, req)

    def composer():
        if not shell:
            return _continue_composer_reason(target, harness)
        seat, gone = session_tidy_shell.attachment(harness, new_sid)
        return gone if seat is None else _continue_composer_reason(target, harness, seat=seat)

    reason = None
    for round_no in range(_CONTINUE_LOOK_ROUNDS):
        reason = look()
        if reason is None or not reason.startswith(("not-idle-", "new-session-unknown")):
            break
        if round_no + 1 < _CONTINUE_LOOK_ROUNDS:
            if shell:
                terminal_surface.wait_native(harness, new_sid, ("idle", "done"), _CONTINUE_SETTLE_MS)
            elif reason.startswith("not-idle-"):
                _run_herdr_wait(target, ["idle", "done"], _CONTINUE_SETTLE_MS)
            else:
                # Each look re-reads the pane and the native record, which may lag the clear;
                # the booking is re-read too, still inside its own window.
                req, why = clear.validate_continue(args.request, args.nonce)
                if req is None:
                    return finish("skipped", why)
    if reason:
        return finish(held(reason), reason)

    req, why = clear.validate_continue(args.request, args.nonce)
    if req is None:
        return finish("skipped", why)
    reason = look()
    if not reason:
        # Before the claim on every harness: a draft or an open form holds the continue unbound.
        reason = composer()
    if reason:
        return finish(held(reason), reason)
    req, why = clear.claim_continue(args.request, args.nonce)
    if req is None:
        return finish("skipped", why)
    claim_id = (req.get("continued") or {}).get("claim_id")
    reason = look()
    if not reason and harness in ("codex", "opencode"):
        reason = composer()
    if reason:
        clear.release_unsent_continue(req)
        return finish(held(reason), reason)

    seat = _booked_seat(req)[1]
    seq_before = int(req.get("prompt_seq", 0) or 0)
    if transfer_ref:
        row = peer_message._read_pending(transfer_ref)
    else:
        sender = {"harness": harness, "session_id": old_sid,
                  "name": _from_name(harness, old_sid)}
        recipient = {"harness": harness, "session_id": new_sid, "name": None,
                     "pane_id": pane}
        # /compact keeps the session id, so only the booking tells this tidy's continue from
        # the last one's; without it the retry rule hands back that already-sent ref.
        nonce = req.get("nonce")
        try:
            _body, transfer_ref = peer_message.prepare_peer_message(
                text, sender, recipient, defer=True, with_trailer=False,
                receipt="session-tidy-continue",
                refs=["session-tidy:" + nonce] if nonce else [])
            row = peer_message._read_pending(transfer_ref)
        except (OSError, ValueError):
            clear.release_unsent_continue(req)
            return finish("unverified", "continue-transfer-unavailable", native_ref=None)
    if not clear.bind_continue_transfer(req, transfer_ref):
        return finish("skipped", "continue-claim-changed", native_ref=transfer_ref)

    if harness == "codex":
        try:
            result = peer_message.deliver_pending_codex(transfer_ref)
        except (OSError, ValueError) as exc:
            result = {"status": "unverified", "reason": str(exc)}
        if result.get("status") == "received":
            verify, outcome, reason = "exact-native-history", "true", None
        elif result.get("status") == "queued":
            verify, outcome, reason = "native-queue-accepted", "queued", result.get("reason")
        else:
            verify, outcome, reason = "native-queue-unverified", "queued", result.get("reason")
    elif harness == "claude":
        verify, outcome, reason = _continue_claude_prompt(target, pane, new_sid, transfer_ref, text)
    else:
        # The OpenCode idle plugin owns the next native delivery.
        # It will retain this exact no-trailer ref until the booked SID consumes it.
        verify, outcome, reason = "native-pending", "queued", "awaiting-native-receiver"

    if (outcome in ("queued", "unverified")
            and _booked_seat(req)[0].read_prompt_seq(seat) > seq_before):
        verify, outcome, reason = "prompt-hook", "true", None
    return finish(outcome, reason, native_ref=transfer_ref)


def _continue_claude_prompt(target, pane, sid, ref, text):
    """Type the booked continue once into the exact idle Claude TUI.

    A fresh Claude session after /clear reaches no hook boundary until something is
    typed, so leaving the ref for the hook leaves the window empty. The guards are the
    idle Claude prompt path of `cmd_prompt`; any refusal keeps the ref pending for the
    hook. A sent ref is never released, so the hook cannot deliver it a second time.
    """
    reason, proof = _native_idle_prompt_guard(target, "claude", sid, pane)
    if reason:
        return "native-pending", "queued", reason
    try:
        claimed = peer_message.reserve_pending_herdr(
            ref, {"harness": "claude", "session_id": sid, "pane_id": pane},
            receipt="claude-pty-prompt-inflight")
    except (OSError, ValueError):
        claimed = None
    if claimed is None:
        return "native-pending", "queued", "peer-delivery-already-claimed"
    reason, _proof = _native_idle_prompt_guard(
        pane, "claude", sid, pane, expected_foreground=proof)
    if reason:
        peer_message.release_unsent_herdr_claim(claimed, receipt=reason)
        return "native-pending", "queued", reason
    reserved = claimed
    claimed = peer_message.begin_pending_write(
        claimed, recipient={"harness": "claude", "session_id": sid, "pane_id": pane},
        receipt="claude-pty-prompt-inflight")
    if claimed is None:
        peer_message.release_pending_herdr_claim(reserved)
        return "native-pending", "queued", "peer-delivery-already-claimed"
    rc, payload = _herdr_prompt(pane, text, wait=True, timeout_ms=_PROMPT_VERIFY_TIMEOUT_MS)
    if rc == 0:
        peer_message.mark_pending_queued(ref, receipt="claude-pty-continue-submitted")
        return "state-flip", "true", None
    reason = _herdr_error_reason(payload, rc) if rc is not None else "herdr-invocation-failed"
    return "native-prompt-unverified", "unverified", reason

def _herdr_error_reason(payload, rc):
    error = payload.get("error") if isinstance(payload, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    if code == "agent_prompt_stalled":
        return "agent-prompt-stalled"
    if code:
        return str(code).replace("_", "-")
    return f"herdr-exit-{rc}"


def _restore_watch_role(watch_id, arm, *, identity=None):
    """Repair relation evidence only for the current exact watch recipient."""
    if not isinstance(arm, dict):
        return
    sid, harness = identity or _current_session_identity()
    recipient = arm.get("steward") or {}
    if (recipient.get("harness"), recipient.get("session_id")) != (harness, sid):
        return
    agent = arm.get("agent") or {}
    if not agent.get("harness") or not (agent.get("session_id") or agent.get("name")):
        return
    # Checked under the grant lock, so a release landing at any point is never undone. A re-arm
    # (the rewake hook's, `steward on`'s) is no new choice: its entry keeps the time it was chosen,
    # and one lost meanwhile (the entry limit) comes back with its watch's: never newer than a claim since.
    paths, key = _watch_paths(watch_id), peer_message.usable_session_id(agent.get("session_id")) or agent.get("name")
    _mark_observed(agent["harness"], agent.get("session_id"), agent.get("name"),
                   from_identity=(sid, harness), pane=agent.get("pane"),
                   target_cwd=agent.get("cwd"), steward_seat=arm.get("steward_seat"),
                   server=arm.get("server"), admit=lambda: not _watch_ending(paths) and [key],
                   chosen=arm.get("armed_ts"))


def _restore_own_watch_roles(harness, sid):
    root = _watch_root()
    for watch_id, arm in _watch_entries(root):
        if not _watch_paths(watch_id, root).receipt.exists():
            _restore_watch_role(watch_id, arm, identity=(sid, harness))


def _launch_entries_of(marker, target_harness, target_sid):
    """Name-only `start` entries of this target: the window each recorded, on its own Herdr
    server or tmux socket (else the caller's), holds this one session now by the rule a window
    address resolves with (`peer_address.window_seat`), all on one process-table read. A Codex
    window that shows no session id yet counts only when the Codex service, read fresh, gives
    its process this one root thread. A window that cannot be read raises: its entry stays."""
    import peer_address
    targets = marker.get("targets") if isinstance(marker, dict) else None
    entries = [(key, entry) for key, entry in (targets.items() if isinstance(targets, dict) else ())
               if isinstance(entry, dict) and entry.get("harness") == target_harness
               and not entry.get("session_id") and entry.get("pane")]
    sessions = peer_address.native_sessions() if entries else ()

    def codex_thread(rows):
        peer_address._tools_path()
        from fleet.collectors import codex
        return {codex._daemon_session_for_process(row["pid"], row["env"], fresh=True) for row in rows}
    found = {}
    for key, entry in entries:
        endpoint = peer_address.caller_endpoint(server=entry.get("server") or _HERDR_SESSION)
        window = peer_address.started_pane_address({**entry, "server": endpoint["server"]}, endpoint)
        seat, reason = peer_address.window_seat(window, endpoint, sessions) if window else (None, None)
        if reason == "target-observation-unavailable":
            raise OSError(reason)
        if seat and seat[0] == target_harness and (seat[1] == target_sid or (
                not seat[1] and target_harness == "codex" and codex_thread(seat[2]) == {target_sid})):
            found[key] = entry
    return found


def release_steward_target(steward_harness, steward_sid, target_harness, target_sid, screens=None, before=None,
                           taker=None, whole=True):
    """Let go of one target and keep the role: the inverse of `watch` (`peer-steward unwatch`).

    This steward's open watches of the target get their end requests first; then, under the
    grant lock, its SID and launch entries leave the marker, and a last entry gives way to
    `steward on`'s explicit self entry; a watch armed meanwhile keeps them (the later act wins).
    Watches are this steward's by the holder a /clear handover resolves. A role it inherited
    that way moves into its own marker, the marker written before the relation is released.
    The roles stay as they are after a /clear moved them on (``handed-over``) or while one
    booked at their seat can still be confirmed (``failed`` ``clear-pending``), both judged
    again under the seat locks (bounded waits) from those seats' ledgers only. Every failure
    is an answer, never an exception. Rerunning the same call finishes a partial release.
    The target is the row Fleet shows: an ID on its confirmed /clear lineage, or an earlier ID
    of the window an entry or watch recorded that Fleet's window join gives the target's row; an
    ID with a row of its own (`_aims_at`, the screen read before the locks; ``screens`` shares one
    read per harness across a panel SAVE or OFF) is its own target.
    ``before`` (another steward's panel SAVE taking the target over, its claim's time) lets go of what is
    no newer, its watches asked to end under the grant lock: an entry or watch of this steward's on it
    since then keeps them all (``kept`` ``newer``; a follow or re-arm keeps the time it was chosen), and
    so does ``taker`` (that SAVE's marker key) no longer holding the target there (``kept`` ``let-go``).
    Not ``whole`` (a target that moved to another server): what a later ID of the target holds stays (`_aims_at`).
    Returns ``{"status": released|none|failed, "watches", "marker": removed|kept|absent|failed,
    "reason"}``."""
    import dispatch_seat_handover as handover
    import session_tidy as tidy
    result = {"status": "none", "watches": 0, "marker": "absent", "reason": None}
    me, keys, followed, ending = {"harness": steward_harness, "sid": steward_sid}, [], [], []
    root = _watch_root()
    path = peer_message.steward_marker_path(steward_harness, steward_sid)
    aimed = _aims_at(target_harness, target_sid, screens, release=True, whole=whole)
    newer = lambda ts: before is not None and str(ts or "") > before  # noqa: E731 -- both `%Y-%m-%dT%H:%M:%SZ`

    def booked_open(key):
        """A /clear booked here with this steward's roles that can still be confirmed: no
        handover row for it yet, and the steward has neither prompted nor started since."""
        booked = handover.read_snapshot(key) or {}
        mine = tidy.session_seat(tidy.Seat("pane", key), steward_harness, steward_sid)
        return (booked.get("from") == me and bool((booked.get("steward") or {}).get("roles"))
                and booked.get("prompt_seq") == tidy.read_prompt_seq(mine)
                and tidy.session_summary(mine).get((steward_harness, steward_sid), {}).get(
                    "last_start_at", 0) <= booked.get("at", 0)
                and not any((row.get("from"), row.get("snapshot_id")) == (steward_sid, booked.get("snapshot_id"))
                            for row in handover.handover_rows(tidy.Seat("pane", key))))

    def refusal(roles):  # (roles held, why they may not change now) from the open roles naming me
        held = [row for row in roles if row.get("holder") == me]
        if roles and not held:  # an old ID holding nothing after /clear: its targets went to that holder
            holder = roles[0].get("holder") or {}
            return [], {"marker": "kept", "reason": f"handed-over holder={holder.get('harness')}:{holder.get('sid')}"}
        if any(booked_open(key) for key in keys or {str(row["seat_key"]) for row in held if row.get("seat_key")}):
            return held, {"status": "failed", "marker": "kept", "reason": "clear-pending"}
        return held, None

    def merged(marker, moved):  # the marker's entries, then those of the roles it inherited
        targets = peer_message.kept_targets(marker)
        for entry in (entry for row in moved for entry in row.get("targets") or ()):
            targets.setdefault(entry.get("session_id") or entry.get("name") or "-", dict(entry))
        return targets
    try:
        held, refused = refusal(peer_message.open_roles_of(steward_harness, steward_sid))
        if refused:
            result.update(refused)
            return result
        keys[:] = sorted({str(row["seat_key"]) for row in held if row.get("seat_key")})
        asked = [ref["watch_id"] for ref in handover.resolved_watch_references(
            steward_harness, steward_sid, strict=True)  # a failed read is a failure, not "no watch"
                 if aimed(_watch_agent(ref)) and not newer(ref.get("armed_ts"))
                 and not _watch_ending(_watch_paths(ref["watch_id"], root))]
        for watch_id in asked if before is None else ():  # a takeover asks under the grant lock (below)
            result["watches"] += settle_steward_exited_watch(watch_id, reason=_TARGET_RELEASED)
        entries = merged(_read_json(path), [row for row in held if row.get("origin") != me])
        launched = _launch_entries_of({"targets": entries}, target_harness, target_sid)
        [aimed(entry) for entry in entries.values() if isinstance(entry, dict)]  # any screen read happens here
    except Exception as exc:  # noqa: BLE001 - the marker stays until both reads succeed
        result.update(status="failed", reason=f"release-request-failed:{type(exc).__name__}")
        return result
    step = ("failed", "marker-write-failed")  # (marker, reason) answered if what follows fails
    try:
        with contextlib.ExitStack() as locks:
            for key in keys:  # the seat lock a /clear commits under, then the grant lock
                locks.enter_context(tidy.seat_lock(key, wait=10.0))
            locks.enter_context(peer_message._steward_grant_lock())
            step = ("kept", "release-check-failed")
            if keys:  # no seat, no handover: the roles read above stand
                held, refused = refusal([row for key in keys for row in handover.resolved_steward_relations(
                    seat_key=key, strict=True)  # a failed read is a failure, not an empty ledger
                    if me in (row.get("origin"), row.get("holder"))])
                if refused:
                    result.update(refused)
                    return result
            moved = [row for row in held if row.get("origin") != me and row.get("seat_key") in keys]
            marker = _read_json(path)
            targets = merged(marker, moved)
            aimed.lock()  # X2 may be X3 now; no screen read
            # A `watch` writes its arm before its grant, so one armed since the pass above (this
            # steward's own arm) is open here: a person's keeps the entries (the later act wins); one
            # a follow armed (`followed_from`) is no such act and ends after the locks.
            opened = [(watch_id, arm) for watch_id, arm in _watch_entries(root) if watch_id not in asked
                      and isinstance(arm, dict) and aimed(_watch_agent(arm))
                      and ((arm.get("steward") or {}).get("harness"), (arm.get("steward") or {}).get("session_id"))
                      == (steward_harness, steward_sid) and not _watch_ending(_watch_paths(watch_id, root))]
            followed[:] = [watch_id for watch_id, arm in opened if arm.get("followed_from")]
            if len(followed) < len(opened):
                result.update(marker="kept", reason="rewatched")
            if taker and not any(aimed(entry) for entry in peer_message.steward_evidence_targets(
                    _read_json(peer_message.steward_marker_path(*taker)))):  # (`before`) the taker's claim went since
                result.update(marker="kept", reason="let-go")
            drop = [key for key, entry in targets.items() if isinstance(entry, dict) and (
                aimed(entry) or launched.get(key) == entry)] if result["marker"] != "kept" else []
            if any(newer(targets[key].get("ts")) for key in drop):  # (`before`) a claim since keeps them
                drop = []
                result.update(marker="kept", reason="newer")
            ending[:] = asked if before is not None and result["marker"] != "kept" else []  # a watch reused since asks here too
            [settle_steward_exited_watch(watch_id, reason=_TARGET_RELEASED, settle=False) for watch_id in ending]
            if drop:
                for key in drop:
                    targets.pop(key)
                if not isinstance(marker, dict):
                    marker = {"schema_version": 2 if all(entry.get("source") for entry in targets.values()) else 1,
                              "harness": steward_harness, "session_id": steward_sid,
                              "since": _utc_now(), "generation": os.urandom(16).hex()}
                if moved:  # the seat and the repository (the census reads it) of the role it came from
                    origin = moved[0].get("origin") or {}
                    origin = _read_json(peer_message.steward_marker_path(origin.get("harness"), origin.get("sid")))
                    marker.setdefault("seat_key", moved[0]["seat_key"])
                    if isinstance(origin, dict) and origin.get("repository"):
                        marker.setdefault("repository", origin["repository"])
                marker["targets"] = targets
                if not peer_message.is_steward_marker(marker):
                    targets["-"] = {"harness": "unknown", "session_id": None, "name": "-",
                                    "kind": "explicit", "ts": _utc_now(), "source": "explicit"}
                marker["updated"] = _utc_now()
                step = ("failed", "marker-write-failed")
                tmp = path.with_name(path.name + ".tmp")
                tmp.write_text(json.dumps(marker, ensure_ascii=False), encoding="utf-8")
                # destructive-ok: reason=atomic publish of the narrowed steward marker (tmp → final); boundary=<dispatch-state-root>/peer-steward/<harness>/<sid>.json
                os.replace(tmp, path)
                result["marker"], step = "removed", ("removed", "relation-release-failed")
                for row in moved:  # after the marker: a crash in between loses no target
                    if not handover.record_steward_release(tidy.Seat("pane", row["seat_key"]), steward_harness,
                                                           steward_sid, row["generation"], relation=row):
                        raise RuntimeError("steward-release-relation-unresolved")
                taking = peer_message._steward_check("chose_again", steward_harness, steward_sid,  # the steward chose again
                                                     target=(target_harness, target_sid), repository=marker.get("repository"))
        for watch_id in followed if result["marker"] != "kept" else ():  # the watch lock after the locks
            result["watches"] += settle_steward_exited_watch(watch_id, reason=_TARGET_RELEASED)
    except Exception as exc:  # noqa: BLE001 - the caller (the panel) gets an answer, never a traceback
        result.update(status="failed", marker=step[0], reason=f"{step[1]}:{type(exc).__name__}")
        return result
    finally:  # each end request made under the locks is settled after them, even on a failure
        for watch_id in ending:
            with contextlib.suppress(Exception):
                result["watches"] += settle_steward_exited_watch(watch_id, reason=_TARGET_RELEASED)
    if result["marker"] == "removed" and taking:  # after the seat and grant locks, for a second at most
        taking.join(1.0)
    if result["watches"] or result["marker"] == "removed":
        result["status"] = "released"
    else:
        result["reason"] = result["reason"] or "not-supervised"
    return result


def cmd_unwatch(args):
    """Stop supervising one target (`harness:session_id` or a window address); the role stays."""
    sid, harness = _current_session_identity()
    if not sid:
        print("steward-target=unchanged reason=no-session-identity")
        return 1
    try:
        target, reason = _resolve_address_name(
            args.target, server=_HERDR_SESSION or "default")
    except Exception:
        target, reason = None, "target-observation-unavailable"
    if not isinstance(target, dict):
        print(f"steward-target=none target={args.target} reason={reason or 'target-not-found'}")
        return 0
    result = release_steward_target(harness, sid, target["harness"], target["session_id"])
    print(f"steward-target={result['status']} harness={target['harness']} "
          f"session_id={target['session_id']} watches={result['watches']} marker={result['marker']}"
          + (f" reason={result['reason']}" if result["reason"] else ""))
    return 1 if result["status"] == "failed" else 0


def cmd_steward(args):
    """F-100c-2 — explicit steward mode switch. The flag is a role, not a side effect of
    sending: only `steward on` (source=explicit), a `wait`/`watch` that observed a real
    target (source=watch) or a `start` that launched a session (source=start) raise it;
    `off` releases it. A session taking the role runs `steward on` once."""
    sid, harness = _current_session_identity()
    if not sid:
        print("steward=unchanged reason=no-session-identity")
        return 1
    if args.state == "on":
        ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        result = peer_message.grant_steward(harness, sid, {"harness": "unknown", "name": "-"},
                                            "explicit", ts, source="explicit")
        if result["status"] == "limited":
            # (12-09: the stewards counted against the limit, on the caller's arguments for the panel to name)
            args.holders = [holder for holder in result.get("holders") or () if holder.get("counted")]
            print(peer_message.format_steward_limited(result))
            return 1
        ok = result["written"]
        if ok:
            _restore_own_watch_roles(harness, sid)
        _ensure_steward_runner(result)
        print(f"steward={'on' if ok else 'unchanged'} harness={harness} session_id={sid}"
              + (f" reason={result['reason']}" if not ok and result.get("reason") else ""))
        if ok:
            try:
                fleet = peer_message._fleet_steward()
                rows = fleet._registry_sessions()
                repository = fleet.repository_for_session(harness, sid, sessions=rows)
                if repository:
                    print(peer_message.format_steward_census(fleet.repo_supervision(
                        repository_key=repository, sessions=rows, agents=())))
            except Exception:
                print("steward-count=unknown reason=census-unavailable policy=new-grants-limited")
        return 0 if ok else 1
    if args.state == "check":
        try:
            check_module = _steward_check_module()
        except ImportError:
            print("steward-check=unavailable reason=module-missing")
            return 1
        return check_module.cmd_check(harness, sid)
    release = peer_message.argparse.Namespace(harness=harness, session_id=sid, holder=None)
    rc = peer_message.cmd_release(release)
    if release.holder:
        print(f"steward=handed-over holder={release.holder}")
    elif rc == 0:
        print(f"steward=off harness={harness} session_id={sid}")
    else:  # the release failed (its reason already went to stderr); the role is still held
        print(f"steward=unchanged harness={harness} session_id={sid}")
    return rc


def build_parser():
    parser = argparse.ArgumentParser(prog="peer-steward")
    parser.add_argument("--herdr-session", default=None,
                        help="herdr session holding the target pane "
                             "(default: AGENT_HERDR_SESSION, else herdr's default session)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_obligation = sub.add_parser("__obligation-runner", help=argparse.SUPPRESS)
    p_obligation.add_argument("--lock-fd", type=int, required=True)
    p_obligation.add_argument("--state-root", required=True)
    p_obligation.add_argument("--service-current", default=None, help=argparse.SUPPRESS)
    p_obligation.set_defaults(func=cmd_obligation_runner)

    p_notices = sub.add_parser("__obligation-notices", help=argparse.SUPPRESS)
    p_notices.add_argument("--state-root", required=True)
    p_notices.add_argument("--wake-fd", type=int, required=True)
    p_notices.set_defaults(func=cmd_obligation_notices)

    p_recover = sub.add_parser("__ensure-obligations", help=argparse.SUPPRESS)
    p_recover.add_argument("--lifecycle-root", default=None, help=argparse.SUPPRESS)
    p_recover.set_defaults(func=cmd_ensure_obligations)

    # Hidden: one call from another registered server, and the notice this one sends back.
    sub.add_parser("__arrive", help=argparse.SUPPRESS).set_defaults(func=cmd_arrive)
    sub.add_parser("__server-notice", help=argparse.SUPPRESS).set_defaults(func=cmd_server_notice)

    p_wait = sub.add_parser("wait")
    p_wait.add_argument("target")
    p_wait.add_argument("--until", action="append", default=[])
    p_wait.add_argument("--timeout", type=int, default=None, help="milliseconds")
    p_wait.add_argument("--ref", action="append", default=[])
    p_wait.set_defaults(func=cmd_wait)

    p_start = sub.add_parser(
        "start", formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="first input, so the new session does not sit idle (either way):\n"
               "  --body-file <file>    any text, multi-line too; sent once the window is up\n"
               "  -- \"<first text>\"     one line on the harness's own command line, after any other\n"
               "                        harness argument")
    p_start.add_argument("name")
    p_start.add_argument("--kind", required=True, choices=("claude", "codex", "opencode"))
    pane_choice = p_start.add_mutually_exclusive_group()
    pane_choice.add_argument("--pane")
    pane_choice.add_argument("--beside", help="default: the calling pane (HERDR_PANE_ID)")
    p_start.add_argument("--cwd", default=None, help="default for a new pane: the calling cwd")
    p_start.add_argument("--permission-mode", choices=("bypass", "inherit"), default=None)
    p_start.add_argument("--body-file", default=None,
                         help="file with the new session's first input; multi-line is fine")
    p_start.set_defaults(func=cmd_start_cli)

    p_retire = sub.add_parser("retire")
    p_retire.add_argument("target")
    p_retire.set_defaults(func=cmd_retire)

    # --- SD-122 (10) detached steward watch ---
    p_watch = sub.add_parser("watch")
    p_watch.add_argument("target")
    p_watch.add_argument("--until", action="append", default=[])
    p_watch.add_argument("--timeout", type=int, default=None, help="milliseconds")
    p_watch.add_argument("--ref", action="append", default=[])
    p_watch.add_argument("--wake", choices=("auto", "hook", "none"), default="auto")
    p_watch.set_defaults(func=cmd_watch, rearmed_from=None, rearm_count=0)

    # Hidden: the detached watcher's own entry point, reached only by re-exec.
    p_run = sub.add_parser("__watch-run")
    p_run.add_argument("--watch-id", required=True)
    p_run.add_argument("--target", required=True)
    p_run.add_argument("--server", default="default")
    p_run.add_argument("--expected-harness", default="-")
    p_run.add_argument("--expected-session-id", default="-")
    p_run.add_argument("--expected-pane", default="-")
    p_run.add_argument("--until", action="append", default=[])
    p_run.add_argument("--timeout", type=int, default=None)
    p_run.add_argument("--ref", action="append", default=[])
    p_run.add_argument("--steward-harness", default="unknown")
    p_run.add_argument("--steward-session-id", default="")
    p_run.add_argument("--steward-project", default="")
    p_run.add_argument("--armed-ts", default="")
    p_run.add_argument("--rearmed-from", default=None)
    p_run.add_argument("--rearm-count", type=int, default=0)
    p_run.add_argument("--lock-fd", type=int, default=None)
    p_run.add_argument("--service-current", default=None, help=argparse.SUPPRESS)
    p_run.set_defaults(func=cmd_watch_run)

    p_join = sub.add_parser("join")
    p_join.add_argument("watch_id")
    p_join.add_argument("--timeout", type=int, default=None, help="milliseconds")
    # The Claude asyncRewake hook joins for the steward and acks after it shows the receipt.
    p_join.add_argument("--no-ack", action="store_true", help=argparse.SUPPRESS)
    p_join.set_defaults(func=cmd_join)

    p_status = sub.add_parser("status")
    p_status.add_argument("--watch", default=None)
    p_status.add_argument("--json", action="store_true")
    p_status.add_argument("--undelivered", action="store_true")
    p_status.set_defaults(func=cmd_status)

    p_rearm = sub.add_parser("rearm")
    p_rearm.add_argument("watch_id")
    p_rearm.set_defaults(func=cmd_rearm)

    p_ack = sub.add_parser("ack")
    p_ack.add_argument("watch_id")
    p_ack.add_argument("--carrier", required=True)
    p_ack.set_defaults(func=cmd_ack)
    p_prompt = sub.add_parser("prompt")
    p_prompt.add_argument("target", help="a session address; a number, name or session id not on this "
                          "server is looked up on the registered servers, and <address>@<server> names one of them")
    p_prompt.add_argument("text", nargs="?", default=None)
    p_prompt.add_argument("--body-file", default=None)
    p_prompt.add_argument("--body-stdin", action="store_true")
    p_prompt.add_argument("--ref", action="append", default=[])
    p_prompt.set_defaults(func=cmd_prompt)

    p_request = sub.add_parser("request", help="ask another session for work (a peer request)")
    p_request.add_argument("target", help="a session address, or an existing request id (rq-xxxxxx)")
    p_request.add_argument("text", nargs="?", default=None)
    p_request.add_argument("--body-file", default=None)
    p_request.add_argument("--body-stdin", action="store_true")
    p_request.add_argument("--title", default=None)
    p_request.add_argument("--rev", default=None, help="label of this revision; a new label supersedes")
    p_request.add_argument("--cancel", action="store_true")
    p_request.add_argument("--reason", default=None)
    p_request.add_argument("--discussion", action="store_true", help="open a discussion with an existing session")
    p_request.add_argument("--discuss-with", help=argparse.SUPPRESS)
    p_request.add_argument("--synthesis", action="store_true", help=argparse.SUPPRESS)
    p_request.add_argument("--deadline", type=int, default=None, help="earlier discussion deadline as a Unix timestamp (default: 30 minutes)")
    p_request.add_argument("--route", action="append", default=None, metavar="ROUTE_ID",
                           help="also hand this route you hold to the receiver (repeatable; any harness)")
    p_request.set_defaults(func=cmd_request)

    p_report = sub.add_parser("report", help="report on a request you received (final unless --partial)")
    p_report.add_argument("rq", nargs="?", default=None)
    p_report.add_argument("--partial", action="store_true")
    p_report.add_argument("--reject", default=None, metavar="REASON")
    p_report.add_argument("--result", default=None)
    p_report.add_argument("--remaining", default=None)
    p_report.add_argument("--artifact", default=None)
    p_report.add_argument("--file", default=None)
    p_report.add_argument("--body-file", default=None)
    p_report.add_argument("--body-stdin", action="store_true")
    p_report.add_argument("--rev", type=int, default=None)
    p_report.set_defaults(func=cmd_report)

    p_show = sub.add_parser("show", help="open a request's sealed body; no id lists open requests")
    p_show.add_argument("rq", nargs="?", default=None)
    p_show.add_argument("--rev", type=int, default=None)
    p_show.add_argument("--report", type=int, default=None)
    p_show.add_argument("--all", action="store_true")
    p_show.set_defaults(func=cmd_show)

    p_clear = sub.add_parser("clear")
    p_clear.add_argument("target")
    p_clear.add_argument("--request", required=True,
                         help="the seat's auto-clear booking (session_tidy_clear.py)")
    p_clear.add_argument("--nonce", default=None, help="the booking's nonce, when the caller holds one")
    p_clear.set_defaults(func=cmd_clear)

    p_idle_card = sub.add_parser("idle-card-request")
    p_idle_card.add_argument("target")
    p_idle_card.add_argument("--request", required=True)
    p_idle_card.add_argument("--nonce", default=None)
    p_idle_card.set_defaults(func=cmd_idle_card_request)

    p_continue = sub.add_parser("continue")
    p_continue.add_argument("target")
    p_continue.add_argument("--request", required=True,
                            help="the seat's auto-clear booking after a confirmed clear (session_tidy_clear.py)")
    p_continue.add_argument("--nonce", default=None, help="the booking's nonce, when the caller holds one")
    p_continue.set_defaults(func=cmd_continue)

    p_mode = sub.add_parser("steward")
    p_mode.add_argument("state", choices=("on", "off", "check"))
    p_mode.set_defaults(func=cmd_steward)

    p_unwatch = sub.add_parser("unwatch", help="stop supervising one target; the role stays on")
    p_unwatch.add_argument("target", help="harness:session_id or a window address")
    p_unwatch.set_defaults(func=cmd_unwatch)

    return parser


def _split_agent_args(argv):
    """Split raw argv on a literal `--`: everything after it is agent-args,
    passed through untouched. argparse's own REMAINDER nargs greedily
    swallows *every* remaining token — including options meant for
    peer-steward itself, like `--kind`/`--pane` — from the first positional
    onward, so the split must happen before argparse ever sees the args.
    """
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--" in argv:
        idx = argv.index("--")
        return argv[:idx], argv[idx + 1:]
    return argv, []


def main(argv=None):
    parsed_argv, agent_args = _split_agent_args(argv)
    args = build_parser().parse_args(parsed_argv)
    args.agent_args = agent_args
    args.steward_server = (os.environ.get("HERDR_SESSION") or "").strip() or "default"
    if args.herdr_session:
        global _HERDR_SESSION
        _HERDR_SESSION = args.herdr_session
        # A detached watcher is re-execed without this argv, so carry the
        # selection in the environment it inherits.
        selected_env = _herdr_env_for_server(args.herdr_session)
        for key in ("AGENT_HERDR_SESSION", "HERDR_SESSION", "HERDR_SOCKET_PATH"):
            if key in selected_env:
                os.environ[key] = selected_env[key]
            else:
                os.environ.pop(key, None)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
