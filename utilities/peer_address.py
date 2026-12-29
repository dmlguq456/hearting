"""Peer address resolution from Hearting's own records — no terminal multiplexer query.

A peer address names one native session. It resolves to ``(harness, session_id)``
from what Hearting already holds, never from a Herdr or tmux answer:

- ``harness:session_id`` is itself;
- ``[xx]`` / ``xx`` is the confirmed Fleet number (``fleet.session_tags``);
- a name is the session's registry name (Claude's session registry, the
  Hearting ``session_registry`` for Codex/OpenCode), unique among live sessions, else
  the name the caller itself started a still-live session under (``_started_window``);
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
  A window whose one seat is OpenCode's home route (``-``: no session yet) resolves, for a
  caller that delivers a first input (``unselected=True``), to the window itself: no
  session id, the window and the seat's native birth. That first input makes the session.

What cannot be resolved is refused with a named reason; nothing is guessed.
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

import process_row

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
        raw = process_row.environ(int(pid))
    except (ValueError, TypeError):
        return None
    if raw is None:
        return None
    env = {}
    for item in raw:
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


class NativeSessions(list):
    """The live sessions read. ``unread`` names the harnesses that may have one more: a session
    missing from the table is then unknown, not absent."""

    unread = frozenset()


def _own_pids(found):
    """The pids of this uid's live processes, read now; what cannot be read is noted in ``found``."""
    listed = process_row.own_pids() if sys.platform == "darwin" else process_row.pids()
    if listed is None:
        found.unread = frozenset(HARNESSES)
        return
    uid = os.getuid()
    for pid in listed:
        try:
            if sys.platform == "darwin":
                if process_row.live(pid) is None:
                    continue
            elif os.stat(f"/proc/{pid}").st_uid != uid:
                continue
        except OSError:
            if sys.platform == "darwin":  # there and unread: it may be any harness's
                found.unread = frozenset(HARNESSES)
            continue
        yield pid


def native_sessions():
    """Live user-facing native TUIs of this uid: ``{harness, sid, pid, env}``.

    The session id comes from the session's shell attachment when one owns the
    process, else from the exact native record (``pane_ownership._native_session``).
    A registered worker or a service process is never a peer seat.
    """
    from pane_ownership import _native_session, _native_user_tui, _registered_worker, _runtime
    found, seen = NativeSessions(), set()
    # A shell attachment is itself birth-bound proof of its native session process.
    for binding in _shell_rows():
        if binding.get("sid") == "-" and binding.get("harness") != "opencode":
            # An unselected Codex or Claude seat is a native the host has not been told a session
            # of yet (a new Codex selects its thread at its first message, Claude at its start
            # hook); its own native record below still names it, as it did before the seat was
            # published. OpenCode's '-' is its home route, which has no session: it stays.
            continue
        pid = binding.get("native_pid")
        env = _environ(pid)
        if env is None or _registered_worker(pid):
            continue
        sid = binding["sid"] if binding.get("sid") not in (None, "", "-") else ""
        found.append({"harness": binding["harness"], "sid": sid, "pid": pid, "env": env,
                      "binding": binding})
        seen.add(pid)
    for pid in _own_pids(found):
        if pid in seen:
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
        if harness == "codex" and not sid and sys.platform == "darwin":
            from fleet.collectors import codex
            if codex._tcp_listener_snapshot(0) is None:
                # Its thread is told by the listener it holds, and no listener could be read.
                found.unread |= {"codex"}
        found.append({"harness": harness, "sid": sid, "pid": pid, "env": env, "binding": None})
    return found


def _not_found(sessions, reason):
    """``(None, reason)`` when every session was read; an incomplete table cannot say it is not there."""
    return None, "target-observation-unavailable" if getattr(sessions, "unread", ()) else reason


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
        if harness in getattr(sessions, "unread", ()):
            return "unknown"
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


