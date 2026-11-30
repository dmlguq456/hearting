"""Peer address resolution from Hearting's own records — no terminal multiplexer query.

A peer address names one native session. It resolves to ``(harness, session_id)``
from what Hearting already holds, never from a Herdr or tmux answer:

- ``harness:session_id`` is itself;
- ``[xx]`` / ``xx`` is the confirmed Fleet number (``fleet.session_tags``);
- a name is the session's registry name (Claude's session registry, the
  Hearting ``session_registry`` for Codex/OpenCode) or the name a successful
  ``peer-steward start`` gave the live native process (``session_registry.live_starts``:
  its window, pid and kernel start), unique among live windows. A started window
  whose session id is not there yet is ``target-name-pending``, never a number;
- a number or a name that finds the viewer of a conversation sent to the background reaches
  the background session holding it (``_follow_parked``; both Claude facts must agree);
- a window address (``wB:pB3``, tmux ``%N@socket``) is the pane value a live
  native session process received when its window started it
  (``HERDR_PANE_ID``/``TMUX_PANE`` in its own environment), on the same terminal
  server as the caller: the same server name and the same Herdr socket, where a
  missing socket value means the server's socket under that environment's own
  Herdr configuration. Another server's window with the same number never matches.
  A session a native service process hosts (Claude's background daemon) carries the
  value that service inherited, not one a window gave it, so it never matches.

What cannot be resolved is refused with a named reason; nothing is guessed.
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

HARNESSES = ("claude", "codex", "opencode")
_SID = re.compile(r"^[A-Za-z0-9._-]{1,256}$")
_TAG = re.compile(r"^\[([0-9a-fA-F]{2})\]$")
_BARE_TAG = re.compile(r"^[0-9a-fA-F]{2}$")
_TMUX_PANE = re.compile(r"^(%[0-9]+)(?:@(/[^\s@]+))?$")
_TOOLS = Path(__file__).resolve().parents[1] / "tools"


def _tools_path():
    if str(_TOOLS) not in sys.path:
        sys.path.insert(0, str(_TOOLS))


def _environ(pid):
    try:
        raw = Path(f"/proc/{int(pid)}/environ").read_bytes()
    except (OSError, ValueError, TypeError):
        return None
    env = {}
    for item in raw.split(b"\0"):
        key, sep, value = item.partition(b"=")
        if sep:
            env[key.decode("utf-8", "replace")] = value.decode("utf-8", "replace")
    return env


def _real(path):
    try:
        return os.path.realpath(path) if path else ""
    except (OSError, TypeError, ValueError):
        return str(path or "")


def _server_name(env):
    return (env.get("AGENT_HERDR_SESSION") or env.get("HERDR_SESSION") or "default").strip() or "default"


def _herdr_config_dir(env):
    config = str(env.get("HERDR_CONFIG_PATH") or "").strip()
    if config:
        return os.path.dirname(config)
    base = str(env.get("XDG_CONFIG_HOME") or "").strip()
    if not base:
        home = str(env.get("HOME") or "").strip() or os.path.expanduser("~")
        base = os.path.join(home, ".config")
    return os.path.join(base, "herdr")


def herdr_namespace(env, server=None):
    """The one Herdr API socket a server name means in ``env``.

    An inherited ``HERDR_SOCKET_PATH`` counts only for the server that owns it.
    Otherwise it is where that server listens under this environment's Herdr
    configuration folder (``herdr.sock`` for default, ``sessions/<name>/herdr.sock``
    for a named server). A missing socket value therefore never stands for any
    server: it is this environment's own one."""
    name = (server or _server_name(env)).strip() or "default"
    socket = str(env.get("HERDR_SOCKET_PATH") or "").strip()
    if socket and _server_name(env) == name:
        return _real(socket)
    base = _herdr_config_dir(env)
    return _real(os.path.join(base, "herdr.sock") if name == "default"
                 else os.path.join(base, "sessions", name, "herdr.sock"))


