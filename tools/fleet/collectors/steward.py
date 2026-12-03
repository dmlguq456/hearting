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
relations still require metadata confirming the same repository; foreign and
unknown targets remain communication only.
"""
import os
import copy
import sqlite3
import threading
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from runtime_observation import ProjectionCache, retained_size, observe_once as _observe_once


def _peer_message_module():
    from . import peer_messages
    return peer_messages._load_peer_message()


def _utilities_dir():
    """The repository (or installed release) ``utilities`` directory."""
    return Path(__file__).resolve().parents[3] / "utilities"


def read_markers(*, strict=False):
    """``{(harness, session_id): marker}`` over every ledger root the board reads (the
    F-98d resolver chain plus each installed runtime's own root); empty on any failure."""
    mod = _peer_message_module()
    if mod is None:
        if strict:
            raise OSError("steward-reader-unavailable")
        return {}
    try:
        from . import peer_messages as _pm
        roots = _pm._state_roots()
    except Exception:
        if strict:
            raise
        roots = None
    try:
        return mod.read_steward_markers(roots or None, **({"strict": True} if strict else {})) or {}
    except Exception:
        if strict:
            raise
        return {}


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


def _repository_key(cwd):
    from ..gitinfo import resolve_gitdir
    from . import dispatch
    scope = dispatch._COLLECTION_INPUTS.get()
    key = ('steward-repository', cwd, resolve_gitdir)
    if scope is not None and key in scope:
        return scope[key]
    try:
        value = resolve_gitdir(cwd)[1] if cwd else None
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
    """Reuse native session metadata; no process, herdr or role probe."""
    rows = []
    for harness in ('claude', 'codex', 'opencode'):
        for record in _registry_records(harness) or ():
            if record and record.get("sessionId") and record.get("cwd"):
                rows.append(SimpleNamespace(harness=harness, session_id=record["sessionId"],
                                            cwd=record["cwd"], runtime_name=record.get("name")))
    return rows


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
            rows.append(SimpleNamespace(harness=harness, session_id=sid, cwd=cwd,
                                        _herdr_name=agent.get("name"),
                                        session_aliases=herdr.pane_session_aliases(harness, sid, pane, cwd),
                                        _gpu_session_aliases=herdr._clear_gpu_session_aliases(
                                            harness, sid, pane, cwd)))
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


def assignment_view():
    from steward_assignments import Assignments
    return Assignments()


def exact_repository(harness, session_id, rows):
    """Resolve repository proof without Fleet's display aliases."""
    repositories = {_repository_key(row.cwd) for row in rows
                    if (row.harness, row.session_id) == (harness, session_id) and row.cwd}
    return next(iter(repositories)) if len(repositories) == 1 else None


def _role_winners(markers, rows, evidence, relations=(), *, assigned=None):
    """Newest evidenced same-repo supervisor per canonical target; no marker mutation."""
    from .peer_messages import _parse_ts
    by_key, by_name, repos = {}, {}, {}
    for row in rows:
        repos[id(row)] = _repository_key(getattr(row, "cwd", None))
        for key in _session_keys(row):
            by_key.setdefault(key, []).append(row)
        for name in {getattr(row, "runtime_name", None), getattr(row, "_herdr_name", None)} - {None, ""}:
            by_name.setdefault((row.harness, name), []).append(row)

    def one(candidates):
        if any(not row.session_id for row in candidates):
            return None
        identities = {(row.harness, row.session_id) for row in candidates}
        repositories = {repos[id(row)] for row in candidates}
        if len(identities) != 1 or len(repositories) != 1 or None in repositories:
            return None
        address, repository = next(iter(identities)), next(iter(repositories))
        if assigned and assigned.covers(":".join(address), repository):
            return None
        return address, repository

    resolved = []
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
        if assigned and isinstance(marker, dict) and marker.get("repository") in assigned.repositories:
            continue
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
            harness = str(target.get("harness") or "").lower()
            sid = target.get("session_id")
            candidates = by_key.get((harness, sid), ()) if sid else by_name.get((harness, target.get("name")), ())
            child = one(candidates)
            if child is None or child[1] != parent[1]:
                continue
            resolved.append((parent[0], child[0], target))
    for relation in relations:
        if relation.get("released") is True:
            continue
        origin = relation.get("origin") or {}
        original = markers.get((origin.get("harness"), origin.get("sid"))) or {}
        if assigned and original.get("repository") in assigned.repositories:
            continue
        holder = relation.get("holder") or {}
        parent_key = (str(holder.get("harness") or "").lower(), holder.get("sid"))
        parent = one(by_key.get(parent_key, ()))
        if parent is None:
            continue
        for target in relation.get("targets") or ():
            harness = str(target.get("harness") or "").lower()
            sid = target.get("session_id")
            candidates = by_key.get((harness, sid), ()) if sid else by_name.get((harness, target.get("name")), ())
            child = one(candidates)
            if child is None or child[1] != parent[1]:
                continue
            resolved.append((parent[0], child[0], target))
    starts = {(parent, child) for parent, child, target in resolved
              if target.get("source") == "start" or "start_ts" in target}
    claims = {}
    for parent, child, target in resolved:
        # Waiting for the launcher does not turn its worker into a supervisor.
        # Use canonical, same-repo endpoints so names and resumed IDs agree.
        if ((target.get("source") or target.get("kind")) == "watch"
                and (child, parent) in starts):
            continue
        raw_ts = str(target.get("ts") or "")
        instant = _parse_ts(raw_ts)
        instant = instant if instant is not None else float("-inf")
        rank = (instant, *parent)
        owners = claims.setdefault(child, {})
        previous = owners.get(parent)
        first = (instant, raw_ts)
        order = min(first, previous[3]) if previous else first
        if previous is None or rank > previous[0]:
            owners[parent] = (rank, parent, dict(target, session_id=child[1]), order)
        else:
            owners[parent] = (*previous[:3], order)
    winners = {child: max(owners.values(), key=lambda claim: claim[0])
               for child, owners in claims.items()}
    # Decide peers after the existing handover: only an actor with a winning
    # same-repository target is a supervisor. Relations between those actors
    # are communication, not another layer of supervision. Keep marker bytes.
    supervisors = {claim[1] for claim in winners.values()}
    winners = {child: claim for child, claim in winners.items() if child not in supervisors}
    for key, row in (assigned.project().items() if assigned else ()):
        if not (address := assigned.address(key)):
            continue
        child = tuple(address.split(":", 1))
        parent = tuple(assigned.address(row["owner"]).split(":", 1))
        winners[child] = (None, parent, dict(row["entry"], harness=child[0], session_id=child[1]),
                          tuple(row["order"]))
    return winners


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
                 _winners=None, include_native=False, _relations=None, _assigned=None):
    """One same-repository role lookup for Fleet and herdr, with proven prior ids.

    Current snapshot rows override registry history for their exact join keys.
    A name-only marker can join an unambiguous existing native/herdr name; it
    never guesses a repository from a project basename or a display tag.
    """
    assigned = assignment_view() if _assigned is None else _assigned
    harness = str(harness or "").lower()
    address = f"{harness}:{session_id}"
    if assigned and assigned.covers(address, _repository_key(cwd) if assigned.repositories else None):
        key = assigned.key(address)
        if assigned.address(key) != address:
            return []
        return assigned.entries(key) if _winners is None else _owner_targets(_winners, harness, session_id)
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
    winners = _role_winners(markers, rows, evidence, relations, assigned=assigned)
    return _owner_targets(winners, harness, session_id)


