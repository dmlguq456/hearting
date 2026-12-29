"""Small, shared live-session number assignments; runtime identity stays untouched."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
import tempfile
import time

_HEX = re.compile(r"^[0-9a-f]{2}$")


def _path():
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "agent-fleet/tag-assignments.json"


def _read(path):
    return _parse(path.read_text(encoding="utf-8"))


def _parse(text):
    data = json.loads(text)
    if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("assignments"), list):
        raise ValueError("invalid tag assignments")
    rows = {}
    for row in data["assignments"]:
        if not isinstance(row, dict):
            raise ValueError("invalid tag assignment")
        key = (row.get("harness"), row.get("session_id"))
        seen = row.get("first_seen")
        started = row.get("started_at")
        revision = row.get("observation_revision", 0)
        if (key[0] not in {"claude", "codex", "opencode"}
                or not isinstance(key[1], str) or not key[1]
                or not isinstance(row.get("tag"), str) or not _HEX.fullmatch(row["tag"])
                or not isinstance(seen, (int, float)) or isinstance(seen, bool) or not math.isfinite(seen)
                or not isinstance(started, (int, float)) or isinstance(started, bool) or not math.isfinite(started)
                or not isinstance(revision, int) or isinstance(revision, bool) or revision < 0
                or key in rows):
            raise ValueError("invalid tag assignment")
        rows[key] = row
    claimed = {}
    for key, row in rows.items():
        prior = claimed.get(row["tag"])
        # Older versions wrote duplicate Claude suffixes. Read them so the
        # existing writer can repair them; no new snapshot keeps duplicates.
        if prior and (key[0] != "claude" or prior[0] != "claude"):
            raise ValueError("duplicate mutable tag assignment")
        claimed[row["tag"]] = key
    return rows


def assigned_tag(harness, sid):
    """Read a confirmed snapshot row without allocation, discovery or locking."""
    return assigned_tags()(harness, sid)


def assigned_tags():
    """``assigned_tag`` for many sessions from one read of the snapshot (12-11: a pass that looks up several sessions reads the
    file once): a function of ``(harness, sid)`` that answers the confirmed row's tag or None."""
    try:
        rows = _read(_path())
    except (OSError, ValueError, TypeError):
        rows = {}

    def tag(harness, sid):
        try:
            row = rows.get((harness, sid))
            if row is None:
                return None
            # Until normal allocation repairs a legacy collision, only its oldest
            # owner is addressable. A reader never publishes two owners of a tag.
            owner = min((r for r in rows.values() if r["tag"] == row["tag"]), key=_order)
            return row["tag"] if owner is row else None
        except (ValueError, TypeError):
            return None
    return tag


def tag_holders():
    """``{number: (harness, session id, since)}`` of the confirmed snapshot: who holds each number now and since when (a session
    that continued a seat's number holds it since the seat had it)."""
    try:
        rows = sorted(_read(_path()).values(), key=_order)
    except (OSError, ValueError, TypeError):
        return {}
    holders = {}
    for row in rows:
        holders.setdefault(row["tag"], (row["harness"], row["session_id"], row["first_seen"]))
    return holders


def _order(row):
    return row["first_seen"], row["started_at"], row["harness"], row["session_id"]


def _held(row):
    """Numbers a live session moved off to follow its name: its earlier addresses stay its own."""
    held = row.get("held")
    return [tag for tag in held if isinstance(tag, str) and _HEX.fullmatch(tag)] if isinstance(held, list) else []


def _started(harness, sid, started=None):
    if isinstance(started, (int, float)) and not isinstance(started, bool) and math.isfinite(started):
        return started
    # Codex thread UUIDv7 encodes creation milliseconds. This also orders the
    # pre-install same-hash pair when Herdr exposes no creation timestamp.
    if harness == "codex" and re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[0-9a-f-]{18}", sid):
        return int(sid[:8] + sid[9:13], 16) / 1000
    return time.time()


def _parked(sessions):
    """``{viewer key: held key}`` for every window Fleet's rows show merged into the session it holds.

    The pass's one decision, carried by the merged row (``collectors.merge_parked_viewers`` sets
    ``_parked_viewer``): while it holds, the window's old id is not an observation of a session.
    The held session does not inherit the window's number: it takes its own new one from the
    start, and the window's number stays reserved for the window's next session. A link the merge
    refused (a second row, a row of another process start) is no decision here either."""
    return {(sess.harness, viewer): (sess.harness, sess.session_id) for sess in sessions
            for viewer in (getattr(sess, "_parked_viewer", None),)
            if viewer and getattr(sess, "session_id", None) and sess.harness == "claude"}