def caller_endpoint(environ=None, *, server=None, namespace=None):
    """The terminal server an address is read on: Herdr server name + namespace, tmux socket.

    ``server`` is the recorded server of a retained message (its duty's identity) and
    ``namespace`` the Herdr socket recorded with it; without a record the caller's own
    environment names the namespace (``herdr_namespace``)."""
    env = os.environ if environ is None else environ
    name = (server or _server_name(env)).strip() or "default"
    socket = _real(namespace) if namespace else herdr_namespace(env, name)
    return {"server": name, "socket": socket,
            "tmux": _real(str(env.get("TMUX") or "").split(",", 1)[0].strip())}


def _same_herdr_server(env, endpoint):
    """Same server name and the same namespace; an unknown socket is never another's."""
    if _server_name(env) != endpoint["server"]:
        return False
    return bool(endpoint["socket"]) and herdr_namespace(env, endpoint["server"]) == endpoint["socket"]


def _tmux_default_socket():
    base = os.environ.get("TMUX_TMPDIR") or "/tmp"
    return _real(os.path.join(base, f"tmux-{os.getuid()}", "default"))


def _shell_rows():
    try:
        import session_shell
        return session_shell.bindings()
    except Exception:
        return []


def native_sessions():
    """Live user-facing native TUIs of this uid: ``{harness, sid, pid, env}``.

    The session id comes from the session's shell attachment when one owns the
    process, else from the exact native record (``pane_ownership._native_session``).
    A registered worker or a service process is never a peer seat.
    """
    from pane_ownership import _native_session, _native_user_tui, _registered_worker, _runtime
    found, seen = [], set()
    # A shell attachment is itself birth-bound proof of its native session process.
    for binding in _shell_rows():
        pid = binding.get("native_pid")
        env = _environ(pid)
        if env is None or _registered_worker(pid):
            continue
        sid = binding["sid"] if binding.get("sid") not in (None, "", "-") else ""
        found.append({"harness": binding["harness"], "sid": sid, "pid": pid, "env": env,
                      "binding": binding})
        seen.add(pid)
    uid = os.getuid()
    try:
        entries = os.listdir("/proc")
    except OSError:
        return found
    for entry in entries:
        if not entry.isdigit() or int(entry) in seen:
            continue
        pid = int(entry)
        try:
            if os.stat(f"/proc/{pid}").st_uid != uid:
                continue
        except OSError:
            continue
        harness, service = _runtime(pid)
        if harness not in HARNESSES or service or not _native_user_tui(pid, harness):
            continue
        try:
            sid = _native_session(pid, harness) or ""
        except Exception:
            sid = ""
        env = _environ(pid)
        if env is None:
            continue
        found.append({"harness": harness, "sid": sid, "pid": pid, "env": env, "binding": None})
    return found


def _registry_name(harness, sid):
    try:
        from peer_steward_base import _from_name
        name = _from_name(harness, sid)
    except Exception:
        return None
    return name if isinstance(name, str) and name and name != "-" else None


def presence(harness, sid, *, sessions=None):
    """``present`` / ``absent`` / ``unknown`` for one native session, from Hearting records.

    ``sessions`` is one already-read ``native_sessions()`` table (a courier pass reads it
    once for every row)."""
    if harness not in HARNESSES or not isinstance(sid, str) or not _SID.fullmatch(sid):
        return "unknown"
    try:
        import session_shell
        binding, reason = session_shell.exact_binding(harness, sid)
        if binding is not None:
            return "present"
        if reason == "attachment-ambiguous":
            return "unknown"
        if sessions is None:
            sessions = native_sessions()
        if any(row["harness"] == harness and row["sid"] == sid for row in sessions):
            return "present"
        if harness == "codex":
            _tools_path()
            from fleet.collectors import codex
            if codex.process_for_thread(sid):
                return "present"
    except Exception:
        return "unknown"
    # Not observed live. Callers that act on absence (expiry) still prove the
    # recorded process's death themselves; absence here only withholds delivery.
    return "absent"


def _identity(harness, sid, **extra):
    return {"harness": harness, "session_id": sid, **extra}


