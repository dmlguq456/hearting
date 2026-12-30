"""F-100c — steward (depth −1) flag projection, read-only.

The ledger tool (`utilities/peer-message.py`) keeps one marker per session under
`<dispatch-state-root>/peer-steward/<harness>/<sid>.json`. Since 2026-09-06 the flag
is a ROLE: a marker entry is evidence only when its `source` is `explicit`
(`peer-steward.py steward on`), `watch` (`peer-steward.py wait`/`watch` observed a
real target) or `start` (`peer-steward.py start` launched the target). No `record`
path raises it — not a steer/handoff/gate-relay send and not a SendMessage with
`notify_when_idle` (recorded as `kind=watch`) — under the old rule every worker that
handed off to its steward wore the steward tag. This collector joins markers onto live sessions by exact
(harness, session_id) and asks the ledger tool's `steward_evidence_targets` — the
one definition of the rule — which entries count; a marker with none (an old
handoff-only leftover) is treated as absent, so `steward_targets` holds evidence
entries only. Nothing here writes, and a missing or unreadable marker root (or an
unavailable ledger module) leaves every session's default (`steward=False`).
An explicit self-role entry keeps the flag without inventing a target. Target
relations require metadata confirming the same repository, except that a
known-repository holder's `start`/`watch` entry naming an exact session in a
folder with no repository shows that session; a target in another known
repository remains communication only. The per-repository count reads
same-repository targets only.
"""
import os
import copy
import functools
import sqlite3
import threading
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from runtime_observation import (ProjectionCache, current_draw, kept_read, once_a_draw, retained_size,
                                 observe_once as _observe_once)


def _peer_message_module():
    from . import peer_messages
    return peer_messages._load_peer_message()


def _utilities_dir():
    """The repository (or installed release) ``utilities`` directory."""
    return Path(__file__).resolve().parents[3] / "utilities"


def read_markers():
    """``{(harness, session_id): marker}`` over every ledger root the board reads (the
    F-98d resolver chain plus each installed runtime's own root); empty on any failure."""
    mod = _peer_message_module()
    if mod is None:
        return {}
    try:
        from . import peer_messages as _pm
        roots = _pm._state_roots()
    except Exception:
        roots = None
    def read():
        return mod.read_steward_markers(roots or None) or {}
    try:
        return read() if current_draw() is None or not roots else kept_read(
            "steward-markers", _marker_files(roots), read, also=mod.read_steward_markers)
    except Exception:
        return {}


def _marker_files(roots):
    """Every folder and marker file ``read_steward_markers`` reads under ``roots``, there or not."""
    paths = []
    for root in roots:
        base = os.path.join(root, 'peer-steward')
        paths.append(base)
        try:
            names = sorted(os.listdir(base))
        except FileNotFoundError:
            continue
        for name in names:
            folder = os.path.join(base, name)
            if name in {'obligations', 'runner-duties'} or not os.path.isdir(folder):
                continue
            paths.append(folder)
            paths.extend(os.path.join(folder, entry) for entry in sorted(os.listdir(folder)) if entry.endswith('.json'))
    return paths


_RELATIONS_OBSERVATION = None
_RELATIONS_LOCK = threading.RLock()


def _relations_generation():
    import dispatch_seat_handover as handover
    mod = _peer_message_module()
    if mod is None:
        raise ValueError('steward-reader-unavailable')
    roots, _source = mod.steward_marker_roots()
    paths = []
    from . import dispatch
    for root in roots:
        directory = Path(root) / 'peer-steward'
        try:
            directories = sorted(directory.iterdir())
        except FileNotFoundError:
            paths.append((os.fspath(directory), None))
            continue
        paths.append((os.fspath(directory), dispatch._stat_stamp(directory)))
        for child in directories:
            if child.name in {'obligations', 'runner-duties'} or not child.is_dir():
                continue
            paths.append((os.fspath(child), dispatch._stat_stamp(child)))
            paths.extend((os.fspath(path), dispatch._stat_stamp(path))
                         for path in sorted(child.glob('*.json')))
    tidy = handover._st()
    return (tuple(paths), handover._snapshot_signature(),
            handover._lineage_signature(tidy.state_root() / 'sessions'),
            mod.read_steward_markers, mod.steward_evidence_targets,
            handover.resolved_steward_relations, handover._role_states,
            handover._transition_rows, handover.read_snapshot, tidy.read_bytes,
            tidy._read_ledger_lines, Path.read_text, Path.open)


def _trusts_unchanged_ledgers():
    """Whether this reader opted into reusing unchanged ledger generations (else False)."""
    try:
        import sys
        utilities = _utilities_dir()
        if str(utilities) not in sys.path:
            sys.path.insert(0, str(utilities))
        import dispatch_seat_handover
        return bool(dispatch_seat_handover.trusting_unchanged_ledgers())
    except Exception:
        return False


def read_relations():
    from . import dispatch
    if current_draw() is not None:
        drawn = once_a_draw('steward-relations', _drawn_relations)
        if drawn is not None:
            return drawn
    if dispatch._COLLECTION_INPUTS.get() is None and not _trusts_unchanged_ledgers():
        return _read_relations_uncached()
    global _RELATIONS_OBSERVATION
    try:
        before = _relations_generation()
        with _RELATIONS_LOCK:
            held = _RELATIONS_OBSERVATION
            if held is not None and held[0] == before:
                return copy.deepcopy(held[1])
    except (ImportError, OSError, TypeError, ValueError):
        return _read_relations_uncached()
    value = _read_relations_uncached()
    try:
        if value and before == _relations_generation():
            with _RELATIONS_LOCK:
                _RELATIONS_OBSERVATION = (before, copy.deepcopy(value))
    except (ImportError, OSError, TypeError, ValueError):
        pass
    return value


def _drawn_relations():
    """The panel's relations, resolved again only when their markers or ledger rows differ; None: read as anyone does."""
    mod = _peer_message_module()
    try:
        handover = _utility('dispatch_seat_handover')
        # (`resolved_steward_relations` asks the peer reader for its markers; they are the ones `read_markers` holds)
        return handover.drawn_steward_relations(read_markers()) if mod is not None else None
    except Exception:
        return None


def _read_relations_uncached():
    """Read confirmed current holders without projecting a marker onto a successor SID."""
    try:
        import sys
        utilities = _utilities_dir()
        if str(utilities) not in sys.path:
            sys.path.insert(0, str(utilities))
        import dispatch_seat_handover
        return dispatch_seat_handover.resolved_steward_relations(include_released=True)
    except Exception:
        return []


def _session_keys(sess):
    """The shared join-key rule — a marker written before a resume still names the id the
    session used to have, so an exact-only join silently drops the relation."""
    from .. import session_registry
    keys = session_registry.session_join_keys(sess)
    harness = str(getattr(sess, "harness", "") or "").lower()
    for sid in getattr(sess, "_gpu_session_aliases", ()) or ():
        if sid and (harness, sid) not in keys:
            keys.append((harness, sid))
    return keys


_UTILITIES = {}
_LEDGER_PARSES = []  # one bounded parse cache for this process's passes (as Fleet's collection pass keeps one)


def _ledger_reads():
    """One pass's ledger read scope: each window's ledger parsed once, and an unchanged one not again in this process."""
    import contextlib
    tidy = _utility("session_tidy")
    if not _LEDGER_PARSES:
        _LEDGER_PARSES.append(tidy.LedgerParseCache())
    stack = contextlib.ExitStack()
    stack.enter_context(tidy.seat_ledger_read_scope(_LEDGER_PARSES[0]))
    stack.enter_context(tidy.seat_ledger_readonly_scope())
    return stack


def _utility(name):
    """A ``utilities`` module (the seat ledger, the /clear lineage) by its import name."""
    if name not in _UTILITIES:
        import importlib
        import sys
        if str(_utilities_dir()) not in sys.path:
            sys.path.insert(0, str(_utilities_dir()))
        _UTILITIES[name] = importlib.import_module(name)
    return _UTILITIES[name]