def _inventory(sessions):
    from .session_handle import _claude_tag_candidate, derived_tag
    from .collectors.herdr import list_agents
    from . import session_registry
    from .collectors.procscan import read_proc_start, same_start
    live = {}
    claude_processes = {}
    viewers = _parked(sessions)
    for sess in sessions:
        harness, sid = sess.harness, getattr(sess, "session_id", None)
        if harness not in {"claude", "codex", "opencode"} or not isinstance(sid, str) or not sid:
            continue
        key = (harness, sid)
        if key in viewers:
            continue
        row = {"harness": harness, "session_id": sid,
               "started_at": _started(harness, sid, getattr(sess, "started_at", None)),
               "pid": getattr(sess, "pid", None), "proc_start": getattr(sess, "proc_start", None)}
        if harness == "claude":
            row["tag"] = getattr(sess, "session_tag", None) or _claude_tag_candidate(sid)
            if row["pid"] and row["proc_start"]:
                claude_processes.setdefault(key, set()).add((str(row["pid"]), str(row["proc_start"])))
        live[key] = row
    # Native/managed registry evidence also reserves sessions outside Herdr or
    # a harness-filtered collection. PID/start agreement prevents recycled PIDs.
    for harness in ("claude", "codex", "opencode"):
        directory = Path(session_registry._dir_for(harness))
        for path in directory.glob("*.json"):
            if not path.stem.isdecimal():
                continue
            pid = int(path.stem)
            record = session_registry.read(harness, pid)
            start = read_proc_start(pid)
            if not record or start is None or record.get("status") == "exited":
                continue
            if harness != "claude" and record.get("procStart") is None:
                continue
            if record.get("procStart") is not None and not same_start(str(record["procStart"]), str(start)):
                continue
            sid = record.get("sessionId")
            if not isinstance(sid, str) or not sid:
                continue
            key = (harness, sid)
            if key not in viewers:
                row = live.setdefault(key, {"harness": harness, "session_id": sid,
                                      "started_at": _started(harness, sid, session_registry._ms_to_sec(record.get("startedAt")))})
                # Only a record that carries its start time confirms the row's process.
                row.update(pid=pid, proc_start=start, proc_confirmed=record.get("procStart") is not None)
                if harness == "claude":
                    if record.get("procStart") is not None:
                        claude_processes.setdefault(key, set()).add((str(pid), str(start)))
                    if not row.get("tag"):
                        row["tag"] = _claude_tag_candidate(sid)
            # The session list shows this window as `<folder>-<xx>`: Claude names an interactive
            # process once, when it registers, and keeps that name across /clear, compaction and
            # an in-process resume. Only a record carrying this process's start time counts. A
            # window sent to the background names no one meanwhile: the held session has its own
            # number and the window's name waits for the window's next session.
            named = live.get(key)
            tag = derived_tag(record.get("name")) if record.get("nameSource") == "derived" else None
            if (harness == "claude" and named is not None and tag and record.get("kind") == "interactive"
                    and record.get("procStart") is not None
                    and key not in viewers.values()):
                bundle = (tag, str(pid), str(start))   # the name with the process that bears it
                named["_registered"] = bundle if named.get("_registered", bundle) == bundle else ""
    for key, processes in claude_processes.items():
        # A merged background row already has a specific naming process chosen by #1849.
        if len(processes) > 1 and key not in viewers.values():
            live[key].pop("_registered", None)
    agents = list_agents()
    for agent in agents or []:
        identity = agent.get("agent_session") or {}
        if not isinstance(identity, dict) or identity.get("kind") != "id":
            continue
        harness, sid = agent.get("agent"), identity.get("value")
        if (harness, sid) in viewers:
            # The window's pane shows the held session now: its number lives on that pane.
            held = live.get(viewers[(harness, sid)])
            if held is not None and agent.get("pane_id"):
                held["pane_id"] = agent.get("pane_id")
            continue
        if harness not in {"claude", "codex", "opencode"} or not isinstance(sid, str) or not sid:
            continue
        row = live.setdefault((harness, sid), {"harness": harness, "session_id": sid,
                              "started_at": _started(harness, sid)})
        row["pane_id"] = agent.get("pane_id")
        if harness == "claude" and not row.get("tag"):
            row["tag"] = _claude_tag_candidate(sid)
    return live, agents


