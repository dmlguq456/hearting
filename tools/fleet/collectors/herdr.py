"""F-100b — herdr attachment probe (stdlib only).

One ``herdr agent list`` per snapshot answers "is this depth-0 session attached to a
herdr pane RIGHT NOW" by exact session-id match: the JSON carries
``agent_session.value`` (the harness's own session id) per agent. That is a stronger
signal than process lineage (``procscan.provenance``), which answers only "who
launched it" and, with a shell between the harness and herdr, could not even see
herdr until F-100 fixed the walk.

Verdict per session (``Session.herdr_attached``):
  · True  — listed by herdr for this harness + session id, OR (F-100c) the session's
            pid is a foreground process of a herdr pane / descends from a herdr pane's
            shell (``herdr pane process-info``), which is exact for every harness —
            herdr reports no session id at all for OpenCode (measured 2026-09-03).
  · False — herdr answered (agent list + pane probe) and neither signal matched.
  · None  — no evidence either way: herdr absent/unreachable/malformed, or a
            worker/companion row. When herdr is absent the lineage walk is the
            fallback and can only ever promote to True.
Misattribution is worse than absence (PRD F-26): every failure path yields None.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from concurrent.futures import wait
from dataclasses import replace

from ..refresh import background_read

_TIMEOUT_S = 2.0
_OBSERVATION_WAIT_MAX_S = 0.75
# Per socket operation of the off-thread read. The read never blocks a pass, so this only decides
# how slow a herdr server may answer and still produce a view. Measured against a fake server:
# a snapshot slower than this timeout never completes (0.15 s timeout: no view at 0.2 s latency).
# First view takes about twice the snapshot latency, so 0.3 s keeps it inside the 0.75 s first wait.
_OBSERVATION_OP_TIMEOUT_S = 0.3
_OBSERVATION_LOCK = threading.RLock()
_OBSERVATION_TRANSPORTS = {}
_OBSERVATION_FUTURES = {}
_OBSERVATION_VIEWS = {}
_OBSERVATION_ERRORS = {}
_OBSERVATION_LAST_STARTED = {}
_OBSERVATION_REFRESH_PENDING = {}
# Endpoint/socket keys whose one bounded first ``list_agents`` wait was used.
_OBSERVATION_FIRST_WAIT_SPENT = set()
_OBSERVATION_MIN_REFRESH_S = 0.25
_PANE_INFO_CACHE = OrderedDict()
_PANE_INFO_CACHE_LIMIT = 512
# What a complete herdr read concluded about one process, so a read that failed does not turn
# every row's session id unknown. pid -> (proc_start, claim); claim None = "no pane claim" (a row
# the pane never binds, such as a Claude run inside the session shell's own PTY, whose id comes
# from the registry or tap, not the pane).
_PANE_CLAIM_MEMORY = {}


def _session_claims(sessions, panes, bindings, *, complete):
    """``pane_process_claims`` that lets a failed herdr read keep what a complete read concluded.

    A process whose pane this read could not tell (no claim, or ``unobserved``) gets the outcome of
    its last complete read back while it is the same live process (same pid and process start):
    that read's claim, or "no pane claim" (the ``unobserved`` guess is dropped so the registry and
    tap decide, as they did in that read). There is no age limit: only a different or dead process,
    or a complete read that reports a different outcome, ends it. A process no complete read ever
    confirmed keeps nothing. Only a process that is gone is forgotten, not one this call's scope
    (a harness filter) did not list.
    """
    from ..process_identity import pane_process_claims
    from . import procscan
    claims = pane_process_claims(sessions, panes, bindings, complete=complete,
                                 unsupported=None if complete else observation_unsupported())
    with _OBSERVATION_LOCK:
        listed = {s.pid for s in sessions}
        for pid, (start, _kept) in list(_PANE_CLAIM_MEMORY.items()):
            if pid not in listed and procscan.read_proc_start(pid) != start:
                del _PANE_CLAIM_MEMORY[pid]
        for s in sessions:
            claim = claims.get(s.pid)
            confirmed = bool(claim and claim.get("session_id"))
            if complete:
                # "No pane claim" is a conclusion only for a row the read could judge at all.
                judged = (s.proc_start and not s.is_child and not s.app_server
                          and procscan.read_proc_start(s.pid) == s.proc_start)
                if confirmed or judged:
                    _PANE_CLAIM_MEMORY[s.pid] = (s.proc_start, dict(claim) if confirmed else None)
                else:
                    _PANE_CLAIM_MEMORY.pop(s.pid, None)
            elif not confirmed:
                kept = _PANE_CLAIM_MEMORY.get(s.pid)
                if (kept and s.proc_start and kept[0] == s.proc_start
                        and procscan.read_proc_start(s.pid) == s.proc_start):
                    if kept[1] is not None:
                        claims[s.pid] = dict(kept[1])
                    else:
                        claims.pop(s.pid, None)
    return claims


def _observation_module():
    from pathlib import Path
    utilities = str(Path(__file__).resolve().parents[3] / "utilities")
    if utilities not in sys.path:
        sys.path.insert(0, utilities)
    import herdr_observation
    return herdr_observation


def observation_view(session=None, *, refresh=False, wait_timeout=0.0):
    """The last complete view of this endpoint/socket; a read runs in the background.

    Inside a collection pass, readers that do not wait share one answer: the first reader reports
    the last finished read and starts the next one, which the next pass finds finished. Before,
    the reader that happened to start the read got "refresh pending" (an incomplete view) although
    the read ends in milliseconds, and which reader started it changed from pass to pass, so
    every other pass lost its herdr evidence. Outside a pass (a hook, a one-shot call) a read
    that is still running keeps the view pending.
    """
    from ..pass_scope import active, cached
    if refresh or wait_timeout > 0 or not active():
        return _observation_view(session, refresh=refresh, wait_timeout=wait_timeout)
    scope = (session, os.environ.get("HERDR_SOCKET_PATH"), os.environ.get("HERDR_SESSION"),
             os.environ.get("AGENT_HERDR_SESSION"))
    return cached(("herdr-observation-view",) + scope,
                  lambda: _observation_view(session, shared_pass=True),
                  keep=lambda view: view is not None)


def _observation_view(session=None, *, refresh=False, wait_timeout=0.0, shared_pass=False):
    try:
        observation = _observation_module()
        endpoint = observation.endpoint_name(session)
        socket_path = observation.socket_path_for_endpoint(session)
        if not socket_path:
            return None
        key = (endpoint, os.path.realpath(socket_path))
        with _OBSERVATION_LOCK:
            transport = _OBSERVATION_TRANSPORTS.get(key)
            if transport is None:
                # A failed socket or snapshot must not delay Fleet's basic
                # process/NOW/resource publication. Transport work is bounded
                # off-thread and reused by the next collector lifetime.
                transport = observation.ObservationTransport(
                    endpoint, socket_path, timeout=_OBSERVATION_OP_TIMEOUT_S)
                _OBSERVATION_TRANSPORTS[key] = transport
            future = _OBSERVATION_FUTURES.get(key)
            completed_now = False
            if future is not None:
                if not future.done() and refresh:
                    _OBSERVATION_REFRESH_PENDING[key] = True
                    return None
                if future.done():
                    _OBSERVATION_FUTURES.pop(key, None)
                    _store_observation_result(key, future)
                    completed_now = True
            if _OBSERVATION_REFRESH_PENDING.pop(key, False):
                refresh = True
            if refresh:
                transport.close()
                _OBSERVATION_VIEWS.pop(key, None)
                _OBSERVATION_ERRORS.pop(key, None)
                completed_now = False
            elif completed_now and not shared_pass:
                # All consumers in this tick share the just-completed result.
                # Do not immediately start another read from this same call.
                return _observation_view_for_key(key)
            elif future is None:
                last_started = _OBSERVATION_LAST_STARTED.get(key, 0.0)
                if time.monotonic() - last_started < _OBSERVATION_MIN_REFRESH_S:
                    return _observation_view_for_key(key)

            if shared_pass and not refresh:
                # Report the last finished read first: only a read an earlier pass started and that
                # has not finished (a slow server) leaves it pending. Then start the next read.
                shown = _observation_view_for_key(key)
                if _OBSERVATION_FUTURES.get(key) is None:
                    _OBSERVATION_FUTURES[key] = background_read(transport.observe)
                    _OBSERVATION_LAST_STARTED[key] = time.monotonic()
                return shown

            if future is None or refresh:
                future = background_read(transport.observe)
                _OBSERVATION_FUTURES[key] = future
                _OBSERVATION_LAST_STARTED[key] = time.monotonic()

            cached = _observation_view_for_key(key, pending=True)
            if wait_timeout <= 0:
                return cached

        try:
            completed = future.result(timeout=min(
                _OBSERVATION_WAIT_MAX_S, float(wait_timeout)))
        except TimeoutError:
            return cached
        except Exception as exc:
            with _OBSERVATION_LOCK:
                if _OBSERVATION_FUTURES.get(key) is future:
                    _OBSERVATION_FUTURES.pop(key, None)
                    _OBSERVATION_ERRORS[key] = "%s: %s" % (type(exc).__name__, str(exc)[:120])
                return _observation_view_for_key(key)
        with _OBSERVATION_LOCK:
            if _OBSERVATION_FUTURES.get(key) is future:
                _OBSERVATION_FUTURES.pop(key, None)
                _store_observation_value(key, completed)
            return _observation_view_for_key(key)
    except Exception:
        return None


def _store_observation_value(key, value):
    if value is not None and getattr(value, "complete", False) is True:
        _OBSERVATION_VIEWS[key] = value
        _OBSERVATION_ERRORS.pop(key, None)
    else:
        transport = _OBSERVATION_TRANSPORTS.get(key)
        why = getattr(transport, "last_failure", None)
        _OBSERVATION_ERRORS[key] = ("herdr returned no complete snapshot"
                                    + (" (%s)" % why if isinstance(why, str) and why else ""))


def _store_observation_result(key, future):
    try:
        value = future.result()
    except Exception as exc:
        _OBSERVATION_ERRORS[key] = "%s: %s" % (type(exc).__name__, str(exc)[:120])
    else:
        _store_observation_value(key, value)


def _observation_view_for_key(key, *, pending=False):
    view = _OBSERVATION_VIEWS.get(key)
    if view is None:
        return None
    active = _OBSERVATION_FUTURES.get(key)
    pending = pending or (active is not None and not active.done())
    if pending or key in _OBSERVATION_ERRORS:
        try:
            return replace(view, complete=False)
        except (TypeError, ValueError):
            return view
    return view


def _observation_error(session=None):
    try:
        observation = _observation_module()
        endpoint = observation.endpoint_name(session)
        socket_path = observation.socket_path_for_endpoint(session)
        if not socket_path:
            return None
        key = (endpoint, os.path.realpath(socket_path))
        with _OBSERVATION_LOCK:
            error = _OBSERVATION_ERRORS.get(key)
            future = _OBSERVATION_FUTURES.get(key)
            if error:
                return error
            if future is not None and not future.done():
                return ("herdr refresh pending" if key in _OBSERVATION_VIEWS
                        else "herdr first read pending")
    except Exception:
        return None
    return None


def observation_unsupported(session=None):
    """The server's version when it has no observation this collector can read, else None.

    Only a finished read that the server itself refused under another protocol says so. A read
    that failed or has not finished leaves the server unknown, which is not this."""
    try:
        observation = _observation_module()
        socket_path = observation.socket_path_for_endpoint(session)
        if not socket_path:
            return None
        key = (observation.endpoint_name(session), os.path.realpath(socket_path))
        with _OBSERVATION_LOCK:
            version = getattr(_OBSERVATION_TRANSPORTS.get(key), "unsupported", None)
        return version if isinstance(version, str) and version else None
    except Exception:
        return None


def _observation_cause(session=None):
    """``_observation_error`` plus how long a still-running read has been running (record only)."""
    error = _observation_error(session)
    if error not in ("herdr refresh pending", "herdr first read pending"):
        return error
    try:
        observation = _observation_module()
        key = (observation.endpoint_name(session),
               os.path.realpath(observation.socket_path_for_endpoint(session)))
        started = _OBSERVATION_LAST_STARTED.get(key)
    except Exception:
        started = None
    return error if not started else "%s (read running %.1fs)" % (error, time.monotonic() - started)


def _spend_first_observation_wait(session=None):
    """True once per endpoint/socket that has not yet produced a complete view.

    A fresh process's first read only starts the subscription; one-shot
    consumers would otherwise always see "unknown". The wait is spent whatever
    its outcome, so a long-running consumer never blocks after its first call.
    """
    try:
        observation = _observation_module()
        endpoint = observation.endpoint_name(session)
        socket_path = observation.socket_path_for_endpoint(session)
        if not socket_path:
            return False
        key = (endpoint, os.path.realpath(socket_path))
        with _OBSERVATION_LOCK:
            if key in _OBSERVATION_VIEWS or key in _OBSERVATION_FIRST_WAIT_SPENT:
                return False
            _OBSERVATION_FIRST_WAIT_SPENT.add(key)
            return True
    except Exception:
        return False


def close_observations():
    """Close endpoint subscriptions when their Fleet consumer exits."""
    with _OBSERVATION_LOCK:
        transports = list(_OBSERVATION_TRANSPORTS.values())
        futures = list(_OBSERVATION_FUTURES.values())
        _OBSERVATION_TRANSPORTS.clear()
        _OBSERVATION_FUTURES.clear()
        _OBSERVATION_VIEWS.clear()
        _OBSERVATION_ERRORS.clear()
        _OBSERVATION_LAST_STARTED.clear()
        _OBSERVATION_REFRESH_PENDING.clear()
        _OBSERVATION_FIRST_WAIT_SPENT.clear()
        _PANE_INFO_CACHE.clear()
    if futures:
        wait(futures, timeout=0.8)
    for transport in transports:
        try:
            transport.close()
        except Exception:
            pass


_CODEX_PANE_CACHE = {"key": None, "until": 0.0, "identities": {}}
_CODEX_PANE_TTL_S = 10.0


def list_agents(runner=subprocess.run, which=shutil.which, *, fresh=False):
    """``[agent dict, ...]`` from ``herdr agent list``; ``None`` when herdr is absent,
    the call fails/times out, or the payload is not the documented shape.

    ``fresh``: one ``herdr agent list`` read now, never the view a collection pass or the
    background subscription already holds (a pane header's check right before its send)."""
    if which("herdr") is None:
        return None
    observation = None
    if runner is subprocess.run and which is shutil.which:
        observation = _observation_module()
    if observation is not None and not fresh:
        view = observation_view()
        if view is None and _spend_first_observation_wait():
            view = observation_view(wait_timeout=_OBSERVATION_WAIT_MAX_S)
        if view is not None:
            return [dict(agent) for agent in view.agents]
        # An explicitly selected socket that did not produce a complete
        # subscription/snapshot is unknown. Do not fall through to a second,
        # potentially different endpoint or stall basic Fleet discovery.
        if observation.socket_path_for_endpoint():
            return None
    try:
        endpoint = observation.endpoint_name() if observation is not None else "default"
        argv = ["herdr"]
        if endpoint != "default":
            argv.extend(("--session", endpoint))
        argv.extend(("agent", "list"))
        proc = runner(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                      timeout=_TIMEOUT_S)
    except Exception:
        return None
    if getattr(proc, "returncode", 1) != 0:
        return None
    try:
        payload = json.loads(proc.stdout or "")
    except ValueError:
        return None
    result = payload.get("result") if isinstance(payload, dict) else None
    agents = result.get("agents") if isinstance(result, dict) else None
    if not isinstance(agents, list):
        return None
    return [a for a in agents if isinstance(a, dict)]


def list_panes(runner=subprocess.run, which=shutil.which, *, wait_timeout=0.0,
               with_observation=False):
    """Return pane dicts, or their paired observation when ``with_observation`` is set."""
    try:
        observation = _observation_module()
        if runner is subprocess.run and which is shutil.which:
            view = (observation_view(wait_timeout=wait_timeout)
                    if wait_timeout > 0 else observation_view())
            if view is not None:
                panes = [dict(pane) for pane in view.panes]
                return (panes, view) if with_observation else panes
            if observation.socket_path_for_endpoint():
                return (None, None) if with_observation else None
        census = observation.pane_census(runner=runner, which=which)
        panes = list(census.panes) if census is not None else None
        return (panes, None) if with_observation else panes
    except Exception:
        return (None, None) if with_observation else None


class PaneEvidence(tuple):
    """Unpackable PID evidence with negative completeness and fresh-pane provenance."""
    def __new__(cls, values, complete=True, errors=(), fresh_shells=None,
                fresh_foreground=None, pane_infos=None):
        result = super().__new__(cls, values)
        result.complete, result.errors = complete, tuple(errors)
        shells = result[0] if len(result) > 0 else set()
        foreground = result[1] if len(result) > 1 else set()
        result.fresh_shells = set(
            (shells if complete else ()) if fresh_shells is None else fresh_shells)
        result.fresh_foreground = set(
            (foreground if complete else ())
            if fresh_foreground is None else fresh_foreground)
        result.pane_infos = {str(pane): dict(info) for pane, info in (pane_infos or {}).items()}
        return result


def pane_evidence(panes, runner=subprocess.run, bindings=None, observation=None):
    """Return shell PIDs, foreground PIDs, and exact Codex PID → thread IDs.

    A pane's session metadata alone can outlive its foreground process. Only a live
    foreground ``codex`` process reported by that same pane may supply an identity;
    conflicting pane claims for one PID are discarded.
    """
    shells, fg = set(), set()
    fresh_shells, fresh_fg = set(), set()
    identities = {}
    pane_infos = {}
    errors = []
    selected = [pane for pane in panes or [] if pane.get("agent")]

    def read(pane):
        pane_id = pane.get("pane_id")
        if not pane_id:
            raise ValueError("pane id missing")
        cache_key = None
        if observation is not None and runner is subprocess.run:
            cache_key = (observation.endpoint, observation.socket_path,
                         observation.generation,
                         observation.pane_revisions.get(str(pane_id), 0), str(pane_id))
            with _OBSERVATION_LOCK:
                cached = _PANE_INFO_CACHE.get(cache_key)
                if cached is not None:
                    _PANE_INFO_CACHE.move_to_end(cache_key)
                    return dict(cached), False
        if observation is not None:
            endpoint = observation.endpoint
        elif runner is subprocess.run:
            try:
                endpoint = _observation_module().endpoint_name()
            except Exception:
                endpoint = "default"
        else:
            endpoint = "default"
        argv = ["herdr"]
        if endpoint != "default":
            argv.extend(("--session", endpoint))
        argv.extend(("pane", "process-info", "--pane", str(pane_id)))
        proc = runner(argv,
                      stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=_TIMEOUT_S)
        if getattr(proc, "returncode", 1) != 0:
            raise RuntimeError("process-info exit %s" % proc.returncode)
        info = (json.loads(proc.stdout or "").get("result") or {}).get("process_info")
        if not isinstance(info, dict):
            raise ValueError("process-info missing")
        if cache_key is not None:
            with _OBSERVATION_LOCK:
                _PANE_INFO_CACHE[cache_key] = dict(info)
                _PANE_INFO_CACHE.move_to_end(cache_key)
                while len(_PANE_INFO_CACHE) > _PANE_INFO_CACHE_LIMIT:
                    _PANE_INFO_CACHE.popitem(last=False)
        return info, True

    # One shared deadline replaces N serial pane deadlines. Daemon reads never
    # hold the TUI open; subprocess.run still owns each child's timeout/cleanup.
    reads = [(pane, background_read(lambda pane=pane: read(pane))) for pane in selected]
    if reads:
        wait([future for _, future in reads], timeout=_TIMEOUT_S)
    for pane, future in reads:
        pane_id = pane.get("pane_id")
        try:
            if not future.done():
                raise TimeoutError("process-info deadline")
            info, fresh = future.result()
            pane_infos[str(pane_id)] = dict(info)
            if info.get("shell_pid"):
                shell_pid = int(info["shell_pid"])
                shells.add(shell_pid)
                if fresh:
                    fresh_shells.add(shell_pid)
            for proc_rec in info.get("foreground_processes") or []:
                if isinstance(proc_rec, dict) and proc_rec.get("pid"):
                    pid = int(proc_rec["pid"])
                    fg.add(pid)
                    if fresh:
                        fresh_fg.add(pid)
                    if bindings is not None and proc_rec.get("name") == pane.get("agent"):
                        bindings.setdefault(pid, set()).add(str(pane_id))
                    agent_session = pane.get("agent_session") or {}
                    if (pane.get("agent") == "codex"
                            and isinstance(agent_session, dict)
                            and agent_session.get("agent") == "codex"
                            and isinstance(agent_session.get("value"), str)
                            and proc_rec.get("name") == "codex"):
                        identities.setdefault(pid, set()).add(agent_session["value"])
        except Exception as exc:
            errors.append("%s: %s: %s" % (pane_id, type(exc).__name__, str(exc)[:120]))
    observation_complete = observation is None or getattr(observation, "complete", True) is True
    return PaneEvidence((shells, fg, {pid: next(iter(sids)) for pid, sids in identities.items()
                                    if len(sids) == 1}),
                        complete=panes is not None and not errors and observation_complete,
                        errors=errors, fresh_shells=fresh_shells,
                        fresh_foreground=fresh_fg, pane_infos=pane_infos)


def pane_pids(panes, runner=subprocess.run, bindings=None, observation=None):
    """F-100c — ``(shell_pids, foreground_pids)`` for agent panes."""
    evidence = pane_evidence(panes, runner=runner, bindings=bindings,
                             observation=observation)
    shells, fg, _identities = evidence
    return PaneEvidence((shells, fg), complete=getattr(evidence, "complete", True),
                        errors=getattr(evidence, "errors", ()),
                        fresh_shells=getattr(evidence, "fresh_shells", None),
                        fresh_foreground=getattr(evidence, "fresh_foreground", None),
                        pane_infos=getattr(evidence, "pane_infos", None))


def _codex_display_footer(lines):
    """Normalize known display chrome; the input-ownership parser stays strict."""
    from pane_ownership import _ANSI_ESCAPE_RE, _codex_current_footer
    if not isinstance(lines, (list, tuple)) or not all(isinstance(line, str) for line in lines):
        return ""
    rows = [_ANSI_ESCAPE_RE.sub("", line).replace("\r", "") for line in lines]
    while rows and not rows[-1].strip():
        rows.pop()
    # The unbound shell's existing fallback line follows the native viewport.
    if rows and re.fullmatch(r"📁 .+ · codex · CTX \?", rows[-1].strip()):
        rows.pop()
    if rows and re.fullmatch(r"(?:\^c|ctrl\+c) copy · enter copy & follow · esc clear",
                             rows[-1].strip().lower()):
        rows[-1] = "? for shortcuts"
    state, sid = _codex_current_footer(rows)
    return sid if state == "current" else ""


def _codex_display_thread(pane, pid, birth, info, *, socket_path, server=None):
    """Select display identity from the native footer and its existing root owner.

    This read-only projection never changes the native/peer input join. A loaded
    root's LISTEN owner and the observed foreground ancestry bind the visible
    choice even when an older wrapper has no attachment record.
    """
    try:
        import pane_ownership as ownership
        from . import codex, procscan
        executable = ownership._pane_reader(pane, None)
        record = ownership._process(pid)
        if (not executable or not socket_path or not record or str(record[5]) != str(birth)
                or not record[3] or record[2] != record[4]
                or ownership._runtime(pid) != ("codex", False)
                or ownership._registered_worker(pid)):
            return ""
        env = procscan.read_environ(pid)
        # The environment keeps the pane number the TUI started with; the foreground
        # ancestry below places it in this pane now.
        if (not env.get("HERDR_PANE_ID") or
                not ownership._same_socket_endpoint(env.get("HERDR_SOCKET_PATH", ""), socket_path, server)):
            return ""
        owner_pid = int((info or {}).get("foreground_process_group_id") or 0)
        owner = ownership._process(owner_pid)

        def connected(value):
            return bool(owner and value and value.get("pane_id") == pane
                        and value.get("foreground_process_group_id") == owner_pid
                        and any(row.get("pid") == owner_pid
                                for row in value.get("foreground_processes", ()) if isinstance(row, dict))
                        and ownership._process(owner_pid) == owner
                        and pid_in_panes(pid, set(), {owner_pid}))

        if not connected(info):
            return ""
        options = {"executable": executable, "socket_path": socket_path}
        sid = _codex_display_footer(ownership._read_pane_visible_lines(pane, **options))
        if not sid or codex.process_for_thread(sid, env) != (pid, str(birth)):
            return ""
        if _codex_display_footer(ownership._read_pane_visible_lines(pane, **options)) != sid:
            return ""
        latest = ownership._pane_process_info(pane, server=server, **options)
        return sid if connected(latest) and ownership._process(pid) == record else ""
    except (ImportError, OSError, subprocess.SubprocessError, ValueError, TypeError, AttributeError):
        return ""


def codex_pane_sessions(sessions, panes=None, runner=subprocess.run, *, force_current=False,
                        wait_timeout=0.0, observation=None):
    """Current native identities for bare or wrapped Codex TUIs in Herdr panes.

    Pane metadata and native environment are candidate hints. The shared pane
    reader proves the native PID/current root, including a wrapper's inner PTY.
    """
    from . import procscan

    targets = {
        int(s.pid): s for s in sessions
        if getattr(s, "pid", None) is not None and getattr(s, "proc_start", None)
    }
    if not targets:
        return {}
    scope = (getattr(observation, "endpoint", None), getattr(observation, "socket_path", None),
             os.environ.get("AGENT_HERDR_SESSION"), os.environ.get("HERDR_SESSION"),
             os.environ.get("HERDR_SOCKET_PATH"))
    key = (scope, tuple(sorted((pid, str(s.proc_start), os.path.realpath(s.cwd or ""))
                              for pid, s in targets.items())))
    now = time.monotonic()
    if not force_current and panes is None and runner is subprocess.run \
            and key == _CODEX_PANE_CACHE["key"] \
            and now < _CODEX_PANE_CACHE["until"]:
        found = _CODEX_PANE_CACHE["identities"]
    else:
        if panes is None:
            observed_panes = getattr(observation, "panes", None)
            if observed_panes is not None:
                panes = [dict(pane) for pane in observed_panes]
            elif runner is subprocess.run:
                listed = list_panes(wait_timeout=wait_timeout, with_observation=True)
                if isinstance(listed, tuple) and len(listed) == 2:
                    panes, pane_observation = listed
                    if observation is None:
                        observation = pane_observation
                else:  # a direct test or adapter wrapper may still provide the legacy list
                    panes = listed
            else:
                panes = list_panes(runner=runner, wait_timeout=wait_timeout)
        cwds = {os.path.realpath(s.cwd or "") for s in targets.values()}
        # Native environment names a candidate only. The shared current-thread
        # reader proves its inner PID through the wrapper's birth-bound join.
        pane_hints = {pid: str(procscan.read_environ(pid).get("HERDR_PANE_ID") or "").strip()
                      for pid in targets}
        hinted_panes = set(pane_hints.values()) - {""}
        selected = [p for p in panes or []
                    if p.get("agent") == "codex"
                    and (os.path.realpath(p.get("cwd") or "") in cwds
                         or p.get("pane_id") in hinted_panes)]
        pane_bindings = {}
        evidence = pane_evidence(selected, runner=runner, bindings=pane_bindings,
                                 observation=observation)
        pane_infos = dict(getattr(evidence, "pane_infos", {}))
        # A moved window keeps its first number in the environment, so no window above
        # may hold it: look at the other Codex windows before giving it up.
        others = [p for p in panes or [] if p.get("agent") == "codex" and p not in selected]
        if others and any(hint and not pane_bindings.get(pid) and not _panes_holding(pid, pane_infos)
                          for pid, hint in pane_hints.items()):
            pane_infos.update(getattr(pane_evidence(
                others, runner=runner, bindings=pane_bindings, observation=observation),
                "pane_infos", {}))
        utilities = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "utilities"))
        if utilities not in sys.path:
            sys.path.insert(0, utilities)
        try:
            from pane_ownership import current_codex_thread
            found = {}
            for pid, session in targets.items():
                if procscan.read_proc_start(pid) != session.proc_start:
                    continue
                bound_panes = pane_bindings.get(pid, set())
                hinted = not bound_panes
                if hinted:
                    hint = pane_hints.get(pid)
                    # An inner native PID is not an outer foreground PID. The pane whose
                    # foreground it descends from is where it sits now; the start number
                    # is only the fallback. Either is a candidate for the same proof;
                    # never synthesize foreground membership or a native SID.
                    bound_panes = (_panes_holding(pid, pane_infos)
                                   or ({hint} if hint in pane_infos else set()))
                if len(bound_panes) != 1:
                    continue
                pane_id = next(iter(bound_panes))
                pane_info = pane_infos.get(str(pane_id))
                options = {"process_info": pane_info}
                endpoint = getattr(observation, "endpoint", None)
                socket_path = getattr(observation, "socket_path", None)
                if not socket_path and hinted and runner is subprocess.run:
                    # A CLI default census has no inherited socket. Reuse the
                    # existing server-reported endpoint resolver, not a guessed
                    # path or the native process's unverified environment.
                    from session_tidy import _herdr_endpoint_socket
                    endpoint = endpoint or _observation_module().endpoint_name()
                    socket_path = _herdr_endpoint_socket("" if endpoint == "default" else endpoint)
                    if not socket_path:
                        continue
                if socket_path:
                    options["socket_path"] = socket_path
                    if endpoint and endpoint != "default":
                        options["server"] = endpoint
                sid = current_codex_thread(str(pane_id), pid, **options)
                if not sid:
                    sid = _codex_display_thread(str(pane_id), pid, session.proc_start, pane_info,
                                                socket_path=socket_path,
                                                server=options.get("server"))
                if sid:
                    found[pid] = sid
        except Exception:
            found = {}
        if runner is subprocess.run:
            _CODEX_PANE_CACHE.update(key=key, until=now + _CODEX_PANE_TTL_S,
                                     identities=found)
    return {pid: sid for pid, sid in found.items()
            if pid in targets and procscan.read_proc_start(pid) == targets[pid].proc_start}