class Lineage:
    """One pass's reads (a check, a panel list, a SAVE, a grant): each session's confirmed /clear predecessors, read from
    that session's own ledger (`before`: every edge writer appends the edge there, `session_tidy._append_ledger_entry`; no
    ledger-wide graph), which session-shell window each native registry session sits in now (`seated`, `sits`), each window
    ledger's session summary, folded once, and, for `row_keys`' ends alone, the /clear lineage graph built at its first
    use. ``fresh()``: read all again at the next use (a lock taken: X2 may be X3 now), keeping what was read before it
    (``then``). Unreadable, an ID has no predecessor and ends at itself."""

    def __init__(self):
        self.handover, self.graph, self.ends, self.summaries = _utility("dispatch_seat_handover"), None, {}, {}
        self.parents, self.then, self.befores, self.seats, self.windows = {}, {}, {}, {}, {}
        self.cross_graph = None

    def summary(self, window):
        """`session_tidy.session_summary` of one window's ledger, folded once for the pass."""
        if window.key not in self.summaries:
            self.summaries[window.key] = _utility("session_tidy").session_summary(window)
        return self.summaries[window.key]

    def _parents(self, harness, sid, then=False):
        if then and (harness, sid) in self.then:
            return self.then[(harness, sid)]
        if (harness, sid) not in self.parents:
            tidy, found = _utility("session_tidy"), set()
            name = tidy._native_session_key(harness, sid)
            raw = tidy.read_bytes(tidy.state_root() / "sessions" / f"{name}.jsonl") if name else None
            if raw and (b'"handover"' in raw or b'"succession"' in raw):
                for row in tidy._parse_ledger_lines(raw):
                    edge = tidy.tidy_lineage_edge(row)
                    if edge is not None and edge[0] == harness and edge[2] == sid and edge[1] != sid:
                        found.add(edge[1])
            self.parents[(harness, sid)] = frozenset(found)
        return self.parents[(harness, sid)]

    def before(self, harness, sid, then=False):
        """Every earlier ID of ``sid`` on its confirmed /clear lineage, nearest first (``then``: as read before the lock),
        to its start however long. A session with two confirmed predecessors (a merge) or a cycle on the way: none, as
        the lineage graph leaves such a component unresolved (`dispatch_seat_handover._unresolved_vertices`)."""
        if (harness, sid, then) not in self.befores:
            out, seen, current = [], {sid}, sid
            while True:
                parents = self._parents(harness, current, then)
                if not parents:
                    break
                if len(parents) > 1 or next(iter(parents)) in seen:
                    out = []
                    break
                current = next(iter(parents))
                seen.add(current)
                out.append(current)
            self.befores[(harness, sid, then)] = out
        return self.befores[(harness, sid, then)]

    def related(self, harness, earlier, later, then=False):
        """Whether ``earlier`` is an earlier ID of ``later`` on a confirmed /clear lineage."""
        return bool(earlier and later) and earlier != later and earlier in self.before(harness, later, then)

    def seated(self, harness):
        """``{window ledger key: {session ID: (cwd, pid)}}``: the native registry's ``harness`` sessions by each window
        their process's environment names (`_seat_keys`): candidates alone, `sits` proves one. A session a person's /clear
        just started is in the registry at once; its hooks first write its window's ledger at its first prompt (the pane
        proof waits for the native record: `session_shell.lifecycle`, `pane_ownership._shell_seat_pane`)."""
        if harness not in self.seats:
            seats = {}
            for row in _registry_sessions():
                kind = str(getattr(row, "kind", "") or "")
                if row.harness == harness and row.session_id and getattr(row, "pid", None) and not kind.endswith("server"):
                    for key in _seat_keys(row.pid, getattr(row, "proc_start", None)):
                        seats.setdefault(key, {})[row.session_id] = (row.cwd, row.pid)
            self.seats[harness] = seats
        return self.seats[harness]

    def sits(self, harness, sid, pid):
        """The window ledger key of the session-shell window ``sid`` sits in on process ``pid`` (`_shell_window`)."""
        if (harness, sid, pid) not in self.windows:
            self.windows[(harness, sid, pid)] = _shell_window(harness, sid, pid)
        return self.windows[(harness, sid, pid)]

    def end(self, harness, sid):
        """``sid``'s lineage end on the /clear lineage graph (built once; `row_keys`' ends)."""
        if (harness, sid) not in self.ends:
            if self.graph is None:
                try:
                    self.graph = self.handover.lineage_graph()
                except (OSError, ValueError, TypeError):
                    self.graph = False
            try:
                self.ends[(harness, sid)] = self.handover._chain_end(self.graph, harness, sid)[0] if self.graph else sid
            except (OSError, ValueError, TypeError):
                self.ends[(harness, sid)] = sid
        return self.ends[(harness, sid)]

    def fresh(self):
        self.then = {**self.then, **self.parents}
        self.graph, self.ends, self.summaries, self.parents, self.befores, self.seats, self.windows = (
            None, {}, {}, {}, {}, {}, {})
        self.cross_graph = None

    def target(self, harness, sid, *, cross_harness_only=True):
        """Qualified endpoint on this pass's retire lineage, or the original pair."""
        if self.cross_graph is None:
            self.cross_graph = self.handover.cross_harness_lineage_graph() or False
        if not self.cross_graph:
            return harness, sid
        try:
            end, end_harness, _state = self.handover._seat_end(
                self.cross_graph, harness, sid, cross_harness_only=cross_harness_only)
        except ValueError:
            return None
        return end_harness, end


def _seat_keys(pid, start=None):
    """The window ledger keys a live process's environment names (its Herdr pane on its socket, its tmux pane): where
    its session might sit, to prove (`_shell_window`); none for another process now on that pid."""
    from . import procscan
    tidy, keys = _utility("session_tidy"), []
    try:
        if start and str(procscan.read_proc_start(int(pid)) or "") != str(start):
            return keys
        env = procscan.read_environ(int(pid))
        pane, tmux = str(env.get("HERDR_PANE_ID") or "").strip(), str(tidy.terminal_tmux_pane(env) or "").strip()
        if pane and not _utility("terminal_surface").is_tmux_pane(pane):
            keys.append(tidy._pane_seat_of(pane, endpoint=tidy._env_endpoint_scope(env)).key)
        if tmux:
            keys.append(tidy._pane_seat_of(tmux, endpoint="").key)
    except (OSError, ValueError, TypeError):
        return []
    return keys


def _shell_seat(harness, sid, pid, *, binding=None):
    """The exact pane used for both the window ledger and its tidy reservation."""
    try:
        shell = _utility("session_shell")
        return shell.reservation_pane_seat(harness, sid, pid, binding=binding, native_pid=int(pid),
                                           native_start=binding.get("native_start") if binding else None)
    except (OSError, ValueError, TypeError, KeyError):
        return None


def _shell_window(harness, sid, pid):
    """The window ledger key of ``_shell_seat`` (see its docstring), or None."""
    seat = _shell_seat(harness, sid, pid)
    return seat.key if seat is not None else None


def row_keys(harness, rows, lineage=None):
    """``{session_id: (the IDs its row joins, its lineage's end then)}`` for ``harness``'s rows: what `own_row` reads.
    With ``lineage`` (a `Lineage`) each row carries its end, read as the rows are (a /clear follow's screen); without one
    (the native registry's: each session by its current ID; the screen's for `target_aim`, which asks the lineage against
    its target alone) none."""
    return {row.session_id: ({sid for h, sid in _session_keys(row) if h == harness},
                             lineage.end(harness, row.session_id) if lineage else None)
            for row in rows if row.harness == harness and row.session_id}


def own_row(keys, harness, lineage, sid, contains=None):
    """Whether ``keys`` (`row_keys`) draw ``sid`` a row of its own: one joining no confirmed successor of it
    (Herdr still naming a cleared window by its old ID), unless it ended its lineage then and is succeeded now.
    ``lineage``: an ID's end now; ``contains``: `seat_chain_contains`."""
    joins, then = keys.get(sid, (None, None))
    if joins is None or then is None:
        return joins is not None
    end, contains = lineage(sid), contains or _utility("dispatch_seat_handover").seat_chain_contains
    return (then != sid or end == sid) and not (end != sid and any(
        other != sid and contains(harness, sid, other) for other in joins))


_HERDR_CONFIG = ("HERDR_CONFIG_PATH", "XDG_CONFIG_HOME", "HOME")
_HERDR_CALLER = ("HERDR_SOCKET_PATH", "AGENT_HERDR_SESSION", "HERDR_SESSION")


def _windows(pane, server=None, namespace=None):
    """The ledgers a window's own hooks key (`session_tidy`): its Herdr endpoint's, found from the server (and socket)
    an entry recorded as Herdr's own configuration places it (`peer_address.herdr_namespace`), and, from a caller in a
    Herdr pane of that same server, the socket that pane exports (a Herdr started on another configuration folder); then
    the endpoint-free legacy one. A tmux pane has that alone; a caller with no Herdr environment (the runner) reads the
    configured place alone."""
    if not pane:
        return []
    tidy = _utility("session_tidy")
    legacy = tidy._pane_seat_of(pane, endpoint="")
    if _utility("terminal_surface").is_tmux_pane(pane) or str(server or "").startswith("tmux:"):
        return [legacy]
    config, caller = (tuple((name, os.environ[name]) for name in names if os.environ.get(name))
                      for names in (_HERDR_CONFIG, _HERDR_CALLER))
    return [*(tidy._pane_seat_of(pane, endpoint=endpoint, socket_path=socket)
              for socket, endpoint in _endpoints(server or "default", namespace or "", config, caller)), legacy]


@functools.lru_cache(maxsize=64)
def _endpoints(server, namespace, config, caller):
    """``((socket, endpoint key), ...)`` of a Herdr server as its panes' hooks key their ledgers (`_windows`): where its
    configuration places it, then the caller's own exported socket when the caller runs on that server."""
    address = _utility("peer_address")
    sockets = [namespace or address.herdr_namespace(dict(config), server)]
    if not namespace and dict(caller).get("HERDR_SOCKET_PATH"):
        sockets.append(address.herdr_namespace(dict(config + caller), server))
    return tuple((socket, _utility("session_tidy")._env_endpoint_scope({"HERDR_SOCKET_PATH": socket}))
                 for socket in dict.fromkeys(sockets))


