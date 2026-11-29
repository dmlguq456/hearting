"""Peer address resolution from Hearting's own records — no terminal multiplexer query.

A peer address names one native session. It resolves to ``(harness, session_id)``
from what Hearting already holds, never from a Herdr or tmux answer:

- ``harness:session_id`` is itself;
- ``[xx]`` / ``xx`` is the confirmed Fleet number (``fleet.session_tags``);
- a name is the session's registry name (Claude's session registry, the
  Hearting ``session_registry`` for Codex/OpenCode), unique among live sessions;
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


# --- a written address and the session that answers for it now ---------------------------
#
# A request (and a message) keeps the address it was written to. Which session answers for that
# address now follows from two facts Hearting already reads: the confirmed session-tidy lineage
# (``dispatch_seat_handover.session_successor``; permanent) and a live background-split link
# (``session_registry.parked_links``: both Claude facts agree; never stored). ``holder`` is the
# one place that walks them and ``answered_by`` its reverse; a ``View`` reads each fact at most
# once for the pass that made it (a list, a hook boundary, a panel draw, one delivery scan) and
# nothing is kept between passes.
_LINEAGE_SID = re.compile(r"[A-Za-z0-9._-]{1,160}\Z")


def _bare(endpoint):
    return {"harness": endpoint["harness"], "session_id": endpoint["session_id"]}


def _vertex(endpoint):
    return endpoint["harness"], endpoint["session_id"]


class View:
    """One pass's reading of the lineage and the split links (see the block above).

    ``read_context`` is handed to the lineage reader as given (None reads it fresh)."""

    def __init__(self, *, read_context=None, links=None):
        self._context, self._links = read_context, links
        self._holders, self._before = {}, {}

    def _read(self):
        """The one lineage observation of this pass (compact rows stand in for unchanged
        ledgers; a missing file falls back to the full read): forward and reverse share it."""
        if self._context is None:
            from peer_read_context import PeerReadContext
            self._context = PeerReadContext(compact_lineage=True)
        return self._context

    def links(self):
        if self._links is None:
            try:
                _tools_path()
                from fleet import session_registry
                self._links = session_registry.parked_links("claude")
            except Exception:
                self._links = {"successor": {}, "origin": {}}
        return self._links

    def link(self, sid):
        """The live split that hands viewer ``sid``'s conversation to a background session."""
        return (self.links().get("successor") or {}).get(sid.lower()) if isinstance(sid, str) else None

    def origin(self, sid):
        """The same split read from the background session ``sid`` that holds it."""
        return (self.links().get("origin") or {}).get(sid.lower()) if isinstance(sid, str) else None

    def successor(self, endpoint, read_context=None):
        """The confirmed lineage end of ``endpoint``; an unconfirmed read keeps it."""
        harness, sid = endpoint["harness"], endpoint["session_id"]
        try:
            import dispatch_seat_handover as handover
            new_sid, new_harness = handover.session_successor(
                sid, harness=harness, read_context=read_context or self._read())
        except Exception:  # noqa: BLE001 - an unconfirmed observation never moves the address
            return {"harness": harness, "session_id": sid}
        if new_sid and new_harness in HARNESSES and _LINEAGE_SID.fullmatch(new_sid):
            return {"harness": new_harness, "session_id": new_sid}
        return {"harness": harness, "session_id": sid}

    def predecessors(self, endpoint):
        """Sessions whose confirmed lineage ends at ``endpoint`` (reverse edges, verified forward)."""
        vertex = _vertex(endpoint)
        if vertex not in self._before:
            self._before[vertex] = self._read_predecessors(*vertex)
        return list(self._before[vertex])

    def _read_predecessors(self, harness, sid):
        try:
            import dispatch_seat_handover as handover
            # ``seat_edges`` is the relation ``session_successor`` follows forward (a retire
            # handover to another harness included), so both directions read the same one.
            reverse = {}
            for origin, target in handover.lineage_graph(read_context=self._read()).seat_edges:
                reverse.setdefault(target, set()).add(origin)
            found, pending, seen = [], list(reverse.get((harness, sid), ())), {(harness, sid)}
            while pending:
                vertex = pending.pop()
                if vertex in seen or vertex[0] not in HARNESSES or not _LINEAGE_SID.fullmatch(vertex[1] or ""):
                    continue
                seen.add(vertex)
                origin = {"harness": vertex[0], "session_id": vertex[1]}
                if _vertex(self.successor(origin)) == (harness, sid):
                    found.append(origin)
                pending.extend(reverse.get(vertex, ()))
            return found
        except Exception:  # noqa: BLE001
            return []


