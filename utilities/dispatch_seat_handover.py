#!/usr/bin/env python3
"""Same-seat handover: who now answers for a registered depth-1 attempt.

A cleared window (``/clear``, ``/new``) is a new session id at the same herdr pane.  The
registry row of a depth-1 owner/frame the old session (A) launched still says
``parent_sid=A`` -- that stays, it is the registered identity the receipt, digest, worker
environment and gate paths are signed with.  What changes is *who may resume it and who
receives its completion*: the next session at the same pane (B).

The relation is one fact in two files under the session-tidy state folder:

``handover/<seat>.json``   the snapshot ``session_tidy.py enqueue`` takes: the registered
                           depth-1 attempts the tidying session answers for.  A card's
                           text never grants anything; only this runtime-made snapshot does.
``sessions/<seat>.jsonl``  the seat ledger; ``run_hook`` appends one ``event=handover`` row
                           (A -> B, with the bindings) when it sees B's confirmed start.

The ledger answers; the snapshot only says what that row will bind.  One that cannot be read
leaves unknown only what its own seat may have handed on (:func:`_hold_unread_seats`).

Rules: one direction (A -> B), never A -> B and A -> C, B -> C only through B's own next
tidy.  The session at the end of a chain answers for every attempt an earlier row bound unless
a later row handed it elsewhere.  Two ways in: a confirmed clear at the same pane and harness (a ``clear`` start source
or the clear booking's own observation; OpenCode has no start hook, so its first message in
a new session after the snapshot), or the official seat change across panes and harnesses
(``peer-steward start --beside`` -> ACK -> ``retire`` from the pane started beside the
predecessor, :func:`record_retire_handover`).  Everything here is read-only except
:func:`record_locked` / :func:`write_snapshot_locked` (caller holds the seat lock) and
:func:`record_retire_handover`; :func:`record_route_assignment` hands whole routes on without succession.

Two questions, two functions:

* :func:`effective_parent` / :func:`owns` -- which session may resume the attempt (B).
* :func:`storage_recipients` -- which pending-delivery directories (A's, keyed by the
  registered ``parent_sid``) hold records addressed to B, and for which attempts.

Both answers come from one lineage judgment (:func:`_lineage_holder`), so delivery and resume
authority never disagree, but for one case: once the session both name has ended with no successor,
its one open supervisor is told (:func:`seat_supervisor`) and may resume nothing by it. Both answer
"the registered parent" when usable state has no
relation. Unavailable lineage leaves authority unresolved until observation recovers.
:func:`record_retire_handover` reports an unreadable registry typed so its caller
keeps the accepted handover pending instead of treating unknown ownership as empty.
"""

from __future__ import annotations
from collections.abc import Mapping
import contextvars
import threading

import contextlib
import copy
import datetime
from dataclasses import dataclass, field, replace
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import secrets
import shlex
import stat
import sys
import time
from types import MappingProxyType
from typing import Iterable, Optional, NamedTuple

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))


ROOT = HERE.parent
SCHEMA = 1
ROW_EVENT = "handover"
WORKER_TYPES = frozenset({"owner", "frame", "review", "support", "stage"})   # support/stage: a unit route's leg (route-bound only: `eligible_row`)
OPEN_ROW_STATUSES = frozenset({"open", "running"})
LINE_MAX_BYTES = 520
KEEP_ROWS = 40
LINEAGE_WRITE_KEY = "lineage-write"
# One graph per observation kind. A compact graph carries relation rows only.
_LINEAGE_GRAPH_CACHE = {}


@dataclass(frozen=True)
class LineageGraph:
    """Immutable normalized lineage snapshot for one sessions-ledger generation."""
    edges: tuple[tuple[str, str, str], ...]
    unresolved: frozenset[tuple[str, str]]
    ledger_keys: object
    ledger_rows: object
    binding_rows: object
    generation: tuple
    seat_edges: tuple
    seat_unresolved: frozenset
    binding_conflicts: frozenset = frozenset()
    # Seats whose handover snapshot cannot be read (and when it was written), and the sessions one leaves unresolved.
    # A factory, not a shared value: Python 3.11 refuses a mappingproxy as a dataclass default.
    unread_seats: object = field(default_factory=lambda: MappingProxyType({}))
    unread: object = field(default_factory=lambda: MappingProxyType({}))


def _lineage_generation(info):
    return (info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns,
            info.st_size, info.st_mode)


def _ledger_names(directory: Path, opened: int):
    return sorted(name for name in os.listdir(opened) if name.endswith(".jsonl") and name != ".jsonl")


def _lineage_signature(directory: Path):
    """Identify file and directory incarnations, including permission changes."""
    location = str(directory.resolve(strict=False))
    try:
        directory_info = directory.stat()
    except FileNotFoundError:
        return location, (), None
    if not stat.S_ISDIR(directory_info.st_mode):
        raise OSError("lineage-directory-unavailable")
    files = []
    # glob/is_file can suppress observation failures and resemble an empty scan. Every window's
    # panel takes this look at every draw, so it names the ledgers under the one open directory.
    opened = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for name in _ledger_names(directory, opened):
            info = os.stat(name, dir_fd=opened, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode):
                raise OSError("lineage-ledger-unavailable")
            files.append((name, info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns,
                          info.st_size, info.st_mode))
    finally:
        os.close(opened)
    generation = _lineage_generation(directory_info)
    if _lineage_generation(directory.stat()) != generation:
        raise OSError("lineage-directory-changed")
    return location, tuple(files), generation


def _appended_since(observed, current) -> bool:
    """Whether a ledger only grew since ``observed``: the same file and mode, no fewer bytes.

    Seat ledgers are append-only (`O_APPEND`) and are only ever replaced whole (a rename),
    so their first ``observed`` size bytes are still exactly what that observation saw.
    A second replace can reuse the inode number (ext4 does), so this check alone does not
    see a replacement: the directory-generation check every reader makes catches it.
    """
    observed, current = tuple(observed), tuple(current)
    return ((observed[0], observed[1], observed[5]) == (current[0], current[1], current[5])
            and current[4] >= observed[4])


def _observed_ledger_bytes(path: Path, file_generation) -> bytes:
    """The ledger bytes its stat observed. Another session appending meanwhile is not a fault;
    a replaced, shrunk or unreadable ledger still is."""
    expected = tuple(file_generation)
    raw = _st().read_bytes(path)
    if (raw is not None and len(raw) >= expected[4]
            and _appended_since(expected, _lineage_generation(path.lstat()))):
        return raw[:expected[4]]
    raise OSError("lineage-ledger-unavailable")


def _observation_holds(observed, current) -> bool:
    """Whether a later stat still describes what ``observed`` read: the same directory and
    ledgers, each unchanged or only appended to."""
    (location, files, generation), (now_location, now_files, now_generation) = observed, current
    if location != now_location or generation != now_generation or len(files) != len(now_files):
        return False
    return all(old[0] == new[0] and _appended_since(old[1:], new[1:])
               for old, new in zip(files, now_files))


def _snapshot_signature():
    """Stat-only identity of every handover snapshot; whether each one reads is `_unread_snapshots`."""
    directory = str(_snapshot_dir())
    observed = []
    for key in sorted(_snapshot_seat_keys()):
        with contextlib.suppress(FileNotFoundError):    # gone since the listing: no longer a snapshot
            observed.append((f"{key}.json", *_lineage_generation(os.lstat(f"{directory}/{key}.json"))))
    return tuple(observed)


# Long-lived readers that pass over the same ledgers continuously (the
# obligation runner) may trust an unchanged stat generation instead of
# re-reading bytes. Every other reader keeps the documented fresh read, which
# also surfaces a transient read failure on an unchanged ledger.
_TRUST_LEDGER_GENERATIONS = contextvars.ContextVar(
    "dispatch_seat_handover_trust_ledger_generations", default=False)


def trust_unchanged_ledgers() -> None:
    """Let this thread reuse ledger reads whose stat generation is unchanged."""
    _TRUST_LEDGER_GENERATIONS.set(True)


def trusting_unchanged_ledgers() -> bool:
    """Whether this thread already reuses unchanged-generation ledger reads."""
    return _TRUST_LEDGER_GENERATIONS.get()


# Readable ledger bytes per lineage directory, keyed by each file's full stat
# generation (inode, ctime, mtime, size, mode). Ledgers are append-only or
# replaced whole, so an unchanged generation means unchanged bytes.
_READABLE_LEDGERS: dict[str, dict[str, tuple]] = {}
_READABLE_LEDGERS_LOCK = threading.Lock()


def _readable_ledger(directory, filename, generation, prior):
    """Reuse bytes and digest only for the same observed file generation."""
    if prior is not None and prior[0] == generation:
        return prior
    raw = _observed_ledger_bytes(directory / filename, generation)
    return generation, raw, hashlib.sha256(raw).hexdigest()


def _remember_readable_ledgers(location, current):
    with _READABLE_LEDGERS_LOCK:
        _READABLE_LEDGERS[location] = current
        while len(_READABLE_LEDGERS) > 4:
            _READABLE_LEDGERS.pop(next(iter(_READABLE_LEDGERS)))


def _readable_lineage_signature(directory: Path):
    """Observe current readable bytes once and retain them for the parser.

    A ledger is read with the normal no-follow reader whenever its stat
    generation differs from the bytes last read; an unchanged generation reuses
    those bytes, bound to the same observed generation.
    """
    location, files, generation = _lineage_signature(directory)
    observed, contents = [], {}
    trusted = _TRUST_LEDGER_GENERATIONS.get()
    with _READABLE_LEDGERS_LOCK:
        held = dict(_READABLE_LEDGERS.get(location, {})) if trusted else {}
    current = {}
    for filename, *file_generation in files:
        file_generation = tuple(file_generation)
        entry = _readable_ledger(directory, filename, file_generation, held.get(filename))
        current[filename] = entry
        _, raw, digest = entry
        observed.append((filename, *file_generation, digest))
        contents[filename] = raw
    if generation is not None and _lineage_generation(directory.stat()) != generation:
        raise OSError("lineage-directory-changed")
    if trusted:
        _remember_readable_ledgers(location, current)
    return (location, tuple(observed), generation), contents


def _replace_pass_graph(read_context, signature, graph):
    replace = getattr(read_context, "replace_lineage_graph", None)
    if replace is not None:
        replace(signature, graph)
    else:
        read_context.invalidate_lineage_graph()
        read_context.lineage_graph(signature, lambda: graph)


def _build_lineage_graph(read_context=None, *, reuse_compact=False, observed=None) -> LineageGraph:
    directory = _st().state_root() / "sessions"
    try:
        if getattr(read_context, "compact_lineage", False):
            if reuse_compact and trusting_unchanged_ledgers():
                compact = _build_compact_lineage_graph(directory, read_context, reuse_generations=True)
            else:
                compact = _build_compact_lineage_graph(directory, read_context)
            if compact is not None:
                return compact
        # Snapshots are not a second lineage reader; one that cannot be read
        # still leaves its own seat's hand-over unknown.
        unread = _unread_snapshots(_snapshot_signature())
        signature, contents = observed if observed is not None else _readable_lineage_signature(directory)
        metadata = (signature[0], tuple(item[:-1] for item in signature[1]), signature[2])
        cached = _LINEAGE_GRAPH_CACHE.get("full")

        def load():
            if cached is not None and cached[0] == signature and cached[1].unread_seats == unread:
                return cached[1]
            graph = _build_lineage_graph_uncached(signature, contents, unread=unread)
            # A replacement while the parser was reading must not publish a
            # graph under the earlier observation's identity.
            if not _observation_holds(metadata, _lineage_signature(directory)):
                raise OSError("lineage-observation-changed")
            _LINEAGE_GRAPH_CACHE["full"] = (signature, graph)
            return graph

        graph = load()
        if read_context is not None:
            # A normal observation replaces the pass, even if only readable
            # bytes changed. Metadata never substitutes for this observation.
            _replace_pass_graph(read_context, metadata, graph)
        return graph
    except (OSError, ValueError, TypeError):
        _LINEAGE_GRAPH_CACHE.clear()
        if read_context is not None:
            read_context.invalidate_lineage_graph()
        raise


def _compact_publication_generation(path: Path):
    try:
        info = path.lstat()
    except OSError:
        return None
    return _lineage_generation(info) if stat.S_ISREG(info.st_mode) else None


def _build_compact_lineage_graph(directory: Path, read_context=None, *, reuse_generations=False):
    """Reuse published compact rows for every unchanged ledger, stat only.

    The effect path re-observes current lineage per claim group. An unchanged
    ledger's recorded generation tuple is exactly the bytes already parsed into
    ``lineage-rows.json``, so a transient read fault on it cannot block a
    delivery (approved notice 3 in the plan). A changed or unlisted ledger keeps
    the normal no-follow read and still fails closed. Returns ``None`` when the
    derived file is missing or unusable so the caller runs the full read.

    The trusted request display can reuse a graph while the publication,
    ledgers and handover snapshots all keep the same generations.
    """
    import dispatch_recipient_inbox as inbox

    root = inbox.dispatch_inbox_root()
    signature = snapshots = cache_key = None
    if reuse_generations:
        publication = inbox.lineage_rows_path(root)
        published = _compact_publication_generation(publication)
        if published is None:
            return None
        signature = _lineage_signature(directory)
        try:
            snapshots = _snapshot_signature()
        except OSError:
            return None
        cache_key = (publication, published, signature, snapshots)
        cached = _LINEAGE_GRAPH_CACHE.get("compact")
        if (cached is not None and cached[0] == cache_key and cached[1].unread_seats == _unread_snapshots(
                item for item in snapshots if Path(item[0]).stem in cached[1].unread_seats)):
            if read_context is not None:
                _replace_pass_graph(read_context, signature, cached[1])
            return cached[1]
        if cached is not None and (carried := _carried_compact_graph(directory, cached, cache_key)) is not None:
            if read_context is not None:
                _replace_pass_graph(read_context, signature, carried)
            return carried
    try:
        payload = inbox.read_lineage_rows(root)
        if payload is None:
            return None
        if snapshots is None:
            snapshots = _snapshot_signature()
    except (OSError, ValueError, TypeError):
        return None
    # Only a snapshot this publication did not read whole is read here.
    published_snapshots = payload.get("snapshots") if isinstance(payload.get("snapshots"), list) else []
    unread = _unread_snapshots(item for item in snapshots if list(item) not in published_snapshots)
    if signature is None:
        signature = _lineage_signature(directory)
    location, files, _generation = signature
    if payload.get("directory") != location:
        return None
    ledgers = payload.get("ledgers") if isinstance(payload.get("ledgers"), dict) else {}
    compact_rows = {}
    current = {}
    with _READABLE_LEDGERS_LOCK:
        held = dict(_READABLE_LEDGERS.get(location, {})) if reuse_generations else {}
    for filename, *file_generation in files:
        file_generation = tuple(file_generation)
        prior = held.get(filename)
        reusable = _compact_rows_from_record(ledgers.get(Path(filename).stem), file_generation)
        if reusable is not None:
            compact_rows[filename] = reusable
            if prior is not None and prior[0] == file_generation:
                current[filename] = prior
            continue
        if reuse_generations:
            entry = _readable_ledger(directory, filename, file_generation, prior)
            current[filename] = entry
            raw = entry[1]
        else:
            raw = _observed_ledger_bytes(directory / filename, file_generation)
        rows = _st()._read_ledger_lines(_st().Seat("pane", Path(filename).stem), raw=raw)
        if not getattr(rows, "usable", True):
            raise OSError("lineage-ledger-unavailable")
        # Changed ledgers need a fresh readable observation, but activity rows
        # need not flow through the relation graph's repeated normalization.
        compact_rows[filename] = [(index, rows[index])
                                  for index in sorted(_compact_row_indexes(rows))]
    if not _observation_holds(signature, _lineage_signature(directory)):
        raise OSError("lineage-observation-changed")
    graph = _build_lineage_graph_uncached(signature, {}, compact_rows=compact_rows, unread=unread)
    if reuse_generations:
        _remember_readable_ledgers(location, current)
    if cache_key is not None and _compact_publication_generation(publication) == published:
        with contextlib.suppress(OSError):
            if _snapshot_signature() == snapshots:
                _LINEAGE_GRAPH_CACHE["compact"] = (cache_key, graph, {
                    name: tuple(index for index, _row in rows) for name, rows in compact_rows.items()})
    if read_context is not None:
        _replace_pass_graph(read_context, signature, graph)
    return graph


def _carried_compact_graph(directory, cached, cache_key):
    """The held graph under a new observation, or ``None`` for the whole read.

    A window writes its ledger at every prompt, and that moves no seat. Only the ledgers whose
    generation changed are read again; while the relation rows and the handover snapshots stay
    what the held graph was built from, that graph is the answer for the new observation too."""
    (publication, _published, before, snapshots), graph, indexes = cached
    if cache_key[0] != publication or cache_key[3] != snapshots or graph.unread_seats:
        return None
    signature = cache_key[2]
    held = {item[0]: item for item in before[1]}
    if before[0] != signature[0] or held.keys() != {item[0] for item in signature[1]}:
        return None
    for item in signature[1]:
        if held[item[0]] == item:
            continue
        key = Path(item[0]).stem
        try:
            raw = _observed_ledger_bytes(directory / item[0], item[1:])
        except OSError:
            return None
        rows = _st()._read_ledger_lines(_st().Seat("pane", key), raw=raw)
        if not getattr(rows, "usable", True):
            return None
        kept = tuple(sorted(_compact_row_indexes(rows)))
        if kept != indexes.get(item[0]) or [rows[index] for index in kept] != [dict(row) for row in graph.ledger_rows[key]]:
            return None
    if _lineage_generation(directory.stat()) != signature[2]:
        return None
    graph = replace(graph, generation=signature)
    _LINEAGE_GRAPH_CACHE["compact"] = (cache_key, graph, indexes)
    return graph


def _compact_rows_from_record(record, generation):
    """Indexed rows for one unchanged ledger, or ``None`` to read its bytes."""
    if not isinstance(record, dict):
        return None
    stored = record.get("generation")
    if (not isinstance(stored, (list, tuple)) or len(stored) != len(generation)
            or any(not isinstance(value, int) or isinstance(value, bool) for value in stored)
            or tuple(stored) != tuple(generation)):
        return None
    rows = record.get("rows")
    if not isinstance(rows, list):
        return None
    indexed = []
    for item in rows:
        if (not isinstance(item, (list, tuple)) or len(item) != 2
                or not isinstance(item[0], int) or isinstance(item[0], bool) or item[0] < 0
                or not isinstance(item[1], dict)):
            return None
        indexed.append((item[0], item[1]))
    return indexed


def _compact_row_indexes(rows) -> set[int]:
    """Rows any lineage resolver reads; the rest only narrows activity history.

    Union of rows carrying bindings, rows either edge helper accepts, explicit
    ``handover`` events, and each ledger's first row per ``(harness, sid)``.
    The last entry keeps ``ledger_keys``/``keys_by_vertex`` identical without
    every activity row.
    """
    st = _st()
    keep, first_vertices = set(), set()
    for index, row in enumerate(rows):
        if row.get("bindings") or row.get("event") == "handover":
            keep.add(index)
        elif st.tidy_lineage_edge(row) is not None or st._handover_origin(row) is not None:
            keep.add(index)
        harness, sid = row.get("harness"), row.get("sid")
        if isinstance(harness, str) and harness and isinstance(sid, str) and sid:
            vertex = (harness, sid)
            if vertex not in first_vertices:
                first_vertices.add(vertex)
                keep.add(index)
    return keep


def build_lineage_rows_payload(directory=None) -> dict:
    """The compact relation rows ``lineage-rows.json`` must carry right now."""
    st = _st()
    directory = Path(directory) if directory is not None else st.state_root() / "sessions"
    location, files, generation = _lineage_signature(directory)
    ledgers, skipped = {}, []
    for filename, *file_generation in files:
        ledger_key = Path(filename).stem
        raw = _observed_ledger_bytes(directory / filename, file_generation)
        rows = st._read_ledger_lines(st.Seat("pane", ledger_key), raw=raw)
        if not getattr(rows, "usable", True):
            # No entry means the effect path re-reads this ledger and fails
            # closed exactly as the full observation does.
            skipped.append(ledger_key)
            continue
        keep = _compact_row_indexes(rows)
        ledgers[ledger_key] = {
            "generation": list(file_generation),
            "rows": [[index, dict(rows[index])] for index in sorted(keep)],
        }
    if not _observation_holds((location, files, generation), _lineage_signature(directory)):
        raise OSError("lineage-observation-changed")
    # The effect path may skip re-reading unchanged snapshots only when the
    # runner validated exactly these incarnations in this same publication.
    # One it could not read stays out, so every reader looks at that one again.
    snapshot_before = _snapshot_signature()
    unread = _unread_snapshots(snapshot_before)
    snapshot_after = _snapshot_signature()
    if snapshot_before != snapshot_after:
        raise OSError("handover-snapshot-changed")
    return {"directory": location,
            "generated_at": time.time(),
            "ledgers": ledgers,
            "skipped": skipped,
            "snapshots": [list(item) for item in snapshot_after if Path(item[0]).stem not in unread]}


def publish_lineage_rows(dispatch_root=None, *, expected_root_identity=None) -> dict:
    """Atomically publish the compact rows; only the existing runner calls this."""
    import dispatch_recipient_inbox as inbox

    root = Path(dispatch_root) if dispatch_root is not None else inbox.dispatch_inbox_root()
    payload = build_lineage_rows_payload()
    inbox.write_lineage_rows(root, payload,
                             expected_root_identity=expected_root_identity)
    return {"path": str(inbox.lineage_rows_path(root)),
            "ledgers": len(payload["ledgers"]),
            "skipped": len(payload["skipped"]),
            "rows": sum(len(entry["rows"]) for entry in payload["ledgers"].values())}


def _pass_lineage_graph(read_context=None, *, reuse_compact=False) -> LineageGraph:
    """Resolve read-only records from this pass; effects observe without it.

    Detect writer changes during a pass, but do not reopen every ledger for
    every record. A normal lineage_graph observation reads each ledger's bytes as of
    that ledger's own stat.
    """
    if read_context is None:
        return lineage_graph()
    if reuse_compact:
        needs_graph = getattr(read_context, "needs_pinned_lineage_graph", None)
        if needs_graph is not None and needs_graph():
            return _build_lineage_graph(read_context, reuse_compact=True)
    try:
        signature = read_context.lineage_signature(
            lambda: _lineage_signature(_st().state_root() / "sessions"))
        return read_context.lineage_graph(signature, lambda: lineage_graph(read_context=read_context))
    except (OSError, ValueError, TypeError):
        _LINEAGE_GRAPH_CACHE.clear()
        read_context.invalidate_lineage_graph()
        raise