def target_aim(harness, sid, keys=None, lineage=None, whole=True, drawn=False, release=False):
    """The one rule (12-09) naming a steward's entry, or a watch's agent, this target: the row Fleet shows. Its ID, an
    earlier ID of the window the entry recorded that Fleet's window join gives this target (`session_tidy.
    pane_session_aliases` on that window's own ledger, `_windows`: a person's /clear leaves the entry there; before the
    target's first prompt writes that ledger, the session-shell window it sits in now, `Lineage.sits`), or an earlier ID on
    its confirmed /clear lineage, in that window or out of it (`Lineage.before`: X -> X2 there, X2 resumed elsewhere and
    cleared to X3); an ID with a row of its own is its own target (#2213). ``whole`` (a release, a wait's naming) also
    reads a later ID of the target as its own (a release by its old ID: the entry a follow moved on); not ``whole`` (an
    old entry's row for the check and the panel, a grant's renewal), earlier IDs alone. ``keys`` reads the rows
    (`row_keys`) once, only for an ID that could be another's; None: the native registry's, each session its own row.
    ``drawn``: ``keys`` are the screen's (Herdr may still name a cleared window by its old ID): a row joining a confirmed
    successor of its ID is not its own, nor one its pair succeeded only since the lock (``then``: as read before it).
    ``release`` also matches both ends of a confirmed cross-harness handover.
    ``lineage`` (a `Lineage`) is the pass's one read. ``aimed.lock()``: from then on rows not read yet
    are the native registry's (unread is no "no row") and the lineage and the window join are read again (a lock taken)."""
    tidy, lineage = _utility("session_tidy"), lineage or Lineage()
    registry = functools.cache(lambda: row_keys(harness, _registry_sessions()))
    rows, locked = functools.cache(keys or registry), []

    def live(one, other):  # ``one`` has a row of its own (``other``: the other ID of the pair asked)
        screen = rows.cache_info().currsize or not locked
        joins = (rows() if screen else registry()).get(one, (None,))[0]
        if joins is None or not (drawn and screen):
            return joins is not None
        return not any(later != one and lineage.related(harness, one, later) for later in joins) and (
            lineage.related(harness, one, other, then=True) or not lineage.related(harness, one, other))

    @functools.cache
    def joined(pane, server, namespace):  # empty unless this target ran in that window or sits there now
        windows = _windows(pane, server, namespace)
        for window in windows:
            cwd = lineage.summary(window).get((harness, sid), {}).get("cwd")
            if cwd:
                return set(tidy.pane_session_aliases(harness, sid, pane, cwd, endpoint=window.endpoint))
        for window in windows:  # its first prompt not written there yet (a /clear just now): the window's last session
            seated = lineage.seated(harness).get(window.key) or {}  # by environment; proven the target first, then alone
            if sid not in seated or lineage.sits(harness, sid, seated[sid][1]) != window.key or any(
                    lineage.sits(harness, other, seat[1]) == window.key for other, seat in seated.items() if other != sid):
                continue
            known = {other: row for (h, other), row in lineage.summary(window).items() if h == harness and other != sid}
            last = max(known, key=lambda other: float(known[other].get("last_seen") or 0), default=None)
            cwd = last and known[last].get("cwd")
            if cwd and _repository_key(cwd) and _repository_key(cwd) == _repository_key(seated[sid][0]):
                return {last, *tidy.pane_session_aliases(harness, last, pane, cwd, endpoint=window.endpoint)}
        return set()

    def aimed(entry):
        entry = entry if isinstance(entry, dict) else {}
        one, where = entry.get("session_id"), (entry.get("pane"), entry.get("server"), entry.get("namespace"))
        source_harness = entry.get("harness")
        if not one:
            return False
        if (source_harness, one) == (harness, sid):
            return True
        if release and source_harness in {"claude", "codex", "opencode"}:
            source, destination = (source_harness, one), (harness, sid)
            source_end = lineage.target(*source)
            destination_end = lineage.target(*destination) if whole else destination
            if source_end is None or destination_end is None:
                return False
            if source_end == destination:
                return True
            if whole and (source_end != source or destination_end != destination):
                source_end = lineage.target(*source, cross_harness_only=False)
                return source_end is not None and source_end == lineage.target(*destination, cross_harness_only=False)
        if source_harness != harness:
            return False
        with _ledger_reads():
            if one in joined(*where) and not live(one, sid):
                return True
            if lineage.related(harness, one, sid):
                return not live(one, sid)
            return whole and lineage.related(harness, sid, one) and not live(sid, one)
    aimed.lineage = lineage
    aimed.lock = lambda: (lineage.fresh(), joined.cache_clear(), locked.append(True))
    return aimed


def entry_row(entry, keys, lineage=None):
    """The session ID of the row of ``keys`` (`row_keys`) an entry names now by `target_aim`: the one session its window
    held since or holds now that its ID is an earlier ID of (a /clear, booked or not, starts the successor in the same
    window), else the one its confirmed /clear lineage reached out of that window, else its own when that has a row."""
    sid, harness, lineage = entry.get("session_id"), entry.get("harness"), lineage or Lineage()
    if not sid:
        return None
    windows = _windows(entry.get("pane"), entry.get("server"), entry.get("namespace"))
    aims = lambda other: target_aim(harness, other, lambda: keys, lineage, whole=False)(entry)  # noqa: E731
    since = {other for window in windows for h, other in lineage.summary(window) if h == harness}
    found = [other for other in since - {sid} if other in keys and aims(other)]
    if not found and sid not in keys:
        seated = {other for window in windows for other in lineage.seated(harness).get(window.key) or ()}
        found = [other for other in seated - since if other in keys and aims(other)] or [
            other for other in keys if other != sid and lineage.related(harness, sid, other) and aims(other)]
    return found[0] if len(found) == 1 else sid if sid in keys and not found else None


def named_rows(entries, rows, known=()):
    """``{(harness, session ID)}`` the steward ``entries`` name among ``rows`` (the screen's) now (`entry_row`): an
    entry under an old ID a person's /clear left is the row it names, one checked row for a target, never one per ID.
    An entry ``known`` already, of no supported harness, or unread names its own ID. One lineage read, each window's
    ledger parsed once."""
    keys, lineage, out = {}, Lineage(), set()
    with _ledger_reads():
        for entry in entries:
            key = (str(entry.get("harness") or "").lower(), entry.get("session_id"))
            if not key[1]:
                continue
            if key in known or key[0] not in ("claude", "codex", "opencode"):
                out.add(key)
                continue
            try:
                keys[key[0]] = keys.get(key[0]) or row_keys(key[0], rows)
                out.add((key[0], entry_row(entry, keys[key[0]], lineage) or key[1]))
            except Exception:  # unread: its own ID
                out.add(key)
    return out


def join_old_ids(rows, markers=None, relations=None):
    """``rows`` (the native registry's: each session its current ID alone; or the screen's), copied, each joined to the
    earlier IDs that steward entries still name after a person's /clear and that name its row now (`entry_row`), as
    Fleet's window join joins the screen's rows. No Herdr read, and the same rows whatever Herdr environment the caller
    runs in: the steward check (a steward's own, the runner's periodic one) reads its targets' state by them (12-09), and
    a panel takeover lets go of the steward each such entry is (12-11)."""
    markers = read_markers() if markers is None else markers
    relations = read_relations() if relations is None else relations
    evidence, entries = getattr(_peer_message_module(), "steward_evidence_targets", None), []
    for marker in markers.values() if evidence else ():
        try:
            entries += evidence(marker)
        except Exception:  # an unreadable marker joins nothing (as `_role_winners` skips it)
            continue
    entries += [entry for relation in relations if relation.get("released") is not True
                for entry in relation.get("targets") or ()]
    rows, keys, lineage, asked = [copy.copy(row) for row in rows], {}, Lineage(), set()
    present, by_id = {key for row in rows for key in _session_keys(row)}, {(row.harness, row.session_id): row for row in rows}
    with _ledger_reads():  # each window's ledger parsed once
        for entry in entries:
            harness, sid = str(entry.get("harness") or "").lower(), entry.get("session_id")
            where = (harness, sid, entry.get("pane"), entry.get("server"), entry.get("namespace"))
            if not sid or (harness, sid) in present or where in asked:  # (a role's entries repeat its marker's)
                continue
            asked.add(where)
            if harness not in keys:
                keys[harness] = row_keys(harness, rows)
            row = by_id.get((harness, entry_row(entry, keys[harness], lineage)))
            if row is not None:
                row.session_aliases = [*(getattr(row, "session_aliases", None) or ()), sid]
                present.add((harness, sid))
    return rows