def _keep(row, agents):
    """Release only proven exited reservations, never uncertain live processes."""
    pid, start = row.get("pid"), row.get("proc_start")
    if pid and start:
        from .collectors.procscan import read_proc_start, is_terminal_state, pid_visible
        actual = read_proc_start(pid)
        if actual is not None:
            return str(actual) == str(start)
        return pid_visible(pid) and not is_terminal_state(pid)
    if agents is None or not row.get("pane_id"):
        return True
    unknown = False
    for agent in agents:
        identity = agent.get("agent_session") or {}
        sid = identity.get("value") if isinstance(identity, dict) and identity.get("kind") == "id" else None
        if not isinstance(sid, str) or not sid:
            sid = None
        same_harness = agent.get("agent") == row["harness"]
        if same_harness and agent.get("pane_id") and sid is None:
            unknown = True
        if agent.get("pane_id") == row["pane_id"]:
            # A present pane without native identity is not an observed exit.
            if same_harness and (sid is None or sid == row["session_id"]):
                return True
    # An uncertain same-harness pane may be the session after a pane move.
    # This reserves its number only; it does not attribute that pane to a SID.
    return unknown


def assign(sessions):
    """Collect normal inventory before attempting the nonblocking shared writer.

    Once the numbers are published and the lock released, a pane header that still shows
    another number is redrawn (``herdr_projection.refresh_observed_tag_metadata``): only such
    panes, each re-checked right before its send, within a bounded time."""
    from . import session_registry
    try:
        try:
            baseline = _read(_path())
        except FileNotFoundError:
            baseline = {}
        live, agents = _inventory(sessions)
        viewers = _parked(sessions)
        carried = set()
        if viewers:
            with session_registry._STEADY_LOCK:
                carried = {held for (_, viewer), held in viewers.items()
                           if viewer in session_registry._STEADY_UNCONFIRMED}
        returned = _assign(live, agents, baseline=baseline,
                           viewers=viewers, carried=carried)
    except (OSError, ValueError, TypeError, ImportError):
        return []
    try:
        from .herdr_projection import refresh_observed_tag_metadata
        refresh_observed_tag_metadata(returned)
    except Exception:
        pass  # display only: a failed redraw never costs the pass its numbers
    return returned


def assign_observed(harness, sid, *, pane_id=None, pid=None, proc_start=None):
    """Attempt one already-proven native observation, without a native census.

    A narrow event proves no other session's absence. Keep every reservation and
    its evidence until the normal full inventory can establish an exit.
    """
    if harness not in {"claude", "codex", "opencode"} or not isinstance(sid, str) or not sid.strip():
        return None
    row = {"harness": harness, "session_id": sid, "started_at": _started(harness, sid)}
    row.update({key: value for key, value in
                (("pane_id", pane_id), ("pid", pid), ("proc_start", proc_start))
                if value is not None})
    if pid is not None and proc_start is not None:
        row["proc_confirmed"] = True   # a native report names its own process
    if harness == "claude":
        from .session_handle import _claude_tag_candidate
        row["tag"] = _claude_tag_candidate(sid)
    _assign({(harness, sid): row}, None, observed_only=True)
    return assigned_tag(harness, sid)


def inherit(harness, predecessor, successor, *, pane_id=None):
    """Give a recorded same-seat successor its predecessor's number.

    Callers pass only an edge Hearting already confirmed (a tidy clear or seat
    handover in one harness). Without a predecessor row nothing is inherited and
    normal allocation applies.
    """
    if (harness not in {"claude", "codex", "opencode"} or not isinstance(predecessor, str)
            or not isinstance(successor, str) or not predecessor or not successor
            or predecessor == successor):
        return None
    try:
        if (harness, predecessor) not in _read(_path()):
            return assigned_tag(harness, successor)  # nothing to continue, or already done
    except (OSError, ValueError, TypeError):
        return None
    row = {"harness": harness, "session_id": successor, "started_at": _started(harness, successor)}
    if pane_id is not None:
        row["pane_id"] = pane_id
    _assign({(harness, successor): row}, None, observed_only=True,
            lineage={(harness, successor): (harness, predecessor)})
    return assigned_tag(harness, successor)