def _build_lineage_graph_uncached(signature, contents, compact_rows=None, unread=MappingProxyType({})) -> LineageGraph:
    st = _st()
    edges, keys_by_vertex, rows_by_key, latest_bindings = set(), {}, {}, {}
    for filename, *_generation in signature[1]:
        ledger_key = Path(filename).stem
        if compact_rows is not None and filename in compact_rows:
            # Original indexes travel with the published rows so the latest
            # binding order stays ``(ts, index, ledger_key)``.
            indexed = compact_rows[filename]
        else:
            seat = st.Seat("pane", ledger_key)
            # Bytes were freshly observed above. These graph builders only read
            # row records, so a passive scan can reuse their pure ledger parse.
            with st.seat_ledger_readonly_scope():
                rows = st._read_ledger_lines(seat, raw=contents[filename])
            if not getattr(rows, "usable", True):
                raise OSError("lineage-ledger-unavailable")
            indexed = list(enumerate(rows))
        rows_by_key[ledger_key] = [row for _index, row in indexed]
        for index, row in indexed:
            row_harness, row_sid = row.get("harness"), row.get("sid")
            if isinstance(row_harness, str) and row_harness and isinstance(row_sid, str) and row_sid:
                keys_by_vertex.setdefault((row_harness, row_sid), set()).add(ledger_key)
            edge = st.tidy_lineage_edge(row)
            if edge is None:
                pass
            else:
                harness, origin, target = edge
                edges.add((harness, origin, target))
                keys_by_vertex.setdefault((harness, origin), set()).add(ledger_key)
                keys_by_vertex.setdefault((harness, target), set()).add(ledger_key)
            for binding in row.get("bindings") or ():
                if not isinstance(binding, dict):
                    continue
                key = tuple(binding.get(field) for field in ("jobs", "route", "hash", "node"))
                if not all(isinstance(value, str) for value in key):
                    continue
                order = (float(row.get("ts", 0) or 0), index, ledger_key)
                if key not in latest_bindings or order > latest_bindings[key][0]:
                    latest_bindings[key] = (order, row)
    unresolved = _unresolved_vertices({((h, origin), (h, target))
                                       for h, origin, target in edges})
    frozen_rows = MappingProxyType({key: tuple(MappingProxyType(dict(row)) for row in rows)
                                    for key, rows in rows_by_key.items()})
    frozen_bindings = MappingProxyType({key: MappingProxyType(dict(value[1]))
                                        for key, value in latest_bindings.items()})
    seat_edges, seat_unresolved = _seat_graph(rows_by_key, edges)
    graph = LineageGraph(tuple(sorted(edges)), frozenset(unresolved),
                        MappingProxyType({vertex: tuple(sorted(keys))
                                          for vertex, keys in keys_by_vertex.items()}), frozen_rows,
                        frozen_bindings, signature, seat_edges, seat_unresolved)
    graph = replace(graph, binding_conflicts=_binding_conflicts(graph))
    return _hold_unread_seats(graph, unread) if unread else graph


# Rows a session's own hooks write while it sits at a seat (a card or a release can be written for it later).
_PRESENT_EVENTS = frozenset({"start", "prompt", "real-prompt", "compact"})


def _hold_unread_seats(graph, unread) -> LineageGraph:
    """Leave unresolved whoever an unreadable snapshot may have handed on, and nobody else.

    ``unread``: seat -> when its snapshot was last written. A session books its hand-over there; the
    hand-over happens when the next session of its harness starts at the seat, and the seat's ledger
    records both that start and the hand-over. So the ledger still answers for a session it shows
    handed on, for one nobody followed there, for one that came after the file was written (it booked
    nothing), and for one that was still there after the other had come and booked later than that.
    Any other session that was followed is unknown: its hand-over may be missing because the snapshot
    could not be read. So are the sessions whose work had reached it."""
    st, held = _st(), {}
    handed = {origin for origin, _target in graph.seat_edges}
    for key, written in sorted(unread.items()):
        if key not in graph.ledger_rows:
            continue                      # no session is known to have been there
        with st.seat_ledger_readonly_scope():
            rows = st._read_ledger_lines(st.Seat("pane", key))    # every row: a compact graph has no activity
        if not getattr(rows, "usable", True):
            raise OSError("lineage-ledger-unavailable")
        came, present = {}, {}
        for index, row in enumerate(rows):
            vertex, ts = (row.get("harness"), row.get("sid")), float(row.get("ts") or 0)
            if all(isinstance(part, str) and part for part in vertex):
                came[vertex] = min(came.get(vertex, (math.inf, 0)), (float(row.get("first_seen") or ts), index))
                if row.get("event") in _PRESENT_EVENTS:
                    present[vertex] = max(present.get(vertex, 0), ts)
        for vertex, start in came.items():
            if (start[0] <= written and vertex not in handed and ("", vertex[1]) not in handed
                    and any(other[0] == vertex[0] and later > start
                            and (present.get(vertex, 0) <= later[0] or written <= later[0])
                            for other, later in came.items())):
                held[vertex] = f"handover/{key}.json"

    def with_ancestors(pairs):
        reached, pending = dict(held), list(held)
        while pending:
            vertex = pending.pop()
            for origin, target in pairs:
                if target == vertex and origin not in reached:
                    reached[origin] = reached[vertex]
                    pending.append(origin)
        return reached

    conversation = with_ancestors([((h, origin), (h, target)) for h, origin, target in graph.edges])
    # A row registered without its parent's harness asks about the session id alone.
    conversation.update({("", sid): name for (_harness, sid), name in conversation.items()})
    seats = with_ancestors(graph.seat_edges)
    return replace(graph, unresolved=graph.unresolved | set(conversation),
                   seat_unresolved=graph.seat_unresolved | set(seats),
                   unread_seats=MappingProxyType(dict(unread)), unread=MappingProxyType({**seats, **conversation}))


def _unresolved(graph, vertex, otherwise="handover-lineage-unresolved") -> ValueError:
    """Why ``vertex`` has no single holder: the snapshot that cannot be read, else the recorded rows."""
    name = graph.unread.get(vertex)
    return ValueError(f"handover-file-unreadable:{name}" if name else otherwise)


def _seat_graph(rows_by_key, edges):
    qualified = {((h, origin), (h, target)) for h, origin, target in edges}
    merge_edges = set(qualified)
    vertices = {vertex for pair in qualified for vertex in pair}
    legacy = set()
    for rows in rows_by_key.values():
        for row in rows:
            if row.get("event") != "handover" or row.get("source") != "retire":
                continue
            origin = _st()._handover_origin(row)
            if origin is None:
                raise ValueError("handover-origin-invalid")
            target = (row["harness"], row["sid"])
            vertices.add(target)
            if isinstance(row.get("from"), str):
                legacy.add((origin[1], target))
            else:
                qualified.add((origin, target))
                vertices.add(origin)
    for sid, target in legacy:
        origins = {vertex for vertex in vertices if vertex[1] == sid}
        pairs = {(origin, target) for origin in origins or {("", sid)}}
        qualified.update(pairs)
        if len(origins) > 1:
            # An unqualified legacy source cannot choose between harnesses.
            merge_edges.update(pairs)
    # Retired work may join an existing holder and its normal tidy suffix.
    # This converges notices; it does not merge native conversation history.
    # Forks/cycles still use every edge, and exact jobs keep their own bindings.
    return tuple(sorted(qualified)), _unresolved_vertices(qualified, merge_edges=merge_edges)


def _unresolved_vertices(qualified, *, merge_edges=None):
    """Forks block their ancestors; merges and cycles block their component.

    Kahn elimination visits every edge, including cycles through a fork. Any
    remainder belongs to a component containing a cycle; propagation below
    intentionally invalidates that entire component, including its tails.
    The notice overlay limits merge detection to conversation edges and
    ambiguous legacy origins, allowing accepted retire fan-in only.
    """
    outgoing, incoming, adjacent = {}, {}, {}
    for origin, target in qualified:
        outgoing.setdefault(origin, set()).add(target)
        incoming.setdefault(target, set()).add(origin)
        adjacent.setdefault(origin, set()).add(target)
        adjacent.setdefault(target, set()).add(origin)
    degree = {v: len(incoming.get(v, ())) for v in adjacent}
    ready = [v for v in degree if degree[v] == 0]
    while ready:
        for target in outgoing.get(ready.pop(), ()):
            degree[target] -= 1
            if degree[target] == 0:
                ready.append(target)
    merge_incoming = incoming
    if merge_edges is not None:
        merge_incoming = {}
        for origin, target in merge_edges:
            merge_incoming.setdefault(target, set()).add(origin)
    invalid = {v for v in adjacent if degree[v] or len(merge_incoming.get(v, ())) > 1}
    pending = list(invalid)
    while pending:
        for neighbor in adjacent.get(pending.pop(), ()):
            if neighbor not in invalid:
                invalid.add(neighbor)
                pending.append(neighbor)
    pending = [v for v in adjacent if len(outgoing.get(v, ())) > 1]
    invalid.update(pending)
    while pending:
        for origin in incoming.get(pending.pop(), ()):
            if origin not in invalid:
                invalid.add(origin)
                pending.append(origin)
    return frozenset(invalid)


def _binding_conflicts(graph):
    """Compare every exact handoff, not just the chronologically latest row.

    Duplicate logical/physical publications collapse to one transfer. Explicit
    transfers take priority over implicit succession, including cross-harness
    retire. Multiple targets are safe only if their exact transfers and normal
    suffixes converge; a timestamp cannot choose between different fork arms.
    A route hand-off (``source=assign``) settles every transfer before it: the
    job's one holder wrote it under the lineage lock. So a route may come back.
    """
    transfers = {}
    for _ts, _index, _ledger, row in sorted(
            ((float(row.get("ts", 0) or 0), index, ledger, row) for ledger, rows in graph.ledger_rows.items()
             for index, row in enumerate(rows) if row.get("bindings")), key=lambda item: item[:3]):
        origin = _st()._handover_origin(row)
        target = (row.get("harness"), row.get("sid"))
        for binding in row["bindings"]:
            if not isinstance(binding, dict):
                continue
            key = tuple(binding.get(field) for field in ("jobs", "route", "hash", "node"))
            if all(isinstance(value, str) for value in key) and key in graph.binding_rows:
                legacy = isinstance(row.get("from"), str) and _st().tidy_lineage_edge(row) is None
                if row.get("source") == "assign":
                    origin, transfers[key] = None, set()
                transfers.setdefault(key, set()).add((origin, target, legacy))
    implicit = {(h, origin): (h, target) for h, origin, target in graph.edges
                if (h, origin) not in graph.unresolved}
    vertices_by_sid = {}
    for pair in graph.seat_edges:
        for vertex in pair:
            vertices_by_sid.setdefault(vertex[1], set()).add(vertex)
    conflicts = set()
    for key, pairs in transfers.items():
        targets = {target for _origin, target, _legacy in pairs}
        if len(targets) < 2:
            continue
        exact, targets_by_sid = {}, {}
        for target in targets:
            targets_by_sid.setdefault(target[1], set()).add(target)
        for origin, target, legacy in pairs:
            if legacy and origin:
                # Schema-1 strings have no source harness. Like _seat_graph,
                # qualify only a unique known SID, including earlier exact
                # holders whose legacy handoffs are not implicit tidy edges.
                candidates = {v for v in vertices_by_sid.get(origin[1], set())
                              | targets_by_sid.get(origin[1], set()) if v[0]}
                if len(candidates) == 1:
                    origin = next(iter(candidates))
            if origin and origin != target:
                exact.setdefault(origin, set()).add(target)
        ends, seen, pending = set(), set(), list(targets)
        # Resolve the union once per exact job. A directed cycle or branching
        # with distinct terminal holders cannot produce unique authority.
        links = set()
        while pending:
            vertex = pending.pop()
            if vertex in seen:
                continue
            seen.add(vertex)
            following = exact.get(vertex)
            if following is None:
                following = {implicit[vertex]} if vertex in implicit else set()
            if not following:
                ends.add(vertex)
            links.update((vertex, target) for target in following)
            pending.extend(following - seen)
        degree = dict.fromkeys(seen, 0)
        adjacency = {}
        for origin, target in links:
            degree[target] += 1
            adjacency.setdefault(origin, set()).add(target)
        ready = [v for v in degree if degree[v] == 0]
        while ready:
            for target in adjacency.get(ready.pop(), ()):
                degree[target] -= 1
                if degree[target] == 0:
                    ready.append(target)
        if len(ends) != 1 or any(degree.values()):
            conflicts.add(key)
    return frozenset(conflicts)


def _seat_end(graph, harness, session, *, cross_harness_only=False):
    vertices = {vertex for pair in graph.seat_edges for vertex in pair} | {v for v in graph.unread if v[0]}
    start = (harness, session)
    if cross_harness_only and start not in vertices:
        # A target's transfer needs a qualified source. An unqualified
        # legacy origin cannot move supervision between harnesses.
        return session, harness, "self"
    if not harness:
        candidates = {vertex for vertex in vertices if vertex[1] == session}
        if len(candidates) > 1:
            raise ValueError("notice-lineage-unresolved")
        start = next(iter(candidates), start)
    elif start not in vertices and ("", session) in vertices:
        start = ("", session)  # Legacy accepted retire with no source harness.
    if start in graph.seat_unresolved:
        raise _unresolved(graph, start, "notice-lineage-unresolved")
    outgoing = dict(graph.seat_edges)
    current, crossed = start, False
    while current in outgoing:
        following = outgoing[current]
        crossed |= following[0] != current[0]
        current = following
    if cross_harness_only and not crossed:
        return session, harness, "self"
    return (current[1], current[0] or harness,
            "successor" if current != start else "self")


def lineage_graph(*, read_context=None) -> LineageGraph:
    """Observe current readable lineage and seed this read-only pass's graph."""
    return _build_lineage_graph(read_context)


def _draw_lineage():
    """The one lineage look of the panel draw under way (``session_shell``), or None: every other reader looks itself."""
    draw = current_draw()
    return draw.lineage if draw is not None and trusting_unchanged_ledgers() else None


def cross_harness_lineage_graph() -> LineageGraph | None:
    """Avoid building a full graph for a projection when no retire row is possible."""
    context = _draw_lineage()
    if context is not None:
        graph = _pass_lineage_graph(context, reuse_compact=True)
        return graph if any(row.get("source") == "retire" for rows in graph.ledger_rows.values() for row in rows) else None
    observed = _readable_lineage_signature(_st().state_root() / "sessions")
    # The writer stores the "retire" source literally. Treat escaped historical
    # JSON as a candidate too and leave validation entirely to the graph.
    if not any(b'"retire"' in raw or b'\\u' in raw for raw in observed[1].values()):
        return None
    return _build_lineage_graph(observed=observed)


def chain_end(harness: str, sid: str, *, read_context=None) -> tuple[str, str]:
    """Return the unique end, or unresolved for ambiguity or unavailable observation."""
    try:
        return _chain_end(_pass_lineage_graph(read_context), harness, sid)
    except (OSError, ValueError, TypeError):
        return sid, "unresolved"


def _chain_end(graph: LineageGraph, harness: str, sid: str, *, traversed=None) -> tuple[str, str]:
    """Resolve once, optionally retaining exact edges for the transition writer."""
    vertex = (harness, sid)
    if vertex in graph.unresolved:
        return sid, "unresolved"
    outgoing = {}
    for edge_harness, origin, target in graph.edges:
        if edge_harness == harness:
            outgoing.setdefault(origin, set()).add(target)
    current, seen, moved = sid, {sid}, False
    while outgoing.get(current):
        targets = outgoing[current]
        if len(targets) != 1:
            return sid, "unresolved"
        target = next(iter(targets))
        if target in seen:
            return sid, "unresolved"
        if traversed is not None:
            traversed.add((harness, current, target))
        current, moved = target, True
        seen.add(current)
        if (harness, current) in graph.unresolved:
            return sid, "unresolved"
    return current, "successor" if moved else "self"


def seat_chain_contains(harness: str, origin: str, sid: str, *, read_context=None) -> bool:
    """Whether ``sid`` is ``origin`` or a confirmed successor on its same-harness chain.

    A fork, cycle or unreadable observation answers False, so a caller keeps its
    current disposition rather than reading an ambiguous seat as the same one."""
    if not origin or not sid:
        return False
    if sid == origin:
        return True
    traversed = set()
    try:
        _end, state = _chain_end(_pass_lineage_graph(read_context), harness, origin,
                                 traversed=traversed)
    except (OSError, ValueError, TypeError):
        return False
    return state != "unresolved" and any(target == sid for _h, _o, target in traversed)


class LineageAttempts(frozenset):
    """Legacy set-compatible attempt scope with separate route-free notice access."""
    lineage_notice = True


class RegistryUnreadable(OSError):
    """The jobs registry exists but its ownership rows could not be read.

    Distinct from "nothing currently owned": a caller keeps its acceptance
    continuation pending and retries the same observation instead of settling
    a transfer that never reached the seat ledger. ``reason`` names the state
    for callers that carry a string receipt rather than this class."""

    reason = "registry-unreadable"


def _st():
    import session_tidy
    return session_tidy


def _meta(pipe: str) -> dict:
    pairs = {}
    for part in pipe.split(","):
        key, sep, value = part.partition("=")
        if sep and key.strip():
            pairs[key.strip()] = value
    return pairs


def _jobs_key(jobs) -> str:
    return str(Path(jobs).resolve(strict=False))


def route_identity(meta: dict) -> tuple:
    """(route id, route hash, node) of a registry row: owner rows carry the route as ``route_id`` too."""
    return (meta.get("owner_route_id") or meta.get("route_id") or "",
            meta.get("owner_route_hash") or meta.get("route_hash") or "",
            meta.get("route_node") or "")


def eligible_row(meta: dict) -> bool:
    """A route-bound depth-1 owner, frame, review, support or stage leg; depth-2, route-free and unregistered rows never qualify."""
    route, digest, _ = route_identity(meta)
    return (meta.get("dispatch_depth") == "1" and meta.get("worker_type") in WORKER_TYPES
            and bool(meta.get("parent_sid")) and bool(meta.get("attempt_id")) and bool(route) and bool(digest))


def latest_rows(jobs, attempts=None) -> dict:
    """Latest rows, optionally limited to addressed attempts through the existing index."""
    try:
        from dispatch_registry_cache import registry_view
        view = registry_view(Path(jobs))
        if attempts is None:
            return view.handover_latest()
        return {attempt: row for attempt in attempts
                if (row := view.handover_attempt(attempt)) is not None}
    except OSError:
        return {}


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------

def _snapshot_dir() -> Path:
    return _st().state_root() / "handover"


def _snapshot_path(seat_key: str) -> Path:
    return _snapshot_dir() / f"{seat_key}.json"


def read_snapshot(seat_key: str) -> Optional[dict]:
    data = _st().read_json(_snapshot_path(seat_key))
    if isinstance(data, dict) and data.get("schema") == SCHEMA and isinstance(data.get("bindings"), list) \
            and isinstance(data.get("from"), dict):
        return data
    return None


def _bindings_readable(bindings):
    return isinstance(bindings, list) and all(
        isinstance(binding, dict)
        and all(isinstance(binding.get(key), str) and bool(binding[key])
                for key in ("jobs", "route", "hash", "attempt"))
        and isinstance(binding.get("node"), str)
        and ("parent" not in binding or isinstance(binding["parent"], str) and bool(binding["parent"]))
        for binding in bindings)


def _snapshot_data_usable(data):
    seat = data.get('seat') if isinstance(data, dict) else None
    return (isinstance(seat, dict) and bool(seat.get('key'))
            and seat.get('kind') in {'pane', 'native', 'project'}
            and isinstance(data['from'].get('sid'), str) and bool(data['from']['sid'])
            and _bindings_readable(data.get('bindings')))


def _snapshot_seat_keys() -> set:
    """The seats that have a handover snapshot. The file name is the seat key, so an unreadable one counts."""
    try:
        with os.scandir(_snapshot_dir()) as entries:
            return {entry.name.removesuffix(".json") if entry.name != ".json" else ".json"
                    for entry in entries if entry.name.endswith(".json")}
    except FileNotFoundError:
        return set()


def _unread_snapshots(observed) -> dict:
    """The seats, among these `_snapshot_signature` entries, whose snapshot is there but cannot be read -- empty,
    cut short, refused, damaged or not a plain file -- and when each was last written."""
    unread = {}
    for name, *generation in observed:
        key, (*_inode, written, _size, mode) = Path(name).stem, generation
        if not stat.S_ISREG(mode) or (
                not _snapshot_data_usable(read_snapshot(key)) and os.path.lexists(_snapshot_path(key))):
            unread[key] = written / 1e9
    return unread


def handover_rows(seat, *, read_context=None) -> list[dict]:
    """The seat ledger's handover rows, oldest first."""
    def load():
        st = _st()
        with st.seat_ledger_readonly_scope():
            return [e for e in st._read_ledger_lines(seat, strict=True)
                    if e.get("event") == ROW_EVENT]

    rows = (read_context.handover_rows(seat, load) if read_context is not None else load())
    return sorted(rows, key=lambda r: float(r.get("ts", 0) or 0))


def _peer_message():
    """Load the shared steward-evidence reader without duplicating its rule."""
    path = HERE / "peer-message.py"
    existing = sys.modules.get("peer_message")
    if existing is not None and Path(getattr(existing, "__file__", "")).resolve() == path.resolve():
        return existing
    spec = importlib.util.spec_from_file_location("peer_message", str(path))
    if spec is None or spec.loader is None:
        raise ImportError("peer-message-reader-unavailable")
    module = importlib.util.module_from_spec(spec)
    # Watch resolution calls this for each retained message. Cache code, never
    # its state reads: every call below still opens the current arm and ledger.
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(spec.name, None)
        raise
    return module


# Steward transition rows of each seat ledger, keyed by the ledger's stat
# generation. Role resolution reads every seat ledger (~800 files / 14 MB on the
# live store) several times per steward duty; an unchanged ledger is not read
# again. Ledgers are append-only or replaced whole, so any change moves the
# size, mtime/ctime or inode. Rows are shared read-only, as under
# ``seat_ledger_readonly_scope``.
_TRANSITION_ROWS: dict[str, tuple[tuple, tuple]] = {}
_TRANSITION_ROWS_LOCK = threading.Lock()


def _ledger_generation(path: str):
    """``(is_symlink, generation)`` of one ledger path; generation ``None`` when absent."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False, None
    return stat.S_ISLNK(info.st_mode), (info.st_dev, info.st_ino, info.st_mode, info.st_size,
                                        info.st_mtime_ns, info.st_ctime_ns)


def _seat_transition_rows(st, path: str, key: str):
    """This seat ledger's steward rows, or ``None`` for a symlinked ledger."""
    def read():
        with st.seat_ledger_readonly_scope():
            return tuple(row for row in st._read_ledger_lines(st.Seat("pane", key))
                         if row.get("event") in {ROW_EVENT, "steward-release"})
    link, before = _ledger_generation(path)
    if link:
        return None
    if st._LEDGER_READ_SCOPE.get() is not None or not _TRUST_LEDGER_GENERATIONS.get():
        return read()  # an open read pass keeps its own pinned rows
    with _TRANSITION_ROWS_LOCK:
        held = _TRANSITION_ROWS.get(path)
    if held is not None and before is not None and held[0] == before:
        return held[1]
    rows = read()
    with _TRANSITION_ROWS_LOCK:
        if before is not None and before == _ledger_generation(path)[1]:
            _TRANSITION_ROWS[path] = (before, rows)
        else:
            _TRANSITION_ROWS.pop(path, None)
    return rows