def _repository_key(cwd):
    from ..gitinfo import resolve_gitdir
    from . import dispatch
    scope = dispatch._COLLECTION_INPUTS.get()
    key = ('steward-repository', cwd, resolve_gitdir)
    if scope is not None and key in scope:
        return scope[key]
    try:
        value = once_a_draw(('gitdir', cwd), lambda: resolve_gitdir(cwd))[1] if cwd else None
    except (OSError, ValueError, TypeError):
        value = None
    if scope is not None:
        scope[key] = value
    return value


_REGISTRY_READ_CACHE = None


def _registry_records(harness):
    """One current metadata census shared by this pass's display consumers."""
    from .. import session_registry
    return _observed_registry_records(harness, session_registry._dir_for(harness),
                                      session_registry.read)


@_observe_once(immutable=True)
def _observed_registry_records(harness, directory, reader):
    """Owned read-only metadata; liveness still uses fresh process evidence."""
    from types import MappingProxyType
    from .. import session_registry
    from . import dispatch
    global _REGISTRY_READ_CACHE
    cache = None
    if dispatch._COLLECTION_INPUTS.get() is not None:
        if _REGISTRY_READ_CACHE is None:
            _REGISTRY_READ_CACHE = session_registry.PassiveReadCache()
        cache = _REGISTRY_READ_CACHE
    try:
        entries = os.listdir(directory)
    except OSError:
        return None
    records = []
    for entry in entries:
        if entry.endswith('.json') and entry[:-5].isdigit():
            record = reader(harness, int(entry[:-5]),
                            **({'validation_cache': cache} if cache is not None else {}))
            if record:
                records.append(MappingProxyType(record))
    return tuple(records)


def _registry_sessions():
    """Reuse native session metadata; no process, herdr or role probe (its process, for `Lineage.seated` alone)."""
    rows = []
    for harness in ('claude', 'codex', 'opencode'):
        for record in _registry_records(harness) or ():
            if record and record.get("sessionId") and record.get("cwd"):
                rows.append(SimpleNamespace(harness=harness, session_id=record["sessionId"],
                                            cwd=record["cwd"], runtime_name=record.get("name"), pid=record.get("pid"),
                                            proc_start=record.get("procStart"), kind=record.get("kind")))
    return rows


def _drawn_pane_ids(harness, sid, pane, cwd):
    """``(pane_session_aliases, _clear_gpu_session_aliases)`` of one pane for the panel draw under way, read again only
    when one of the pane's own ledgers, its booking or the repository of a folder it names differs; None outside a draw."""
    if current_draw() is None:
        return None
    if harness not in {"claude", "codex", "opencode"} or not sid or not pane or not cwd:
        return [], []
    from ..gitinfo import resolve_gitdir

    def repository(folder):
        return once_a_draw(('gitdir', folder), lambda: resolve_gitdir(folder))
    asked = {}

    def resolve(folder):
        asked[folder] = None        # (stays so where it cannot be told: it is then asked again)
        asked[folder] = repository(folder)
        return asked[folder]
    try:
        tidy = _utility('session_tidy')

        def read():
            asked.clear()
            return (*tidy.pane_display_ids(harness, sid, pane, cwd, resolve_gitdir=resolve), dict(asked))
        found = kept_read(('pane-ids', harness, sid, pane, cwd), tidy.pane_display_paths(pane), read,
                          also=(tidy._read_ledger_lines, resolve_gitdir))
        if any(repository(folder) != value for folder, value in found[2].items()):
            found = read()
        return list(found[0]), list(found[1])
    except Exception:
        return None


def _projection_sessions():
    """Read the same native/herdr metadata as Fleet, without a process/role probe."""
    from . import herdr
    rows = []
    for agent in herdr.list_agents() or ():
        identity = agent.get("agent_session") or {}
        sid = identity.get("value") if isinstance(identity, dict) else None
        harness = str(agent.get("agent") or "").lower()
        cwd = agent.get("cwd")
        pane = agent.get("pane_id")
        if not sid:
            native = herdr.pane_session_metadata(harness, pane, cwd)
            sid = native.get("sid") if native else None
        if harness and cwd:
            drawn = _drawn_pane_ids(harness, sid, pane, cwd)
            aliases, earlier = drawn if drawn is not None else (
                herdr.pane_session_aliases(harness, sid, pane, cwd),
                herdr._clear_gpu_session_aliases(harness, sid, pane, cwd))
            rows.append(SimpleNamespace(harness=harness, session_id=sid, cwd=cwd,
                                        _herdr_name=agent.get("name"),
                                        session_aliases=aliases, _gpu_session_aliases=earlier))
    registry_rows = _registry_sessions()
    live_keys = {(str(getattr(row, "harness", "") or "").lower(),
                  getattr(row, "session_id", None))
                 for row in [*rows, *registry_rows] if getattr(row, "session_id", None)}
    for row in rows:
        harness = str(getattr(row, "harness", "") or "").lower()
        for field in ("session_aliases", "_gpu_session_aliases"):
            aliases = getattr(row, field, None) or ()
            setattr(row, field, [sid for sid in aliases if (harness, sid) not in live_keys])
    projected_keys = {(str(getattr(row, "harness", "") or "").lower(),
                       getattr(row, "session_id", None))
                      for row in rows if getattr(row, "session_id", None)}
    return rows + [row for row in registry_rows
                   if (str(getattr(row, "harness", "") or "").lower(),
                       getattr(row, "session_id", None)) not in projected_keys]


def _native_role_sessions(markers, rows, relations=()):
    """Exact native directory metadata for evidenced actors/targets absent from the snapshot.

    An OpenCode pane can omit its SID, and old process registry files can be
    absent. Read only named actors and evidenced targets from the native metadata tables
    (OpenCode ``session_v2`` first, then the legacy ``session`` table), never
    conversation bodies, process state, or an inferred same-cwd identity.
    """
    from . import codex, opencode
    from . import dispatch
    scope = dispatch._COLLECTION_INPUTS.get()
    cache = None
    if scope is not None:
        cache = scope.get(('native-role-cwds',))
        if cache is None:
            cache = scope[('native-role-cwds',)] = ProjectionCache(
                max_entries=256, max_bytes=80 * 1024)
    policy = (codex._state_db, codex._home, opencode._db, sqlite3.connect)
    present = {key for row in rows for key in _session_keys(row)}
    wanted = set(markers)
    mod = _peer_message_module()
    evidence = getattr(mod, "steward_evidence_targets", None) if mod is not None else None
    for marker in markers.values():
        try:
            targets = evidence(marker) if evidence is not None else ()
        except Exception:
            continue
        for target in targets:
            harness = str(target.get("harness") or "").lower()
            sid = target.get("session_id")
            if sid:
                wanted.add((harness, sid))
    for relation in relations:
        if relation.get("released") is True:
            continue
        holder = relation.get("holder") or {}
        if holder.get("harness") and holder.get("sid"):
            wanted.add((str(holder["harness"]).lower(), holder["sid"]))
        for target in relation.get("targets") or ():
            harness = str(target.get("harness") or "").lower()
            sid = target.get("session_id")
            if sid:
                wanted.add((harness, sid))
    out = []
    for harness, database, queries in (
            ("codex", lambda: codex._state_db(codex._home()),
             ("SELECT cwd FROM threads WHERE id=?",)),
            ("opencode", opencode._db,
             ("SELECT directory FROM session_v2 WHERE id=?",
              "SELECT directory FROM session WHERE id=?"))):
        ids = sorted({sid for h, sid in wanted if h == harness and sid
                      and (h, sid) not in present})
        found = {}
        missing = []
        for sid in ids:
            key = (harness, sid, policy)
            if cache is not None and key in cache:
                found[sid] = cache[key]
            else:
                missing.append(sid)
        if not ids:
            continue
        try:
            db = database() if missing else None
            if db:
                with closing(sqlite3.connect(Path(db).absolute().as_uri() + "?mode=ro",
                                             uri=True, timeout=0.2)) as con:
                    for sid in missing:
                        cwd = None
                        observed = False
                        for query in queries:
                            try:
                                result = con.execute(query, (sid,)).fetchone()
                            except sqlite3.OperationalError:
                                continue
                            observed = True
                            if result and isinstance(result[0], str) and result[0]:
                                cwd = result[0]
                                break
                        found[sid] = cwd
                        if cache is not None and observed:
                            # Policy functions are shared module identities,
                            # rather than new owned objects for every SID.
                            cache.remember((harness, sid, policy), cwd,
                                           weight=retained_size((harness, sid, cwd)) + 128)
        except (OSError, sqlite3.Error):
            pass
        out.extend(SimpleNamespace(harness=harness, session_id=sid, cwd=found[sid])
                   for sid in ids if found.get(sid))
    return out