def _continuations(live, observed, lineage):
    """Successor -> predecessors whose seat number it continues.

    Two records count: an explicit confirmed lineage edge, and one native process
    (same PID and start time) in the same pane now reporting a new session id
    while its earlier id is no longer observed. Anything less keeps a new number.
    """
    edges = {}
    for successor, predecessor in (lineage or {}).items():
        if successor in live and predecessor in live and predecessor not in observed \
                and successor[0] == predecessor[0]:
            edges.setdefault(successor, set()).add(predecessor)
    groups = {}
    for key, row in live.items():
        pid, start, pane = row.get("pid"), row.get("proc_start"), row.get("pane_id")
        if pid and start is not None and pane:
            groups.setdefault((key[0], str(pid), str(start), pane), []).append(key)
    for members in groups.values():
        current = [key for key in members if key in observed]
        earlier = [key for key in members if key not in observed]
        # One process can serve several sessions only as a shared server; then
        # no single successor is evident and nothing is inherited.
        if len(current) == 1 and earlier:
            edges.setdefault(current[0], set()).update(earlier)
    return edges


def _same_process(row, pid, start):
    """``row`` was stored from a record or native report of this very process (PID and start time)."""
    return row.get("proc_confirmed") is True and (str(row.get("pid")), str(row.get("proc_start"))) == (pid, start)


def _renumber(row, tag, keep=()):
    """Give ``row`` the number ``tag``; the numbers in ``keep`` (and its own) stay reserved for it."""
    held = sorted((set(_held(row)) | set(keep)) - {tag})
    row["tag"] = tag
    if held:
        row["held"] = held
    else:
        row.pop("held", None)


def _follow_registered_names(live, observed, registered, stored, protected, owner):
    """Give a Claude window's session the number of the name the session list shows for it.

    ``registered`` maps a session to its name suffix and the live process that bears it.
    Claude fixes that name when the process registers, while a stored number follows the session
    id: a resume in a new process,
    an in-process resume, or a number drawn before the record named the session leave the two
    apart. The number moves to the name's only when no stored session holds or keeps it, or its
    holder is this window's earlier session (same harness, its row confirmed in the very process
    that bears the name, not observed, no newer row than this census read), which retires and
    hands its seat evidence and its numbers over. A number the session owned (``owner``: the
    earliest stored row of a number) stays reserved for it (``held``) while it lives. A newer row
    (``protected``) is not this census's to rename. Among windows sharing a name, the one Fleet
    stored first takes its number."""
    for key in sorted((key for key, named in registered.items() if named and key in live
                       and key not in protected), key=lambda key: _order(live[key])):
        row, (named, pid, start) = live[key], registered[key]
        holders = [other for other, kept in live.items() if other != key
                   and (kept.get("tag") == named and other in stored or named in _held(kept))]
        if (row.get("tag") == named and not holders) or any(
                other in observed or other in protected or other[0] != key[0]
                or not _same_process(live[other], pid, start) for other in holders):
            continue
        if holders:
            # Binding publication can succeed while its narrow tag report misses the lock.
            from session_shell import bindings
            if any((str(binding["native_pid"]), str(binding["native_start"])) != (pid, start)
                   for harness, sid in holders for binding in bindings(harness=harness, sid=sid)):
                continue
        keep = [row["tag"]] if owner.get(row.get("tag")) == key else []
        for other in holders:
            earlier = live.pop(other)
            first = min(earlier, row, key=_order)
            row["first_seen"], row["started_at"] = first["first_seen"], first["started_at"]
            if row.get("pane_id") is None and earlier.get("pane_id") is not None:
                row["pane_id"] = earlier["pane_id"]
            keep += _held(earlier) + ([earlier["tag"]] if owner.get(earlier.get("tag")) == other else [])
        _renumber(row, named, keep)