def _ppid_of(pid):
    from . import procscan
    return procscan._ppid_of(pid)


def pid_in_panes(pid, shells, fg, max_depth=6, ppid_of=None):
    """True when ``pid`` is a pane's foreground process or descends from a pane shell."""
    if ppid_of is None:
        ppid_of = _ppid_of          # resolved at call time so tests can patch the module
    try:
        cur = int(pid)
    except (TypeError, ValueError):
        return False
    if cur in fg:
        return True
    for _ in range(max_depth):
        cur = ppid_of(cur)
        if not cur or cur <= 1:
            return False
        if cur in shells or cur in fg:
            return True
    return False


_CORNER_TTL_S = 30.0
_CORNER_LIMIT = 64
_CORNER_LOCK = threading.Lock()
_CORNERS = OrderedDict()   # (endpoint, tab id) -> {"at", "value", "future"}


def _terminal_surface():
    _observation_module()  # puts utilities/ on the path
    import terminal_surface
    return terminal_surface


def location(pane):
    """``wB:tZ·pA6`` — a Herdr pane row's tab and pane, or None (display only)."""
    if not isinstance(pane, dict):
        return None
    pane_id, tab_id, workspace = pane.get("pane_id"), pane.get("tab_id"), pane.get("workspace_id")
    if not all(isinstance(value, str) and value for value in (pane_id, tab_id, workspace)):
        return None
    prefix = workspace + ":"
    if not (pane_id.startswith(prefix) and tab_id.startswith(prefix)):
        return None
    return "%s·%s" % (tab_id, pane_id[len(prefix):])