def started_pane_address(entry, endpoint):
    """Qualify a recorded start in the same namespace used by pane resolution."""
    pane, server = entry.get("pane") or "", entry.get("server") or ""
    if not is_pane_address(pane) or not isinstance(server, str):
        return None
    if tmux := _TMUX_PANE.fullmatch(pane):
        socket = server.removeprefix("tmux:")
        socket = _tmux_default_socket() if socket == "default" else _real(socket)
        if server.startswith("tmux:") and socket and (not tmux[2] or _real(tmux[2]) == socket):
            return f"{tmux[1]}@{socket}"
    elif server == endpoint["server"] and entry.get("namespace", endpoint["socket"]) == endpoint["socket"]:
        return pane
    return None


def pane_sessions(target, endpoint, sessions=None):
    tmux = _TMUX_PANE.fullmatch(target)
    matches = []
    for row in native_sessions() if sessions is None else sessions:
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


def window_seat(target, endpoint, sessions=None):
    """The one native seat ``(harness, sid, rows)`` a window holds now, else ``(None, reason)``.

    ``sid`` is ``""`` while that session's id is not seen; ``sessions`` is one already-read
    ``native_sessions()`` table."""
    try:
        sessions = native_sessions() if sessions is None else sessions
        matches = pane_sessions(target, endpoint, sessions)
    except Exception:
        return None, "target-observation-unavailable"
    seats = {(row["harness"], row["sid"]) for row in matches}
    if not seats:
        return _not_found(sessions, "target-pane-unresolved")
    if len(seats) > 1:
        return None, "target-pane-ambiguous"
    return (*next(iter(seats)), matches), None


def unselected_seat(seat):
    """``[native_pid, native_start]`` when a ``window_seat`` answer is one OpenCode home seat, else None.

    The host publishes OpenCode's home route as ``-`` (host.cjs): a native with no session yet,
    whose first submitted input makes one. Only that shell seat is window-bound; a census row
    with no seat (no host to take a first input) and Codex or Claude ``-`` seats (skipped in
    ``native_sessions``: their native record names the session) never are."""
    if seat is None or seat[0] != "opencode" or seat[1] or len(seat[2]) != 1:
        return None
    binding = seat[2][0].get("binding") or {}
    if binding.get("sid") != "-" or binding.get("native_pid") != seat[2][0].get("pid"):
        return None
    return [binding["native_pid"], binding.get("native_start")]


def _resolve_pane(target, endpoint, *, unselected=False):
    seat, reason = window_seat(target, endpoint)
    if seat is not None and not seat[1] and unselected and (birth := unselected_seat(seat)):
        # The home round the seat is in (its host's `round`), when the host publishes one.
        home_round = (seat[2][0].get("binding") or {}).get("round")
        return _identity(seat[0], None, pane=target, seat=birth,
                         **({"round": home_round} if type(home_round) is int else {})), None
    if seat is None or not seat[1]:
        return None, reason or "target-session-unresolved"
    return _identity(seat[0], seat[1], pane=target), None


def start_name(entry):
    """The name ``start`` printed for the window of a steward entry, else None. An entry a later
    ``watch`` or ``wait`` wrote again has the session's own name and keeps this one beside it
    (``peer-message.grant_steward``)."""
    return entry.get("name") if entry.get("source") == "start" else entry.get("start_name")