def holder(addr, view, *, lineage=True, link=True):
    """The session that answers now for the written address ``addr``: its lineage end, the
    background session a live split hands that to, that one's lineage end, and so on until it
    stops. ``lineage``/``link`` choose which of the two facts a caller follows (a plain message
    and a number follow only the split until the second slice). Any doubt keeps ``addr``."""
    start = _bare(addr)
    key = (*_vertex(start), lineage, link)
    if key not in view._holders:
        current, seen = start, {_vertex(start)}
        while True:
            moved = view.successor(current) if lineage else current
            found = view.link(moved["session_id"]) if link and moved["harness"] == "claude" else None
            if found:
                moved = {"harness": "claude", "session_id": found["session_id"]}
            if _vertex(moved) == _vertex(current):
                break
            if _vertex(moved) in seen:
                current = start  # a loop is doubt: the written address stays
                break
            seen.add(_vertex(moved))
            current = moved
        view._holders[key] = current
    return dict(view._holders[key])


def answered_by(me, view, *, lineage=True, link=True):
    """The written addresses ``me`` answers for now (``holder``'s reverse): ``me`` first, then its
    lineage predecessors and, following the split, the window viewer whose conversation it holds
    and that viewer's predecessors — each verified forward (``holder`` of it is ``me``)."""
    me = _bare(me)
    found, pending, seen = [me], [me], {_vertex(me)}
    while pending:
        current = pending.pop()
        candidates = view.predecessors(current) if lineage else []
        origin = view.origin(current["session_id"]) if link and current["harness"] == "claude" else None
        if origin:
            candidates.append({"harness": "claude", "session_id": origin["viewer_sid"]})
        for candidate in candidates:
            if _vertex(candidate) in seen:
                continue
            seen.add(_vertex(candidate))
            pending.append(candidate)
            if _vertex(holder(candidate, view, lineage=lineage, link=link)) == _vertex(me):
                found.append(candidate)
    return found


def _follow_parked(identity):
    """A number or a name that finds a window's viewer of a conversation sent to the background
    reaches the background session that now holds it (``holder`` over the split alone; any
    doubt keeps the exact session found).

    Only a number or a name follows: ``harness:session_id`` is exact and a window address
    names the window, so neither is moved here."""
    if not identity or identity.get("harness") != "claude":
        return identity
    try:
        found = holder(identity, View(), lineage=False)
    except Exception:
        return identity
    return _identity("claude", found["session_id"]) if _vertex(found) != _vertex(identity) else identity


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


def _resolve_pane(target, endpoint):
    tmux = _TMUX_PANE.fullmatch(target)
    try:
        sessions = native_sessions()
    except Exception:
        return None, "target-observation-unavailable"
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
    matches = [row for row in matches if row.get("binding") is not None or not _service_hosted(row["pid"])]
    seats = {(row["harness"], row["sid"]) for row in matches}
    if len(seats) > 1:
        return None, "target-pane-ambiguous"
    if not seats:
        return None, "target-pane-unresolved"
    harness, sid = next(iter(seats))
    if not sid:
        return None, "target-session-unresolved"
    return _identity(harness, sid, pane=target), None


def _resolve_name(target):
    try:
        sessions = native_sessions()
    except Exception:
        return None, "target-observation-unavailable"
    seats = set()
    for row in sessions:
        if row["sid"] and _registry_name(row["harness"], row["sid"]) == target:
            seats.add((row["harness"], row["sid"]))
    if len(seats) > 1:
        return None, "target-name-ambiguous"
    if not seats:
        return None, "target-name-not-found"
    return _follow_parked(_identity(*next(iter(seats)))), None


def is_pane_address(target):
    return isinstance(target, str) and (
        _TMUX_PANE.fullmatch(target) is not None
        or (":" in target and not any(c.isspace() for c in target)
            and target.split(":", 1)[0] not in HARNESSES))


def is_herdr_pane_address(target):
    """A Herdr window address (``w1:p1``): it names a window only in one Herdr namespace."""
    return is_pane_address(target) and _TMUX_PANE.fullmatch(target) is None


def resolve(target, *, server=None, environ=None, namespace=None):
    """``(identity, reason)``: identity is ``{harness, session_id[, pane]}`` or None.

    ``namespace`` is a retained message's recorded Herdr socket (``caller_endpoint``)."""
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
    found, reason = _resolve_name(target)
    if found is None and reason == "target-name-not-found" and _BARE_TAG.fullmatch(target):
        return _resolve_tag(target)
    return found, reason