def _role_winners(markers, rows, evidence, relations=(), table=None, *, foreign=False):
    """Newest evidenced same-repo supervisor per canonical target; no marker mutation. ``table`` (a dict) gets each claim
    on a target the screen can draw: ``{target: [(instant, steward, its marker or holder key, ts)]}`` (a panel takeover's).

    ``foreign`` (the display reads, never the count) also shows a known-repository
    holder's exact-SID ``start``/``watch`` target in a folder with no repository,
    but only where the same-repository decision placed neither endpoint. A target
    in another known repository remains communication, never supervision."""
    from .peer_messages import _parse_ts
    by_key, by_exact, by_name, repos = {}, {}, {}, {}
    for row in rows:
        repos[id(row)] = _repository_key(getattr(row, "cwd", None))
        by_exact.setdefault((row.harness, row.session_id), []).append(row)
        for key in _session_keys(row):
            by_key.setdefault(key, []).append(row)
        for name in {getattr(row, "runtime_name", None), getattr(row, "_herdr_name", None)} - {None, ""}:
            by_name.setdefault((row.harness, name), []).append(row)

    def one(candidates):
        if any(not row.session_id for row in candidates):
            return None
        identities = {(row.harness, row.session_id) for row in candidates}
        repositories = {repos[id(row)] for row in candidates}
        if len(identities) != 1:
            return None
        return next(iter(identities)), (next(iter(repositories)) if len(repositories) == 1 else None)

    resolved, crossing = [], []

    @functools.cache
    def target_lineage():
        return Lineage()

    @functools.cache
    def target_candidates(harness, sid):
        key = (harness, sid)
        if handover is not None:
            try:
                end = target_lineage().target(harness, sid)
            except (OSError, ValueError, TypeError):
                return by_exact.get(key, ())
            if end is None:
                return by_exact.get(key, ())
            if end != key:
                return by_exact.get(end, ())
        return by_key.get(key, ())

    def add(parent, target, parent_key):
        harness = str(target.get("harness") or "").lower()
        sid = target.get("session_id")
        candidates = target_candidates(harness, sid) if sid else by_name.get((harness, target.get("name")), ())
        child = one(candidates)
        if child is None or parent[1] is None:
            return
        if child[1] == parent[1]:
            resolved.append((parent[0], child[0], target, parent_key))
        elif (foreign and sid and target.get("source") in ("start", "watch")
              and {repos[id(row)] for row in candidates} == {None}):
            # A launched or watched exact session in a folder with no
            # repository. A known-repository target never crosses; candidates
            # disagreeing about the repository do not cross either.
            crossing.append((parent[0], child[0], target, parent_key))
    try:
        import sys
        utilities = _utilities_dir()
        if str(utilities) not in sys.path:
            sys.path.insert(0, str(utilities))
        import dispatch_seat_handover as handover
        known_generations = {str(relation.get("generation")) for relation in relations
                             if relation.get("generation")}
    except Exception:
        handover = None
        known_generations = set()
    for parent_key, marker in markers.items():
        if handover is not None:
            try:
                if handover.steward_marker_generation(marker) in known_generations:
                    continue
            except Exception:
                pass
        parent = one(by_key.get(parent_key, ()))
        if parent is None:
            continue
        try:
            targets = evidence(marker)
        except Exception:
            continue
        for target in targets:
            add(parent, target, parent_key)
    for relation in relations:
        if relation.get("released") is True:
            continue
        holder = relation.get("holder") or {}
        parent_key = (str(holder.get("harness") or "").lower(), holder.get("sid"))
        parent = one(by_key.get(parent_key, ()))
        if parent is None:
            continue
        for target in relation.get("targets") or ():
            add(parent, target, parent_key)
    starts = {(parent, child) for parent, child, target, _key in resolved + crossing
              if target.get("source") == "start" or "start_ts" in target}

    def pick(entries, record_table=False):
        claims = {}
        for parent, child, target, key in entries:
            # Waiting for the launcher does not turn its worker into a supervisor.
            # Use canonical endpoints so names and resumed IDs agree.
            if ((target.get("source") or target.get("kind")) == "watch"
                    and (child, parent) in starts):
                continue
            raw_ts = str(target.get("ts") or "")
            instant = _parse_ts(raw_ts)
            instant = instant if instant is not None else float("-inf")
            if record_table and table is not None:
                table.setdefault(child, []).append((instant, parent, key, raw_ts))
            rank = (instant, *parent)
            owners = claims.setdefault(child, {})
            previous = owners.get(parent)
            first = (instant, raw_ts)
            order = min(first, previous[3]) if previous else first
            if previous is None or rank > previous[0]:
                owners[parent] = (rank, parent, dict(target, harness=child[0], session_id=child[1]), order)
            else:
                owners[parent] = (*previous[:3], order)
        return {child: max(owners.values(), key=lambda claim: claim[0])
                for child, owners in claims.items()}

    winners = pick(resolved, record_table=True)
    # Decide peers after the existing handover: only an actor with a winning
    # same-repository target is a supervisor. Relations between those actors
    # are communication, not another layer of supervision. Keep marker bytes.
    supervisors = {claim[1] for claim in winners.values()}
    for child in supervisors.intersection(table or ()):  # a steward's claims on another steward: no target's
        table.pop(child)
    shown = {child: claim for child, claim in winners.items() if child not in supervisors}
    # Another repository's launch/watch only fills what that decision left empty:
    # it never moves a placed target or supervisor, nor lifts a shown target.
    extra = pick([(parent, child, target, key) for parent, child, target, key in crossing
                  if child not in winners and child not in supervisors and parent not in shown])
    leaders = {claim[1] for claim in extra.values()}
    shown.update((child, claim) for child, claim in extra.items() if child not in leaders)
    return shown


def _owner_targets(winners, harness, session_id):
    targets = [claim for claim in winners.values() if claim[1] == (harness, session_id)]
    return [entry for _rank, _parent, entry, _order in sorted(targets, key=lambda claim: claim[3])]


def self_role_candidate(harness, session_id, *, aliases=(), markers=None, relations=None):
    """Whether this exact session could carry the role at all.

    The Stop hook draws one pane header: a session whose own marker or confirmed
    relation holder names neither itself nor a proven alias cannot be a steward,
    so the caller returns before enumerating every live agent. Evidence is the
    same marker/relation data `role_targets`/`role_flag` use; this adds no new
    authority rule.
    """
    harness = str(harness or "").lower()
    if not session_id:
        return False
    identities = {(harness, sid) for sid in (session_id, *aliases) if sid}
    if markers is None and relations is None:
        return False
    for identity in identities:
        if markers is not None and markers.get(identity):
            return True
    for relation in relations or ():
        if relation.get("released") is True:
            continue
        holder = relation.get("holder") or {}
        if (str(holder.get("harness") or "").lower(), holder.get("sid")) in identities:
            return True
    return False


def role_targets(harness, session_id, *, aliases=(), markers=None, cwd=None, sessions=None,
                 _winners=None, include_native=False, _relations=None, _claims=None):
    """One role lookup for Fleet and herdr from the holder's repository, with proven prior ids.

    Current snapshot rows override registry history for their exact join keys.
    A name-only marker can join an unambiguous existing native/herdr name; it
    never guesses a repository from a project basename or a display tag.
    """
    if markers is None:
        markers = read_markers()
    # ``enrich`` supplies one relation snapshot for the whole refresh; direct
    # helper callers still get a fresh read by default.
    relations = read_relations() if _relations is None else _relations
    mod = _peer_message_module()
    evidence = getattr(mod, "steward_evidence_targets", None) if mod is not None else None
    if evidence is None:
        return []
    harness = str(harness or "").lower()
    has_marker = any(markers.get((harness, sid)) for sid in [session_id, *aliases] if sid)
    has_relation = any(relation.get("released") is not True
                       and (relation.get("holder") or {}).get("harness") == harness
                       and (relation.get("holder") or {}).get("sid") in {session_id, *aliases}
                       for relation in relations)
    if not has_marker and not has_relation:
        return []
    if _winners is not None:
        return _owner_targets(_winners, harness, session_id)
    rows = _projection_sessions() if sessions is None else list(sessions)
    own_keys = {(harness, sid) for sid in [session_id, *aliases] if sid}
    read_native = sessions is None or include_native
    native_loaded = (read_native and cwd is None
                     and not any(own_keys.intersection(_session_keys(row)) for row in rows))
    if native_loaded:
        rows += _native_role_sessions(markers, rows, relations)
    if cwd is None:
        own_cwds = {row.cwd for row in rows if own_keys.intersection(_session_keys(row))}
        cwd = own_cwds.pop() if len(own_cwds) == 1 else None
    repository = _repository_key(cwd)
    if not repository:
        return []
    own_rows = [row for row in rows if own_keys.intersection(_session_keys(row))]
    own_names = {getattr(row, "_herdr_name", None) for row in own_rows} - {None, ""}
    runtime_names = {getattr(row, "runtime_name", None) for row in own_rows} - {None, ""}
    own = SimpleNamespace(harness=harness, session_id=session_id, cwd=cwd,
                          session_aliases=list(aliases),
                          _herdr_name=next(iter(own_names)) if len(own_names) == 1 else None,
                          runtime_name=next(iter(runtime_names)) if len(runtime_names) == 1 else None)
    rows = [own] + [row for row in rows if not own_keys.intersection(_session_keys(row))]
    if read_native and not native_loaded:
        rows += _native_role_sessions(markers, rows, relations)
    winners = _role_winners(markers, rows, evidence, relations, _claims, foreign=True)
    return _owner_targets(winners, harness, session_id)