def steward_candidates(harness, session_id, *, sessions=None, markers=None, relations=None,
                       agents=None, include_rows=False):
    """The sessions this steward may pick, in a stable order: same repository, live, not
    itself; each with its Fleet tag, title, current steward and whether this one holds it.
    ``current`` is this steward's targets now; ``excluded`` keeps why others are not listed."""
    from ..herdr_projection import session_title
    from ..session_tags import assigned_tag
    markers = read_markers() if markers is None else markers
    relations = read_relations() if relations is None else relations
    rows = _context_rows(markers, relations, sessions)
    evidence = getattr(_peer_message_module(), "steward_evidence_targets", None)
    assigned = assignment_view()
    winners = _role_winners(markers, rows, evidence, relations, assigned=assigned) if evidence else {}
    address = f"{harness}:{session_id}"
    owner = assigned.key(address)
    repository = (exact_repository(harness, session_id, rows) or assigned.roles.get(owner, {}).get("repo")
                  if assigned.covers(address) else repository_for_session(harness, session_id, sessions=rows))
    observation = end_observation()
    if agents is None:
        try:
            from . import herdr
            agents = herdr.list_agents() or ()
        except Exception:
            agents = ()

    tags = {}

    def tag(key):
        if key in tags:
            return tags[key]
        try:
            found = assigned_tag(*key)
        except Exception:
            found = None
        tags[key] = str(found) if found else None
        return tags[key]
    candidates, excluded, seen = [], {}, set()
    for row in rows:
        key = (str(row.harness or "").lower(), row.session_id)
        if not key[1] or key in seen:
            continue
        seen.add(key)
        target = ":".join(key)
        lineage = assigned.key(target)
        reason = ("self" if lineage == owner else "ended" if assigned.address(lineage) != target
                  else "other-repository"
                  if not repository or _repository_key(row.cwd) != repository else
                  {"live": None, "ended": "ended"}.get(
                      session_liveness(*key, agents=agents, observation=observation, _assigned=assigned),
                      "liveness-unknown"))
        if reason:
            excluded[f"{key[0]}:{key[1]}"] = reason
            continue
        parent = winners[key][1] if key in winners else None
        try:
            title = session_title(*key)
        except Exception:
            title = ""
        candidates.append({"harness": key[0], "session_id": key[1], "tag": tag(key), "title": title,
                           "name": getattr(row, "runtime_name", None) or getattr(row, "_herdr_name", None),
                           "steward": {"harness": parent[0], "session_id": parent[1], "tag": tag(parent)}
                           if parent else None, "selected": parent == (harness, session_id)})
    candidates.sort(key=lambda c: (c["tag"] is None, str(c["tag"] or ""), c["harness"], c["session_id"]))
    current = [{"harness": str(t.get("harness") or "").lower(), "session_id": t["session_id"], "tag": tag(
        (str(t.get("harness") or "").lower(), t["session_id"]))}
        for t in _owner_targets(winners, harness, session_id) if t.get("session_id")]
    if include_rows:
        for child, (_, parent, _, _) in winners.items():
            tag(child)
            tag(parent)
    return {"candidates": candidates, "current": current, "excluded": excluded,
            **({"_rows": rows, "_agents": agents,
                "_tags": {":".join(key): value for key, value in tags.items()},
                "_winners": {child: (claim[1], claim[2]) for child, claim in winners.items()}}
               if include_rows else {})}