def _started_window(target, started, endpoint, sessions, unselected):
    """The one session or window the caller's own starts of ``target`` opened, while it lives.

    A session need not keep its start name: Claude names its own, OpenCode's have none. A start
    record that names its session is that exact session, never the window's next one. One without
    (the session came after the start) is its window, only while the process the start launched
    (``start_process``: same pid and birth) holds it, so a reused window id never matches. One that
    may still live but cannot be told leaves the name untold: no other start is it instead."""
    from dispatch_contract import process_identity_disposition
    found, untold = {}, False
    for entry in started or ():
        if (not isinstance(entry, dict) or start_name(entry) != target
                or entry.get("harness") not in HARNESSES):
            continue
        harness, sid = entry["harness"], entry.get("session_id")
        if sid:
            state = presence(harness, sid, sessions=sessions)
            if state == "present":
                found[harness, sid] = None
            untold |= state == "unknown"
            continue
        process = entry.get("start_process")
        if not isinstance(process, list) or len(process) != 2:
            continue
        pane = started_pane_address(entry, endpoint)
        seat = window_seat(pane, endpoint, sessions)[0] if pane else None
        state = process_identity_disposition(process[0], str(process[1]))
        if (state == "live" and seat is not None and seat[0] == harness
                and [row["pid"] for row in seat[2]] == [process[0]]):
            found[harness, seat[1] or pane] = pane
        else:
            untold |= state != "dead"
    if untold:
        return None, "target-observation-unavailable"
    if len(found) != 1:
        return (None, "target-name-ambiguous") if found else _not_found(sessions, "target-name-not-found")
    ((harness, sid), pane), = found.items()
    identity, reason = (_resolve_pane(pane, endpoint, unselected=unselected) if pane
                        else (_identity(harness, sid), None))
    return _follow_parked(identity), reason


def _resolve_name(target, *, started=None, endpoint=None, unselected=False, sessions=None):
    try:
        sessions = native_sessions() if sessions is None else sessions
    except Exception:
        return None, "target-observation-unavailable"
    seats = set()
    for row in sessions:
        if row["sid"] and _registry_name(row["harness"], row["sid"]) == target:
            seats.add((row["harness"], row["sid"]))
    if len(seats) > 1:
        return None, "target-name-ambiguous"
    if not seats:
        if started and endpoint is not None:
            try:
                return _started_window(target, started, endpoint, sessions, unselected)
            except Exception:
                return None, "target-observation-unavailable"
        return _not_found(sessions, "target-name-not-found")
    return _follow_parked(_identity(*next(iter(seats)))), None


def is_pane_address(target):
    return isinstance(target, str) and (
        _TMUX_PANE.fullmatch(target) is not None
        or (":" in target and not any(c.isspace() for c in target)
            and target.split(":", 1)[0] not in HARNESSES))


def is_herdr_pane_address(target):
    """A Herdr window address (``w1:p1``): it names a window only in one Herdr namespace."""
    return is_pane_address(target) and _TMUX_PANE.fullmatch(target) is None


def nobody_at(identity, reason):
    """Whether a ``resolve`` answer says no one session holds the address. A session there whose
    id is not seen yet, or sessions that could not be read, are not that answer."""
    return identity is None and bool(reason) and not reason.endswith(("-unavailable", "-session-unresolved"))


def resolve(target, *, server=None, environ=None, namespace=None, unselected=False, started=None,
            sessions=None):
    """``(identity, reason)``: identity is ``{harness, session_id[, pane]}`` or None.

    ``namespace`` is a retained message's recorded Herdr socket (``caller_endpoint``).
    ``unselected`` takes a window whose one seat is OpenCode's home route as
    ``{harness, session_id: None, pane, seat: [native_pid, native_start]}`` (a first input
    makes its session); without it that window stays ``target-session-unresolved``.
    ``started`` is the caller's own steward entries: a name no live session has in the registry
    may name what the caller started under it (``_started_window``).
    ``sessions`` is one already-read ``native_sessions()`` table a name is looked up in; a
    caller that acts on a found name resolves it again without the table."""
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
        return _resolve_pane(target, caller_endpoint(environ, server=server, namespace=namespace),
                             unselected=unselected)
    found, reason = _resolve_name(
        target, started=started, unselected=unselected, sessions=sessions,
        endpoint=caller_endpoint(environ, server=server, namespace=namespace) if started else None)
    if found is None and reason == "target-name-not-found" and _BARE_TAG.fullmatch(target):
        return _resolve_tag(target)
    return found, reason