def _assign(live, agents, *, observed_only=False, baseline=None, lineage=None, viewers=None, carried=()):
    """Reserve against the latest snapshot and persist atomically under one lock.

    The agents returned are the panes whose header shows an assigned number: a pane
    of a window in ``viewers`` ({viewer key: held key}) shows the held session's, and
    is returned with ``held_session`` naming it (the pane header reads that)."""
    from .session_handle import minted_tag
    registered = {key: row.pop("_registered", None) for key, row in live.items()}
    observed, protected = set(live), set()
    path = _path()
    try:
        import fcntl
        path.parent.mkdir(parents=True, exist_ok=True)
        with (path.parent / "tag-assignments.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                old = _read(path)
            except FileNotFoundError:
                old = {}
            baseline = baseline or {}
            if not observed_only:
                # A newer full writer's deletion wins over this stale census.
                for key in baseline.keys() - old.keys():
                    live.pop(key, None)
                    observed.discard(key)
            for key, row in old.items():
                # Only unchanged rows can be retired/refreshed by this census.
                # The row's revision also counts a report with unchanged pane/PID evidence.
                newer = not observed_only and row != baseline.get(key)
                if newer or (key not in live and (observed_only or _keep(row, agents))):
                    live[key] = row.copy()
                    if not observed_only:
                        observed.discard(key)
                    if newer:
                        protected.add(key)
            now = time.time()
            for key, row in live.items():
                previous = old.get(key, {})
                if previous:
                    # Missing fields in a narrow observation cannot erase prior
                    # PID/start/pane evidence or a confirmed reservation.
                    if observed_only:
                        row = {**previous, **{k: v for k, v in row.items() if v is not None}}
                        live[key] = row
                    row["started_at"] = previous["started_at"]
                row["first_seen"] = previous.get("first_seen", now)
                if key in observed and key not in carried:
                    # A real reaffirmation is newer even if pane/PID data match.
                    row["observation_revision"] = previous.get("observation_revision", 0) + 1
                elif "observation_revision" in previous:
                    # A parked link carried through a failed read keeps its last revision.
                    row["observation_revision"] = previous["observation_revision"]
                if previous:
                    row["tag"] = previous["tag"]
                    if _held(previous):
                        row["held"] = _held(previous)
                elif not _HEX.fullmatch(str(row.get("tag") or "")):
                    row["tag"] = minted_tag(row["session_id"])
            # The same seat keeps its number: the successor takes the number of
            # the earliest session it continues, and those ended ids retire.
            stored = set(old)
            for successor, predecessors in _continuations(live, observed, lineage).items():
                # A newer row (``protected``) is not this census's to retire or hand over; a new
                # successor waits for the next pass without a number rather than with a passing one.
                if successor not in live or protected & {successor, *predecessors}:
                    if successor not in old:
                        live.pop(successor, None)
                    continue
                chain = [live[key] for key in predecessors if key in live]
                if not chain:
                    continue
                first = min(chain + [live[successor]], key=_order)
                row = live[successor]
                for field in ("first_seen", "started_at"):
                    row[field] = first[field]
                _renumber(row, first["tag"], [tag for earlier in chain for tag in _held(earlier)])
                stored.add(successor)
                if row.get("pane_id") is None and chain[0].get("pane_id") is not None:
                    row["pane_id"] = chain[0]["pane_id"]
                for key in predecessors:
                    live.pop(key, None)
            # One owner per stored number, decided once before any name moves: the row that
            # keeps it in allocation order (a legacy Claude duplicate's earliest row).
            owner = {}
            for key in sorted(stored & live.keys(), key=lambda key: (key not in old, *_order(live[key]))):
                owner.setdefault(live[key].get("tag"), key)
            _follow_registered_names(live, observed, registered, stored, protected, owner)
            taken = set()
            held = {tag for row in live.values() for tag in _held(row)}
            movable = sorted(live.items(), key=lambda item: (0 if item[0] in old else 1, *_order(item[1])))
            # Reserve every surviving old number before placing newcomers or a
            # displaced number. A new hash must never evict an existing session,
            # nor take a number a live session moved off (its earlier address).
            displaced = []
            for key, row in movable:
                tag = row.get("tag")
                if tag and tag not in taken and (owner.get(tag) == key or tag not in held):
                    taken.add(tag)
                else:
                    displaced.append(row)
            taken |= held
            for row in displaced:
                base = int(row["tag"], 16)
                tag = next((f"{(base + step) % 256:02x}" for step in range(256)
                            if f"{(base + step) % 256:02x}" not in taken), None)
                if tag is None:
                    row.pop("tag", None)  # namespace exhausted: leave the number absent
                else:
                    row["tag"] = tag
                    taken.add(tag)
            rows = [row for row in live.values() if row.get("tag")]
            current = {(row["harness"], row["session_id"]): row for row in rows}
            if old != current or not path.exists():
                fd, temp = tempfile.mkstemp(prefix=".tag-assignments-", dir=path.parent)
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as output:
                        json.dump({"version": 1, "assignments": rows}, output, sort_keys=True)
                        output.flush()
                        os.fsync(output.fileno())
                    os.replace(temp, path)
                finally:
                    if os.path.exists(temp):
                        os.unlink(temp)
        assigned = {(row["harness"], row["session_id"]) for row in rows}
        viewers = viewers or {}

        returned = []
        for agent in agents or []:
            key = (agent.get("agent"), (agent.get("agent_session") or {}).get("value"))
            held = viewers.get(key)
            if (held or key) in assigned:
                returned.append(dict(agent, held_session=held[1]) if held else agent)
        return returned
    except (OSError, ValueError, TypeError, ImportError):
        return []  # observation must not block any session or consumer