def unresolved_role_targets(harness, session_id, *, sessions=None):
    """Keep the holder's unjoined evidence visible as uncertainty, never a winning edge."""
    rows = _registry_sessions() if sessions is None else list(sessions)
    keys = {key for row in rows for key in _session_keys(row)}
    names = {(row.harness, getattr(row, "runtime_name", None)) for row in rows}
    targets = []
    seen = set()
    for relation in read_relations():
        holder = relation.get("holder") or {}
        if relation.get("released") or (holder.get("harness"), holder.get("sid")) != (harness, session_id):
            continue
        for target in relation.get("targets") or ():
            h, sid, name = target.get("harness"), target.get("session_id"), target.get("name")
            if target.get("source") not in {"start", "watch"}:
                continue
            if (sid and (h, sid) in keys) or (not sid and name and (h, name) in names):
                continue
            # Known native metadata resolves it (`role_targets` reads the same
            # rows), so it is not unresolved.
            if sid and _native_role_sessions({(h, sid): {}}, rows):
                continue
            key = (h, sid, name, target.get("pane"))
            if key not in seen:
                seen.add(key)
                targets.append(dict(target, unresolved=True))
    return targets


def role_flag(harness, session_id, *, aliases=(), markers=None, cwd=None, sessions=None,
              _targets=None, _relations=None, observation=None):
    """One display decision: exact self-role evidence or same-repository targets.

    The CLI's unknown/- sentinel is a flag on the current session, never a
    relationship target. Aliases must come from the caller's confirmed native
    clear history, just as in ``role_targets``; marker history creates no rows.
    """
    if not session_id:
        return False
    if markers is None:
        markers = read_markers()
    relations = read_relations() if _relations is None else _relations
    mod = _peer_message_module()
    evidence = getattr(mod, "steward_evidence_targets", None) if mod is not None else None
    if evidence is None:
        return False
    harness = str(harness or "").lower()
    end_proof = getattr(mod, "steward_session_end_proof", None)
    if end_proof is not None and end_proof(harness, session_id, observation=observation) == "ended":
        return False
    for sid in (session_id, *aliases):
        marker = markers.get((harness, sid))
        if (not isinstance(marker, dict) or marker.get("session_id") != sid
                or marker.get("harness", harness) != harness):
            continue
        if any(target.get("source") == "explicit" and target.get("kind") == "explicit"
               and target.get("harness") == "unknown" and target.get("name") == "-"
               and target.get("session_id") is None and not target.get("pane")
               for target in evidence(marker)):
            return True
    for relation in relations:
        if relation.get("released") is True:
            continue
        holder = relation.get("holder") or {}
        if (holder.get("harness") == harness and holder.get("sid") in {session_id, *aliases}
                and any(target.get("source") == "explicit" and target.get("kind") == "explicit"
                        and target.get("harness") == "unknown" and target.get("name") == "-"
                        and target.get("session_id") is None and not target.get("pane")
                        for target in relation.get("targets") or ())):
            return True
    targets = _targets if _targets is not None else role_targets(
        harness, session_id, aliases=aliases, markers=markers, cwd=cwd, sessions=sessions,
        _relations=relations)
    return bool(targets)


# --- per-repository supervision count (grant limit + Fleet display) -----------------

_DEFAULT_MAX_SUPERVISORS = 2
_dispatch_defaults_module = None


def _steward_limit():
    """``steward.max_supervisors_per_repo`` from the one policy reader; the shipped
    default when the settings cannot be read (no bypass of the limit)."""
    global _dispatch_defaults_module
    try:
        if _dispatch_defaults_module is None:
            import importlib.util
            path = Path(__file__).resolve().parents[3] / "utilities" / "dispatch-defaults.py"
            spec = importlib.util.spec_from_file_location("dispatch_defaults_policy", str(path))
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            _dispatch_defaults_module = module
        policy, _warnings = _dispatch_defaults_module.load_steward_policy()
        return int(policy["max_supervisors_per_repo"])
    except Exception:
        return _DEFAULT_MAX_SUPERVISORS


def _registry_record(harness, session_id, observation=None):
    if isinstance(observation, _EndObservation):
        return (observation.registry(harness) or {}).get(session_id)
    from .. import session_registry
    try:
        entries = os.listdir(session_registry._dir_for(harness))
    except (OSError, ValueError):
        return None
    for entry in entries:
        if not entry.endswith(".json") or not entry[:-5].isdigit():
            continue
        record = session_registry.read(harness, int(entry[:-5]))
        if record and record.get("sessionId") == session_id:
            return record
    return None


def _utility(name):
    """A module of ``utilities/``, which this package does not have on its path by itself."""
    import importlib
    import sys
    utilities = str(_utilities_dir())
    if utilities not in sys.path:
        sys.path.insert(0, utilities)
    return importlib.import_module(name)


class _EndObservation:
    """One pass's reading of the live Claude/Codex/OpenCode session holders, taken lazily
    and at most once per harness, so a pass whose holders all have herdr rows reads no
    /proc."""

    def __init__(self):
        self._seen = {}

    def _once(self, harness, read):
        if harness not in self._seen:
            try:
                self._seen[harness] = read()
            except Exception:
                self._seen[harness] = None
        return self._seen[harness]

    def claude(self):
        return self._once("claude", lambda: _utility("recipient_lifetime").RecipientCensus())

    def codex(self):
        from . import codex
        return self._once("codex", codex.open_rollout_sessions)

    def opencode(self):
        from . import opencode
        return self._once("opencode", opencode.session_visibility)

    def gone(self, harness, session_id):
        """Whether no process holds the session under a complete reading and no
        conversation of it is left on this server."""
        def read():
            if harness == "claude":
                census = self.claude()
                if census is None or not census.unheld(session_id):
                    return False
            elif harness in ("codex", "opencode"):
                seen = self.codex() if harness == "codex" else self.opencode()
                if (not seen or not seen["complete"]
                        or session_id in seen["open" if harness == "codex" else "visible"]):
                    return False
                if harness == "opencode":
                    from . import opencode
                    return opencode.session_absent(session_id)
            else:
                return False
            import recipient_lifetime
            return recipient_lifetime.conversation_absent(harness, session_id)
        return self._once(("gone", harness, session_id), read) is True

    def windows(self, harness):
        """``{native pid: sid}``: the conversation each open Hearting window of this harness shows now."""
        def read():
            return {row["native_pid"]: row["sid"] for row in _utility("session_shell").bindings(harness=harness)
                    if row["sid"] != "-"}       # "-": it shows none yet
        return self._once(("windows", harness), read) or {}

    def window(self, harness, session_id):
        """Whether an open window shows this conversation now.

        A Hearting window says itself which one it shows, for every harness; a Claude window whose conversation went
        on under another id still names the old one, which the Claude census tells. A Codex TUI in no such window is
        named by the app-server for each thread it opened (``codex.process_for_thread``), so the one its ``/new`` left
        counts no more once a confirmed replacement of it is there too."""
        def read():
            windows = self.windows(harness)
            if session_id in windows.values():
                census = self.claude() if harness == "claude" else None
                return census is None or census.state("claude", session_id) != "ended"
            if harness != "codex":
                return False
            from . import codex
            owner = codex.process_for_thread(session_id)
            if owner is None:
                return session_id in (self.codex() or {}).get("open", ()) and session_id in self.codex_tuis()
            if owner[0] in windows:             # that window shows another one
                return False
            replaced_by, state = _utility("dispatch_seat_handover").chain_end(harness, session_id)
            return state != "successor" or codex.process_for_thread(replaced_by) != owner
        return self._once(("window", harness, session_id), read) is True

    def codex_tuis(self):
        """The conversations Codex TUIs without an app-server hold open themselves."""
        def read():
            from . import codex, procscan
            return {sid for pid in procscan._visible_pids() or () if codex._live_tui_start(pid)
                    for sid in codex.threads_of_process(pid, None)}
        return self._once("codex-tuis", read) or set()

    def registry(self, harness):
        def read():
            records = {}
            observed = _registry_records(harness)
            if observed is None:
                return None
            for record in observed:
                if record.get('sessionId'):
                    records.setdefault(record['sessionId'], record)
            return records
        return self._once(('registry', harness), read)


def end_observation():
    """A fresh per-pass observation for ``session_liveness(..., observation=...)``."""
    return _EndObservation()