def _read_corner(endpoint, pane, marks):
    surface = _terminal_surface()

    def bounded(argv):
        return subprocess.run(argv, capture_output=True, text=True, timeout=1.0,
                              stdin=subprocess.DEVNULL, check=False)
    herdr = surface.HerdrSurface(runner=bounded, session=None if endpoint == "default" else endpoint)
    layout = herdr.layout(pane)
    return surface.supervisor_corner(layout, marks) if layout else None


def tab_corner(endpoint, tab, pane, marks, *, reader=None):
    """The last ``(supervisor pane, top_left)`` read for ``tab``; never waits.

    One ``pane layout`` read per tab at most every 30 s runs in the background; the
    tick that starts it shows the previous answer (None at first).
    """
    key, now = (endpoint, tab), time.monotonic()
    with _CORNER_LOCK:
        entry = _CORNERS.get(key)
        if entry is not None and entry["future"] is not None and entry["future"].done():
            try:
                entry["value"] = entry["future"].result()
            except Exception:
                entry["value"] = None
            entry["future"], entry["at"] = None, now
        if entry is None or (entry["future"] is None and now - entry["at"] >= _CORNER_TTL_S):
            if entry is None:
                entry = _CORNERS[key] = {"at": now, "value": None, "future": None}
                while len(_CORNERS) > _CORNER_LIMIT:
                    _CORNERS.popitem(last=False)
            read = reader or _read_corner
            entry["future"] = background_read(lambda: read(endpoint, pane, dict(marks)))
            entry["at"] = now
        return entry["value"]