def _transition_rows(seat_key: Optional[str] = None) -> list[tuple[str, dict]]:
    """Read only confirmed steward transitions and releases from the existing seat ledgers."""
    if seat_key:
        return _seat_keys_transition_rows((seat_key,))
    st = _st()
    directory = st.state_root() / "sessions"
    paths = sorted(path for path in directory.glob("*.jsonl")
                   if path.is_file() and not path.is_symlink())
    out = []
    for path in paths:
        rows = _seat_transition_rows(st, str(path), path.stem)
        if rows is not None:
            out.extend((path.stem, row) for row in rows)
    # A ledger that left the directory leaves the cache with it.
    present = {str(path) for path in paths}
    prefix = str(directory) + os.sep
    with _TRANSITION_ROWS_LOCK:
        for stale in [name for name in _TRANSITION_ROWS
                      if name.startswith(prefix) and name not in present]:
            _TRANSITION_ROWS.pop(stale, None)
    return out


def _seat_keys_transition_rows(keys) -> list[tuple[str, dict]]:
    """`_transition_rows` of each seat key in order, resolving the ledger directory once."""
    st = _st()
    prefix = os.path.join(str(st.state_root() / "sessions"), "")
    out = []
    for key in keys:
        rows = _seat_transition_rows(st, prefix + f"{key}.jsonl", key)
        if rows is not None:
            out.extend((key, row) for row in rows)
    return out