def _follow_parked(identity):
    """A number or a name that finds a window's viewer of a conversation sent to the background
    reaches the background session that now holds it (``session_registry.parked_successor``:
    both Claude facts agree, read live; any doubt keeps the exact session found).

    Only a number or a name follows: ``harness:session_id`` is exact and a window address
    names the window, so neither is moved here."""
    if not identity or identity.get("harness") != "claude":
        return identity
    try:
        _tools_path()
        from fleet import session_registry
        found = session_registry.parked_successor("claude", identity.get("session_id"))
    except Exception:
        return identity
    return _identity("claude", found["session_id"]) if found else identity


def _resolve_tag(tag):
    _tools_path()
    try:
        from fleet import session_tags
        rows = session_tags._read(session_tags._path())
    except FileNotFoundError:
        return None, "fleet-tag-not-found"
    except (OSError, ValueError, TypeError):
        return None, "fleet-tag-unavailable"
    tag = tag.lower()
    # A number a live session moved off to follow its name is still that session's address.
    keys = [key for key, row in rows.items() if tag in session_tags._held(row)
            or row["tag"] == tag and session_tags.assigned_tag(*key) == tag]
    if len(keys) != 1:
        return None, "fleet-tag-ambiguous" if keys else "fleet-tag-not-found"
    return _follow_parked(_identity(*keys[0])), None


def _service_hosted(pid):
    """A native service process (Claude's background daemon) started this session.

    Its window value is the one that service inherited from whichever window first
    started it, so it is not the value a window gave this session."""
    from pane_ownership import _process, _runtime
    record = _process(pid)
    for _ in range(32):
        if not record or record[1] <= 1:
            return False
        harness, service = _runtime(record[1])
        if harness and service:
            return True
        record = _process(record[1])
    return False


def pane_rows(target, endpoint, sessions):
    """The live native rows a window address names on ``endpoint`` (service-hosted excluded)."""
    tmux = _TMUX_PANE.fullmatch(target)
    matches = []
    for row in sessions:
        env = row["env"]
        if tmux:
            socket = _real(str(env.get("TMUX") or "").split(",", 1)[0].strip())
            wanted = _real(tmux.group(2)) if tmux.group(2) else (endpoint["tmux"] or _tmux_default_socket())
            if env.get("TMUX_PANE") == tmux.group(1) and socket and socket == wanted:
                matches.append(row)
        elif env.get("HERDR_PANE_ID") == target and _same_herdr_server(env, endpoint):
            matches.append(row)
    # A shell attachment is its window's own session; only a census row can be service-hosted.
    return [row for row in matches if row.get("binding") is not None or not _service_hosted(row["pid"])]


def _resolve_pane(target, endpoint):
    try:
        sessions = native_sessions()
    except Exception:
        return None, "target-observation-unavailable"
    matches = pane_rows(target, endpoint, sessions)
    seats = {(row["harness"], row["sid"]) for row in matches}
    if len(seats) > 1:
        return None, "target-pane-ambiguous"
    if not seats:
        return None, "target-pane-unresolved"
    harness, sid = next(iter(seats))
    if not sid:
        return None, "target-session-unresolved"
    return _identity(harness, sid, pane=target), None


def _start_registry():
    _tools_path()
    from fleet import session_registry
    return session_registry


def _start_row(record, sessions):
    """The live census rows of the process a start record names (same pid, harness, window)."""
    rows = []
    for row in sessions:
        if row.get("pid") != record["pid"] or row.get("harness") != record["harness"]:
            continue
        env = row.get("env") or {}
        tmux = _TMUX_PANE.fullmatch(record["pane"])
        if tmux:
            if env.get("TMUX_PANE") != tmux.group(1):
                continue
        elif env.get("HERDR_PANE_ID") != record["pane"]:
            continue
        rows.append(row)
    return rows