def _mark_corners(sessions, rows, pane_of):
    """Set ``pane_corner`` on the ``⚑`` pane of every tab Fleet shows a session in."""
    endpoint = _observation_module().endpoint_name()
    tabs = {}
    for row in rows.values():
        tabs.setdefault(row.get("tab_id"), []).append(row)
    surface = _terminal_surface()
    by_pane = {pane: s for s, pane in pane_of}
    for tab, members in tabs.items():
        if not isinstance(tab, str) or not any(row.get("pane_id") in by_pane for row in members):
            continue
        marks = {row["pane_id"]: (row.get("display_agent"), row.get("title")) for row in members}
        if not any(surface._SUPERVISOR.match(str(text or "")) for headers in marks.values()
                   for text in headers):
            continue
        found = tab_corner(endpoint, tab, members[0]["pane_id"], marks)
        if found and found[0] in by_pane:
            by_pane[found[0]].pane_corner = bool(found[1])


def attached_index(agents):
    """``{(harness, session_id): agent}`` over the listed agents."""
    out = {}
    for agent in agents or []:
        if not isinstance(agent, dict):
            continue
        sess = agent.get("agent_session")
        if not isinstance(sess, dict):
            continue
        harness = str(sess.get("agent") or agent.get("agent") or "").lower()
        value = sess.get("value")
        if harness and isinstance(value, str) and value:
            out[(harness, value)] = agent
    return out