def _process_proof(harness, session_id, observation):
    """``"live"`` | ``"ended"`` | ``"unknown"`` from the runtime's own session-ownership
    proof, read backwards: a Claude session no live Claude process claims (registry, exact
    tap, launch argument) under a complete census while it exists in native
    history/transcripts, a Codex rollout nobody holds open, or an OpenCode session no
    client shows and no running runtime can still be running. Only a complete observation
    can say ``ended``, except an unshown OpenCode session last written before this boot;
    an unreadable table or a PID namespace that hides processes is ``unknown``."""
    try:
        if harness == "claude":
            census = observation.claude()
            if census is None:
                return "unknown"
            return {"alive": "live", "ended": "ended"}.get(
                census.state("claude", session_id), "unknown")
        if harness == "codex":
            seen = observation.codex()
            if not seen:
                return "unknown"
            if session_id in seen["open"]:
                return "live"
            if not seen["complete"]:
                return "unknown"
            from . import codex
            return "ended" if codex.rollout_exists_for_session_id(session_id) else "unknown"
        seen = observation.opencode()
        if not seen:
            return "unknown"
        if session_id in seen["visible"]:
            return "live"
        from . import opencode
        activity = opencode.session_activity(session_id)
        if activity is None:
            return "unknown"
        updated, idle = activity
        if seen.get("boot_ms") is not None and updated < seen["boot_ms"]:
            return "ended"  # the boot fence the marker's own process proof uses
        if not seen["complete"]:
            return "unknown"
        started = seen["earliest_start_ms"]
        if started is None or updated < started or (idle is not None and idle >= updated):
            return "ended"
    except Exception:
        pass
    return "unknown"


def window_shows(harness, session_id, *, observation=None):
    """Whether an open window shows this conversation now, whatever was written about it before.

    A window Hearting does not run is its process's, for Claude and OpenCode: ``other_session_process_live`` and
    ``_process_proof`` read that one."""
    return (end_observation() if observation is None else observation).window(harness, session_id)


def other_session_process_live(harness, session_id, ended_process, *, observation=None):
    """Positive ownership outside the process named by a lifetime receipt.

    A stale claim from the exiting process (including a /resume elsewhere) is
    not a second holder. The native census implementations remain unchanged.
    """
    from . import liveness, procscan
    observation = end_observation() if observation is None else observation
    ended_process = ended_process if isinstance(ended_process, dict) else {}
    try:
        mod = _peer_message_module()
        context = mod._steward_process_context()
        same_context = all(ended_process.get(key) == value for key, value in context.items())
    except (OSError, AttributeError):
        same_context = False

    def other(pid, birth):
        return not (same_context and pid == ended_process.get("pid")
                    and str(birth) == ended_process.get("pid_start"))

    # Read every record: the first SID match may be the exiting process itself.
    for record in _registry_records(harness) or ():
        pid, birth = record.get("pid"), record.get("procStart")
        if (record.get("sessionId") == session_id and record.get("status") != "exited"
                and type(pid) is int and birth and other(pid, birth)):
            alive, match = liveness._proc_evidence(pid, birth)
            if alive and match is True:
                return True
    if _process_proof(harness, session_id, observation) != "live":
        return False
    # An unbound/legacy receipt cannot disprove a current native holder.
    if not same_context:
        return True
    alive, match = liveness._proc_evidence(ended_process.get("pid"), ended_process.get("pid_start"))
    if not alive or match is False:
        return True
    pids = procscan._visible_pids()
    if pids is None:
        return False
    if harness == "opencode":
        from . import opencode
        seen = opencode.session_visibility(pids=[pid for pid in pids
            if other(pid, procscan.read_proc_start(pid))])
        return bool(seen and session_id in seen["visible"])
    if harness == "claude":
        import claude_process_identity as identity
        # The census supplies session-level evidence. Resolve its other process
        # claims with the same native/argv/tap readers, excluding this birth.
        for pid in pids:
            process = identity.observe_process(pid)
            if not process or process["kind"] != "runtime" or not other(pid, process["proc_start"]):
                continue
            env = procscan.read_environ(pid)
            home = env.get("CLAUDE_CONFIG_DIR") or str(Path(env.get("HOME", "")) / ".claude")
            if not Path(home).is_absolute():
                continue
            try:
                native, valid = identity._native_session_claim(Path(home), str(pid), process["proc_start"])
                claims = identity._argument_sessions(process["argv"])
                if valid:
                    claims.update(identity.tap_sids_by_pid(home, pid, process["proc_start"]))
                    if native:
                        claims.add(native)
                if session_id in claims and identity.observe_process(pid) == process:
                    return True
            except (OSError, ValueError):
                continue
    return False


def session_liveness(harness, session_id, *, agents=None, observation=None):
    """``"live"`` | ``"ended"`` | ``"unknown"``. Only proof of exit says ``ended``, and never of a
    session an open window shows (``window_shows``): a herdr row means live; Claude, Codex and
    OpenCode then answer from the processes that hold the session (``_process_proof``); otherwise
    the registry record's process is checked (dead pid, recycled pid, or an ``exited`` status).
    Anything unobserved is ``unknown``; the per-repository count takes only ``live``."""
    harness = str(harness or "").lower()
    if not session_id:
        return "unknown"
    observation = end_observation() if observation is None else observation
    mod = _peer_message_module()
    end_proof = getattr(mod, "steward_session_end_proof", None)
    if end_proof is not None:
        proof = end_proof(harness, session_id, observation=observation)
        if proof in {"live", "ended"}:
            return proof
    if agents is None:
        try:
            from . import herdr
            agents = herdr.list_agents()
        except Exception:
            agents = None
    for agent in agents or ():
        identity = agent.get("agent_session") or {}
        if (str(agent.get("agent") or "").lower() == harness and isinstance(identity, dict)
                and identity.get("value") == session_id):
            return "live"
    if harness in ("claude", "codex", "opencode"):
        proof = _process_proof(harness, session_id, observation)
        if proof == "live":
            return "live"
        if proof == "ended" and _registry_record(harness, session_id, observation) is None:
            return "live" if window_shows(harness, session_id, observation=observation) else "ended"
    try:
        record = _registry_record(harness, session_id, observation)
        if record is None:
            return "unknown"
        pid = record.get("pid")
        if isinstance(pid, bool) or not isinstance(pid, int):
            return "unknown"
        from . import liveness
        alive, match = liveness._proc_evidence(pid, record.get("procStart"))
    except Exception:
        return "unknown"
    ended = record.get("status") == "exited" or not alive or match is False
    return "live" if not ended or window_shows(harness, session_id, observation=observation) else "ended"


def repository_for_session(harness, session_id, *, sessions=None, _cwds_by_session=None):
    """Canonical repository key of one session, or ``None``. The cwd comes from the
    session's own row (herdr/registry/native metadata) and only when it is a single
    value; the process cwd is never a substitute."""
    harness = str(harness or "").lower()
    if not session_id:
        return None
    rows = _projection_sessions() if sessions is None else list(sessions)
    key = (harness, session_id)
    indexed = _cwds_by_session is not None and key in _cwds_by_session
    cwds = (set(_cwds_by_session[key]) if indexed else
            {row.cwd for row in rows if getattr(row, "cwd", None) and key in _session_keys(row)})
    if not cwds and not indexed:
        cwds = {row.cwd for row in _native_role_sessions({(harness, session_id): {}}, rows)
                if row.harness == harness and row.session_id == session_id}
    return _repository_key(cwds.pop()) if len(cwds) == 1 else None


def _repository_cwds_for_pass(holders, rows):
    """Batch the same alias joins/native misses instead of rescanning per holder."""
    wanted = set(holders)
    if len(wanted) > 512:
        return None
    cwds = {key: set() for key in wanted}
    for row in rows:
        if getattr(row, 'cwd', None):
            for key in _session_keys(row):
                if key in cwds:
                    cwds[key].add(row.cwd)
    missing = {key: {} for key, directories in cwds.items() if not directories}
    if missing:
        for row in _native_role_sessions(missing, rows):
            key = row.harness, row.session_id
            if key in missing:
                cwds[key].add(row.cwd)
    index = ProjectionCache(max_entries=512, max_bytes=128 * 1024)
    for key, directories in cwds.items():
        index[key] = frozenset(directories)
    return index


def _context_rows(markers, relations, sessions):
    rows = _projection_sessions() if sessions is None else list(sessions)
    return rows + _native_role_sessions(markers, rows, relations)


def _holder_name(harness, session_id, rows):
    for row in rows:
        if (harness, session_id) in _session_keys(row):
            name = getattr(row, "runtime_name", None) or getattr(row, "_herdr_name", None)
            if name:
                return name
    try:
        from . import dispatch
        if dispatch._COLLECTION_INPUTS.get() is not None:
            for record in _registry_records(harness) or ():
                if record.get('sessionId') == session_id:
                    name = record.get('name')
                    return name if isinstance(name, str) and name else None
            return None
        from .. import session_registry
        return session_registry.name_for_session_id(session_id, harness)
    except Exception:
        return None