def unresolved_role_targets(harness, session_id, *, sessions=None):
    """Keep the holder's unjoined evidence visible as uncertainty, never a winning edge."""
    rows = _registry_sessions() if sessions is None else list(sessions)
    assigned = assignment_view()
    address = f"{harness}:{session_id}"
    if assigned.covers(address, exact_repository(harness, session_id, rows)):
        key = assigned.key(address)
        return assigned.entries(key, unresolved=True) if assigned.address(key) == address else []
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
            if (sid and (h, sid) in keys) or (name and (h, name) in names):
                continue
            # Known native metadata may put it in a foreign repository: exclude
            # that communication edge rather than labelling it unresolved.
            if sid and _native_role_sessions({(h, sid): {}}, rows):
                continue
            key = (h, sid, name, target.get("pane"))
            if key not in seen:
                seen.add(key)
                targets.append(dict(target, unresolved=True))
    return targets


def role_flag(harness, session_id, *, aliases=(), markers=None, cwd=None, sessions=None,
              _targets=None, _relations=None, observation=None, _assigned=None):
    """One display decision: exact self-role evidence or same-repository targets.

    The CLI's unknown/- sentinel is a flag on the current session, never a
    relationship target. Aliases must come from the caller's confirmed native
    clear history, just as in ``role_targets``; marker history creates no rows.
    """
    if not session_id:
        return False
    assigned = assignment_view() if _assigned is None else _assigned
    harness = str(harness or "").lower()
    address = f"{harness}:{session_id}"
    if assigned and assigned.repositories and assigned.covers(address, _repository_key(cwd) or exact_repository(
            harness, session_id, sessions or ())):
        key = assigned.key(address)
        return assigned.address(key) == address and assigned.held(key)
    if markers is None:
        markers = read_markers()
    relations = read_relations() if _relations is None else _relations
    mod = _peer_message_module()
    evidence = getattr(mod, "steward_evidence_targets", None) if mod is not None else None
    if evidence is None:
        return False
    harness = str(harness or "").lower()
    end_proof = getattr(mod, "steward_session_end_proof", None)
    if end_proof is not None and end_proof(harness, session_id, observation=observation,
                                          **({"_assigned": assigned} if assigned and assigned.repositories else {})) == "ended":
        return False
    for sid in (session_id, *aliases):
        marker = markers.get((harness, sid))
        if (not isinstance(marker, dict) or marker.get("session_id") != sid
                or marker.get("harness", harness) != harness
                or assigned and marker.get("repository") in assigned.repositories):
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
        _relations=relations, _assigned=assigned)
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
        def read():
            import sys
            utilities = str(_utilities_dir())
            if utilities not in sys.path:
                sys.path.insert(0, utilities)
            import recipient_lifetime
            return recipient_lifetime.RecipientCensus()
        return self._once("claude", read)

    def codex(self):
        from . import codex
        return self._once("codex", codex.open_rollout_sessions)

    def opencode(self):
        from . import opencode
        return self._once("opencode", opencode.session_visibility)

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
    can say ``ended``; an unreadable table or a PID namespace that hides processes is
    ``unknown``."""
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
            return "ended" if codex.exact_rollout_for_session_id(session_id) else "unknown"
        seen = observation.opencode()
        if not seen:
            return "unknown"
        if session_id in seen["visible"]:
            return "live"
        if not seen["complete"]:
            return "unknown"
        from . import opencode
        activity = opencode.session_activity(session_id)
        if activity is None:
            return "unknown"
        updated, idle = activity
        started = seen["earliest_start_ms"]
        if started is None or updated < started or (idle is not None and idle >= updated):
            return "ended"
    except Exception:
        pass
    return "unknown"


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


def session_liveness(harness, session_id, *, agents=None, observation=None, _assigned=None):
    """``"live"`` | ``"ended"`` | ``"unknown"``. Only proof of exit says ``ended``:
    a herdr row means live; Claude, Codex and OpenCode then answer from the processes that
    hold the session (``_process_proof``); otherwise the registry record's process is checked
    (dead pid, recycled pid, or an ``exited`` status). Anything unobserved is
    ``unknown`` and keeps counting."""
    harness = str(harness or "").lower()
    if not session_id:
        return "unknown"
    mod = _peer_message_module()
    end_proof = getattr(mod, "steward_session_end_proof", None)
    if end_proof is not None:
        proof = end_proof(harness, session_id, observation=observation,
                          **({"_assigned": _assigned} if _assigned is not None else {}))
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
        observation = end_observation() if observation is None else observation
        proof = _process_proof(harness, session_id, observation)
        if proof == "live":
            return "live"
        if proof == "ended" and _registry_record(harness, session_id, observation) is None:
            return "ended"
    try:
        record = _registry_record(harness, session_id, observation)
        if record is None:
            return "unknown"
        pid = record.get("pid")
        if isinstance(pid, bool) or not isinstance(pid, int):
            return "unknown"
        if record.get("status") == "exited":
            return "ended"
        from . import liveness
        alive, match = liveness._proc_evidence(pid, record.get("procStart"))
    except Exception:
        return "unknown"
    return "ended" if (not alive or match is False) else "live"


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
                  observation=None, _rows=None, _read=None, _assigned=None):
    """Distinct current holders attributed to ``repository_key``.

    A holder belongs to the repository when its role shows there (``basis="role"``,
    the Fleet flag rule) or its marker recorded the repository at grant time
    (``basis="grant"``) while no row says otherwise. ``counted`` is False only for
    a session whose exit is proven."""
    if not repository_key:
        return []
    assigned = assignment_view() if _assigned is None else _assigned
    if assigned and repository_key in assigned.repositories:
        rows = _registry_sessions() if sessions is None else sessions
        holders = []
        for key, role in assigned.roles.items():
            if not role["active"] or role["repo"] != repository_key:
                continue
            harness, sid = assigned.address(key).split(":", 1)
            life = ("ended" if not assigned.held(key) else "live" if session_liveness(
                harness, sid, agents=agents, observation=observation, _assigned=assigned) == "live" else "unknown")
            holders.append(dict(harness=harness, session_id=sid, basis="role", counted=assigned.held(key),
                                name=_holder_name(harness, sid, rows), liveness=life, seat_key=None,
                                last_activity=role.get("ts"), activity_basis="role-marker",
                                count_reason="end-unproven" if life == "unknown" else life))
        return holders
    markers = read_markers() if markers is None else markers
    relations = read_relations() if relations is None else relations
    mod = _peer_message_module()
    evidence = getattr(mod, "steward_evidence_targets", None) if mod is not None else None
    if evidence is None:
        return []
    rows = (_read["rows"] if _read is not None else
            _context_rows(markers, relations, sessions) if _rows is None else _rows)
    winners = (_read["winners"] if _read is not None else
               _role_winners(markers, rows, evidence, relations, assigned=assigned))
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
        if not sid or (harness, sid) in seen or assigned and assigned.covers(f"{harness}:{sid}"):
            continue
        row_repository = (_read["repositories"].get((harness, sid)) if _read is not None else
                          repository_for_session(harness, sid, sessions=rows))
        basis = None
        if row_repository == repository_key and role_flag(
                harness, sid, markers=markers, sessions=rows, _relations=relations,
                _targets=_owner_targets(winners, harness, sid), _assigned=assigned):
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
                    "basis": basis, "counted": liveness != "ended",
                    "seat_key": relation.get("seat_key") or marker.get("seat_key"),
                    "last_activity": marker.get("updated") or marker.get("since"),
                    "activity_basis": "role-marker",
                    "count_reason": "end-unproven" if liveness == "unknown" else liveness})
    # A new holder at the same physical seat does not consume two places.
    # Keep uncertainty and history; this is counting, never authority to end work.
    for holder in out:
        seat_key = holder["seat_key"]
        if not seat_key or holder["liveness"] == "live":
            continue
        if any(other is not holder and other["seat_key"] == seat_key
               and other["liveness"] != "ended"
               and other["last_activity"] and holder["last_activity"]
               and other["last_activity"] > holder["last_activity"] for other in out):
            holder.update(counted=False, count_reason="same-seat-successor")
    return out


def repo_supervision(cwd=None, *, repository_key=None, limit=None, markers=None, relations=None,
                     sessions=None, agents=None, observation=None, _read=None, _assigned=None):
    """The one count of current supervisors in a repository (linked worktrees fold
    into their primary). The grant limit and the Fleet display both call this."""
    key = repository_key or _repository_key(cwd)
    limit = _steward_limit() if limit is None else limit
    holders = _repo_holders(key, markers=markers, relations=relations, sessions=sessions,
                            agents=agents,
                            _read=_read, _assigned=_assigned,
                            observation=end_observation() if observation is None else observation)
    counted = sum(1 for holder in holders if holder["counted"])
    return {"repository": Path(key).parent.name if key else None, "repository_key": key,
            "holders": holders, "counted": counted, "limit": limit,
            "over_limit": counted > limit}


def supervision_by_repository(sessions=None, *, limit=None, markers=None, relations=None,
                              agents=None, observation=None, _assigned=None):
    """``{repository_key: repo_supervision(...)}`` for every repository that has a
    holder; a thin loop with no counting rule of its own."""
    assigned = assignment_view() if _assigned is None else _assigned
    markers = read_markers() if markers is None else markers
    relations = read_relations() if relations is None else relations
    rows = _context_rows(markers, relations, sessions)
    observation = end_observation() if observation is None else observation
    mod = _peer_message_module()
    evidence = getattr(mod, "steward_evidence_targets", None) if mod is not None else None
    read = {"rows": rows, "repositories": {},
            "winners": _role_winners(markers, rows, evidence, relations, assigned=assigned) if evidence else {}}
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
    keys = {role["repo"] for role in assigned.roles.values() if role["active"]} if assigned else set()
    for relation in relations:
        if relation.get("released") is True:
            continue
        holder = relation.get("holder") or {}
        harness = str(holder.get("harness") or "").lower()
        sid = holder.get("sid")
        if not sid or assigned and assigned.covers(f"{harness}:{sid}"):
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
                                  observation=observation, _read=read, _assigned=assigned)
            for key in sorted(keys)}


# The board-wide census from the last collection pass. The MODELS view reads this
# instead of rereading markers, relations and the registry on every draw.
_last_supervision = None


def last_supervision():
    """``supervision_by_repository`` from the last ``enrich`` pass; ``None`` before one ran."""
    return _last_supervision


def _record_supervision(context, markers, relations, *, observation=None, _assigned=None):
    global _last_supervision
    if not relations and not (_assigned and _assigned.roles):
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
            observation=end_observation() if observation is None else observation, _assigned=_assigned)
    except Exception:
        _last_supervision = None


def enrich(sessions, markers=None, *, record_supervision=True):
    for s in sessions:
        s.steward = False
        s.steward_targets = s.steward_parents = None
    try:
        assigned = assignment_view()
    except (OSError, ValueError):
        return  # an unreadable authority must not resurrect legacy claims
    if markers is None:
        markers = read_markers()
    relations = read_relations()
    if not markers and not relations and not assigned.roles:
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
        _record_supervision(context, markers, relations, observation=observation, _assigned=assigned)
    mod = _peer_message_module()
    evidence = getattr(mod, "steward_evidence_targets", None) if mod is not None else None
    if evidence is None:
        return
    winners = _role_winners(markers, context, evidence, relations, assigned=assigned)
    # target key → the stewards that named it. Built from the SAME evidence entries the
    # forward projection uses, so "who watches me" can never claim a relation that the
    # steward's own row does not also show.
    parents_by_key = {child: [dict(harness=parent[0], session_id=parent[1],
                                  name=_holder_name(*parent, context), source=entry.get("source"),
                                  ts=entry.get("ts"))]
                      for child, (rank, parent, entry, _) in winners.items() if rank is None}
    for s in sessions:
        keys = _session_keys(s)
        targets = role_targets(s.harness, s.session_id, markers=markers,
                               aliases=[sid for _harness, sid in keys[1:]],
                               cwd=getattr(s, "cwd", None), sessions=context, _winners=winners,
                               _relations=relations, _assigned=assigned)
        s.steward = role_flag(s.harness, s.session_id, markers=markers,
                              aliases=[sid for _harness, sid in keys[1:]], _targets=targets,
                              _relations=relations, observation=observation, _assigned=assigned,
                              cwd=getattr(s, "cwd", None) if assigned.repositories else None)
        if not targets:
            continue
        # `steward_evidence_targets` returns oldest-first — the stable order the
        # renderer's front-preserving +N fold relies on.
        s.steward_targets = list(targets)
        for target in targets:
            target_sid = target.get("session_id")
            if not target_sid or assigned.covers(f"{target.get('harness')}:{target_sid}"):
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
        address = f"{s.harness}:{s.session_id}"
        keys = ([(s.harness, s.session_id)] if assigned.repositories and assigned.covers(
            address, _repository_key(getattr(s, "cwd", None))) else _session_keys(s))
        for key in keys:
            for parent in parents_by_key.get(key, ()):
                identity = (parent["harness"], parent["session_id"])
                if identity in seen or identity == (str(getattr(s, "harness", "") or "").lower(),
                                                    getattr(s, "session_id", None)):
                    continue      # a session is never its own supervisor
                seen.add(identity)
                parents.append(parent)
        if parents:
            s.steward_parents = parents