def _eligible(session):
    if getattr(session, "is_child", False) or getattr(session, "app_server", False):
        return False
    if getattr(session, "mem_worker", False):
        return False
    return True


def _clear_gpu_session_aliases(harness, sid, pane, cwd=None):
    """Confirmed display predecessors from the shared same-repository reader."""
    if harness not in {"claude", "codex", "opencode"} or not sid or not pane or not cwd:
        return []
    try:
        import sys
        from pathlib import Path
        utilities = str(Path(__file__).resolve().parents[3] / "utilities")
        if utilities not in sys.path:
            sys.path.insert(0, utilities)
        import session_tidy
        with session_tidy.seat_ledger_readonly_scope():     # (it only looks at the rows)
            return session_tidy.confirmed_pane_predecessors(harness, sid, pane, cwd)
    except (OSError, ValueError, TypeError, AttributeError, ImportError):
        return []


def pane_session_metadata(harness, pane, cwd):
    """Existing native seat metadata when the pane omits its session ID.

    Read-only display context, not a process identity or a new probe. A foreign
    repository record cannot identify the pane's current displayed project.
    """
    if not pane or harness not in {"claude", "codex", "opencode"}:
        return None
    try:
        import sys
        from pathlib import Path
        utilities = str(Path(__file__).resolve().parents[3] / "utilities")
        if utilities not in sys.path:
            sys.path.insert(0, utilities)
        import session_tidy
        from ..gitinfo import resolve_gitdir
        seat = session_tidy.Seat("pane", session_tidy._digest("pane", pane), pane, harness)
        row = session_tidy.latest_session(seat, harness)
        repository = resolve_gitdir(cwd)[1]
        if row and repository and resolve_gitdir(row.get("cwd"))[1] == repository:
            return row
    except Exception:
        pass
    return None