def _role_identity(relation: dict) -> str:
    """Role evidence, independent of the ledger that happens to carry it."""
    return json.dumps({field: relation.get(field) for field in (
        "seat_key", "generation", "origin", "holder", "marker_digest", "targets", "lineage")},
        ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _role_follows(before: dict, after: dict) -> bool:
    """Only an exact extension of the recorded same-harness chain supersedes a role."""
    if any(before.get(field) != after.get(field) for field in
           ("seat_key", "generation", "origin", "marker_digest", "targets")):
        return False
    prefix, lineage = before.get("lineage") or [], after.get("lineage") or []
    if len(prefix) >= len(lineage) or lineage[:len(prefix)] != prefix:
        return False
    holder = before.get("holder") or {}
    successor = after.get("holder") or {}
    if holder.get("harness") != successor.get("harness"):
        return False
    sid = holder.get("sid")
    for edge in lineage[len(prefix):]:
        if (not isinstance(edge, dict) or edge.get("from") != sid
                or not edge.get("to") or not edge.get("snapshot_id")):
            return False
        sid = edge["to"]
    return sid == successor.get("sid")


def _role_transition_matches(identity: tuple, relation: dict) -> bool:
    lineage = relation.get("lineage") or []
    if identity[1] == "marker" or not lineage:
        return True  # physical-only legacy evidence remains readable
    edge = json.loads(identity[1])
    last = lineage[-1]
    return (isinstance(last, dict)
            and (edge.get("from"), edge.get("sid"), edge.get("snapshot_id"))
            == (last.get("from"), last.get("to"), last.get("snapshot_id"))
            and edge.get("harness") == (relation.get("holder") or {}).get("harness"))


def _current_roles(states: dict) -> dict:
    eligible = {identity: _role_transition_matches(identity, relation)
                for identity, relation in states.items()}
    groups = {}
    unhashable = object()
    generation_key = {}
    for identity, relation in states.items():
        generation = relation.get('generation')
        try:
            hash(generation)
        except TypeError:
            generation = unhashable
        generation_key[identity] = generation
        if eligible[identity]:
            groups.setdefault(generation, []).append(relation)
    return {identity: relation for identity, relation in states.items()
            if not (eligible[identity] and any(_role_follows(relation, other)
                    for other in groups.get(generation_key[identity], ())))}


def _role_actor(relation: dict, harness: str, sid: str) -> bool:
    return any(relation.get(field) == {"harness": harness, "sid": sid}
               for field in ("origin", "holder"))


def _release_selection(candidates, harness: str, sid: str):
    """The one relation a release by ``(harness, sid)`` can mean, or None.

    One rule shared by recording a release and by folding release rows back:
    a uniquely held relation (holder is the actor) wins; otherwise a sole
    actor candidate that is a confirmed multi-hop successor of the actor
    (lineage of at least two edges starting at the actor). A direct
    successor the actor merely originated is not selectable: binding it
    would release the successor's role, and a resumed actor's own held role
    beside it is the marker relation this rule must not lose.
    """
    actor = {"harness": harness, "sid": sid}
    held = [relation for relation in candidates if relation.get("holder") == actor]
    if len(held) == 1:
        return held[0]
    if not held and len(candidates) == 1:
        candidate = candidates[0]
        lineage = candidate.get("lineage") or []
        # A confirmed multi-hop successor: a continuous chain from the actor
        # to the candidate's holder, every edge carrying its snapshot.
        if (len(lineage) >= 2 and candidate.get("origin") == actor
                and (candidate.get("holder") or {}).get("harness") == harness):
            sid_now, continuous = sid, True
            for edge in lineage:
                if (not isinstance(edge, dict) or edge.get("from") != sid_now
                        or not edge.get("to") or not edge.get("snapshot_id")):
                    continuous = False
                    break
                sid_now = edge["to"]
            if continuous and sid_now == (candidate.get("holder") or {}).get("sid"):
                return candidate
    return None


def _entry_epoch(value) -> Optional[float]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and value.isdigit():
        return float(value)
    try:
        return datetime.datetime.fromisoformat(
            str(value).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def _target_key(target) -> Optional[str]:
    if not isinstance(target, dict):
        return None
    return target.get("session_id") or target.get("name") or None


def _trim_handed_targets(states: dict, relation_times: dict, source=None) -> dict:
    """Drop handed-over targets a rewritten origin marker merely carried over.

    A marker rewritten by its handed-over origin (a resumed old ID granted
    again) carries a new digest, so the successor relation no longer
    supersedes it wholesale and the handed targets resurrect as a ghost
    relation. An entry merely carried over (not newer than the handover)
    stays handed; an entry written after the handover — the origin
    explicitly supervising that target again — is kept. `source` defaults
    to `states` itself; release matching passes the whole canonical ledger
    because the successor relation lives under the old generation while the
    rewritten marker lives under the new one."""
    # Keyed by origin identity and target only — never seat_key: a grant in
    # another window rewrites the marker's seat_key to that window, and the
    # trim must still find the handover. The handed time is the LAST time
    # the origin handed this target over (`max`): with several handovers in
    # one generation only the final successor's relation survives
    # `_current_roles`, and every fold must agree with that one time.
    handed: dict = {}
    for identity, relation in (source or states).items():
        lineage = relation.get("lineage") or []
        if not lineage:
            continue
        origin = relation.get("origin") or {}
        first = lineage[0] if isinstance(lineage[0], dict) else {}
        when = relation_times.get(identity)
        if when is None or first.get("from") != origin.get("sid"):
            continue
        for target in relation.get("targets") or ():
            target_key = _target_key(target)
            if target_key:
                key = (origin.get("harness"), origin.get("sid"), target_key)
                handed[key] = max(when, handed.get(key, when))
    if not handed:
        return states
    trimmed = {}
    for identity, relation in states.items():
        if relation.get("lineage"):
            trimmed[identity] = relation
            continue
        holder = relation.get("holder") or {}
        kept = []
        for target in relation.get("targets") or ():
            target_key = _target_key(target)
            when = handed.get((holder.get("harness"), holder.get("sid"),
                               target_key)) if target_key else None
            entry_ts = _entry_epoch(target.get("ts")) if when is not None else None
            # Second-resolution comparison on both sides (entry stamps are
            # whole seconds, ledger rows carry fractional seconds); an
            # unparsable stamp on a handed target reads as carried over.
            if when is None or (entry_ts is not None and int(entry_ts) > int(when)):
                kept.append(target)
        trimmed[identity] = (relation if len(kept) == len(relation.get("targets") or ())
                             else {**relation, "targets": kept})
    return trimmed


def _role_states(seat_key: Optional[str] = None, *, rows=None, marker_relations=()) -> tuple[dict, set]:
    states, released = {}, set()
    relation_times: dict = {}
    canonical = {}
    for relation in marker_relations:
        identity = (_role_identity(relation), "marker")
        states[identity] = relation
        if relation.get("seat_key"):
            canonical.setdefault(relation["seat_key"], {})[identity] = relation
    for key, row in (_transition_rows(seat_key) if rows is None else rows):
        state = row.get("steward") if isinstance(row.get("steward"), dict) else {}
        for relation in state.get("roles") or ():
            if not isinstance(relation, dict) or not relation.get("generation"):
                continue
            item = dict(relation)
            item["seat_key"] = item.get("seat_key") or key
            # The confirmed edge also belongs to identity. A conflicting alias
            # cannot borrow authority merely by copying a generation or payload.
            edge = json.dumps({field: row.get(field) for field in
                               ("seat_key", "harness", "from", "sid", "snapshot_id", "source")},
                              sort_keys=True, separators=(",", ":"))
            identity = (_role_identity(item), edge)
            states[identity] = item
            row_ts = row.get("ts")
            if isinstance(row_ts, (int, float)) and not isinstance(row_ts, bool):
                relation_times[identity] = min(row_ts, relation_times.get(identity, row_ts))
            if key == item["seat_key"]:
                canonical.setdefault(key, {})[identity] = item
        if (row.get("event") == "steward-release" and row.get("generation")
                and row.get("seat_key", key) == key):
            # A release row written with the matched role identity binds
            # exactly that relation, wherever it lives in the ledger (marker
            # included); if it is nowhere to be found, nothing binds. Rows
            # without the payload keep the selection rule below.
            payload_identity = row.get("role_identity") if isinstance(row.get("role_identity"), str) else ""
            if payload_identity:
                whole = {identity: relation for identity, relation in canonical.get(key, {}).items()
                         if str(relation.get("generation")) == str(row["generation"])}
                # The payload was written from the resolved (handed-trimmed)
                # relation, so match it against both the ledger relation and
                # its trimmed form; older rows carry the untrimmed identity.
                # Both sides go through `_current_roles` first, exactly as
                # the record-time resolved projection did, so the trim keeps
                # the same handed time whichever ledger shape is folded.
                trimmed_whole = _trim_handed_targets(
                    _current_roles(whole), relation_times,
                    source=_current_roles(canonical.get(key, {})))
                released.update(identity for identity, relation in whole.items()
                                if _role_actor(relation, row.get("harness"), row.get("sid"))
                                and payload_identity in (
                                    _role_identity(relation),
                                    _role_identity(trimmed_whole[identity])
                                    if identity in trimmed_whole else ""))
                continue
            # Old release rows have no full payload. Bind them with the same
            # selection rule record_steward_release writes by.
            history = {identity: relation for identity, relation in canonical.get(key, {}).items()
                       if identity[1] != "marker"
                       and str(relation.get("generation")) == str(row["generation"])}
            basis = history or {identity: relation for identity, relation in canonical.get(key, {}).items()
                                if str(relation.get("generation")) == str(row["generation"])}
            candidates = {identity: relation
                          for identity, relation in _current_roles(basis).items()
                          if _role_actor(relation, row.get("harness"), row.get("sid"))}
            selected = _release_selection(list(candidates.values()), row.get("harness"), row.get("sid"))
            if selected is not None:
                released.update(identity for identity, relation in candidates.items()
                                if relation is selected)
            elif history:
                # The held role may live only on its marker, which the history
                # basis excludes; bind it when it is the unique held candidate
                # there (its marker may already be gone, then nothing binds
                # and the predecessor stays open for its holder).
                whole = {identity: relation for identity, relation in canonical.get(key, {}).items()
                         if str(relation.get("generation")) == str(row["generation"])}
                whole_candidates = {identity: relation
                                    for identity, relation in _current_roles(whole).items()
                                    if _role_actor(relation, row.get("harness"), row.get("sid"))}
                selected_whole = _release_selection(list(whole_candidates.values()),
                                                    row.get("harness"), row.get("sid"))
                if selected_whole is not None and selected_whole.get("holder") == {
                        "harness": row.get("harness"), "sid": row.get("sid")}:
                    released.update(identity for identity, relation in whole_candidates.items()
                                    if relation is selected_whole)
    return _trim_handed_targets(_current_roles(states), relation_times), released


def steward_marker_generation(marker: dict) -> str:
    """Stable evidence-generation key, including for source-less legacy markers."""
    encoded = json.dumps(marker, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    digest = hashlib.sha256(encoded).hexdigest()
    return str(marker.get("generation") or digest)


def _marker_relation(harness: str, sid: str, marker: dict, evidence: list[dict], seat_key=None) -> dict:
    encoded = json.dumps(marker, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    digest = hashlib.sha256(encoded).hexdigest()
    return {
        "generation": steward_marker_generation(marker),
        "marker_digest": digest,
        "origin": {"harness": harness, "sid": sid},
        "holder": {"harness": harness, "sid": sid},
        "targets": [dict(target) for target in evidence],
        "lineage": [],
        "seat_key": marker.get("seat_key") or seat_key,
        "released": False,
    }


def resolved_steward_relations(harness: Optional[str] = None, sid: Optional[str] = None, *,
                                seat_key: Optional[str] = None, include_released: bool = False,
                                strict: bool = False) -> list[dict]:
    """Resolve valid original role evidence to its confirmed current same-seat holder.

    This is a read-only projection. It never creates or copies a marker. Ordinary
    handover rows and session aliases are not role evidence.
    (``strict``: a failed read raises instead of reading as an empty ledger.)
    """
    try:
        pm = _peer_message()
        roots, _source = pm.steward_marker_roots()
        markers = pm.read_steward_markers(roots)
        states, releases = _steward_states(pm, markers, _relation_rows(markers) if seat_key is None
                                           else _transition_rows(seat_key), seat_key)
    except Exception:  # noqa: BLE001 - unknown authority is never a new role
        if strict:
            raise
        return []
    return _projected_relations(states, releases, harness, sid, seat_key=seat_key,
                                include_released=include_released)


def _relation_rows(markers, ledgers=None) -> list[tuple[str, dict]]:
    """The transition rows every role of ``markers`` and of the handover snapshots is judged from.
    ``ledgers``: the seat keys of a lineage look already taken, instead of listing them here."""
    keys = _snapshot_seat_keys()
    legacy_marker = False
    for marker in markers.values():
        key = marker.get("seat_key") if isinstance(marker, dict) else None
        if key:
            keys.add(str(key))
        else:
            legacy_marker = True
    if legacy_marker:
        directory = _st().state_root() / "sessions"
        keys.update(ledgers if ledgers is not None else (
            path.stem for path in directory.glob("*.jsonl")
            if path.is_file() and not path.is_symlink()))
    ordered = sorted(keys)
    # One ledger-directory resolution for all seats; an empty key keeps its old read.
    return (_seat_keys_transition_rows(ordered) if all(ordered)
            else [entry for key in ordered for entry in _transition_rows(key)])


_DRAWN_RELATIONS = {}    # a drawing panel's last ``resolved_steward_relations(include_released=True)``, with its inputs


def drawn_steward_relations(markers) -> list[dict] | None:
    """``resolved_steward_relations(include_released=True)`` for the panel draw under way, judged again only when a marker
    or a transition row differs; the rows of an unchanged ledger are not read again (``_seat_transition_rows``). None
    outside a draw. The relations are shared: read, never written."""
    context = _draw_lineage()
    if context is None:
        return None
    try:
        graph = _pass_lineage_graph(context, reuse_compact=True)
        held, look = _DRAWN_RELATIONS.get("held"), (graph.generation, _snapshot_seat_keys())
        if held is not None and held[0] == look and held[1] == markers:
            return held[3]
        rows = _relation_rows(markers, ledgers=[item[0].removesuffix(".jsonl") for item in graph.generation[1]])
        relations = (held[3] if held is not None and held[1] == markers and held[2] == rows else _projected_relations(
            *_steward_states(_peer_message(), markers, rows), include_released=True))
        _DRAWN_RELATIONS["held"] = look, markers, rows, relations
        return relations
    except Exception:  # noqa: BLE001 - the reader then resolves them as any other caller does
        _DRAWN_RELATIONS.clear()
        return None


def _steward_states(pm, markers, rows, seat_key=None):
    marker_relations = []
    marker_reader = getattr(pm, "steward_evidence_targets", None)
    for (marker_harness, marker_sid), marker in markers.items():
        if marker_reader is None:
            continue
        evidence = marker_reader(marker)
        if not evidence:
            continue
        relation = _marker_relation(marker_harness, marker_sid, marker, evidence, seat_key)
        if not relation.get("seat_key"):
            # Legacy markers lack a seat. Infer one only from matching
            # original evidence, never from a generation-only last winner.
            keys = {saved.get("seat_key") or key for key, row in rows
                    for saved in (row.get("steward") or {}).get("roles") or ()
                    if isinstance(saved, dict) and all(saved.get(field) == relation.get(field)
                        for field in ("generation", "origin", "marker_digest", "targets"))}
            if len(keys) == 1:
                relation["seat_key"] = keys.pop()
        marker_relations.append(relation)
    return _role_states(rows=rows, marker_relations=marker_relations)


def _projected_relations(states, releases, harness=None, sid=None, *, seat_key=None, include_released=False) -> list[dict]:
    out = []
    for identity, saved in sorted(states.items()):
        relation = dict(saved)
        relation["released"] = relation.get("released") is True or identity in releases
        holder = relation.get("holder") or {}
        if ((harness is not None and holder.get("harness") != harness)
                or (sid is not None and holder.get("sid") != sid)
                or (seat_key is not None and relation.get("seat_key") not in {None, seat_key})
                or (relation["released"] and not include_released)):
            continue
        out.append(relation)
    return out


def _watch_states(seat_key: Optional[str] = None) -> dict[str, tuple[str, dict]]:
    states = {}
    for key, row in _transition_rows(seat_key):
        steward = row.get("steward") if isinstance(row.get("steward"), dict) else {}
        for watch in steward.get("watches") or ():
            if isinstance(watch, dict) and watch.get("watch_id"):
                value = dict(watch)
                value.setdefault("seat_key", key)
                states[str(watch["watch_id"])] = (key, value)
    return states


def _watch_roots(pm) -> list[Path]:
    try:
        roots, _source = pm.steward_marker_roots()
    except Exception:
        roots = []
    own = pm.peer_state_root()
    return list(dict.fromkeys([Path(own), *(Path(root) for root in roots)]))


def watch_ack_valid(path: Path, watch_id: str, harness: str, sid: str) -> bool:
    """An ACK settles only when its readable record names this exact recipient."""
    data = _st().read_json(path)
    if not isinstance(data, dict):
        return False
    return (data.get("watch_id") in {None, watch_id}
            and data.get("session_id") == sid
            and data.get("harness") in {None, harness})


def _write_fsynced_temp(path: Path, payload: bytes) -> Path:
    """Write a complete sibling file and fsync it before any canonical publication."""
    tmp = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    fd = None
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        view = memoryview(payload)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("short staged state write")
            view = view[written:]
        os.fsync(fd)
        os.close(fd)
        fd = None
    except BaseException:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    return tmp


def _ack_inode(path: Path, watch_id: str, harness: str, sid: str):
    """Read one regular ACK inode without following links; classify torn vs stale data."""
    try:
        before = path.lstat()
    except FileNotFoundError:
        return "missing", None
    except OSError:
        return "unsafe", None
    identity = (before.st_dev, before.st_ino)
    if not stat.S_ISREG(before.st_mode):
        return "unsafe", identity
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return "missing", None
    except OSError:
        return "unsafe", identity
    try:
        opened = os.fstat(fd)
        if (opened.st_dev, opened.st_ino) != identity or not stat.S_ISREG(opened.st_mode):
            return "unsafe", identity
        chunks = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        raw = b"".join(chunks)
    finally:
        os.close(fd)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return "torn", identity
    if not isinstance(data, dict):
        return "torn", identity
    if (data.get("watch_id") in {None, watch_id}
            and data.get("session_id") == sid
            and data.get("harness") in {None, harness}):
        return "current", identity
    return "other", identity


def _unlink_torn_ack(path: Path, identity) -> bool:
    """Remove only the same unreadable regular inode observed under the seat lock."""
    if identity is None:
        return False
    try:
        current = path.lstat()
        if (not stat.S_ISREG(current.st_mode)
                or (current.st_dev, current.st_ino) != identity):
            return False
        os.unlink(path)
        return True
    except OSError:
        return False


def resolved_watch_references(harness: Optional[str] = None, sid: Optional[str] = None, *,
                              seat_key: Optional[str] = None, strict: bool = False) -> list[dict]:
    """Return exact, unresolved watch duties and their current confirmed recipient
    (``strict``: a failed read raises instead of reading as none)."""
    try:
        pm = _peer_message()
        states = _watch_states(seat_key)
        roots = _watch_roots(pm)
    except Exception:  # noqa: BLE001
        if strict:
            raise
        return []
    arms: dict[str, dict] = {}
    for root in roots:
        watch_root = root / "peer-watches"
        try:
            paths = sorted(watch_root.glob("*.json"))
        except OSError:
            continue
        for path in paths:
            # A dotfile here is an atomic-write temp (`.tmp-*.json`, an observation or receipt in
            # flight): its partial identity must never seed this watch's reference ahead of its arm
            # (`_watch_entries` skips dotfiles the same way, or the two listings disagree).
            if path.name.startswith(".") or path.name.endswith((".receipt.json", ".ack.json", ".observation.json")) or path.is_symlink():
                continue
            arm = _st().read_json(path)
            if not isinstance(arm, dict) or not arm.get("watch_id"):
                continue
            watch_id = str(arm["watch_id"])
            ack = watch_root / f"{watch_id}.ack.json"
            original = arm.get("steward") or {}
            seat = arm.get("steward_seat") or {}
            value = {
                "watch_id": watch_id,
                "origin": {"harness": original.get("harness"), "sid": original.get("session_id")},
                "holder": {"harness": original.get("harness"), "sid": original.get("session_id")},
                "seat_key": seat.get("key"),
                "storage_root": str(root),
                "server": arm.get("server") or "default",
                "target": arm.get("target"),
                "agent": dict(arm.get("agent") or {}),
                "until": list(arm.get("until") or []),
                "armed_ts": arm.get("armed_ts"),
                "deadline": arm.get("deadline"),
            }
            previous = states.get(watch_id)
            ack_holder = ((previous[1].get("holder") or {}) if previous else value["holder"])
            if watch_ack_valid(ack, watch_id, ack_holder.get("harness"), ack_holder.get("sid")):
                continue
            states.setdefault(watch_id, (str(value.get("seat_key") or ""), value))
            arms[watch_id] = value
    out = []
    for watch_id, (key, saved) in states.items():
        value = dict(saved)
        if not value.get("seat_key") and key:
            value["seat_key"] = key
        root = Path(str(value.get("storage_root") or pm.peer_state_root()))
        arm = arms.get(watch_id)
        if arm is not None:
            identity = {
                field: arm.get(field) for field in
                ("storage_root", "server", "target", "agent", "until", "armed_ts",
                 "deadline", "origin", "seat_key")
            }
            if any(value.get(field) != expected for field, expected in identity.items()):
                continue
        holder = value.get("holder") or {}
        if watch_ack_valid(root / "peer-watches" / f"{watch_id}.ack.json", watch_id,
                           holder.get("harness"), holder.get("sid")):
            continue
        if ((harness is not None and holder.get("harness") != harness)
                or (sid is not None and holder.get("sid") != sid)
                or (seat_key is not None and value.get("seat_key") != seat_key)):
            continue
        out.append(value)
    return out


def _watch_reference_from_arm(watch_id: str, root: Path, arm: dict) -> dict:
    steward = arm.get("steward") or {}
    seat = arm.get("steward_seat") or {}
    return {
        "watch_id": watch_id,
        "origin": {"harness": steward.get("harness"), "sid": steward.get("session_id")},
        "holder": {"harness": steward.get("harness"), "sid": steward.get("session_id")},
        "seat_key": seat.get("key"), "storage_root": str(root),
        "server": arm.get("server") or "default", "target": arm.get("target"),
        "agent": dict(arm.get("agent") or {}), "until": list(arm.get("until") or []),
        "armed_ts": arm.get("armed_ts"), "deadline": arm.get("deadline"),
    }


def resolve_watch(watch_id: str, *, seat_key: Optional[str] = None,
                  include_acked: bool = False) -> Optional[dict]:
    """Resolve one duty by its exact arm and seat ledger without scanning all watches."""
    try:
        pm = _peer_message()
        primary = Path(pm.peer_state_root())
        roots = [primary]
        primary_path = primary / "peer-watches" / f"{watch_id}.json"
        if not primary_path.is_file():
            roots.extend(Path(root) for root in _watch_roots(pm) if Path(root) != primary)
        for root in roots:
            watch_root = root / "peer-watches"
            arm_path = watch_root / f"{watch_id}.json"
            arm = _st().read_json(arm_path)
            if isinstance(arm, dict) and arm.get("watch_id") == watch_id:
                value = _watch_reference_from_arm(watch_id, root, arm)
                key = value.get("seat_key")
                if seat_key is not None and key != seat_key:
                    continue
                if key:
                    saved = _watch_states(key).get(watch_id)
                    if saved:
                        row_key, relation = saved
                        if row_key != key or any(relation.get(field) != value.get(field) for field in
                                ("origin", "seat_key", "storage_root", "server", "target", "agent",
                                 "until", "armed_ts", "deadline")):
                            return None
                        value = dict(relation)
                holder = value.get("holder") or {}
                acked = watch_ack_valid(watch_root / f"{watch_id}.ack.json", watch_id,
                                        holder.get("harness"), holder.get("sid"))
                if acked and not include_acked:
                    return None
                return value
        return None
    except Exception:  # noqa: BLE001 - unreadable lineage remains pending, not retargeted
        return None


def watch_delivery_binding(watch_ids: Iterable[str], *, include_acked: bool = False) -> Optional[dict]:
    """Snapshot the current holders and confirmed handover lineages for exact watches."""
    ids = list(watch_ids)
    if not ids or any(not isinstance(watch_id, str) or not watch_id for watch_id in ids):
        return None
    watches = []
    recipient = None
    for watch_id in ids:
        relation = resolve_watch(watch_id, include_acked=include_acked)
        if not isinstance(relation, dict) or relation.get("watch_id") != watch_id:
            return None
        holder = relation.get("holder") or {}
        current = {"harness": holder.get("harness"), "session_id": holder.get("sid")}
        seat_key = relation.get("seat_key")
        lineage = relation.get("lineage") or []
        if (current["harness"] not in {"claude", "codex", "opencode"}
                or not isinstance(current["session_id"], str) or not current["session_id"]
                or not isinstance(seat_key, str) or not seat_key
                or not isinstance(lineage, list)
                or any(not isinstance(item, dict) for item in lineage)):
            return None
        if recipient is not None and recipient != current:
            return None
        recipient = current
        watches.append({
            "watch_id": watch_id,
            "seat_key": seat_key,
            "holder": current,
            # The writer appends each confirmed A -> B transition here. Keep
            # that lineage as the generation; do not infer a second owner.
            "handover_generation": list(lineage),
        })
    return {"recipient": recipient, "watches": watches}


@contextlib.contextmanager
def watch_delivery_binding_lock(binding: dict):
    """Hold the existing seat writer locks while rechecking a watch binding."""
    watches = binding.get("watches") if isinstance(binding, dict) else None
    if not isinstance(watches, list) or not watches:
        yield False
        return
    ids, keys = [], set()
    for watch in watches:
        if not isinstance(watch, dict):
            yield False
            return
        watch_id, key = watch.get("watch_id"), watch.get("seat_key")
        if (not isinstance(watch_id, str) or not watch_id
                or not isinstance(key, str) or not key):
            yield False
            return
        ids.append(watch_id)
        keys.add(key)
    stack = contextlib.ExitStack()
    try:
        import session_tidy
        for key in sorted(keys):
            stack.enter_context(session_tidy.seat_lock(key))
        current = watch_delivery_binding(ids, include_acked=True)
    except (OSError, ValueError, RuntimeError):
        stack.close()
        yield False
        return
    try:
        yield current == binding
    finally:
        stack.close()


def watch_acknowledgements_valid(binding: dict) -> bool:
    """Confirm every exact watch in a locked current binding has a durable ACK."""
    watches = binding.get("watches") if isinstance(binding, dict) else None
    recipient = binding.get("recipient") if isinstance(binding, dict) else None
    if not isinstance(watches, list) or not watches or not isinstance(recipient, dict):
        return False
    for watch in watches:
        if not isinstance(watch, dict):
            return False
        watch_id, seat_key = watch.get("watch_id"), watch.get("seat_key")
        if (not isinstance(watch_id, str) or not watch_id
                or not isinstance(seat_key, str) or not seat_key):
            return False
        relation = resolve_watch(watch_id, seat_key=seat_key, include_acked=True)
        if not isinstance(relation, dict) or relation.get("watch_id") != watch_id:
            return False
        holder = relation.get("holder") or {}
        if (holder.get("harness") != recipient.get("harness")
                or holder.get("sid") != recipient.get("session_id")):
            return False
        root = Path(str(relation.get("storage_root") or ""))
        if (not root.is_absolute()
                or not watch_ack_valid(root / "peer-watches" / f"{watch_id}.ack.json",
                                       watch_id, recipient.get("harness"),
                                       recipient.get("session_id"))):
            return False
    return True


def acknowledge_watch(watch_id: str, harness: str, sid: str, carrier: str, *,
                      wait: Optional[float] = None) -> str:
    """Create the original watch ACK only for its revalidated current recipient
    (``wait``: bound on the seat lock; still held after it reads as ``unknown``)."""
    try:
        row = resolve_watch(watch_id, include_acked=True)
        if row is None:
            return "unknown"
        holder = row.get("holder") or {}
        if holder.get("harness") != harness or holder.get("sid") != sid:
            return "not-recipient"
        root = Path(str(row.get("storage_root") or ""))
        if not root.is_absolute():
            return "unknown"
        path = root / "peer-watches" / f"{watch_id}.ack.json"
        seat_key = row.get("seat_key")
        lock = _st().seat_lock(str(seat_key), wait=wait) if seat_key else contextlib.nullcontext()
        with lock:
            if root.is_symlink() or path.parent.is_symlink():
                return "unknown"
            identity_fields = ("seat_key", "storage_root", "server", "target", "agent",
                               "until", "armed_ts", "deadline", "origin")
            for _attempt in range(4):
                current = resolve_watch(watch_id, seat_key=seat_key, include_acked=True)
                if not current:
                    return "unknown"
                current_holder = current.get("holder") or {}
                if current_holder != holder:
                    return "not-recipient"
                if any(current.get(field) != row.get(field) for field in identity_fields):
                    return "unknown"

                status, inode = _ack_inode(path, watch_id, harness, sid)
                if status == "current":
                    return "already"
                if status == "torn":
                    # Re-resolve immediately before removing the exact corrupt inode. A
                    # stale predecessor cannot clear a successor's competing ACK.
                    current = resolve_watch(watch_id, seat_key=seat_key, include_acked=True)
                    if (not current or (current.get("holder") or {}) != holder
                            or any(current.get(field) != row.get(field)
                                   for field in identity_fields)):
                        return "not-recipient" if current else "unknown"
                    if not _unlink_torn_ack(path, inode):
                        continue
                    continue
                if status != "missing":
                    return "unknown"

                payload = (json.dumps({"watch_id": watch_id, "carrier": str(carrier)[:80],
                                      "session_id": sid, "harness": harness,
                                      "ts": _st().now_epoch()}, sort_keys=True) + "\n").encode("utf-8")
                tmp = _write_fsynced_temp(path, payload)
                try:
                    try:
                        # A hard link claims the canonical name atomically without
                        # replacing a competing valid ACK.
                        os.link(tmp, path, follow_symlinks=False)
                    except FileExistsError:
                        continue
                    return "created"
                finally:
                    with contextlib.suppress(OSError):
                        os.unlink(tmp)
            return "unknown"
    except Exception:  # noqa: BLE001 - uncertainty does not consume the watch
        return "unknown"


def collect_snapshot_steward(seat, harness: str, sid: str) -> Optional[dict]:
    roles = resolved_steward_relations(harness, sid, seat_key=seat.key)
    watches = resolved_watch_references(harness, sid, seat_key=seat.key)
    if not roles and not watches:
        return None
    return {"schema": 1, "roles": roles, "watches": watches}


def _revalidate_snapshot_steward(seat, harness: str, sid: str, payload: dict) -> Optional[dict]:
    """Recheck collected role/watch identities inside the seat writer transaction."""
    if not isinstance(payload, dict) or payload.get("schema") != 1:
        raise RuntimeError("snapshot-steward-payload-invalid")
    current_roles = resolved_steward_relations(seat_key=seat.key, include_released=True)
    roles = []
    for candidate in payload.get("roles") or ():
        if not isinstance(candidate, dict) or not candidate.get("generation"):
            raise RuntimeError("snapshot-steward-role-invalid")
        matches = [row for row in current_roles if _role_identity(row) == _role_identity(candidate)]
        if len(matches) != 1:
            raise RuntimeError("snapshot-steward-role-unresolved")
        current = matches[0]
        if current.get("released") is True:
            continue
        holder = current.get("holder") or {}
        if holder.get("harness") != harness or holder.get("sid") != sid:
            raise RuntimeError("snapshot-steward-holder-changed")
        roles.append(current)

    current_watches = {str(row.get("watch_id")): row for row in
                       resolved_watch_references(seat_key=seat.key)}
    watches = []
    for candidate in payload.get("watches") or ():
        if not isinstance(candidate, dict) or not candidate.get("watch_id"):
            raise RuntimeError("snapshot-watch-invalid")
        watch_id = str(candidate["watch_id"])
        current = current_watches.get(watch_id)
        if current is None:
            root = Path(str(candidate.get("storage_root") or ""))
            holder = candidate.get("holder") or {}
            if (root.is_absolute() and watch_ack_valid(
                    root / "peer-watches" / f"{watch_id}.ack.json", watch_id,
                    holder.get("harness"), holder.get("sid"))):
                continue
            raise RuntimeError("snapshot-watch-unresolved")
        if any(candidate.get(field) != current.get(field) for field in
               ("seat_key", "storage_root", "server", "target", "agent", "until", "deadline", "origin")):
            raise RuntimeError("snapshot-watch-identity-changed")
        holder = current.get("holder") or {}
        if holder.get("harness") != harness or holder.get("sid") != sid:
            raise RuntimeError("snapshot-watch-holder-changed")
        watches.append(current)
    if not roles and not watches:
        return None
    return {"schema": 1, "roles": roles, "watches": watches}


def carry_successor_messages(row: dict) -> None:
    """A recorded move of a session takes its waiting requests and watch results to the new one's list.

    Both ledger appenders (this module's and ``session_tidy._append_ledger_entry``) call this once
    the row is durable. The list is a derived hint, so a failure never fails the writer; the
    runner's index rebuild adds what was missed.
    """
    try:
        if row.get("event") not in {"handover", "succession"}:
            return
        origin = _st()._handover_origin(row)
        target = (row.get("harness"), row.get("sid"))
        if origin is None or origin == target:
            return
        _peer_message().carry_listed_rows(origin, target)
    except Exception:  # noqa: BLE001 - derived observation only
        return


def _append_transition_row(seat, row: dict) -> None:
    """Atomically publish one fsynced transition before any predecessor is retired.

    Rewriting the bounded seat ledger from its complete newline-terminated prefix also
    discards a torn tail left by a stopped write; a whole last record that lost only its
    newline stays. A failed staged write/fsync never changes the canonical ledger, so a
    retry still sees the predecessor as holder.
    """
    st = _st()
    path = st._ledger_path(seat)
    st.ensure_dir(path.parent)
    st._reject_symlink(path)
    current = st.read_bytes(path)
    if current is None:
        if path.exists() or path.is_symlink():
            raise OSError("unable to read seat ledger before transition")
        current = b""
    complete_end = current.rfind(b"\n") + 1
    tail = st._parse_ledger_lines(current[complete_end:])
    replacement = current[:complete_end] + "".join(
        json.dumps(item, ensure_ascii=False, sort_keys=True) + "\n"
        for item in [*(tail if tail.usable else ()), row]).encode("utf-8")
    tmp = _write_fsynced_temp(path, replacement)
    try:
        st._reject_symlink(path)
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
    # Folding is compaction after the durable transition boundary. If it fails, the
    # canonical row is already committed and must not be reported as an uncommitted hop.
    with contextlib.suppress(Exception):
        st._fold_ledger(seat)
    carry_successor_messages(row)


def _bump_dispatch_edge_generation(jobs=None) -> None:
    """A confirmed edge change invalidates derived recipient inboxes.

    Only discovery reads the generation, and a missed bump costs one periodic
    runner reconciliation; it never grants or revokes authority, which every
    record re-reads. The canonical ledger row is already durable here, so a
    failure to record this derived observation never fails the writer.
    """
    try:
        import dispatch_recipient_inbox as inbox
        inbox.bump_edge_generation(inbox.dispatch_inbox_root(jobs=jobs))
    except Exception:  # noqa: BLE001 - derived observation only
        return


def record_steward_release(seat, harness: str, sid: str, generation: str, now=None, *, relation=None) -> bool:
    """Revoke the unique actor-bound canonical relation under the caller's seat lock."""
    if not generation:
        return False
    current = [row for row in resolved_steward_relations(seat_key=seat.key, include_released=True)
               if str(row.get("generation")) == str(generation) and _role_actor(row, harness, sid)]
    selected = _release_selection(current, harness, sid)
    if relation is not None:
        matched = [row for row in current
                   if _role_identity(row) == _role_identity(relation)
                   or _role_follows(relation, row)]
        # Write the row only when the relation this call matched is the very
        # relation the shared selection rule picks; otherwise the fold would
        # bind a different role (or none) while answering True.
        if len(matched) != 1 or selected is None or _role_identity(selected) != _role_identity(matched[0]):
            return False
        current = matched
    elif selected is None:
        if current:
            return False
        # No candidate at all: the legacy bare-row check below may still
        # prove an already-recorded physical-only release.
    else:
        current = [selected]
    if current and current[0].get("released"):
        return True
    # Preserve the legacy physical-only writer. A bare old release is not
    # idempotence evidence for a different relation that later reuses its label.
    if not current and relation is not None:
        return False
    if not current and any(row.get("event") == "steward-release"
                           and str(row.get("generation")) == str(generation)
                           and row.get("seat_key", key) == seat.key
                           and (row.get("harness"), row.get("sid")) == (harness, sid)
                           for key, row in _transition_rows(seat.key)):
        return True
    _append_transition_row(seat, {
        "ts": _st().now_epoch() if now is None else now,
        "harness": harness, "sid": sid, "event": "steward-release",
        "seat_key": seat.key, "generation": generation,
        # The relation this release matched, so the fold binds exactly it
        # (readers that do not know the field ignore it).
        **({"role_identity": _role_identity(current[0])} if current else {}),
    })
    return True


def _seat_of(key: str, snapshot: Optional[dict] = None):
    st = _st()
    data = (snapshot or {}).get("seat") if snapshot else None
    if isinstance(data, dict) and data.get("key") == key:
        return st.seat_from_dict(data)
    return st.Seat("pane", key)


def pane_seat(env=None, harness: Optional[str] = None, sid: Optional[str] = None, pid: Optional[int] = None):
    """The proven pane or exact native seat; project seats never hand over."""
    st = _st()
    env = os.environ if env is None else env
    detected, own_sid = st.session_from_env(harness, env)
    seat = st.resolve_seat(harness or detected, env=env, sid=sid or own_sid, project=False, pid=pid)
    return seat if seat.kind in ("pane", "native") else None


@contextlib.contextmanager
def readiness_transition_lock(pane: str, server: str, socket_path: Optional[str] = None,
                             *, wait: Optional[float] = None):
    """Use the existing pane-seat lock while a watch checks and publishes readiness.

    Handover and tidy-claim writers for this pane already take this lock. The
    watch lock is per-watch and does not coordinate those writers.
    """
    if not isinstance(pane, str) or not pane or pane == "-":
        raise ValueError("readiness-pane-identity-invalid")
    st = _st()
    env = {}
    if isinstance(server, str) and server and server != "default":
        env["AGENT_HERDR_SESSION"] = server
    if isinstance(socket_path, str) and socket_path:
        env["HERDR_SOCKET_PATH"] = socket_path
    endpoint = st._endpoint_scope(env)
    seat_key = (st._digest("pane", endpoint, pane) if endpoint
                else st._digest("pane", pane))
    with st.seat_lock(seat_key, wait=wait):
        yield


# ---------------------------------------------------------------------------
# Bindings: which registered attempts a session answers for
# ---------------------------------------------------------------------------

def binding_of(jobs, meta: dict) -> dict:
    """``parent`` is the registered parent, the key its pending records stay stored under."""
    route, digest, node = route_identity(meta)
    return {"jobs": _jobs_key(jobs), "attempt": meta["attempt_id"], "route": route, "hash": digest, "node": node,
            "parent": str(meta.get("parent_sid") or "")}


def _binds(bindings: Iterable[dict], jobs, meta: dict) -> bool:
    """A binding is exact on registry file, route id, route hash and node.  A replacement
    attempt of the same logical node shares all four, so the lineage follows it; the attempt
    id in the binding is the audit record, not a key."""
    key = _jobs_key(jobs)
    route, digest, node = route_identity(meta)
    return any(b.get("jobs") == key and b.get("route") == route and b.get("hash") == digest
               and b.get("node") == node for b in bindings if isinstance(b, dict))


class RecipientResolution(NamedTuple):
    session_id: str
    harness: str
    state: str
    registered_session: str
    registered_harness: str
    reason: str = ""


def recipient_continuation(result, actor=None):
    from route_authority import ContinuationDecision, lineage_unreadable_wait
    if result.state == "unreadable":
        return lineage_unreadable_wait({"parent_sid": result.registered_session}, cause=result.reason)
    if actor is not None and result.session_id != actor:
        return ContinuationDecision(False, "protected", "work-parent-recovery-required", "report")
    return ContinuationDecision(True, "continue")



def _lineage_index(read_context=None):
    """Compatibility rows projection; graph health owns the observation."""
    try:
        return _lineage_seats(read_context=read_context), ""
    except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
        return {}, "handover-unreadable:" + str(exc)


def resolve_recipient(question, *, metadata=None, jobs=None, session="", harness="", read_context=None):
    """Answer each recipient question from the common qualified observation.

    An observation that cannot be read is looked at once more and that answer stands: another
    session writing its ledger under the first read leaves the lineage readable. Ownership,
    continuation and delivery all judge from this one answer.
    """
    asked = {"metadata": metadata, "jobs": jobs, "session": session, "harness": harness,
             "read_context": read_context}
    result = _observe_recipient(question, **asked)
    return _observe_recipient(question, **asked) if result.state == "unreadable" else result


def _observe_recipient(question, *, metadata, jobs, session, harness, read_context):
    """One observation of ``resolve_recipient``'s answer."""
    metadata = metadata or {}
    notice = question in {"attempt-parent", "owner-session"}
    registered = str((metadata.get("session_id") if notice else metadata.get("parent_sid")) or session or "")
    original_harness = str((metadata.get("harness") if notice else _registered_parent_harness(metadata)) or harness or "")
    try:
        if notice:
            from dispatch_completion_join import current_attempt_row, read_supervisor_phase_state
            from dispatch_contract import dispatch_state_root
            from harness_capabilities import parent_completion
            row = current_attempt_row(jobs, metadata["attempt_id"], read_context=read_context) if jobs is not None else None
            # The parent is a fact recorded at launch, so how the child ended never hides it; only
            # the attempt's own session (nobody is left to read it once it ended) needs a live row.
            if row is None or (question == "owner-session" and row.status not in {"open", "running", "done"}):
                raise ValueError("notice-attempt-unavailable")
            if question == "owner-session":
                if row.metadata.get("harness") != original_harness:
                    raise ValueError("notice-consumer-harness-mismatch")
                state = read_supervisor_phase_state(dispatch_state_root(jobs) / "supervisor-state" /
                    (metadata["attempt_id"] + ".json"), metadata["attempt_id"])
                if state is None or not isinstance(state.resource, dict) or state.resource.get("session_id") != registered:
                    raise ValueError("notice-consumer-unavailable")
                return RecipientResolution(registered, original_harness, "no-handover", registered, original_harness)
            if (row.metadata.get("parent_sid") != registered
                    or (_registered_parent_harness(row.metadata) or original_harness) != original_harness
                    or row.metadata.get("parent_completion_delivery") != parent_completion(original_harness).get("carrier")):
                raise ValueError("notice-parent-mismatch")
            return resolve_recipient("job-holder", metadata=row.metadata, jobs=jobs,
                session=registered, harness=original_harness, read_context=read_context)
        graph = _pass_lineage_graph(read_context)
        if question in {"seat-successor", "cross-harness-successor", "watch-target"}:
            current, current_harness, disposition = _seat_end(
                graph, original_harness, registered,
                cross_harness_only=question in {"cross-harness-successor", "watch-target"})
            if question == "watch-target" and disposition == "self":
                # Ordinary watch replacement is still a native conversation
                # successor. A confirmed cross-harness handover moves the work.
                current, disposition = _chain_end(graph, original_harness, registered)
        elif question == "job-holder":
            if not registered or jobs is None or not eligible_row(metadata):
                current, current_harness, disposition = registered, original_harness, "self"
            else:
                jobs_key = read_context.jobs_key(jobs) if read_context is not None else _jobs_key(jobs)
                current, current_harness, disposition = _lineage_holder(graph,
                    (jobs_key, *route_identity(metadata)), registered, original_harness)
        else:
            raise ValueError("unknown-recipient-question")
        if disposition == "unresolved":
            raise _unresolved(graph, (current_harness, current))
        return RecipientResolution(current, current_harness,
            "confirmed" if (current, current_harness) != (registered, original_harness) else "no-handover",
            registered, original_harness)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
        return RecipientResolution("", "", "unreadable", registered, original_harness,
                                   "handover-unreadable:" + str(exc))


def seat_way(session, harness, *, read_context=None):
    """``((harness, sid), ...)``: this session, then each that took its seat on by a confirmed handover, the last
    being ``resolve_recipient("seat-successor")``'s answer; None while the lineage cannot be read."""
    end = resolve_recipient("seat-successor", session=session, harness=harness, read_context=read_context)
    if end.state == "unreadable":
        return None
    way = [(harness, session)]
    if end.state == "confirmed":
        try:
            onward = dict(_pass_lineage_graph(read_context).seat_edges)
        except (OSError, ValueError, TypeError):
            return None
        vertex = way[0] if way[0] in onward else ("", session)     # a legacy row names no harness
        while vertex in onward and len(way) <= len(onward):
            vertex = onward[vertex]
            way.append(vertex)
    return tuple(way)


def current_draw():
    """The panel draw under way (``runtime_observation.KeptReads``), or None. (A process that draws none never loads it.)"""
    observation = sys.modules.get("runtime_observation")
    return observation.current_draw() if observation is not None else None


_SEATS_MOVED = {}        # what a drawing panel last read of one graph's rows (``held``: the rows, the answer)


def seats_moved(read_context=None) -> dict:
    """``{(harness, sid): ((harness, sid) that holds its seat now, when it handed the seat on)}`` of every session whose
    seat went on by a confirmed handover, from one observation: whoever took a seat on reads as the window before it.

    One route handed to another window (``source=assign``) moves no seat. A seat that forked, one whose handover cannot be
    read and a lineage that cannot be read at all are left out: they read as never handed on, and nothing is guessed.
    ``read_context``: the lineage a caller already observed; without one the published relation rows are read once."""
    if read_context is None:
        from peer_read_context import PeerReadContext
        read_context = PeerReadContext(compact_lineage=True)
    try:
        graph = _pass_lineage_graph(read_context, reuse_compact=getattr(read_context, "compact_lineage", False))
        held, basis = _SEATS_MOVED.get("held"), (graph.ledger_rows, graph.seat_edges, graph.seat_unresolved)
        if current_draw() is not None and held is not None and all(old is new for old, new in zip(held[0], basis)):
            return dict(held[1])
        st, when = _st(), {}
        for row in (row for rows in graph.ledger_rows.values() for row in rows if row.get("event") in (ROW_EVENT, "succession")):
            if row.get("source") == "retire" or st.tidy_lineage_edge(row) is not None:
                # (a legacy row names its origin's id alone; the first row of a move is when it was made)
                pair = st._handover_origin(row)[1], (row["harness"], row["sid"])
                when[pair] = min(when.get(pair, math.inf), float(row.get("ts") or 0))
        onward, moved = dict(graph.seat_edges), {}
        for origin, holder in onward.items():
            if origin[0] and origin not in graph.seat_unresolved and (origin[1], holder) in when:
                left = when[origin[1], holder]
                while holder in onward:
                    holder = onward[holder]
                moved[origin] = holder, left
        if current_draw() is not None:
            _SEATS_MOVED["held"] = basis, dict(moved)
        return moved
    except (OSError, ValueError, TypeError, KeyError):
        return {}


# Who holds each owner row's job now is a pure function of the row and one lineage graph. A graph
# is one object for as long as the ledgers keep their incarnation, so the answers are kept on it
# (this one slot) and a row that did not change, under a lineage that did not change, is not
# resolved again. The lineage observation itself is made every pass (``_pass_lineage_graph``).
_HOLDER_LOCK = threading.Lock()
_HOLDER_MEMO = {"graph": None, "answers": {}}
_HOLDER_METRICS = {"holder_resolves": 0, "holder_memo_hits": 0}


def holder_metrics() -> dict:
    return dict(_HOLDER_METRICS)


def job_holders(records, jobs, *, read_context=None) -> list:
    """``resolve_recipient("job-holder", ...)`` of each registry record, in order.

    Same answers as asking one by one; a record object the previous pass already resolved, while
    the lineage graph is still the same object and the registry path resolves to the same key,
    answers from memory. An unreadable lineage is not kept. The memory is dropped when the lineage
    changes, and thinned to the records asked about when it holds many that nobody asks about any
    more (a registry rewrite replaces record objects).
    """
    def direct(record):
        return resolve_recipient("job-holder", metadata=record.handover_metadata(), jobs=jobs,
                                 read_context=read_context)
    try:
        graph = _pass_lineage_graph(read_context)
        jobs_key = read_context.jobs_key(jobs) if read_context is not None else _jobs_key(jobs)
    except (OSError, ValueError, TypeError):
        return [direct(record) for record in records]
    with _HOLDER_LOCK:
        if _HOLDER_MEMO["graph"] is not graph:
            _HOLDER_MEMO["graph"], _HOLDER_MEMO["answers"] = graph, {}
        answers = _HOLDER_MEMO["answers"]
    out = []
    for record in records:
        key = (jobs_key, id(record))
        hit = answers.get(key)
        if hit is not None and hit[0] is record:
            _HOLDER_METRICS["holder_memo_hits"] += 1
            out.append(hit[1])
            continue
        _HOLDER_METRICS["holder_resolves"] += 1
        answer = direct(record)
        if answer.state != "unreadable":
            answers[key] = (record, answer)
        out.append(answer)
    if len(answers) > 2 * len(records) + 64:
        live = {(jobs_key, id(record)) for record in records}
        with _HOLDER_LOCK:
            if _HOLDER_MEMO["answers"] is answers:
                # (of this registry: another one's records are not asked about here)
                for key in [key for key in answers if key[0] == jobs_key and key not in live]:
                    answers.pop(key, None)
    return out


def resolve_attempt_recipient(jobs, attempt, registered, harness="", *, read_context=None):
    """Missing exact rows still consult ledger bindings; damaged input waits."""
    from dispatch_registry_cache import registry_snapshot
    try:
        try:
            snapshot = (read_context.registry_snapshot(Path(jobs))
                        if read_context is not None else registry_snapshot(Path(jobs)))
        except FileNotFoundError:
            snapshot = None
        if snapshot is not None and not snapshot.complete:
            raise ValueError(snapshot.reason)
        row = snapshot.view.handover_attempt(attempt) if snapshot is not None else None
        if row is not None:
            if row[1].get("parent_sid") != registered:
                raise ValueError("registered-parent-mismatch")
            return resolve_recipient("job-holder", metadata=row[1], jobs=jobs,
                                     session=registered, harness=harness, read_context=read_context)
        graph = _pass_lineage_graph(read_context)
        bindings = set()
        legacy_membership_unknown = False
        for rows in graph.ledger_rows.values():
            for row in rows:
                origin = _st()._handover_origin(row)
                for binding in row.get("bindings") or ():
                    parent = str(binding.get("parent") or (origin[1] if origin else ""))
                    if (binding.get("jobs") == _jobs_key(jobs) and parent == registered
                            and not binding.get("attempt")):
                        legacy_membership_unknown = True
                    if (binding.get("jobs") == _jobs_key(jobs) and binding.get("attempt") == attempt
                            and parent == registered):
                        bindings.add((_logical_key(binding), parent))
        owners = {_lineage_holder(graph, key, parent, harness) for key, parent in bindings}
        if len(owners) > 1 or any(state == "unresolved" for _sid, _harness, state in owners):
            raise _unresolved(graph, next(((name, sid) for sid, name, _state in owners
                                           if (name, sid) in graph.unread), None), "handover-conflicting-attempt")
        if owners:
            current, current_harness, _state = next(iter(owners))
        else:
            # With no binding this is still a job question, not seat succession.
            if legacy_membership_unknown or _chain_end(graph, harness, registered)[1] != "self":
                raise _unresolved(graph, (harness, registered), "missing-attempt-binding")
            current, current_harness = registered, harness
        return RecipientResolution(current, current_harness,
            "confirmed" if (current, current_harness) != (registered, harness) else "no-handover", registered, harness)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
        return RecipientResolution("", "", "unreadable", registered, harness,
                                   "handover-unreadable:" + str(exc))


def _lineage_seats(extra=(), *, read_context=None) -> dict:
    """Compatibility projection over the single normalized graph snapshot."""
    graph = _pass_lineage_graph(read_context)
    return {key: [dict(row) for row in rows if row.get("event") in {"handover", "succession"}]
            for key, rows in graph.ledger_rows.items()}


def _lineage_successor(rows_by_seat: dict, sid: str, harness: str) -> str:
    """Legacy private wrapper; unresolved is explicitly the original SID."""
    end, state = chain_end(harness, sid)
    return sid if state == "unresolved" else end


def _lineage_holder(graph: LineageGraph, key: tuple, registered: str, harness: str, *,
                    traversed=None) -> tuple[str, str, str]:
    """Who answers for one logical job (jobs, route, hash, node) now.

    The latest row that binds the job names its holder (a later hand-off wins).  From there the
    job follows the holder's confirmed same-harness graph even without another
    binding; a cross-pane ``retire`` row moves it only when it binds it. The
    queried session therefore answers only while it is the end of that chain.
    Keep the selected holder's disposition: an unresolved explicit handoff
    cannot restore the registered parent or authorize the ambiguous holder."""
    if key in graph.binding_conflicts:
        return registered, harness, "unresolved"
    latest = graph.binding_rows.get(key)
    holder = registered
    if latest is not None:
        row = latest
        holder = str(row.get("sid") or registered)
        harness = str(row.get("harness") or harness)
    # Explicit bindings are authority independent of the row's source (in
    # particular, legacy schema-1 and cross-harness retire handovers). Only
    # the shared source-qualified graph can advance that exact holder without
    # another binding. A later legacy binding for a different job is not an
    # unbound edge, nor can chronological rows bypass a fork.
    end, state = _chain_end(graph, harness, holder, traversed=traversed)
    return end, harness, state


def seats_before(seat_edges, vertex) -> list:
    """Every session whose seat went on to ``vertex``, over any number of recorded moves."""
    found, pending = {vertex}, [vertex]
    while pending:
        target = pending.pop()
        new = {origin for origin, onward in seat_edges if onward == target} - found
        found |= new
        pending += new
    return sorted(found - {vertex})


# What this process read of who supervises whom and who has ended, for a few seconds and however many items ask.
_SUPERVISION_SECONDS = 5.0
_SUPERVISION: dict = {}


def _supervision(*, fresh=False) -> dict:
    """``names``: every session a supervision marker names, with the markers' owners; ``liveness``: the end probe."""
    import human_gate_observation
    probe, pm = human_gate_observation._session_liveness_probe, _peer_message()
    roots = pm.steward_marker_roots()[0]
    key, held = (tuple(map(str, roots)), probe), _SUPERVISION.get("held")
    if fresh or held is None or held["key"] != key or time.monotonic() - held["at"] >= _SUPERVISION_SECONDS:
        names = {}
        for owner, marker in pm.read_steward_markers(roots).items():
            for target in pm.steward_evidence_targets(marker):
                if target.get("session_id"):
                    names.setdefault((str(target.get("harness") or "").lower(), target["session_id"]), set()).add(owner)
        held = _SUPERVISION["held"] = {"key": key, "at": time.monotonic(), "names": names, "liveness": probe()}
    return held


def _open_relations(look) -> list:
    """The open supervision relations of this look, read once when a session it names has ended."""
    if "relations" not in look:
        look["relations"] = [relation for relation in _peer_message()._fleet_steward().read_relations()
                             if relation.get("released") is not True]
    return look["relations"]


def supervision_names(edges, vertex, *, but=None) -> bool:
    """Whether a supervision marker names this session or another of its seat: the cheap look before the question.
    ``but``: whose own markers do not count (a supervisor's own words never come back to it)."""
    look = _supervision()
    if look["names"].get(vertex) == {but}:
        return False
    if look.get("edges") is not edges:
        near, seats, pending = {}, set(look["names"]), list(look["names"])
        for origin, onward in edges:
            near.setdefault(origin, []).append(onward)
            near.setdefault(onward, []).append(origin)
        while pending:
            new = set(near.get(pending.pop(), ())) - seats
            seats |= new
            pending += new
        look.update(edges=edges, seats=seats)
    return vertex in look["seats"]


def _own_rows(look, harness: str, session: str) -> list:
    """The rows of this session's own ledger, read once in a look."""
    known = look.setdefault("rows", {})
    if (harness, session) not in known:
        known[(harness, session)] = _st().session_rows(harness, session)
    return known[(harness, session)]


# The reasons a machine that goes down does not give: somebody ended the session.
_ENDED_BY_HAND = frozenset({"prompt_input_exit", "logout", "session.deleted"})


def _said_it_ended(look, harness: str, session: str) -> bool:
    """Whether this session is over by its own word, as the supervisor rule means it: its end is on record
    (``session_tidy.record_session_end``), it was not used since, nobody holds it and no window has it open.

    A process that is gone is no such word: after a reboot every window not opened again yet looks like that, and what
    waits for it is its own. So does an end of an earlier boot that a machine going down may have caused itself. A
    window opened again counts before its first turn (``peer_address.presence``: Codex starts its hooks only then)."""
    known, pair = look.setdefault("ended", {}), (harness, session)
    if pair not in known:
        end = _st().recorded_end(_own_rows(look, harness, session))
        if "boot" not in look:
            look["boot"] = _peer_message()._steward_process_context()["boot_id"]
        known[pair] = bool(
            end and (end.get("boot_id") == look["boot"] or end.get("source") in _ENDED_BY_HAND)
            and look["liveness"](harness, session) == "ended" and not _window_open(look, harness, session))
    return known[pair]


def _window_open(look, harness: str, session: str) -> bool:
    """Whether a native window has this session open, or may: from Hearting's records and the processes, in any terminal."""
    import peer_address
    peer_address._tools_path()
    from fleet.collectors import procscan
    if "windows" not in look:
        look["windows"] = peer_address.native_sessions()
    return (peer_address.presence(harness, session, sessions=look["windows"]) != "absent"
            or any(row["harness"] == harness and not row["sid"] and session in (procscan._read_argv(row["pid"]) or ())
                   for row in look["windows"]))


def _repositories(look, harness: str, session: str) -> Optional[set]:
    """The repositories this session worked in, by the folders on its ledger that are still there; None when none is."""
    folders = {row["cwd"] for row in _own_rows(look, harness, session) if row.get("cwd") and os.path.isdir(row["cwd"])}
    repository_key = _peer_message()._fleet_steward()._repository_key
    return {repository for folder in folders if (repository := repository_key(folder))} if folders else None


def _supervises(look, relation, seat, edges, launched) -> bool:
    """Whether this relation supervises that seat, as Fleet tells supervision from communication
    (``collectors.steward._role_winners``). A session that only watches does; a worker that only waits for the seat that
    ``launched`` it does not. The supervisor works in a repository of the seat, or the seat in no repository at all:
    where either is unknown there is no supervision."""
    holder = relation.get("holder") or {}
    one = (holder.get("harness"), holder.get("sid"))
    waits_for_its_launcher = bool({one, *seats_before(edges, one)} & launched)
    if one in seat or not any(
            (str(target.get("harness") or "").lower(), target.get("session_id")) in seat
            and not (waits_for_its_launcher and (target.get("source") or target.get("kind")) == "watch"
                     and "start_ts" not in target)
            for target in relation.get("targets") or ()):
        return False
    theirs, ours = _repositories(look, *one), [_repositories(look, *pair) for pair in seat]
    ours = [found for found in ours if found is not None]
    return bool(theirs and ours and (theirs & set().union(*ours) or not any(ours)))


def seat_supervisor(session: str, harness: str, *, writer=None, read_context=None, fresh=False) -> tuple[str, str]:
    """The one open session that supervises this seat, when nobody is left in it: ``(session id, harness)`` (12-24).

    ``("", "")`` while a session of the seat has not said it ended (:func:`_said_it_ended`), and while none, or more
    than one, supervises it: what was kept for it then waits as before. A supervisor whose process is gone is the
    session its own seat went on to (:func:`session_successor`); one that did not say it ended still counts, and is
    sent nothing unless it is open. ``writer`` is who wrote the item: a supervisor's own words never come back to it,
    and what the seat wrote to itself goes nowhere. ``fresh`` reads all of it again. What cannot be read names nobody."""
    from peer_read_context import PeerReadContext
    try:
        look = _supervision(fresh=fresh)
        names, probe = look["names"], look["liveness"]
        if not session or not names:
            return "", ""
        context = read_context or PeerReadContext(compact_lineage=True)
        with context.pinned_lineage():
            way, edges = seat_way(session, harness, read_context=context), _pass_lineage_graph(context).seat_edges
            seat = {*way, *seats_before(edges, way[-1])} if way else set()
            if not any(pair in names for pair in seat) or writer in seat or not all(
                    _said_it_ended(look, *pair) for pair in way if chain_end(*pair, read_context=context)[1] != "successor"):
                return "", ""
            relations, found = _open_relations(look), set()
            launched = {(str(target.get("harness") or "").lower(), target.get("session_id"))
                        for relation in relations for target in relation.get("targets") or ()
                        if ((relation.get("holder") or {}).get("harness"), relation["holder"].get("sid")) in seat
                        and (target.get("source") == "start" or "start_ts" in target)}
            for relation in relations:
                if _supervises(look, relation, seat, edges, launched):
                    held = relation["holder"]
                    sid, name = session_successor(held["sid"], harness=held["harness"], after_end=True,
                                                  read_context=context, liveness=probe)
                    found.add((name, sid) if sid else (held["harness"], held["sid"]))
            found = {pair for pair in found if not _said_it_ended(look, *pair)}
            if len(found) != 1 or probe(*(one := found.pop())) != "live" or (
                    writer and one in (seat_way(writer[1], writer[0], read_context=context) or (writer,))):
                return "", ""
            return one[1], one[0]
    except (ImportError, OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
        return "", ""


def supervised_seats(session: str, harness: str, edges) -> list:
    """Where something may wait that is this session's to take as a supervisor: each ``(harness, session)`` its own
    markers name, or another of that seat, that said it ended. Whose each item found there is, its own question tells
    (:func:`seat_supervisor`); no role is read for the looking. ``edges``: every recorded move of a seat."""
    try:
        look, me = _supervision(), (harness, session)
        mine = {me, *seats_before(edges, me)}      # a role a /clear moved on stays on the marker of its first holder
        named = {pair for pair, owners in look["names"].items() if owners & mine}
        onward, pending = dict(edges), list(named)
        while pending:
            pair = pending.pop()
            new = {onward.get(pair), *seats_before(edges, pair)} - named - {None}
            named |= new
            pending += new

        def last(pair):
            seen = {pair}
            while (after := onward.get(pair)) and after not in seen:
                seen.add(pair := after)
            return pair
        return sorted(pair for pair in named - mine if _said_it_ended(look, *last(pair)))
    except (ImportError, OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
        return []


def supervision_owners(sessions) -> set:
    """Whose markers name one of these sessions, which held a job: who may have been told of its end as a supervisor."""
    try:
        names = _supervision()["names"]
        return set().union(*(names.get(pair, ()) for pair in sessions))
    except (ImportError, OSError, ValueError, TypeError, KeyError, RuntimeError):
        return set()


def session_successor(session: str, *, harness=None, after_end=False, read_context=None,
                      liveness=None) -> tuple[str, str]:
    """Whose is what was kept for ``session`` now? A letter, a request, a question and a notice all ask this.

    ``(session id, harness)`` of the session its seat went on to, ``("", "")`` while it is still its own; OSError
    while the lineage cannot be read. A request and a notice go with the recorded move. ``after_end`` (a question, a
    letter) leaves it there until that session is proved ended, then names the first on its way that has not (12-23):
    a handover is recorded when its card is accepted, and neither one taken back nor an old window that goes on
    working moves anything. A conversation a confirmed ``/clear`` replaced has ended, whatever still holds it: Codex
    keeps the thread its ``/new`` left open for a while, with no window to read in. With all of them ended it is the
    last, and nobody answers for it: a letter, a request, a finished job's completion and the end of a run the session
    started itself (:func:`_ends_a_run`) then ask for its one open supervisor (:func:`seat_supervisor`); a question and
    a session's other notices stay."""
    if not after_end:
        result = resolve_recipient("seat-successor", session=session, harness=harness or "", read_context=read_context)
        if result.state == "unreadable":
            raise OSError(result.reason)
        return (result.session_id, result.harness) if result.state == "confirmed" else ("", "")
    from peer_read_context import PeerReadContext
    context = read_context or PeerReadContext()
    with context.pinned_lineage():      # the way and what replaced each conversation, from one observation
        way = seat_way(session, harness, read_context=context)
        if way is None:
            raise OSError("handover-unreadable")
        if len(way) == 1:
            return "", ""
        open_ones = [pair for pair in way if chain_end(*pair, read_context=context)[1] != "successor"]
    if liveness is None:
        from human_gate_observation import _session_liveness_probe
        liveness = _session_liveness_probe()
    holder = next((pair for pair in open_ones if liveness(*pair) != "ended"), way[-1])
    return ("", "") if holder == way[0] else (holder[1], holder[0])


def _effective(meta: dict, jobs=None, *, read_context=None, extra_seats=()) -> tuple[str, str]:
    result = resolve_recipient("job-holder", metadata=meta, jobs=jobs, read_context=read_context)
    return result.session_id, result.harness

def _registered_parent_harness(meta: dict) -> str:
    """Recover the parent harness from real depth-1 registry rows.

    Current rows commonly omit ``parent_harness`` while retaining the runtime
    harness and completion carrier. Keep the explicit value authoritative, then
    use the carrier table as the stable fallback.
    """
    explicit = str(meta.get("parent_harness") or meta.get("main_runtime_harness") or "")
    if explicit:
        return explicit
    carrier = meta.get("parent_completion_delivery")
    if not isinstance(carrier, str) or not carrier:
        return ""
    try:
        from harness_capabilities import HARNESSES, parent_completion
        return next((harness for harness in HARNESSES
                     if parent_completion(harness).get("carrier") == carrier), "")
    except (ImportError, KeyError, TypeError, ValueError):
        return ""


def _lineage_identity_key(binding: dict) -> tuple[str, str, str, str]:
    return (str(binding.get("jobs") or ""), str(binding.get("route") or ""),
            str(binding.get("hash") or ""), str(binding.get("node") or ""))


@contextlib.contextmanager
def binding_mutexes(bindings: Iterable[dict], *, wait: Optional[float] = None):
    """Lock exact logical bindings using the existing seat-lock backend.

    The key exists before a snapshot does; it is synchronization only. Writers
    enter while holding their seat transaction, so effect readers must not take
    a seat lock here (seat -> binding is the sole nested order).
    """
    keys = set()
    for binding in bindings:
        if not isinstance(binding, dict):
            continue
        identity = _lineage_identity_key(binding)
        if not identity[0] or not identity[1]:
            continue
        digest = hashlib.sha256(json.dumps(identity, ensure_ascii=False,
                                           separators=(",", ":")).encode("utf-8")).hexdigest()
        keys.add("lineage-binding-" + digest)
    with contextlib.ExitStack() as stack:
        for key in sorted(keys):
            stack.enter_context(_st().seat_lock(key, wait=wait))
        yield


@contextlib.contextmanager
def lineage_effect_lock(meta: dict, jobs, expected_parent: str, *, wait: float = 0.05):
    """Serialize an effect with every writer of this binding, including its first one."""
    stack = contextlib.ExitStack()
    try:
        stack.enter_context(binding_mutexes([{"jobs": _jobs_key(jobs), "route": route_identity(meta)[0],
            "hash": route_identity(meta)[1], "node": route_identity(meta)[2]}], wait=wait))
        # No pass cache crosses the effect boundary.
        current = resolve_recipient("job-holder", metadata=meta, jobs=jobs)
        allowed = recipient_continuation(current, expected_parent).allowed
    except (OSError, ValueError, TypeError, RuntimeError):
        stack.close()
        yield False
        return
    try:
        yield allowed
    finally:
        stack.close()

def completion_recipient(meta: dict, jobs=None, *, status="done", holder=None, read_context=None,
                         fresh=False) -> tuple[str, str]:
    """``(session id, harness)`` that is told this job ended: the session that holds it, or that seat's one open
    supervisor once nobody is left in it (:func:`seat_supervisor`). Telling it moves no authority over the job
    (:func:`effective_parent`); a job still running has no completion, and its questions and alerts stay.
    ``holder``: that session, when the caller just read it."""
    sid, harness = holder or _effective(meta, jobs, read_context=read_context)
    if status != "done" or not sid or not _supervision()["names"]:
        return sid, harness
    if meta.get("delivery_id"):
        import dispatch_pending_delivery as pending
        try:
            record = pending.read(Path(jobs).parent, meta.get("parent_sid", ""), meta["delivery_id"])
        except (OSError, ValueError, TypeError, RuntimeError):
            return sid, harness
        if record is not None and (handed := _handed_supervisor(record, (harness, sid), jobs, meta)):
            return handed[1], handed[0]
        if record is not None and not _still_news(record):
            return sid, harness
    one = seat_supervisor(sid, harness, read_context=read_context, fresh=fresh)
    if not one[0]:
        return sid, harness
    import session_move
    return (sid, harness) if session_move.left(harness, sid) else one   # its window went on to another server


def _handed_supervisor(record: dict, holder: tuple, jobs, meta: Optional[dict] = None, *,
                       attempt: Optional[str] = None) -> Optional[tuple[str, str]]:
    """The ``(harness, session id)`` whose window the runner already handed this item to as a supervisor's, while
    that one did not end: it stays its own, as a letter some window was handed does, whoever is opened again meanwhile.
    ``holder`` holds the job, or has the run's notice. A session that held the job was never its supervisor: the job is
    the record's own, or ``attempt``, the one a run's notice follows.

    The fact is the hand-over on the transfer's own row (``peer-message`` ``_stamp_handover``); one still waiting to be
    handed over goes to whoever it belongs to now."""
    owner = str(record.get("claim_owner") or "")
    if record.get("state") != "sent-ambiguous" or not owner.startswith("retained-rewake:") or not _supervision()["names"]:
        return None
    try:
        from peer_obligations import ObligationStore
        store = ObligationStore(Path(jobs).parent, allow_state_root_creation=False)
        duty = store.get(owner.removeprefix("retained-rewake:")) or {}
        ref = (duty.get("observation") or {}).get("transfer_ref")
        row = (_peer_message()._read_pending(ref) if ref else None) or {}
        to = row.get("to") or {}
        one = (to.get("harness"), to.get("session_id"))
        if row.get("state") not in {"queued", "unverified", "received"} or not one[1] or one == tuple(holder):
            return None
        attempt = attempt or next(iter(record.get("attempt_ids") or ()), None)
        if meta is None and attempt:
            from dispatch_registry_cache import registry_view
            found = registry_view(Path(jobs)).handover_attempt(attempt)
            if not found:
                return None
            meta = found[1]
        if meta is not None and one in job_sessions(meta, jobs) or _said_it_ended(_supervision(), *one):
            return None
        return one
    except (ImportError, OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, RuntimeError):
        return None


def _still_news(record: dict) -> bool:
    """Whether a completion may still go to a supervisor: not one past the thirty days a letter waits, nor one kept
    before its time was. They lie where their session ended, some for months, and nobody asked for them."""
    from dispatch_pending_delivery import made_at
    from peer_obligations import undeliverable_due
    made = made_at(record)
    return made is not None and not undeliverable_due(made)


def _ends_a_run(receipt) -> bool:
    """An experiment's final or a compute run's end: of the notices about a session's own run, the two that say it is over."""
    import session_notice
    key = str((receipt or {}).get("key") or "")
    return session_notice.EXPERIMENT_FINAL_KEY.match(key) is not None or key.startswith("compute-run:")


def _run_end_recipient(record: dict, kept: tuple, holder: tuple, jobs, *, attempt=None, read_context=None,
                       asker=None) -> tuple:
    """``(harness, session id)`` told that a run ended: ``holder``, whose notice it is, or that seat's one open
    supervisor once nobody is left in it (:func:`seat_supervisor`), for the days a notice waits for its recipient.
    ``kept``: the session it is stored for; what its seat went on to was never a supervisor's, nor was a session that
    held ``attempt``, the job a run's notice goes with."""
    from dispatch_pending_delivery import NOTICE_TTL_SECONDS, made_at, read
    if not _supervision()["names"]:
        return holder
    handed = _handed_supervisor(record, holder, jobs, attempt=attempt)
    if handed and handed not in (seat_way(kept[1], kept[0], read_context=read_context) or (handed,)):
        return handed
    if holder == asker:
        return holder
    try:        # a carrier that read the record's file itself has no time of it: the store keeps that beside it
        made = made_at(record) or made_at(read(Path(jobs).parent, kept[1], record["delivery_id"]) or {})
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        return holder
    if made is None or time.time() - made >= NOTICE_TTL_SECONDS:
        return holder
    sid, harness = seat_supervisor(holder[1], holder[0], read_context=read_context)
    return (harness, sid) if sid else holder


def notice_sessions(record: dict, storage: str, kept: str, taker: tuple, jobs, *, read_context=None) -> set:
    """Every ``(harness, session id)`` a notice kept for session ``storage`` of ``kept`` may have reached before
    ``taker``, whose it is now: that session, each that had the job whose run it tells of, those their seats went on
    to, and the one a supervisor takes it for."""
    import session_notice
    from dispatch_completion_join import JoinContractError, current_attempt_row
    found = {(kept, storage)}
    jobs, lineage = session_notice.pending_lineage(record, kept, storage, jobs)
    if lineage["kind"] == "attempt-parent":
        try:
            row = current_attempt_row(Path(jobs), lineage["attempt_id"])
        except JoinContractError:
            row = None
        found |= job_sessions(row.metadata, jobs, read_context=read_context) if row is not None else set()
    for one in [pair for pair in found if all(pair)]:
        found |= set(seat_way(one[1], one[0], read_context=read_context) or ())
    if taken := supervised_end(record, taker, read_context=read_context):
        found.add(tuple(taken[SUPERVISED_KEY].split(":", 1)))
    return {pair for pair in found if all(pair)} - {tuple(taker)}


def supervised_end(record: dict, taker: tuple, *, read_context=None) -> dict:
    """:func:`supervised_from` for a run's end notice, which names no job: whose it is, is read from its own stored
    lineage, and ``taker`` got it as a supervisor's when it is neither that session nor one the seat went on to."""
    receipt = record.get("receipt") if isinstance(record.get("receipt"), dict) else {}
    if receipt.get("kind") != "notice" or not _ends_a_run(receipt):
        return {}
    try:
        import session_notice
        prefix = session_notice.LINEAGE_PREFIX
        stored = json.loads(next(value for value in record.get("lineage") or ()
                                 if str(value).startswith(prefix))[len(prefix):])
        lineage = stored.get("binding", stored)
        kept = (lineage["harness"], lineage["session_id"])
        way = seat_way(kept[1], kept[0], read_context=read_context)
        holder = _notice_recipient_binding(lineage, stored.get("jobs"), kept[0], read_context=read_context)
        if way is None or holder is None or tuple(taker) in way or tuple(taker) == holder:
            return {}
    except (ImportError, OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, StopIteration):
        return {}
    return {SUPERVISED_KEY: "%s:%s" % holder}


def supervised_from(meta: dict, jobs, taker, *, read_context=None) -> dict:
    """``{SUPERVISED_KEY: "<harness>:<session>"}`` for a carrier's view of a completion that ``taker``, a
    ``(harness, session id)``, takes as the supervisor of the session that held the job; ``{}`` for one that held it."""
    sid, harness = _effective(meta, jobs, read_context=read_context)
    if not sid or (harness, sid) == tuple(taker) or tuple(taker) in job_sessions(meta, jobs):
        return {}
    return {SUPERVISED_KEY: f"{harness}:{sid}"}


SUPERVISED_KEY = "_supervised_from"


def effective_parent(meta: dict, jobs=None, *, read_context=None) -> str:
    """The session that answers for ``meta``'s attempt now: the registered ``parent_sid``, or
    the end of its handover lineage. Unresolved or unavailable lineage has no authority."""
    return _effective(meta, jobs, read_context=read_context)[0]


def effective_parent_harness(meta: dict, jobs=None, *, read_context=None) -> str:
    """The harness of :func:`effective_parent` (the registered ``parent_harness`` without a handover)."""
    return _effective(meta, jobs, read_context=read_context)[1]


def record_recipient(record: dict, storage_key: str, *, harness: str,
                     jobs=None, read_context=None) -> Optional[str]:
    """SID-only compatibility projection of the common current recipient binding."""
    binding = record_recipient_binding(record, storage_key, harness=harness,
                                       jobs=jobs, read_context=read_context)
    return binding[1] if binding is not None else None


def _notice_recipient_binding(lineage, jobs, source_harness, *, read_context=None):
    """A run's own notice goes with its attempt; any other with the seat of the session it was kept for.

    A handover names the jobs it takes on, not one that is over, and the run such a job left going still has news:
    once the session that had the job last has ended, its notice goes where that seat went (12-30)."""
    try:
        if lineage.get("kind") == "provenance":
            holder = lineage["harness"], lineage["session_id"]
            sid, harness = session_successor(holder[1], harness=holder[0], read_context=read_context)
        else:
            result = resolve_recipient(lineage.get("kind"), metadata=lineage, jobs=jobs,
                session=lineage.get("session_id", ""), harness=source_harness or "", read_context=read_context)
            if result.state == "unreadable" or not result.session_id:
                return None
            holder = result.harness, result.session_id
            if lineage.get("kind") != "attempt-parent":
                return holder
            from human_gate_observation import _session_liveness_probe
            sid, harness = session_successor(holder[1], harness=holder[0], after_end=True, read_context=read_context,
                                             liveness=_session_liveness_probe(read_context=read_context))
    except OSError:
        return None
    return (harness, sid) if sid else holder


def _resource_prompt_recipient(lineage, jobs, source_harness, storage_key, read_context):
    from human_gate_observation import _session_liveness_probe
    from peer_read_context import PeerReadContext

    original = (source_harness, storage_key)
    context = read_context or PeerReadContext()
    with context.pinned_lineage():
        holder = _notice_recipient_binding(lineage, jobs, source_harness, read_context=context)
        if holder is None or holder == original:
            return holder
        # The inherited address still belongs to the open original window.
        # Once it ends, the attempt and its seat must agree on the successor.
        liveness = _session_liveness_probe(read_context=context)
        old = liveness(*original)
        if old == "live":
            return original
        if old != "ended" or liveness(*holder) == "ended":
            return None
        seat = resolve_recipient("seat-successor", session=storage_key, harness=source_harness, read_context=context)
        return holder if seat.state == "confirmed" and (seat.harness, seat.session_id) == holder else None


def record_recipient_binding(record: dict, storage_key: str, *, harness: str,
                             jobs=None, read_context=None, asker=None) -> Optional[tuple[str, str]]:
    """Validate storage identity, then project every member's common answer: for a completion or a run's end notice,
    the supervisor of an ended session with no successor. ``asker``: the open session that asks, which has not ended."""
    if not isinstance(record, dict) or not isinstance(storage_key, str) or not storage_key:
        return None
    receipt = record.get("receipt")
    if "receipt" in record and not isinstance(receipt, dict):
        return None
    if isinstance(receipt, dict) and receipt.get("kind") == "notice":
        try:
            import session_notice
            from harness_capabilities import HARNESSES, parent_completion
            source_harness = next((name for name in HARNESSES
                if parent_completion(name).get("carrier") == record.get("recipient_kind")), None)
            jobs, lineage = session_notice.pending_lineage(record, source_harness, storage_key, jobs)
            # A question's answer stays stored under the session that asked and goes to the one
            # that holds its seat now, or to the window that took it on once that one closed.
            if "answer_binding" in receipt:
                answer = receipt["answer_binding"]
                if (answer["harness"] != source_harness or answer["session_id"] != storage_key
                        or lineage != {"kind": "provenance", "harness": source_harness,
                                       "session_id": storage_key}):
                    return None
                import human_wait_state
                taker = session_notice.answer_taker(record)
                return human_wait_state.message_holder(
                    dict(zip(("harness", "session_id"), taker)) if taker else answer, read_context=read_context)
            if "resource_run_id" in receipt:
                return _resource_prompt_recipient(lineage, jobs, source_harness, storage_key, read_context)
            holder = _notice_recipient_binding(lineage, jobs, source_harness, read_context=read_context)
            if holder is None or not _ends_a_run(receipt):
                return holder
            return _run_end_recipient(record, (source_harness, storage_key), holder, jobs,
                                      attempt=lineage["attempt_id"] if lineage["kind"] == "attempt-parent" else None,
                                      read_context=read_context, asker=asker)
        except (ImportError, OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
            return None
    ids = record.get("attempt_ids")
    if not isinstance(ids, list) or not ids or any(not isinstance(item, str) or not item for item in ids):
        return None
    jobs = Path(jobs) if jobs is not None else _default_jobs()
    if jobs is None:
        return None
    from peer_read_context import PeerReadContext
    context = read_context or PeerReadContext()
    answers = [resolve_attempt_recipient(jobs, attempt, storage_key, harness, read_context=context) for attempt in ids]
    if any(answer.state == "unreadable" for answer in answers):
        return None
    targets = {(answer.harness, answer.session_id) for answer in answers}
    if len(targets) != 1:
        return None
    target = next(iter(targets))
    if handed := _handed_supervisor(record, target, jobs):
        return handed
    if target != asker and target[1] and _supervision()["names"]:
        from dispatch_session_sweep import is_completion_record
        sid, name = (seat_supervisor(target[1], target[0], read_context=context)
                     if is_completion_record(record) and _still_news(record) else ("", ""))
        return (name, sid) if sid else target
    return target

_OWN_SEATS: dict = {}


def _own_seat(session: str):
    """The caller's own seat, only when ``session`` is the caller; resolved once per process.

    Another session's seats come from handover snapshots, so a check over many registry rows
    never probes panes for sessions that cannot be proven from here."""
    try:
        if _st().session_from_env(None, os.environ)[1] != session:
            return None
        key = (session, os.environ.get("HERDR_PANE_ID", ""), os.environ.get("HERDR_SOCKET_PATH", ""))
        if key not in _OWN_SEATS:
            _OWN_SEATS[key] = pane_seat(None, None, session)
        return _OWN_SEATS[key]
    except Exception:  # noqa: BLE001
        return None


def owns(meta: dict, session: str, jobs=None, *, read_context=None) -> Optional[bool]:
    """Whether this exact session is the shared reader's confirmed current holder.

    Three answers: True, False (another session holds it, or no session was named), and
    None when the lineage cannot be read. A registered parent always has a holder while the
    lineage reads (itself or its successor), so no holder for one is that unknown. Unknown
    is neither owner nor not-owner: a caller that refuses on False maps it through
    ``route_authority.require_owner`` to the recipient judgment's wait (LOOP §4).
    """
    if not session:
        return False
    holder = effective_parent(meta, jobs, read_context=read_context)
    if holder:
        return holder == session
    return None if meta.get("parent_sid") else False


class RecipientScopes(list):
    """``(storage_key, attempts)`` scopes plus whether enumeration finished.

    Existing consumers unpack the list exactly as before. ``complete=False``
    marks a partial enumeration: it is never published as a current inbox, and
    the caller keeps the previous inbox plus the session's own scope instead.
    """

    __slots__ = ("complete", "edges")

    def __init__(self, items=(), *, complete: bool = True, edges=None):
        super().__init__(items)
        self.complete = complete
        # The confirmed edges of the lineage observation these scopes came
        # from, or None when no graph was read. A published inbox digests this
        # set, never a graph observed later than the scopes.
        self.edges = edges


def storage_recipients(session: str, env=None, harness: Optional[str] = None, *,
                       read_context=None, deadline_ns: Optional[int] = None) -> RecipientScopes:
    """Original storage scopes for the current qualified recipient; never move rows.

    ``deadline_ns`` is a caller-side monotonic bound (the hook effect path never
    calls this; the inbox prefill and discovery fallback do). Past it the
    enumeration stops and returns the scopes gathered so far with
    ``complete=False``; the graph read itself is not interrupted mid-file.
    """
    from peer_read_context import PeerReadContext
    context = read_context or PeerReadContext()

    def expired() -> bool:
        return deadline_ns is not None and time.monotonic_ns() >= deadline_ns

    observed = {}

    def scopes(owed, complete):
        return RecipientScopes([(session, None), *((key, LineageAttempts(attempts))
                             for key, attempts in sorted(owed.items()) if key != session)],
                             complete=complete, edges=observed.get("edges"))

    try:
        with context.pinned_lineage():
            if expired():
                return scopes({}, False)
            graph = _pass_lineage_graph(context)
            observed["edges"] = notice_edges(graph)
            vertex = (harness, session)
            # The jobs of a session that ended with no successor: its completions are its one supervisor's to take.
            owed = {sid: set() for _name, sid in supervised_seats(session, harness, graph.seat_edges)} if harness else {}
            if (harness and not any(target == vertex for _origin, target in graph.seat_edges)
                    and not any((name, target) == vertex for name, _origin, target in graph.edges)
                    and not any((row.get("harness"), row.get("sid")) == vertex
                                for row in graph.binding_rows.values())):
                # Activity rows alone grant no inherited scope. Every confirmed
                # successor or logical holder occurs in an edge or binding row.
                return scopes(owed, True)
            candidates = set(graph.ledger_keys)
            complete = True
            for rows in graph.ledger_rows.values():
                for row in rows:
                    if expired():
                        complete = False
                        break
                    origin = _st()._handover_origin(row)
                    if origin is not None:
                        candidates.add(origin)
                    for binding in row.get("bindings") or ():
                        parent = str(binding.get("parent") or (origin[1] if origin else ""))
                        meta = {"dispatch_depth": "1", "worker_type": "owner", "attempt_id": binding.get("attempt") or "candidate",
                                "parent_sid": parent, "parent_harness": origin[0] if origin else harness or "",
                                "route_id": binding["route"], "route_hash": binding["hash"], "route_node": binding["node"]}
                        answer = resolve_recipient("job-holder", metadata=meta, jobs=binding["jobs"], read_context=context)
                        if (answer.state != "unreadable" and answer.session_id == session
                                and (not harness or answer.harness == harness)):
                            owed.setdefault(parent, set())
                            if binding.get("attempt"):
                                owed[parent].add(binding["attempt"])
                if not complete:
                    break
            if complete:
                for source_harness, origin in candidates:
                    if expired():
                        complete = False
                        break
                    answer = resolve_recipient("seat-successor", session=origin, harness=source_harness, read_context=context)
                    if (answer.state == "confirmed" and answer.session_id == session
                            and (not harness or answer.harness == harness)):
                        owed.setdefault(origin, set())
        return scopes(owed, complete)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        # Unreadable authority is not an empty, complete enumeration.
        return RecipientScopes(complete=False)

def _chain_to(rows: list, session: str, *, graph=None) -> list:
    """Authority handovers plus tidy edges on the unique ancestry to ``session``.

    Binding-carrying handover rows are explicit authority regardless of source.
    Tidy succession/handover edges remain available where a row has no binding.
    """
    graph = graph if graph is not None else lineage_graph()
    candidates = []
    for ledger_key, ledger_rows in graph.ledger_rows.items():
        for index, row in enumerate(ledger_rows):
            if row.get("event") != "handover":
                continue
            edge = _st().tidy_lineage_edge(row)
            has_bindings = any(isinstance(binding, dict)
                               for binding in row.get("bindings") or ())
            if edge is None and not has_bindings:
                continue
            source = _st()._handover_origin(row)
            harness, origin, target = edge or (
                row.get("harness"), source[1] if source else None, row.get("sid"))
            if all(isinstance(value, str) and value for value in (harness, origin, target)):
                candidates.append((harness, origin, target, ledger_key, index, row))
    # Succession is a tidy edge with no handover row counterpart.
    handover_pairs = {(h, origin, target) for h, origin, target, *_ in candidates}
    for harness, origin, target in graph.edges:
        if (harness, origin, target) in handover_pairs:
            continue
        matches = []
        for ledger_key, ledger_rows in graph.ledger_rows.items():
            for index, row in enumerate(ledger_rows):
                if _st().tidy_lineage_edge(dict(row)) == (harness, origin, target):
                    matches.append((harness, origin, target, ledger_key, index, row))
        if matches:
            candidates.append(max(matches, key=lambda item: (float(item[5].get("ts", 0) or 0), item[4])))
    harnesses = {harness for harness, _origin, target, *_ in candidates if target == session}
    if not harnesses:
        harnesses = {str(row.get("harness")) for row in rows
                     if row.get("sid") == session and row.get("harness")}
    if len(harnesses) != 1:
        return []
    harness = next(iter(harnesses))
    if (harness, session) in graph.unresolved:
        return []
    reverse = {}
    for edge_harness, origin, target, ledger_key, index, row in candidates:
        if edge_harness == harness:
            reverse.setdefault(target, {}).setdefault(origin, []).append(
                (float(row.get("ts", 0) or 0), index, ledger_key, row))
    chain, cursor, seen = [], session, {session}
    if len(reverse.get(cursor, {})) > 1:
        return []
    while len(reverse.get(cursor, {})) == 1:
        origin = next(iter(reverse[cursor]))
        if ((harness, origin) in graph.unresolved
                or (harness, origin) in graph.seat_unresolved):
            break
        if origin in seen:
            return []
        matches = reverse[cursor][origin]
        # Publications on one edge can carry disjoint exact binding scopes.
        # Recency resolves a logical binding's holder in _lineage_holder, not
        # which scopes discovery may see. Keep every row on this ancestry;
        # candidate admission still rechecks each binding's current authority.
        chain.extend(dict(match[3]) for match in matches)
        seen.add(origin)
        cursor = origin
        if len(reverse.get(cursor, {})) > 1:
            return []
    return chain


def record_for_session(record: dict, allowed: Optional[frozenset], *, session=None, harness=None,
                       storage_key=None, read_context=None, jobs=None) -> bool:
    """An enumeration scope never substitutes for current recipient authority."""
    if session is not None:
        if storage_key is not None:
            pair = record_recipient_binding(record, storage_key, harness=str(harness or ""), jobs=jobs, read_context=read_context,
                                            **({"asker": (harness, session)} if _supervision()["names"] else {}))
            return pair is not None and (pair == (harness, session) if harness else pair[1] == session)
        from peer_read_context import PeerReadContext
        context = read_context or PeerReadContext()
        ids = record.get("attempt_ids") or []
        for attempt in ids:
            row = None
            try:
                snapshot = context.registry_snapshot(Path(jobs))
                row = snapshot.view.handover_attempt(attempt) if snapshot is not None else None
                registered = row[1].get("parent_sid") if row else session
            except FileNotFoundError:
                registered = session
            except (OSError, ValueError, TypeError):
                return False
            # Missing-row inherited scopes still identify their original parent.
            if row is None and allowed is not None:
                graph = _pass_lineage_graph(context)
                parents = {str(b.get("parent") or (_st()._handover_origin(r) or ("", ""))[1])
                           for rows in graph.ledger_rows.values() for r in rows for b in r.get("bindings") or ()
                           if b.get("jobs") == _jobs_key(jobs) and b.get("attempt") == attempt}
                if len(parents) != 1:
                    return False
                registered = next(iter(parents))
            answer = resolve_attempt_recipient(jobs, attempt, registered, harness or "", read_context=context)
            if answer.state == "unreadable" or answer.session_id != session:
                return False
    if allowed is None:
        return True
    receipt = record.get("receipt") if isinstance(record, dict) else None
    receipt_kind = receipt.get("kind") if isinstance(receipt, dict) else None
    if isinstance(allowed, dict):
        if (allowed.get("lineage_notice") and
                receipt_kind == "notice" and
                not record.get("attempt_ids")):
            return True
        allowed = allowed.get("attempts")
    if (getattr(allowed, "lineage_notice", False)
            and receipt_kind == "notice"
            ):
        ids = record.get("attempt_ids")
        if isinstance(ids, list) and ids and all(
                isinstance(item, str) and item.startswith("notice-") for item in ids):
            try:
                import session_notice
                session_notice.validate_pending_record(record)
                return True
            except (ImportError, ValueError, TypeError, KeyError):
                return False
    ids = record.get("attempt_ids")
    return isinstance(ids, list) and bool(ids) and all(i in allowed for i in ids)

# ---------------------------------------------------------------------------
# Snapshot (at enqueue) and the ledger row (at the successor's confirmed start)
# ---------------------------------------------------------------------------

def _default_jobs() -> Optional[Path]:
    env = os.environ.get("AGENT_DISPATCH_JOBS")
    if env:
        return Path(env)
    try:
        from dispatch_contract import resolve_dispatch_state_root
        return resolve_dispatch_state_root(ROOT, None) / "jobs.log"
    except Exception:  # noqa: BLE001
        return None


def _delivery_open(jobs, meta: dict) -> bool:
    """A finished attempt still owes its completion when a pending record for it is open."""
    try:
        import dispatch_pending_delivery as pending
        directory = pending.record_directory(Path(jobs).resolve(strict=False).parent, meta["parent_sid"])
        for path in directory.glob("delivery-*.json"):
            value = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(value, dict) and meta["attempt_id"] in (value.get("attempt_ids") or ()) \
                    and value.get("state") in pending.OPEN_STATES:
                return True
    except Exception:  # noqa: BLE001
        return False
    return False


def _route_open(jobs, meta: dict) -> bool:
    """An acknowledged terminal attempt can still own an unfinished route."""
    route, digest, _ = route_identity(meta)
    filename = meta.get("owner_route_file") or meta.get("route_file")
    try:
        if meta.get("worker_type") == "owner" and meta.get("owner_route_file"):
            # Follow the existing verified owner generation, not an old closed anchor.
            from owner_route_binding import resolve_owner_route_lifecycle
            binding, status = resolve_owner_route_lifecycle(jobs, owner_attempt_id=meta["attempt_id"])
            if binding is None or status not in {"owner-route-launch-binding",
                    "owner-route-post-launch-attachment", "owner-route-advance-current"}:
                return False
            filename, route, digest = binding.route_file, binding.route_id, binding.route_hash
        if not filename:
            return False
        path = Path(filename)
        value = json.loads(path.read_text(encoding="utf-8"))
        return (isinstance(value, dict) and value.get("route_id") == route
                and value.get("route_hash") == digest
                and not os.path.lexists(path.with_suffix(".outcome.json")))
    except Exception:  # noqa: BLE001 - unreadable identity grants no new ownership
        return False


def _route_closed(jobs, meta: dict) -> bool:
    """Whether this row's exact route is proven closed by its outcome sidecar.
    Unlike _route_open, an unreadable/mismatched file proves nothing, so an
    open row keeps its display unless closure is verified; an owner follows
    its verified lifecycle past a closed anchor generation."""
    route, digest, _ = route_identity(meta)
    filename = meta.get("owner_route_file") or meta.get("route_file")
    if not filename:
        return False

    def verified_outcome(name, rid, dig) -> bool:
        try:
            path = Path(name)
            value = json.loads(path.read_text(encoding="utf-8"))
            return (isinstance(value, dict) and value.get("route_id") == rid
                    and value.get("route_hash") == dig
                    and os.path.lexists(path.with_suffix(".outcome.json")))
        except Exception:  # noqa: BLE001 - unproven closure
            return False

    if not verified_outcome(filename, route, digest):
        return False
    if meta.get("worker_type") == "owner" and meta.get("owner_route_file"):
        try:
            from owner_route_binding import resolve_owner_route_lifecycle
            binding, status = resolve_owner_route_lifecycle(
                jobs, owner_attempt_id=meta["attempt_id"])
        except Exception:  # noqa: BLE001 - the verified anchor closure stands
            binding, status = None, ""
        if binding is not None and binding.route_file != filename and status in {
                "owner-route-launch-binding", "owner-route-post-launch-attachment",
                "owner-route-advance-current"}:
            return verified_outcome(binding.route_file, binding.route_id, binding.route_hash)
    return True


def _logical_key(binding: dict) -> tuple:
    """The stable logical-job key shared by all attempt and parent bindings."""
    return (_jobs_key(binding.get("jobs") or ""), str(binding.get("route") or ""),
            str(binding.get("hash") or ""), str(binding.get("node") or ""))


def _binding_identity(binding: dict) -> tuple:
    """Exact flat identity: only identical attempt/parent rows are duplicates."""
    return (*_logical_key(binding), str(binding.get("attempt") or ""), str(binding.get("parent") or ""))


def _deduplicate_bindings(bindings: Iterable[dict]) -> list[dict]:
    seen = set()
    result = []
    for binding in bindings:
        if not isinstance(binding, dict):
            continue
        identity = _binding_identity(binding)
        if identity not in seen:
            seen.add(identity)
            result.append(binding)
    return result


def _select_binding_rows(rows: Iterable[tuple[dict, Optional[str]]]) -> list[dict]:
    """Preserve every exact binding; logical ownership has no display limit."""
    return _deduplicate_bindings(binding for binding, _status in rows)


def _handover_binding_keys_for_session(jobs, sid: str, *, read_context=None) -> tuple[tuple[str, str, str], ...]:
    """Enumerate candidates using the same job answer as current admission."""
    from peer_read_context import PeerReadContext
    context = read_context or PeerReadContext()
    try:
        graph = _pass_lineage_graph(context)
    except (OSError, ValueError, TypeError) as exc:
        raise RegistryUnreadable(str(exc)) from exc
    keys = set()
    with context.pinned_lineage():  # one observation answers for every candidate of this enumeration
        for key, row in graph.binding_rows.items():
            if key[0] != _jobs_key(jobs):
                continue
            origin = _st()._handover_origin(row)
            meta = {"dispatch_depth": "1", "worker_type": "owner", "attempt_id": "candidate",
                    "parent_sid": origin[1] if origin else "", "parent_harness": origin[0] if origin else "",
                    "route_id": key[1], "route_hash": key[2], "route_node": key[3]}
            answer = resolve_recipient("job-holder", metadata=meta, jobs=jobs, read_context=context)
            if answer.state != "unreadable" and answer.session_id == sid:
                keys.add((key[1], key[2], key[3]))
    return tuple(keys)
def _handover_candidate_rows(jobs, sid: str, *, read_context=None):
    from dispatch_registry_cache import registry_view
    view = registry_view(
        Path(jobs),
        append_only=bool(getattr(read_context, "registry_append_only", False)),
    )
    if view.malformed_rows or view.has_invalid_utf8 or view.has_partial_tail:
        raise RegistryUnreadable("registry-unreadable")
    keys = _handover_binding_keys_for_session(jobs, sid, read_context=read_context)
    return view.handover_candidates(sid, keys)


def _handover_candidates(harness: str, sid: str, jobs, rows=None, *, read_context=None) -> list[tuple[dict, str]]:
    """Collect every candidate still allowed by the existing route authority."""
    if read_context is None:
        from peer_read_context import PeerReadContext
        read_context = PeerReadContext()     # one pass reads each seat ledger once, however many candidates
    if rows is None:
        try:
            candidate_rows = ((status, record.handover_metadata())
                              for status, record in _handover_candidate_rows(
                                  jobs, sid, read_context=read_context))
        except OSError as exc:
            raise RegistryUnreadable(str(exc)) from exc
    else:
        candidate_rows = rows.values()
    found = []
    import route_authority
    for status, meta in candidate_rows:
        choice = route_authority.decide_continuation(action="handover", status=status, metadata=meta, jobs=jobs,
            facts={"actor": sid, "eligible": eligible_row(meta), "read_context": read_context})
        if choice.allowed:
            found.append((binding_of(jobs, meta), status))
    return found


def _bindings_with_current_status(bindings: Iterable[dict]) -> list[tuple[dict, Optional[str]]]:
    """Attach status only when the current registry row exactly matches a kept binding."""
    cache: dict[str, object] = {}
    result = []
    for binding in bindings:
        if not isinstance(binding, dict):
            continue
        jobs = str(binding.get("jobs") or "")
        if jobs not in cache:
            try:
                from dispatch_registry_cache import registry_view
                cache[jobs] = registry_view(Path(jobs)) if jobs else None
            except OSError:
                cache[jobs] = None
        view = cache[jobs]
        current = view.handover_attempt(str(binding.get("attempt") or "")) if view else None
        status = None
        if current:
            current_status, meta = current
            try:
                if _binding_identity(binding) == _binding_identity(binding_of(jobs, meta)):
                    status = current_status
            except (KeyError, TypeError):
                pass
        result.append((binding, status))
    return result


def current_bindings(harness: str, sid: str, jobs=None, *, read_context=None) -> list:
    """The selected depth-1 attempts ``sid`` answers for, whatever harness registered them.
    Every logical job keeps all eligible flat bindings.
    A finished (done, cancelled or killed) attempt counts while its route or completion record is
    still open; node-less owner bindings count like node bindings.
    ``harness`` is kept for callers; ownership alone decides."""
    jobs = jobs or _default_jobs()
    if jobs is None or not Path(jobs).is_file():
        return []
    return _select_binding_rows(_handover_candidates(harness, sid, jobs, read_context=read_context))


def write_snapshot_locked(seat, harness: str, sid: str, *, now: Optional[float] = None, jobs=None) -> int:
    """Take (or drop) the snapshot; return its flat binding count.  Caller holds the seat lock."""
    bindings = collect_snapshot_bindings(harness, sid, jobs=jobs)
    steward = collect_snapshot_steward(seat, harness, sid)
    return publish_snapshot_locked(seat, harness, sid, bindings, now=now, jobs=jobs,
                                   steward_payload=steward)


def collect_snapshot_bindings(harness: str, sid: str, jobs=None) -> list[dict]:
    """Read the registry outside a seat lock; publication performs the identity recheck."""
    return current_bindings(harness, sid, jobs)


def publish_snapshot_locked(seat, harness: str, sid: str, bindings: list[dict], *,
                            now: Optional[float] = None, expected_prompt_seq: Optional[int] = None,
                            expected_card_generation: Optional[int] = None, jobs=None,
                            steward_payload: Optional[dict] = None) -> int:
    """Publish a previously collected snapshot only if the seat's card/input window still matches."""
    st = _st()
    now = st.now_epoch() if now is None else now
    if seat.kind not in ("pane", "native"):
        return 0
    if expected_prompt_seq is not None and st.read_prompt_seq(seat) != expected_prompt_seq:
        raise RuntimeError("snapshot-input-changed")
    card = st.read_latest_card(seat)
    generation = int(card.get("generation", 0) or 0) if card else 0
    if expected_card_generation is not None and generation != expected_card_generation:
        raise RuntimeError("snapshot-card-changed")
    if steward_payload:
        steward_payload = _revalidate_snapshot_steward(seat, harness, sid, steward_payload)
    old_snapshot = read_snapshot(seat.key)
    affected = [*(old_snapshot.get("bindings") or [] if old_snapshot else []), *bindings]
    with binding_mutexes(affected):
        if read_snapshot(seat.key) != old_snapshot:
            raise RuntimeError("snapshot-binding-changed")
        if not bindings and not steward_payload and not card and not handover_rows(seat):
            with contextlib.suppress(OSError):
                os.unlink(_snapshot_path(seat.key))
            return 0
        path = _snapshot_path(seat.key)
        st._reject_symlink(path)
        snapshot = {
            "schema": SCHEMA, "seat": seat.as_dict(), "from": {"harness": harness, "sid": sid},
            "at": now, "prompt_seq": st.read_prompt_seq(seat), "card_generation": generation,
            "bindings": bindings, "snapshot_id": os.urandom(16).hex()}
        if steward_payload:
            snapshot["steward"] = steward_payload
        st.atomic_write_json(_snapshot_path(seat.key), snapshot)
        return len(bindings)


@contextlib.contextmanager
def source_session_mutex(harness, sid):
    """Shared source decision even when there are no jobs or destination seats differ."""
    key = "lineage-source-" + hashlib.sha256(json.dumps([harness, sid]).encode()).hexdigest()
    with _st().seat_lock(key):
        yield


def record_locked(seat, harness: str, sid: str, event: str, source: str, now: float) -> Optional[dict]:
    # Caller holds the physical seat. All edge writers then take the same
    # mutation lock before source/binding locks: reachability and publication
    # must see one graph even when concurrent edges have disjoint endpoints.
    with _st().seat_lock(LINEAGE_WRITE_KEY):
        snap = read_snapshot(seat.key)
        if not snap:
            return None
        with source_session_mutex(str(snap["from"].get("harness") or ""), str(snap["from"].get("sid") or "")):
            if read_snapshot(seat.key) != snap:
                return None
            old = str(snap["from"].get("sid") or "")
            result = resolve_recipient("seat-successor", session=old, harness=harness)
            if result.state == "unreadable" or (result.state == "confirmed" and result.session_id != sid):
                return None
            target = resolve_recipient("seat-successor", session=sid, harness=harness)
            if target.state == "unreadable" or target.session_id == old:
                return None
            return _record_locked(seat, harness, sid, event, source, now)


def _record_locked(seat, harness: str, sid: str, event: str, source: str, now: float) -> Optional[dict]:
    """Append the A -> B row when ``sid`` is the confirmed successor of the snapshot's session
    (caller holds the seat lock).  Returns the row, or None (nothing to do / not confirmed)."""
    st = _st()
    if seat.kind not in ("pane", "native") or event not in ("start", "prompt"):
        return None
    snap = read_snapshot(seat.key)
    if not snap:
        return None
    origin = snap["from"]
    old = str(origin.get("sid") or "")
    if not old or old == sid or origin.get("harness") != harness:
        return None
    rows = handover_rows(seat)
    prior = next((r for r in rows if r.get("from") == old and r.get("sid") == sid), None)
    if prior is not None:
        return prior                                   # duplicate callback is the same transition
    summary = st.session_summary(seat).get((harness, sid))
    if summary is None or float(summary.get("first_seen", 0) or 0) + 1.0 < float(snap.get("at", 0) or 0):
        return None                                    # a session older than the snapshot is not its successor
    if not _confirmed_clear(seat, harness, old, sid, event, source):
        return None
    taken = {(b.get("jobs"), b.get("route"), b.get("hash"), b.get("node")) for r in rows
             if r.get("from") == old for b in r.get("bindings") or () if isinstance(b, dict)}
    snapshot_bindings = [b for b in snap["bindings"] if isinstance(b, dict)]
    bindings = [b for b in snapshot_bindings
                if (b.get("jobs"), b.get("route"), b.get("hash"), b.get("node")) not in taken]
    if len(bindings) != len(snap["bindings"]):
        return None                                    # A -> C while A -> B stands: refused

    # Resolve each exact role again inside the seat transaction. A copied
    # snapshot is not authority after a release or a newer confirmed holder.
    snapshot_steward = snap.get("steward") if isinstance(snap.get("steward"), dict) else {}
    current_roles = resolved_steward_relations(seat_key=seat.key, include_released=True)
    steward_roles = []
    for candidate in snapshot_steward.get("roles") or ():
        if not isinstance(candidate, dict) or not candidate.get("generation"):
            continue
        matches = [row for row in current_roles if _role_identity(row) == _role_identity(candidate)]
        if len(matches) != 1 or matches[0].get("released"):
            continue
        current = matches[0]
        holder = current.get("holder") or {}
        if holder.get("harness") != harness or holder.get("sid") != old:
            continue
        adopted = dict(current)
        adopted["holder"] = {"harness": harness, "sid": sid}
        adopted["seat_key"] = seat.key
        adopted["lineage"] = [*(current.get("lineage") or []), {
            "from": old, "to": sid, "snapshot_id": snap.get("snapshot_id") or "legacy"}]
        steward_roles.append(adopted)

    current_watches = {str(row.get("watch_id")): row for row in
                       resolved_watch_references(seat_key=seat.key)}
    steward_watches = []
    for candidate in snapshot_steward.get("watches") or ():
        if not isinstance(candidate, dict) or not candidate.get("watch_id"):
            continue
        current = current_watches.get(str(candidate["watch_id"]))
        if not current:
            continue
        holder = current.get("holder") or {}
        if holder.get("harness") != harness or holder.get("sid") != old:
            continue
        if any(candidate.get(field) != current.get(field) for field in
               ("seat_key", "storage_root", "server", "target", "agent", "until", "deadline", "origin")):
            continue
        adopted = dict(current)
        adopted["holder"] = {"harness": harness, "sid": sid}
        adopted["seat_key"] = seat.key
        adopted["lineage"] = [*(current.get("lineage") or []), {
            "from": old, "to": sid, "snapshot_id": snap.get("snapshot_id") or "legacy"}]
        steward_watches.append(adopted)
    steward_payload = ({"schema": 1, "roles": steward_roles, "watches": steward_watches}
                       if steward_roles or steward_watches else None)

    # A selected job can acquire a permitted retry after enqueue but before the
    # confirmed clear hook.  Refresh only those selected logical keys, retaining
    # the snapshot rows as the original authority boundary.
    selected_keys = {_logical_key(binding) for binding in snapshot_bindings}
    graph = _pass_lineage_graph()
    transition = (harness, old, sid)
    # The matched booking may have published this exact succession already.
    # New retries use that same current holder's normal admission check.
    refresh_actor = sid if transition in graph.edges else old
    refreshed = []
    for jobs_path in dict.fromkeys(str(binding.get("jobs") or "") for binding in snapshot_bindings):
        if not jobs_path or not Path(jobs_path).is_file():
            continue
        try:
            # Only attempts the snapshot does not bind yet are asked about: the bound ones are
            # kept anyway, and each answer may verify a whole route inside this start hook.
            jobs_key = _jobs_key(jobs_path)
            bound = {str(b.get("attempt") or "") for b in snapshot_bindings
                     if _jobs_key(b.get("jobs") or "") == jobs_key}
            from dispatch_registry_cache import registry_view
            view = registry_view(Path(jobs_path))
            route_keys = {(route, digest, node) for selected_jobs, route, digest, node in selected_keys
                          if selected_jobs == jobs_key}
            fresh = {}
            for status, record in view.handover_candidates(old, route_keys):
                meta = record.handover_metadata()
                aid = meta.get("attempt_id", "")
                if (aid and aid not in bound
                        and (jobs_key, *route_identity(meta)) in selected_keys):
                    fresh[aid] = (status, meta)
            refreshed.extend(binding for binding, _status in _handover_candidates(
                harness, refresh_actor, jobs_path, rows=fresh))
        except Exception:  # noqa: BLE001 - the original snapshot remains a safe fallback
            continue
    bindings = _deduplicate_bindings([*bindings, *refreshed])
    row = {"ts": now, "harness": harness, "sid": sid, "event": ROW_EVENT, "from": old,
           "seat_key": seat.key, "snapshot_id": snap.get("snapshot_id"),
           "source": source or ("first-message" if harness == "opencode" else "reservation"),
           "bindings": bindings, "epoch": int((summary or {}).get("epoch", 0) or 0)}
    if steward_payload:
        row["steward"] = steward_payload
    with binding_mutexes(snapshot_bindings):
        if read_snapshot(seat.key) != snap:
            return None
        try:
            graph = _pass_lineage_graph()
        except (OSError, ValueError, TypeError, KeyError, RuntimeError):
            return None
        kept = []
        for binding in bindings:
            traversed = set()
            holder, holder_harness, disposition = _lineage_holder(
                graph, _logical_key(binding), str(binding.get("parent") or old), harness,
                traversed=traversed)
            if (disposition != "unresolved" and holder_harness == harness
                    and (holder == old or holder == sid and transition in traversed)):
                kept.append(binding)
        bindings = kept
        row["bindings"] = bindings
        _append_transition_row(seat, row)
        _bump_dispatch_edge_generation()
        refreshed_snapshot = dict(snap)
        refreshed_snapshot["bindings"] = bindings
        if steward_payload:
            refreshed_snapshot["steward"] = steward_payload
        try:
            st.atomic_write_json(_snapshot_path(seat.key), refreshed_snapshot)
        except Exception:  # noqa: BLE001 - the durable ledger row remains the handover authority
            pass
    return row


def _retire_rows(start: tuple, end: tuple) -> list:
    """``(ledger key, row)`` of each recorded seat hand-over on the one way from ``start`` to ``end``, both
    ``(harness, sid)``. A /clear on that way has none: work follows it by itself."""
    graph = _writer_graph()
    onward, recorded, found = dict(graph.seat_edges), {}, []
    for key, rows in graph.ledger_rows.items():
        for row in rows:
            if row.get("source") == "retire":
                recorded.setdefault((_st()._handover_origin(row), (row.get("harness"), row.get("sid"))), (key, dict(row)))
    while start != end and start in onward:
        hop = start, onward[start]
        if hop in recorded:
            found.append(recorded[hop])
        start = onward[start]
    return found


def _writer_graph() -> LineageGraph:
    """The lineage a writer goes by: one that cannot be read is unknown, not empty."""
    try:
        return _pass_lineage_graph()
    except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
        raise RegistryUnreadable("handover-unreadable:" + str(exc)) from exc


def record_retire_handover(predecessor_sid: str, predecessor_harness: str, successor_sid: str,
                           successor_harness: str, *, env=None, jobs=None, now: Optional[float] = None,
                           successor_seat=None, after=None, again=None) -> Optional[dict]:
    """Record the current holder's transfer to its exact seat successor.

    A validated typed acceptance may call this before reply delivery or physical
    retirement; retained retire settlement also calls it for legacy and missed
    transitions. The predecessor's unfinished depth-1 work (registered or
    inherited) is bound in the successor's existing seat ledger. Bindings retain
    the registered parent under which pending records stay stored, and registry
    rows remain untouched. ``source=retire`` keeps its exact binding-selection
    meaning for both callers. Returns the existing row on replay, or None when
    there is nothing currently owned to hand over, including attempts already
    handed to another session. When the registry file exists but its rows cannot
    be read, ownership is unknown rather than empty, so this raises
    :class:`RegistryUnreadable` instead of returning None; callers keep their
    existing continuation pending and observe again. Deferred retire uses the
    seat proved by its immutable requester and original successor mark; its
    observer need not own that physical pane. ``after`` is the ``(harness, sid)``
    of the predecessor's last successor once that is confirmed over: the transfer
    goes on from it, so what it had taken over is not left with it. What the
    predecessor itself took up since goes the same way first, one recorded hop at a
    time. ``again`` does that for a successor that is still there: the person handed
    the seat on once more, and this is when that card was made. One made before the
    last transfer was recorded went with it, and a replay without it moves nothing more.
    """
    if not predecessor_sid or not successor_sid or predecessor_sid == successor_sid:
        return None
    st = _st()
    seat = successor_seat or pane_seat(env, successor_harness, successor_sid)
    if seat is None or seat.kind not in {"pane", "native", "project"}:
        return None
    if seat.kind == "project":
        if st.session_identity(seat) != (successor_harness, successor_sid):
            return None  # A shared project/inherited pane is not an exact native receiver.
        import dataclasses
        seat = dataclasses.replace(st.session_seat(seat, successor_harness, successor_sid),
                                   key=st._native_session_key(successor_harness, successor_sid))
    jobs = jobs or _default_jobs()
    source, target = (predecessor_harness, predecessor_sid), (successor_harness, successor_sid)
    if after is not None or again is not None:
        held = resolve_recipient("seat-successor", session=predecessor_sid, harness=predecessor_harness)
        end = (held.harness, held.session_id)
        once_more = again is not None and again > max(
            (float(row.get("ts") or 0) for rows in _writer_graph().ledger_rows.values() for row in rows
             if row.get("source") == "retire" and st._handover_origin(row) == source), default=0.0)
        if held.state == "confirmed" and end in (tuple(after or ()), target if once_more else ()):
            for key, row in _retire_rows(source, end):
                _record_retire_row(st._handover_origin(row), (row["harness"], row["sid"]),
                                   _seat_of(key, read_snapshot(key)), jobs, now, end=end)
            if end != target:
                source = end
    return _record_retire_row(source, target, seat, jobs, now)


def _record_retire_row(predecessor: tuple, successor: tuple, seat, jobs, now, *, end=None) -> Optional[dict]:
    """:func:`record_retire_handover`'s one row. With ``end`` the hop is recorded already and the seat has gone on
    to ``end``: only what ``predecessor`` still holds is added to it, or nothing."""
    st = _st()
    predecessor_harness, predecessor_sid = predecessor
    successor_harness, successor_sid = successor
    now = st.now_epoch() if now is None else now
    # Never acquire another physical seat after the common mutation lock.
    # Lock order: destination seat -> lineage write -> source -> sorted bindings.
    with st.seat_lock(seat.key), st.seat_lock(LINEAGE_WRITE_KEY), \
            source_session_mutex(predecessor_harness, predecessor_sid):
        seats, error = _lineage_index()
        if error:
            raise RegistryUnreadable(error)
        # A replay row is history, not an alternative current-recipient
        # judgment. Observe the common answer before using that history.
        target = resolve_recipient("seat-successor", session=successor_sid, harness=successor_harness)
        if target.state == "unreadable":
            raise RegistryUnreadable(target.reason)
        if target.session_id == predecessor_sid:
            return None
        source = resolve_recipient("seat-successor", session=predecessor_sid, harness=predecessor_harness)
        if source.state == "unreadable":
            raise RegistryUnreadable(source.reason)
        prior = [] if end else [r for values in seats.values() for r in values
                 if (st.tidy_lineage_edge(r) is not None or r.get("source") == "retire")
                 and (st._handover_origin(r) == (predecessor_harness, predecessor_sid)
                      or isinstance(r.get("from"), str) and r["from"] == predecessor_sid
                      and r.get("source") == "retire")]
        if prior:
            if (source.harness, source.session_id) == successor:
                # Already this one's: directly, through a successor that ended in between, or by a /clear.
                way = _retire_rows(predecessor, successor)
                if way:
                    return way[-1][1]
            return next((r for r in prior if (r["sid"], r["harness"]) ==
                         (successor_sid, successor_harness)), None)
        now_at = (end or predecessor)[1]
        if source.session_id != now_at:
            return None
        rows = {}
        if jobs:
            try:
                from dispatch_registry_cache import registry_view
                view = registry_view(Path(jobs))
                if view.malformed_rows or view.has_invalid_utf8 or view.has_partial_tail:
                    raise RegistryUnreadable("registry-schema-invalid")
                rows = {record.handover_metadata().get("attempt_id", ""): (status, record.handover_metadata())
                        for status, record in _handover_candidate_rows(jobs, predecessor_sid)}
            except FileNotFoundError:
                pass  # A verified absent registry has zero jobs.
            except (OSError, ValueError) as exc:
                raise RegistryUnreadable(str(exc)) from exc
        possible_rows = _handover_candidates(predecessor_harness, predecessor_sid, jobs, rows=rows)
        own_before = read_snapshot(seat.key)
        affected = [*(own_before.get("bindings") or [] if own_before else []),
                    *(binding for binding, _status in possible_rows)]
        with binding_mutexes(affected):
            if read_snapshot(seat.key) != own_before:
                return None
            source = resolve_recipient("seat-successor", session=predecessor_sid, harness=predecessor_harness)
            if source.state == "unreadable":
                raise RegistryUnreadable(source.reason)
            if source.session_id != now_at:
                return None
            bindings = _deduplicate_bindings(binding for binding, _status in possible_rows
                if effective_parent(rows[binding["attempt"]][1], jobs) == predecessor_sid)
            if end and not bindings:
                return None
            # If a job changed while waiting, transfer only the still-owned bindings.
            kept = own_before["bindings"] if own_before and (
                end or own_before["from"].get("sid") == successor_sid) else []
            union = _deduplicate_bindings([*kept, *bindings])
            bound = _writer_graph().binding_rows
            last = max((float(bound[key].get("ts") or 0) for key in map(_lineage_identity_key, bindings)
                        if key in bound), default=0.0)
            now = max(now, last + 0.001)  # after its last binding, as a route hand-off is
            row = {"ts": now, "harness": successor_harness, "sid": successor_sid,
                   "event": ROW_EVENT, "from": {"harness": predecessor_harness, "sid": predecessor_sid},
                   "source": "retire", "bindings": bindings}
            seat_data = seat.as_dict()
            if seat.kind == "project":
                seat_data["session"] = {"harness": successor_harness, "sid": successor_sid}
            st.atomic_write_json(_snapshot_path(seat.key), {
                # A seat that has gone on keeps its own snapshot; only the work it answers for grew.
                **(own_before if end and own_before else {
                    "schema": SCHEMA, "seat": seat_data,
                    "from": {"harness": successor_harness, "sid": successor_sid}, "at": now}),
                "bindings": union})
            _append_transition_row(seat, row)
            _bump_dispatch_edge_generation(jobs)
            return row


# ---------------------------------------------------------------------------
# Route hand-off: one route (a stream of routes) to another live session
# ---------------------------------------------------------------------------

class RouteAssignmentRefused(ValueError):
    """A hand-off that records nothing: ``args`` are ``(refusal word, route)`` pairs, one per route that
    cannot move; an empty route stands for every route asked for."""


def _assignment_seat(harness: str, sid: str):
    """The receiver's own session ledger, keyed by its exact native identity (no pane probe)."""
    st = _st()
    key = st._native_session_key(harness, sid)
    return st.session_seat(st.Seat("native", key, harness=harness), harness, sid) if key else None


def notice_edges(graph) -> tuple:  # what a derived inbox digests: confirmed edges and every route hand-off
    rows = getattr(graph, "ledger_rows", None)
    return (*(getattr(graph, "edges", ()) or ()), *(("assign", str((r.get("from") or {}).get("sid")), str(r.get("sid")))
            for ledger in (rows.values() if isinstance(rows, Mapping) else ()) for r in ledger if r.get("source") == "assign"))


def route_assigned(meta: dict, jobs, *, read_context=None) -> bool:
    """Whether a route hand-off (``source=assign``) bound this row's job."""
    key = (_jobs_key(jobs), *route_identity(meta))
    try:
        ledgers = _pass_lineage_graph(read_context).ledger_rows.values()
    except (OSError, ValueError, TypeError):
        return False
    return any(row.get("source") == "assign" and key in map(_lineage_identity_key, row.get("bindings") or ())
               for rows in ledgers for row in rows)


def route_job(rows, route_id: str):
    """One depth-1 job of a route, or None. A hand-off moves them all together, so any answers for the route.
    ``rows`` maps an attempt to ``(status, metadata)`` in registry order."""
    return next((meta for _status, meta in rows.values()
                 if eligible_row(meta) and route_identity(meta)[0] == route_id), None)


def handed_route_holders(graph) -> dict:
    """Route id -> ``{harness, session_id, ts}`` of the session that holds it now, for every route a hand-off moved.
    One in ``graph.unread`` held it last; whether it still does is unknown."""
    held = {}
    for rows in graph.ledger_rows.values():
        for row in rows:
            for binding in (row.get("bindings") or ()) if row.get("source") == "assign" else ():
                key = _lineage_identity_key(binding)
                sid, harness, state = _lineage_holder(graph, key, str(binding.get("parent") or ""), str(row.get("harness") or ""))
                since = max(float(row.get("ts") or 0), (held.get(key[1]) or {}).get("ts", 0.0))
                if state != "unresolved" or (harness, sid) in graph.unread:
                    held[key[1]] = {"harness": harness, "session_id": sid, "ts": since}
    return held


def holder_environment(meta, jobs, environ=None) -> dict:
    """The environment of a command the runtime runs for this job later: a timer, a watcher. It was armed by
    whoever held the job then; the command acts for the session that holds it now. A job that never moved, or a
    lineage that cannot be read, keeps the environment it was armed with."""
    env = dict(os.environ if environ is None else environ)
    holder = resolve_recipient("job-holder", metadata=meta, jobs=jobs) if meta else None
    if holder is None or holder.state != "confirmed":
        return env
    from harness_capabilities import CARRIER_ENV, parent_completion
    from session_route_resume import child_env
    if env.get(CARRIER_ENV):
        env[CARRIER_ENV] = "%s:%s" % (parent_completion(holder.harness)["carrier"], holder.session_id)
    return child_env(holder.harness, holder.session_id, env)


def job_sessions(meta: dict, jobs, *, read_context=None) -> set:
    """Every ``(harness, session)`` this job's results may have reached: the registered parent, each session a row
    moved it from or to, and what a ``/clear`` made of them."""
    graph, key = _pass_lineage_graph(read_context), (_jobs_key(jobs), *route_identity(meta))
    held = {(_registered_parent_harness(meta), str(meta.get("parent_sid") or ""))}
    for row in (row for rows in graph.ledger_rows.values() for row in rows):
        if key in map(_lineage_identity_key, row.get("bindings") or ()):
            held |= {(row.get("harness"), row.get("sid")), _st()._handover_origin(row) or ("", "")}
    while grown := {(h, target) for h, origin, target in graph.edges if (h, origin) in held} - held:
        held |= grown
    return held


def route_document(meta: dict):
    """The route file a row names, only when it is that exact route (id and real hash), else None."""
    from route_identity import route_hash
    route, digest, _node = route_identity(meta)
    try:
        doc = json.loads(Path(meta.get("owner_route_file") or meta.get("route_file")).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    ok = isinstance(doc, dict) and doc.get("route_id") == route and route_hash(doc) == digest == doc.get("route_hash")
    return doc if ok else None


def _settled_lineage_graph(context) -> LineageGraph:
    """The pass's graph. A session that starts or folds its own ledger during the read changed the
    observation, nothing is wrong with it: read it again, as the registry reader does."""
    for left in (2, 1, 0):
        try:
            return _pass_lineage_graph(context)
        except OSError:
            if not left:
                raise


def _route_jobs(route: str, sender: tuple, latest: dict, graph, jobs, context):
    """``(bindings, last_ts)``: every depth-1 job of ``route`` (its owner, its frame or unit legs), when the
    sender holds all of them and the route can still go on; else :class:`RouteAssignmentRefused`."""
    import route_parent_close
    from capability_route_verify import verify_route
    from dispatch_attempt_policy import committed_outcome
    from dispatch_notice_state import closed_outcome
    tips = {}                         # each job's latest attempt
    for status, meta in latest.values():
        if route_identity(meta)[0] == route and eligible_row(meta):
            if _effective(meta, jobs, read_context=context) != sender:
                raise RouteAssignmentRefused(("route-not-held", route))
            tips[route_identity(meta)] = status, meta
    if not tips:
        raise RouteAssignmentRefused(("route-not-held", route))
    ends = [tip for tip in tips.values() if tip[1]["worker_type"] == "owner"] or list(tips.values())
    meta = ends[-1][1]
    doc = route_document(meta)
    try:  # `correct`'s own route check: a generation it cannot read, or another one's closure, takes no later turn
        closed = closed_outcome(Path(meta.get("owner_route_file") or meta.get("route_file")), doc) or {} \
            if doc and verify_route(doc) else None
    except (ValueError, KeyError, TypeError, OSError):
        closed = None
    if (closed is None or closed.get("autoclose") or closed.get("terminal_gate_proven", True) is not True
            or all(committed_outcome(status, end) == "cancelled" or route_parent_close.row_requested(end, jobs)
                   for status, end in ends)):
        raise RouteAssignmentRefused(("route-closed", route))
    logical = {(_jobs_key(jobs), *job) for job in tips}
    last = max((float(row.get("ts") or 0) for ledger in graph.ledger_rows.values() for row in ledger
                if any(_lineage_identity_key(b) in logical for b in row.get("bindings") or ())), default=0.0)
    return [binding_of(jobs, meta) for _status, meta in tips.values()], last


def check_route_assignment(sender_harness: str, sender_sid: str, receiver_harness: str,
                           receiver_sid: str, routes, jobs):
    """``(bindings, last_ts)`` when every route can move now, else :class:`RouteAssignmentRefused` naming each
    one that cannot. Read-only. A route its exact holder holds moves whole, whatever its shape and state, to any
    live session; one stopped, closed unproven or unreadable has no later turn. Stage workers stay with the owner."""
    import steward_check
    from dispatch_registry_cache import registry_view
    from peer_read_context import PeerReadContext
    if _assignment_seat(receiver_harness, receiver_sid) is None or receiver_sid == sender_sid:
        raise RouteAssignmentRefused(("receiver-not-live", ""))
    context, latest = PeerReadContext(), registry_view(Path(jobs)).handover_latest()
    held, last, refused = [], 0.0, []
    with context.pinned_lineage():  # one observation judges every route: a ledger written meanwhile changes no answer
        graph = _settled_lineage_graph(context)
        if _chain_end(graph, receiver_harness, receiver_sid)[1] != "self":
            raise RouteAssignmentRefused(("receiver-not-live", ""))  # its window went on as another session
        for route in dict.fromkeys(routes):
            try:
                bindings, bound = _route_jobs(route, (sender_sid, sender_harness), latest, graph, jobs, context)
            except RouteAssignmentRefused as exc:
                refused.extend(exc.args)
                continue
            held, last = held + bindings, max(last, bound)
    if refused:
        raise RouteAssignmentRefused(*refused)
    if steward_check._session_liveness(receiver_harness, receiver_sid) != "live":
        raise RouteAssignmentRefused(("receiver-not-live", ""))  # looked at last: right before the row is written
    return held, last


def record_route_assignment(sender_harness: str, sender_sid: str, receiver_harness: str,
                            receiver_sid: str, routes, *, jobs=None, request: str = "",
                            now: Optional[float] = None) -> dict:
    """Bind ``routes`` to the receiver: ``record_retire_handover`` without succession, one ``source=assign``
    row in its ledger, never taken back and no registry row rewritten. Completion, attention and
    start/correct/close follow the binding's holder; questions, requests, the steward flag and other
    routes stay. :func:`check_route_assignment` (liveness too) runs again right before the write."""
    jobs, st = jobs or _default_jobs(), _st()
    seat = _assignment_seat(receiver_harness, receiver_sid)
    if seat is None:
        raise RouteAssignmentRefused(("receiver-not-live", ""))
    args = (sender_harness, sender_sid, receiver_harness, receiver_sid, routes, jobs)
    # The lock order of record_retire_handover: destination -> lineage write -> source -> bindings.
    with st.seat_lock(seat.key), st.seat_lock(LINEAGE_WRITE_KEY), \
            source_session_mutex(sender_harness, sender_sid):
        bindings, _last = check_route_assignment(*args)
        with binding_mutexes(bindings):
            # An effect that held a binding while this waited has settled; read everything again. A turn that
            # started or ended meanwhile is the same job (route, hash, node) and moves with it.
            bindings, last = check_route_assignment(*args)
            row = {"ts": max(st.now_epoch() if now is None else now, last + 0.001),  # after its last binding
                   "harness": receiver_harness, "sid": receiver_sid, "event": ROW_EVENT,
                   "from": {"harness": sender_harness, "sid": sender_sid}, "source": "assign",
                   "bindings": bindings, "request": request}
            _append_transition_row(seat, row)
    _bump_dispatch_edge_generation(jobs)
    from peer_obligations import retain_registered_completion
    from peer_steward_native import settle_received
    for binding in bindings:  # what the sender was given stays its own; the runner wakes the receiver with the rest
        for act in (settle_received, lambda jobs, attempt: retain_registered_completion(jobs, attempt, receiver_sid)):
            with contextlib.suppress(OSError, ValueError, RuntimeError):
                act(jobs, binding["attempt"])
    return row


def _confirmed_clear(seat, harness: str, old: str, sid: str, event: str, source: str) -> bool:
    origins = {str(row.get("source") if row.get("event") == "start" else row.get("start_source") or "")
               for row in _st()._read_ledger_lines(seat, strict=True)
               if (row.get("harness"), row.get("sid")) == (harness, sid)}
    if source == "fork" or "fork" in origins:
        return False
    if event == "start" and source == "clear":
        return True
    try:
        import session_tidy_clear as clear
        booking = clear.read_reservation(seat.key)
    except (OSError, ValueError, TypeError):
        booking = None
    if bool(booking) and booking.get("sid") == old and booking.get("harness") == harness and (
            (booking.get("observed") or {}).get("sid") == sid or booking.get("new_session") == sid):
        return True
    if harness == "opencode" and event == "prompt":
        return not (origins | {source}) & {"startup", "resume", "select", "new"}
    return False


# ---------------------------------------------------------------------------
# The card line: the verified route and the existing resume command
# ---------------------------------------------------------------------------

def _ids_only(references, total: int) -> str:
    """The handover line without a resume command: the routes it can name and the rest's count."""
    omitted = total - len(references)
    if not references:
        return f"[이어받은 진행 작업] route {total}개 (재개 명령이 한 줄에 들어가지 않음)"
    return (f"[이어받은 진행 작업] route={', '.join(references)}"
            + (f" 외 {omitted}개" if omitted else "") + " (재개 명령이 한 줄에 들어가지 않음)")


def resume_line(seat, harness: str, sid: str) -> str:
    """One line for the successor's card: the routes it took over and the existing resume command.
    Only attempts the ledger shows handed to ``sid`` and the registry still shows open count."""
    try:
        rows = [r for r in handover_rows(seat) if r.get("sid") == sid]
        if not rows:
            return ""
        wanted = [b for r in rows for b in r.get("bindings") or () if isinstance(b, dict)]
        # Each registry is read once and each logical job looked at once: the card hook has
        # seconds, and a handover carries one binding per attempt of the same job.
        registries: dict = {}
        looked: set = set()
        shown: dict = {}
        for b in wanted:
            jobs = b.get("jobs")
            identity = (b.get("route"), b.get("hash"), b.get("node"))
            if not jobs or (jobs, identity) in looked or not Path(jobs).is_file():
                continue
            looked.add((jobs, identity))
            if jobs not in registries:
                grouped: dict = {}
                if _jobs_key(jobs) == jobs:            # a binding names its registry by resolved path
                    for status, meta in latest_rows(jobs).values():
                        if eligible_row(meta):
                            grouped.setdefault(route_identity(meta), []).append((status, meta))
                registries[jobs] = grouped
            for status, meta in registries[jobs].get(identity, ()):
                if status not in OPEN_ROW_STATUSES and status != "done":
                    continue
                # A finished attempt is shown only while its notice is owed and its route is
                # still open: a closed route has nothing to resume, whatever record lingers.
                # An open attempt is dropped likewise once its route is proven closed.
                # An unreadable lineage (unknown) is not shown as this session's work yet.
                if owns(meta, sid, jobs) is not True or (status == "done" and not (
                        _delivery_open(jobs, meta) and _route_open(jobs, meta))) \
                        or (status in OPEN_ROW_STATUSES and _route_closed(jobs, meta)):
                    continue
                shown.setdefault((jobs, route_identity(meta)[0]), meta.get("route_file", ""))
        # The resume command differs only by its route, so it is written once per registry
        # and every route taken over is listed; what the line cannot hold is counted.
        from parent_next_directive import resume_command, route_reference
        groups: dict = {}
        for (jobs, route), route_file in shown.items():
            if route_file:
                reference = route_reference(route_file)
                command = resume_command(route_file, jobs, agent_home=ROOT)
                template = command.replace(" --route " + shlex.quote(reference), " --route <route>", 1)
                groups.setdefault(template, []).append((route, reference, command))
        total = sum(len(items) for items in groups.values())
        if not total:
            return ""

        def render(selected):
            parts = []
            for template, items in selected:
                if len(items) == 1:
                    parts.append(f"route={items[0][0]} 이어서: {items[0][2]}")
                else:
                    parts.append(f"route={', '.join(item[1] for item in items)} 이어서: {template}")
            omitted = total - sum(len(items) for _template, items in selected)
            return ("[이어받은 진행 작업] " + " | ".join(parts)
                    + (f" 외 {omitted}개" if omitted else ""))

        def fits(text):
            return len(text.encode("utf-8")) <= LINE_MAX_BYTES

        # The count of what is left out is measured with every trial, so it is never cut;
        # listed routes give way first, and a command that cannot fit whole is not shown.
        selected: list = []
        full = False
        for template, items in groups.items():
            for item in items:
                trial = [(t, list(i)) for t, i in selected]
                if trial and trial[-1][0] == template:
                    trial[-1][1].append(item)
                else:
                    trial.append((template, [item]))
                if not fits(render(trial)):
                    full = True
                    break
                selected = trial
            if full:
                break
        if selected:
            return render(selected)
        references = [item[1] for items in groups.values() for item in items]
        listed = 0
        while listed < total and fits(_ids_only(references[:listed + 1], total)):
            listed += 1
        return _ids_only(references[:listed], total)
    except Exception:  # noqa: BLE001
        return ""