def _repo_holders(repository_key, *, markers=None, relations=None, sessions=None, agents=None,
                  observation=None, _rows=None, _read=None):
    """Distinct current holders attributed to ``repository_key``.

    A holder belongs to the repository when its role shows there (``basis="role"``,
    the Fleet flag rule) or its marker recorded the repository at grant time
    (``basis="grant"``) while no row says otherwise. Only a session seen open
    (``liveness == "live"``) is ``counted``; an ended or unobserved one is listed and
    takes no place (the limit bounds what open stewards run; passing beats blocking)."""
    if not repository_key:
        return []
    markers = read_markers() if markers is None else markers
    relations = read_relations() if relations is None else relations
    mod = _peer_message_module()
    evidence = getattr(mod, "steward_evidence_targets", None) if mod is not None else None
    if evidence is None:
        return []
    rows = (_read["rows"] if _read is not None else
            _context_rows(markers, relations, sessions) if _rows is None else _rows)
    winners = (_read["winners"] if _read is not None else
               _role_winners(markers, rows, evidence, relations))
    if agents is None:
        try:
            from . import herdr
            agents = herdr.list_agents()
        except Exception:
            agents = None
    out, seen = [], set()
    for relation in relations:
        if relation.get("released") is True:
            continue
        holder = relation.get("holder") or {}
        harness = str(holder.get("harness") or "").lower()
        sid = holder.get("sid")
        if not sid or (harness, sid) in seen:
            continue
        row_repository = (_read["repositories"].get((harness, sid)) if _read is not None else
                          repository_for_session(harness, sid, sessions=rows))
        basis = None
        if row_repository == repository_key and role_flag(
                harness, sid, markers=markers, sessions=rows, _relations=relations,
                _targets=_owner_targets(winners, harness, sid)):
            basis = "role"
        elif row_repository is None or row_repository == repository_key:
            origin = relation.get("origin") or {}
            for owner in ((str(origin.get("harness") or "").lower(), origin.get("sid")), (harness, sid)):
                marker = markers.get(owner)
                if isinstance(marker, dict) and marker.get("repository") == repository_key:
                    basis = "grant"
                    break
        if basis is None:
            continue
        seen.add((harness, sid))
        liveness = session_liveness(harness, sid, agents=agents, observation=observation)
        origin = relation.get("origin") or {}
        marker = (markers.get((harness, sid)) or
                  markers.get((str(origin.get("harness") or "").lower(), origin.get("sid"))) or {})
        out.append({"harness": harness, "session_id": sid,
                    "name": _holder_name(harness, sid, rows), "liveness": liveness,
                    "basis": basis, "counted": liveness == "live",
                    "last_activity": marker.get("updated") or marker.get("since"),
                    "activity_basis": "role-marker",
                    "count_reason": "not-seen-open" if liveness == "unknown" else liveness})
    return out


def repo_supervision(cwd=None, *, repository_key=None, limit=None, markers=None, relations=None,
                     sessions=None, agents=None, observation=None, _read=None):
    """The one count of current supervisors in a repository (linked worktrees fold
    into their primary): the holders seen open. The grant limit and the Fleet display
    both call this."""
    key = repository_key or _repository_key(cwd)
    limit = _steward_limit() if limit is None else limit
    holders = _repo_holders(key, markers=markers, relations=relations, sessions=sessions,
                            agents=agents,
                            _read=_read,
                            observation=end_observation() if observation is None else observation)
    counted = sum(1 for holder in holders if holder["counted"])
    return {"repository": Path(key).parent.name if key else None, "repository_key": key,
            "holders": holders, "counted": counted, "limit": limit,
            "over_limit": counted > limit}


def supervision_by_repository(sessions=None, *, limit=None, markers=None, relations=None,
                              agents=None, observation=None):
    """``{repository_key: repo_supervision(...)}`` for every repository that has a
    holder; a thin loop with no counting rule of its own."""
    markers = read_markers() if markers is None else markers
    relations = read_relations() if relations is None else relations
    rows = _context_rows(markers, relations, sessions)
    observation = end_observation() if observation is None else observation
    mod = _peer_message_module()
    evidence = getattr(mod, "steward_evidence_targets", None) if mod is not None else None
    read = {"rows": rows, "repositories": {},
            "winners": _role_winners(markers, rows, evidence, relations) if evidence else {}}
    from . import dispatch
    scope = dispatch._COLLECTION_INPUTS.get()
    repository_options = {}
    if scope is not None:
        holders = {(str(holder.get('harness') or '').lower(), holder.get('sid'))
                   for relation in relations if relation.get('released') is not True
                   and (holder := relation.get('holder') or {}).get('sid')}
        index = _repository_cwds_for_pass(holders, rows)
        if index is not None:
            repository_options['_cwds_by_session'] = index
            scope[('steward-repository-cwds',)] = index
    keys = set()
    for relation in relations:
        if relation.get("released") is True:
            continue
        holder = relation.get("holder") or {}
        harness = str(holder.get("harness") or "").lower()
        sid = holder.get("sid")
        if not sid:
            continue
        holder_key = (harness, sid)
        if holder_key not in read["repositories"]:
            read["repositories"][holder_key] = repository_for_session(
                harness, sid, sessions=rows, **repository_options)
        key = read["repositories"][holder_key]
        if key is None:
            origin = relation.get("origin") or {}
            for owner in ((str(origin.get("harness") or "").lower(), origin.get("sid")), (harness, sid)):
                marker = markers.get(owner)
                if isinstance(marker, dict) and marker.get("repository"):
                    key = marker["repository"]
                    break
        if key:
            keys.add(key)
    return {key: repo_supervision(repository_key=key, limit=limit, markers=markers,
                                  relations=relations, sessions=rows, agents=agents,
                                  observation=observation, _read=read)
            for key in sorted(keys)}


# The board-wide census from the last collection pass. The MODELS view reads this
# instead of rereading markers, relations and the registry on every draw.
_last_supervision = None


def last_supervision():
    """``supervision_by_repository`` from the last ``enrich`` pass; ``None`` before one ran."""
    return _last_supervision


def _record_supervision(context, markers, relations, *, observation=None):
    global _last_supervision
    if not relations:
        _last_supervision = {}
        return
    try:
        from . import herdr
        agents = herdr.list_agents()
    except Exception:
        agents = None
    try:
        _last_supervision = supervision_by_repository(
            context, limit=_steward_limit(), markers=markers, relations=relations, agents=agents,
            observation=end_observation() if observation is None else observation)
    except Exception:
        _last_supervision = None


def enrich(sessions, markers=None, *, record_supervision=True):
    for s in sessions:
        s.steward = False
        s.steward_targets = s.steward_parents = None
    if markers is None:
        markers = read_markers()
    relations = read_relations()
    if not markers and not relations:
        if record_supervision:
            _record_supervision((), markers, relations)
        return
    # Reuse registry history for ended targets, but never overrule current rows.
    current_keys = {key for s in sessions for key in _session_keys(s)}
    context = list(sessions) + [s for s in _registry_sessions()
                                if not current_keys.intersection(_session_keys(s))]
    context += _native_role_sessions(markers, context, relations)
    observation = end_observation()
    if record_supervision:
        _record_supervision(context, markers, relations, observation=observation)
    mod = _peer_message_module()
    evidence = getattr(mod, "steward_evidence_targets", None) if mod is not None else None
    if evidence is None:
        return
    winners = _role_winners(markers, context, evidence, relations, foreign=True)
    # target key → the stewards that named it. Built from the SAME evidence entries the
    # forward projection uses, so "who watches me" can never claim a relation that the
    # steward's own row does not also show.
    parents_by_key = {}
    for s in sessions:
        keys = _session_keys(s)
        targets = role_targets(s.harness, s.session_id, markers=markers,
                               aliases=[sid for _harness, sid in keys[1:]],
                               cwd=getattr(s, "cwd", None), sessions=context, _winners=winners,
                               _relations=relations)
        s.steward = role_flag(s.harness, s.session_id, markers=markers,
                              aliases=[sid for _harness, sid in keys[1:]], _targets=targets,
                              _relations=relations, observation=observation)
        if not targets:
            continue
        # `steward_evidence_targets` returns oldest-first — the stable order the
        # renderer's front-preserving +N fold relies on.
        s.steward_targets = list(targets)
        for target in targets:
            target_sid = target.get("session_id")
            if not target_sid:
                continue
            parent = {"harness": str(getattr(s, "harness", "") or "").lower(),
                      "session_id": getattr(s, "session_id", None),
                      "name": getattr(s, "runtime_name", None) or getattr(s, "slug", None),
                      "source": target.get("source"), "ts": target.get("ts")}
            key = (str(target.get("harness") or "").lower(), target_sid)
            parents_by_key.setdefault(key, []).append(parent)
    if not parents_by_key:
        return
    for s in sessions:
        parents = []
        seen = set()
        for key in _session_keys(s):
            for parent in parents_by_key.get(key, ()):
                identity = (parent["harness"], parent["session_id"])
                if identity in seen or identity == (str(getattr(s, "harness", "") or "").lower(),
                                                    getattr(s, "session_id", None)):
                    continue      # a session is never its own supervisor
                seen.add(identity)
                parents.append(parent)
        if parents:
            s.steward_parents = parents