def pane_session_aliases(harness, sid, pane, cwd):
    """Reuse the common seat-history display join, without another pane probe."""
    try:
        import sys
        from pathlib import Path
        utilities = str(Path(__file__).resolve().parents[3] / "utilities")
        if utilities not in sys.path:
            sys.path.insert(0, utilities)
        import session_tidy
        with session_tidy.seat_ledger_readonly_scope():     # (it only looks at the rows)
            return session_tidy.pane_session_aliases(harness, sid, pane, cwd)
    except Exception:
        return []


def _lineage_attachment(sessions, lineage):
    """Reuse launcher evidence when the pane surface cannot be observed."""
    if lineage is None:
        from . import procscan
        lineage = procscan.provenance
    for s in sessions:
        if not _eligible(s):
            continue
        try:
            s.herdr_attached = True if lineage(s.pid) == "herdr" else None
        except Exception:
            s.herdr_attached = None


def _join_pane_aliases(s, pane, sessions):
    """The ids this pane's current session had before a clear or compact (display joins).

    A steward relation, a peer record or a GPU claim may still name the earlier id. The
    process must be the same one the pane was matched on, and an id that is still some
    live row's own identity is never an alias.
    """
    harness = str(getattr(s, "harness", "") or "").lower()
    sid = getattr(s, "session_id", None)
    session_cwd = getattr(s, "cwd", None)
    aliases = _clear_gpu_session_aliases(harness, sid, pane, session_cwd)
    pane_aliases = pane_session_aliases(harness, sid, pane, session_cwd)
    if aliases or pane_aliases:
        from . import procscan
        if getattr(s, "proc_start", None) and procscan.read_proc_start(s.pid) == s.proc_start:
            live = {(other.harness, other.session_id) for other in sessions}
            s._gpu_session_aliases = [old for old in aliases if (harness, old) not in live]
            s.session_aliases = list(dict.fromkeys(
                list(getattr(s, "session_aliases", None) or [])
                + [other for other in pane_aliases if (harness, other) not in live]))