def _resolve_start(basis, sessions):
    """``(identity, reason)`` for the one window generation a message already fixed."""
    registry = _start_registry()
    alive = registry.start_alive(basis)
    if alive == "ended":
        return None, "target-start-ended"
    if alive != "alive":
        return None, "target-observation-unavailable"
    sids = {row["sid"] for row in _start_row(basis, sessions) if row.get("sid")}
    if len(sids) > 1:
        return None, "target-name-ambiguous"
    if not sids:
        return None, "target-name-pending"
    return _identity(basis["harness"], next(iter(sids)), start=dict(basis)), None


def _resolve_name(target, *, start_basis=None, starts=True, detail=None):
    """A name: registry names and live start names, one lookup for first send and retry.

    ``start_basis`` is the window generation a retained message fixed when it was first
    sent: only that process answers for it. ``starts=False`` keeps a message that never
    had one (sent before its window was started, or before start names were kept) on
    registry names only, so a later start never binds it retroactively. ``detail``
    receives ``{"start": basis}`` when a started window answers (or is getting its id)."""
    try:
        sessions = native_sessions()
    except Exception:
        return None, "target-observation-unavailable"
    if start_basis is not None:
        try:
            found, reason = _resolve_start(start_basis, sessions)
        except Exception:
            return None, "target-observation-unavailable"
        if detail is not None:
            detail["start"] = dict(start_basis)
        return found, reason
    seats = set()
    for row in sessions:
        if row["sid"] and _registry_name(row["harness"], row["sid"]) == target:
            seats.add((row["harness"], row["sid"]))
    started, pending = {}, []
    if starts:
        try:
            registry = _start_registry()
            records = registry.live_starts(target)
        except Exception:
            records = None
        if records is None:
            if not seats:
                return None, "target-observation-unavailable"
            records = []
        for record in records:
            basis = registry.start_basis(record)
            sids = {row["sid"] for row in _start_row(record, sessions) if row.get("sid")}
            if len(sids) == 1:
                started[(record["harness"], next(iter(sids)))] = basis
            else:
                pending.append(basis)
    windows = len(seats | set(started)) + len(pending)
    if windows > 1:
        return None, "target-name-ambiguous"
    if pending:
        if detail is not None:
            detail["start"] = dict(pending[0])
        return None, "target-name-pending"
    if not seats and not started:
        return None, "target-name-not-found"
    seat = next(iter(seats | set(started)))
    if seat in started:
        if detail is not None:
            detail["start"] = dict(started[seat])
        # A start name names the window's own process: it is not followed elsewhere.
        return _identity(*seat, start=dict(started[seat]), by_start=seat not in seats), None
    return _follow_parked(_identity(*seat)), None


def is_pane_address(target):
    return isinstance(target, str) and (
        _TMUX_PANE.fullmatch(target) is not None
        or (":" in target and not any(c.isspace() for c in target)
            and target.split(":", 1)[0] not in HARNESSES))


def is_herdr_pane_address(target):
    """A Herdr window address (``w1:p1``): it names a window only in one Herdr namespace."""
    return is_pane_address(target) and _TMUX_PANE.fullmatch(target) is None


def resolve(target, *, server=None, environ=None, namespace=None, start_basis=None,
            starts=True, detail=None):
    """``(identity, reason)``: identity is ``{harness, session_id[, pane]}`` or None.

    ``namespace`` is a retained message's recorded Herdr socket (``caller_endpoint``).
    ``start_basis``/``starts``/``detail`` are the name lookup's (``_resolve_name``)."""
    if not isinstance(target, str) or not target:
        return None, "target-not-found"
    if ":" in target and target.split(":", 1)[0] in HARNESSES:
        harness, sid = target.split(":", 1)
        if not _SID.fullmatch(sid) or sid == "-":
            return None, "target-not-found"
        return _identity(harness, sid), None
    tag = _TAG.fullmatch(target)
    if tag:
        return _resolve_tag(tag.group(1))
    if is_pane_address(target):
        return _resolve_pane(target, caller_endpoint(environ, server=server, namespace=namespace))
    found, reason = _resolve_name(target, start_basis=start_basis, starts=starts, detail=detail)
    if (found is None and reason == "target-name-not-found" and start_basis is None
            and _BARE_TAG.fullmatch(target)):
        return _resolve_tag(target)
    return found, reason