def join_deferred_pane_aliases(sessions):
    """Finish ``enrich``'s pane alias join for rows whose id was resolved after it."""
    for s in sessions:
        pane = getattr(s, "_herdr_alias_pane", None)
        if pane and getattr(s, "session_id", None):
            _join_pane_aliases(s, pane, sessions)
        s._herdr_alias_pane = None


def _inner_process_panes(session, pids):
    """Display placement from this endpoint's existing foreground observation.

    This does not add a native session claim to ``pane_process_claims``. A
    wrapper's inner PTY can be placed before its optional SID metadata exists.
    """
    from . import procscan
    birth = getattr(session, "proc_start", None)
    if (not birth or not getattr(pids, "complete", False)
            or procscan.read_proc_start(session.pid) != birth):
        return set()
    matches = _panes_holding(session.pid, getattr(pids, "pane_infos", {}))
    return matches if procscan.read_proc_start(session.pid) == birth else set()


def _panes_holding(pid, pane_infos):
    """The panes whose current foreground ``pid`` is or descends from."""
    return {pane for pane, info in pane_infos.items()
            if pid_in_panes(pid, set(), {
                row["pid"] for row in info.get("foreground_processes") or ()
                if isinstance(row, dict) and type(row.get("pid")) is int})}


def enrich(sessions, agents=None, lineage=None, panes=None, pids=None, pane_bindings=None,
           wait_timeout=0.0):
    """Set ``herdr_attached`` on every eligible depth-0 session. ``agents`` = a
    pre-fetched ``list_agents()`` result (``None`` → probe once here); ``panes``/``pids``
    = pre-fetched pane list / ``pane_pids()`` result (``None`` → probe once here);
    ``lineage`` = ``pid -> provenance`` callable used only when herdr is absent."""
    for session in sessions:
        if getattr(session, "multiplexer", None) == "herdr":
            session.pane_location = session.multiplexer = session.pane_corner = None
    for session in sessions:
        session._gpu_session_aliases = []
        session._herdr_name = None
        session._pane_session_claim = None
        session._herdr_alias_pane = None
    observation = None
    if agents is None and panes is None:
        # A process's first view needs two subscribe + snapshot round trips (measured: about twice
        # the snapshot latency), so the usual short wait misses it. The first pass that waits at
        # all may wait as long as ``list_agents`` does, once; later passes keep their own wait.
        if wait_timeout > 0 and _spend_first_observation_wait():
            wait_timeout = max(wait_timeout, _OBSERVATION_WAIT_MAX_S)
        observation = observation_view(wait_timeout=wait_timeout)
        if observation is not None:
            agents = [dict(agent) for agent in observation.agents]
            panes = [dict(pane) for pane in observation.panes]
        elif _observation_module().socket_path_for_endpoint():
            agents = None
            panes = None
        else:
            agents = list_agents()
    elif agents is None:
        agents = list_agents()
    if agents is None:
        _lineage_attachment(sessions, lineage)
        # Agent-list failure does not erase a supplied foreground observation.
        # For a known herdr process, an absent pane observation cannot confirm
        # its older native registry identity either. Do not issue another probe.
        claims = _session_claims(sessions, panes, pane_bindings or {}, complete=False)
        for s in sessions:
            s._pane_session_claim = claims.get(s.pid)
        silent = ("no herdr view: no read has finished yet" if _observation_module().socket_path_for_endpoint()
                  else "herdr agent list failed or herdr is absent")
        return {"complete": False, "last_error": _observation_error() or "herdr 조회 불가",
                "cause": _observation_cause() or silent}
    index = attached_index(agents)
    bindings = {} if pane_bindings is None else pane_bindings
    if pids is None:
        if panes is None:
            listed = list_panes(with_observation=True)
            if isinstance(listed, tuple) and len(listed) == 2:
                panes, pane_observation = listed
                if observation is None:
                    observation = pane_observation
            else:
                panes = listed
        pids = pane_pids(panes, bindings=bindings, observation=observation) if panes is not None else None
    if panes is None:
        _lineage_attachment(sessions, lineage)
    shells, fg = pids if pids else (set(), set())
    probe_ok = pids is not None and getattr(pids, "complete", True)
    fresh_shells = getattr(pids, "fresh_shells", shells if probe_ok else set())
    fresh_fg = getattr(pids, "fresh_foreground", fg if probe_ok else set())
    positive_shells, positive_fg = (shells, fg) if probe_ok else (fresh_shells, fresh_fg)
    claims = _session_claims(sessions, panes, bindings,
                             complete=pids is not None and getattr(pids, "complete", True))
    for session in sessions:
        session._pane_session_claim = claims.get(session.pid)
    # A native resume can run inside the still-live foreground runtime. Keep
    # one pane row instead of letting that detached companion make the same
    # display alias ambiguous. Independent live processes remain separate.
    from . import procscan
    companions = set()
    for owner in sessions:
        owner_panes = bindings.get(owner.pid, set())
        if not _eligible(owner) or len(owner_panes) != 1 or not owner.proc_start:
            continue
        pane = next(iter(owner_panes))
        aliases = pane_session_aliases(owner.harness, owner.session_id, pane, owner.cwd)
        for other in sessions:
            agent = index.get((other.harness, other.session_id), {})
            if (other is owner or not _eligible(other) or other.harness != owner.harness
                    or not other.detached or other.session_id not in aliases
                    or agent.get("pane_id") != pane or not other.proc_start
                    or procscan.read_proc_start(owner.pid) != owner.proc_start
                    or procscan.read_proc_start(other.pid) != other.proc_start
                    or not pid_in_panes(other.pid, set(), {owner.pid})):
                continue
            companions.add(id(other))
            owner.session_aliases = list(dict.fromkeys(
                list(getattr(owner, "session_aliases", None) or []) + [other.session_id]))
            for field in ("liveness", "mtime", "title", "summary", "summary_ts", "model", "effort",
                          "ctx_pct", "context", "context_window_tokens", "exec_tool", "work_projection"):
                value = getattr(other, field, None)
                if value is not None:
                    setattr(owner, field, value)
            if (owner.session_id == other.session_id
                    and getattr(owner, "attempt_id", None) == getattr(other, "attempt_id", None)):
                from . import shell_jobs
                owner.shell_jobs = shell_jobs.merge_jobs(
                    getattr(owner, "shell_jobs", None), getattr(other, "shell_jobs", None))
                owner.shell_job_observation = (getattr(owner, "shell_job_observation", None)
                                               or getattr(other, "shell_job_observation", None))
    if companions:
        sessions[:] = [s for s in sessions if id(s) not in companions]
    pane_rows = {row["pane_id"]: row for row in panes or ()
                 if isinstance(row, dict) and isinstance(row.get("pane_id"), str)}
    pane_of = []
    for s in sessions:
        if not _eligible(s):
            continue
        sid = getattr(s, "session_id", None)
        harness = str(getattr(s, "harness", "") or "").lower()
        observation_complete = observation is None or getattr(observation, "complete", True) is True
        if observation_complete and sid and (harness, sid) in index:
            s.herdr_attached = True
        elif pids is not None and pid_in_panes(
                getattr(s, "pid", None), positive_shells, positive_fg):
            s.herdr_attached = True
        elif probe_ok:
            # herdr answered on both surfaces (or on the id surface for a verified-id
            # harness) and nothing matched → a plain terminal, not a guess.
            s.herdr_attached = False
        else:
            s.herdr_attached = None
        # Herdr can lag a native resume/clear. Its exact foreground PID (or an
        # existing session match) identifies the pane; seat history joins its IDs.
        matching_panes = bindings.get(s.pid, set())
        if not matching_panes:
            matching_panes = _inner_process_panes(s, pids)
        if not matching_panes and sid and (harness, sid) in index:
            pane = index[(harness, sid)].get("pane_id")
            matching_panes = {pane} if pane else set()
        if len(matching_panes) == 1:
            pane = next(iter(matching_panes))
            where = location(pane_rows.get(pane))
            if where and s.herdr_attached is True:
                s.pane_location, s.multiplexer = where, "herdr"
                pane_of.append((s, pane))
            names = {agent.get("name") for agent in agents
                     if isinstance(agent, dict) and agent.get("pane_id") == pane
                     and agent.get("agent") == harness
                     and agent.get("name")}
            if len(names) == 1:
                s._herdr_name = names.pop()
            if sid:
                _join_pane_aliases(s, pane, sessions)
            else:
                # A Claude row gets its id from the native enricher, which needs the
                # pane claim made here and so runs after this pass: keep the pane and
                # let ``join_deferred_pane_aliases`` finish the join once the id is known.
                s._herdr_alias_pane = pane
    errors = list(getattr(pids, "errors", ()))
    last_error = "; ".join(errors) if errors else None
    cause = last_error
    if errors:
        asked = sum(1 for pane in panes or () if isinstance(pane, dict) and pane.get("agent"))
        cause = "pane process-info failed for %d/%d panes; first %s" % (len(errors), asked, errors[0])
    if not probe_ok and not last_error:
        pending = _observation_error()
        last_error = pending or "pane 조회 불가"
        cause = _observation_cause() or (
            "pane list unavailable" if panes is None
            else "herdr view marked incomplete with no read pending or failed"
            if observation is not None and getattr(observation, "complete", True) is not True
            else "pane process evidence incomplete")
    if pane_of:
        try:
            _mark_corners(sessions, pane_rows, pane_of)
        except Exception:
            pass  # The corner hint is optional display; it never changes attachment.
    return {"complete": probe_ok, "last_error": last_error, "cause": cause}
