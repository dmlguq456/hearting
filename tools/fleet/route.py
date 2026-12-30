"""Route record consumption (F-28a, prd.md:302) — read-only, tolerant.

`route.py` is the sibling of `model.py`: `model` owns the cross-harness Session/DispatchJob
schema + F-25 classifier, `route` owns immutable stage-dispatch route-record parsing, its DAG,
and per-route view assembly. Both `render.py` (F-28b breadcrumb, F-30 process view) and
`fleet.py` (`--json route`) need this — it is not collector-only — so it lives at the package
root next to `model.py`, not under `collectors/`.

Zero-dep stdlib only. **NEVER writes** — this module contains no file-write call of any kind
(no write-mode file open, no path-replace, no stream-write method call). The read-only invariant
(prd.md:287) is enforced by a static grep gate (plan §7 G3), not just by convention — see
`_internal/dev_reviews/` for the exact pattern the gate checks.

Contract:
  load(path, expect_hash=None, expect_id=None)  -> record dict | None, never raises.
  gate_mark(record, node_id)                     -> True | None — completion-marker verdict
                                                     (prd.md:308). NEVER False: marker absence
                                                     is "no claim", not "not passed".
  resolve_gate_marks(records)                    -> {route_id: {node_id: True}} — the second
                                                     impure entry point (sibling of
                                                     resolve_records); build_views stays PURE.
  route_hash(record)                             -> "sha256:..." (utilities/capability-route.py
                                                     :21-26 reproduced verbatim, P1).
  continuation_lineage(record, records, node_evidence=None, jobs=())
                                                 -> typed, all-or-nothing in-memory lineage.
  round_history(record, scope)                   -> semantic and route-local retry evidence.
  node_order(record)                             -> [[node_id, ...], ...] Kahn levels.
  resolve_records(jobs, node_evidence=None)      -> {route_id: record} — the ONE impure entry
                                                     point (calls load() per distinct route_file
                                                     seen on a live job OR in terminal-row
                                                     evidence — a route with no live job left
                                                     still resolves via node_evidence).
  build_views(jobs, node_evidence, records, now, gate_marks=None)
                                                 -> [view, ...] — PURE (no I/O, no clock read);
                                                     `now` is always an argument, never sampled
                                                     internally, so it is hermetically testable.
                                                     `gate_marks` is optional so every existing
                                                     4-positional caller is unaffected.
  collect_views(jobs, node_evidence, now=None)   -> [view, ...] — convenience wrapper:
                                                     resolve_records() + build_views().
  summary(views)                                 -> --json-shaped list (drops internal refs).
  clear_cache()                                  -> test hermeticity (model.reset_state_tracker
                                                     precedent).
  load_outcome(route_file, expect_id=None, expect_hash=None)
                                                 -> outcome sidecar dict, read-only, cached
                                                     (F-<next> route chain, plan §3 Phase A A-2).
"""
import hashlib
import json
import os
import sys
import time
import copy
from datetime import datetime
from dataclasses import dataclass, field
from pathlib import Path

if __package__:
    from .model import current_attempt_rank
    from .work_titles import readable
else:  # Existing file-path consumers load this module without a package.
    tools_dir = str(Path(__file__).resolve().parents[1])
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    from fleet.model import current_attempt_rank
    from fleet.work_titles import readable

_CACHE = {}          # {abspath: (identity, record|None)}; identity = (dev, ino, size, mtime_ns, ctime_ns)
_OUTCOME_CACHE = {}  # {abspath: (identity, outcome|None)} — F-<next> sidecar reader;
                     # identity = (dev, ino, size, mtime_ns, ctime_ns), so a rewrite that
                     # restores size and mtime still reads again

# F-30 retry rounds are display evidence, not route shape. Only these semantic
# nodes carry the compact marker; every other opaque route node keeps its sealed
# identifier verbatim.
_ROUND_NODE_IDS = frozenset(("plan", "plan-check", "execute", "review", "impl-review"))
_LINEAGE_MAX_HOPS = 8
_REVISION_REVIEWS = {"plan": ("plan-check",), "execute": ("impl-review", "review")}
_NO_OWNER = frozenset(("", "-", None))


def _started_attempt_ids(node_id, evidence):
    """Return exact current-contract attempts that have actually started."""
    if node_id not in _ROUND_NODE_IDS or not isinstance(evidence, dict):
        return set()
    history = evidence.get("attempt_history")
    if not isinstance(history, list):
        return set()
    ids = set()
    for item in history:
        if (not isinstance(item, dict)
                or item.get("contract_status") != "current"
                or not isinstance(item.get("attempt_id"), str)
                or not item.get("attempt_id", "").strip()):
            continue
        pid = item.get("pid")
        if (item.get("status") in ("running", "done")
                or (isinstance(pid, int) and not isinstance(pid, bool) and pid > 0)):
            ids.add(item["attempt_id"].strip())
    return ids


def _verified_attempt_round(node_id, evidence):
    """Count unique current-contract attempts for an F-30 retry node.

    ``attempt_history`` survives terminal registry-row suppression. A row with
    no exact attempt id, or one whose dispatch contract was not verified as
    current, cannot establish a round. Repeated status rows for one attempt
    therefore count once.
    """
    return len(_started_attempt_ids(node_id, evidence)) or None


def _completed_attempt_ids(evidence):
    """Return current attempts whose final registry history row completed cleanly."""
    if not isinstance(evidence, dict) or not isinstance(evidence.get("attempt_history"), list):
        return set()
    latest = {}
    for item in evidence["attempt_history"]:
        if isinstance(item, dict) and isinstance(item.get("attempt_id"), str):
            attempt_id = item["attempt_id"].strip()
            if attempt_id:
                latest[attempt_id] = item
    return {
        attempt_id for attempt_id, item in latest.items()
        if item.get("contract_status") == "current"
        and item.get("status") == "done"
        and not str(item.get("note") or "").startswith(("dead-", "fleet-kill"))
    }


def owner_bound_attempts(route_id, route_hash, node_evidence, jobs=()):
    """Return owner attempts exactly corroborated by predecessor evidence."""
    bound = set()
    evidence = (node_evidence or {}).get(route_id, node_evidence or {})
    for item in evidence.values() if isinstance(evidence, dict) else ():
        if not isinstance(item, dict):
            continue
        parent = item.get("parent_attempt_id")
        if isinstance(parent, str) and parent.strip():
            bound.add(parent.strip())
        for history in item.get("attempt_history") or ():
            if isinstance(history, dict):
                parent = history.get("parent_attempt_id")
                if isinstance(parent, str) and parent.strip():
                    bound.add(parent.strip())
    for job in jobs or ():
        if (getattr(job, "owner_route_id", None) == route_id
                and getattr(job, "owner_route_hash", None) == route_hash):
            attempt = getattr(job, "attempt_id", None)
            if isinstance(attempt, str) and attempt.strip():
                bound.add(attempt.strip())
    return bound


def _real_owner(value):
    return isinstance(value, str) and value.strip() not in _NO_OWNER


def _identity_tuple(record):
    """Return the sealed continuation identity, or ``None`` if incomplete."""
    keys = ("capability", "capability_mode", "cwd", "artifact_root")
    values = tuple(record.get(key) for key in keys)
    if any(not isinstance(value, str) or not value.strip() for value in values):
        return None
    return values


def _edge_shape(successor):
    edge = successor.get("source_route_supersession")
    if not isinstance(edge, dict):
        return None
    if (edge.get("edge_version") != 1
            or edge.get("operation") != "continuation"
            or edge.get("source_verdict_preserved") is not True
            or not isinstance(edge.get("from_route_id"), str)
            or not isinstance(edge.get("from_route_hash"), str)
            or not isinstance(edge.get("to_continuation_id"), str)):
        return None
    return edge


def continuation_hop_reason(successor, predecessor, bound_attempts=()):
    """Return a typed reason when one sealed continuation hop cannot be trusted."""
    if not isinstance(successor, dict) or not isinstance(predecessor, dict):
        return "edge-malformed"
    source_id = successor.get("source_route_id")
    source_hash = successor.get("source_route_hash")
    if not isinstance(source_id, str) or not isinstance(source_hash, str):
        return "edge-malformed"
    if predecessor.get("route_id") != source_id:
        return "predecessor-record-unavailable"
    if predecessor.get("route_hash") != source_hash:
        return "predecessor-hash-mismatch"
    edge = _edge_shape(successor)
    if edge is None:
        return "edge-malformed"
    if (edge.get("from_route_id"), edge.get("from_route_hash")) != (source_id, source_hash):
        return "edge-malformed"
    if edge.get("to_continuation_id") != successor.get("continuation_id"):
        return "edge-malformed"
    expected_edges = list(predecessor.get("supersession_edges") or []) + [edge]
    if successor.get("supersession_edges") != expected_edges:
        return "edge-history-mismatch"
    try:
        monotonic = int(successor.get("advance_generation")) == int(
            predecessor.get("advance_generation")) + 1
    except (TypeError, ValueError):
        monotonic = False
    if not monotonic:
        return "generation-not-monotonic"
    reused = successor.get("reused_nodes")
    if not isinstance(reused, list):
        return "evidence-digest-mismatch"
    digest = "sha256:" + hashlib.sha256(_canonical(reused)).hexdigest()
    if successor.get("source_evidence_digest") != digest:
        return "evidence-digest-mismatch"
    successor_identity = _identity_tuple(successor)
    predecessor_identity = _identity_tuple(predecessor)
    if successor_identity is None or predecessor_identity is None:
        return "identity-missing"
    if successor_identity[:2] != predecessor_identity[:2]:
        return "identity-mismatch"
    if (os.path.realpath(successor_identity[2]) != os.path.realpath(predecessor_identity[2])
            or os.path.realpath(successor_identity[3])
            != os.path.realpath(predecessor_identity[3])):
        return "identity-mismatch"
    successor_owner = successor.get("owner_attempt_id")
    predecessor_owner = predecessor.get("owner_attempt_id")
    if _real_owner(successor_owner) and _real_owner(predecessor_owner):
        if (successor_owner != predecessor_owner
                or successor.get("route_family_key") != predecessor.get("route_family_key")):
            return "foreign-owner"
    elif _real_owner(successor_owner) and not _real_owner(predecessor_owner):
        if successor_owner not in set(bound_attempts or ()):
            return "owner-unproven"
    return None


def _record_nodes(record):
    node_ids = {
        node.get("id") for node in (record.get("nodes") or ())
        if isinstance(node, dict) and isinstance(node.get("id"), str)
    }
    node_ids.update(
        node.get("node_id") for node in (record.get("new_nodes") or ())
        if isinstance(node, dict) and isinstance(node.get("node_id"), str)
    )
    return node_ids


def continuation_lineage(record, records, node_evidence=None, jobs=(), max_hops=_LINEAGE_MAX_HOPS):
    """Verify an entire in-memory continuation chain without doing any I/O."""
    if not isinstance(record, dict):
        return {"status": "unverified", "reason": "record-malformed", "generation": None,
                "chain": [], "continuation_reason": None}
    if not record.get("source_route_id") and not record.get("source_route_supersession"):
        return {"status": "none", "reason": None, "generation": None, "chain": [],
                "continuation_reason": None}
    records = records or {}
    current = record
    chain = []
    seen = {record.get("route_id")}
    for _hop in range(max_hops + 1):
        source_id = current.get("source_route_id")
        source_hash = current.get("source_route_hash")
        if not source_id or not source_hash:
            reason = "edge-malformed"
            return {"status": "unverified", "reason": reason,
                    "generation": record.get("advance_generation"),
                    "chain": list(reversed(chain)),
                    "continuation_reason": (record.get("reason") or
                                             record.get("source_route_supersession", {}).get("reason"))}
        if len(chain) >= max_hops:
            return {"status": "unverified", "reason": "lineage-hop-limit",
                    "generation": record.get("advance_generation"),
                    "chain": list(reversed(chain)),
                    "continuation_reason": record.get("reason")}
        predecessor = records.get(source_id)
        if predecessor is None:
            predecessor = next((candidate for candidate in records.values()
                                if isinstance(candidate, dict)
                                and candidate.get("route_id") == source_id), None)
        if predecessor is None:
            reason = "predecessor-record-unavailable"
            return {"status": "unverified", "reason": reason,
                    "generation": record.get("advance_generation"),
                    "chain": list(reversed(chain)),
                    "continuation_reason": record.get("reason")}
        if predecessor.get("route_hash") != source_hash:
            reason = "predecessor-hash-mismatch"
            return {"status": "unverified", "reason": reason,
                    "generation": record.get("advance_generation"),
                    "chain": list(reversed(chain)),
                    "continuation_reason": record.get("reason")}
        if predecessor.get("route_id") in seen:
            return {"status": "unverified", "reason": "lineage-cycle",
                    "generation": record.get("advance_generation"),
                    "chain": list(reversed(chain)),
                    "continuation_reason": record.get("reason")}
        siblings = []
        for candidate in records.values():
            if not isinstance(candidate, dict) or candidate is current:
                continue
            if (candidate.get("source_route_id") == source_id
                    and candidate.get("source_route_hash") == source_hash
                    and _edge_shape(candidate) is not None):
                siblings.append(candidate)
        if len(siblings) > 1 or (siblings and siblings[0].get("route_id") != current.get("route_id")):
            return {"status": "unverified", "reason": "lineage-branching",
                    "generation": record.get("advance_generation"),
                    "chain": list(reversed(chain)),
                    "continuation_reason": record.get("reason")}
        bound = owner_bound_attempts(
            predecessor.get("route_id"), predecessor.get("route_hash"), node_evidence, jobs,
        )
        reason = continuation_hop_reason(current, predecessor, bound)
        if reason:
            return {"status": "unverified", "reason": reason,
                    "generation": record.get("advance_generation"),
                    "chain": list(reversed(chain)),
                    "continuation_reason": record.get("reason")}
        chain.append(predecessor.get("route_id"))
        seen.add(predecessor.get("route_id"))
        current = predecessor
        if not current.get("source_route_id") and not current.get("source_route_supersession"):
            return {"status": "verified", "reason": None,
                    "generation": record.get("advance_generation"),
                    "chain": list(reversed(chain)),
                    "continuation_reason": record.get("reason")}
    return {"status": "unverified", "reason": "lineage-hop-limit",
            "generation": record.get("advance_generation"), "chain": list(reversed(chain)),
            "continuation_reason": record.get("reason")}


@dataclass
class RoundScope:
    records: dict
    node_evidence: dict
    jobs: tuple = ()
    _memo: dict = field(default_factory=dict)
    _pass_memo: dict = field(default_factory=dict)

    def memoized(self, namespace, key, producer):
        """Return a defensive copy of one result cached only for this observation pass."""
        memo_key = (namespace, key)
        if memo_key not in self._pass_memo:
            self._pass_memo[memo_key] = producer()
        return copy.deepcopy(self._pass_memo[memo_key])

    def gate_marks_for(self, record, route_id=None, home=None):
        """Resolve completion gates once per exact route/evidence/state-root pass."""
        rid = route_id or (record or {}).get("route_id")
        if not rid or not isinstance(record, dict):
            return {}
        raw_evidence = (self.node_evidence or {}).get(rid)
        evidence = raw_evidence if isinstance(raw_evidence, dict) else {}
        state_roots = tuple(_route_state_roots(
            rid, self.jobs, home=home, node_evidence=evidence))
        home_key = os.path.realpath(home) if home else None
        jobs_key = tuple((id(job), getattr(job, "_registry_path", None),
                          getattr(job, "attempt_id", None), getattr(job, "route_id", None),
                          getattr(job, "owner_route_id", None)) for job in self.jobs)
        key = (rid, record.get("route_hash"), home_key, state_roots,
               id(self), id(self.node_evidence),
               id(raw_evidence) if raw_evidence is not None else None, jobs_key)

        def resolve():
            marks = {}
            for node in (record.get("nodes") or ()):
                node_id = node.get("id") if isinstance(node, dict) else None
                if isinstance(node_id, str) and gate_mark(
                        record, node_id, home=home, state_roots=state_roots):
                    marks[node_id] = True
            return marks

        return self.memoized("gate-marks", key, resolve)


def round_history(record, scope):
    """Compute semantic and route-local retry evidence for one record."""
    key = (record.get("route_id"), record.get("route_hash"))
    if key in scope._memo:
        return scope._memo[key]
    lineage = continuation_lineage(record, scope.records, scope.node_evidence, scope.jobs)
    route_local = {}
    for node_id in _ROUND_NODE_IDS:
        route_local[node_id] = _verified_attempt_round(
            node_id, (scope.node_evidence.get(record.get("route_id"), {}) or {}).get(node_id),
        )
    result = {"lineage": lineage, "nodes": {}}
    chain_records = []
    if lineage.get("status") == "verified":
        chain_records = [scope.records[rid] for rid in lineage.get("chain", [])
                         if rid in scope.records] + [record]
    for node_id in _ROUND_NODE_IDS:
        local = route_local[node_id]
        semantic = local
        mapped = bool(chain_records)
        started_current = bool(_started_attempt_ids(
            node_id, (scope.node_evidence.get(record.get("route_id"), {}) or {}).get(node_id),
        ))
        if mapped:
            ids = set()
            for candidate in chain_records:
                candidate_nodes = _record_nodes(candidate)
                reused = {item.get("node_id") for item in (candidate.get("reused_nodes") or ())
                          if isinstance(item, dict)}
                if node_id not in candidate_nodes and node_id not in reused:
                    mapped = False
                    break
                evidence = (scope.node_evidence.get(candidate.get("route_id"), {}) or {}).get(node_id)
                ids.update(_started_attempt_ids(node_id, evidence))
            if mapped and (started_current or node_id in {
                    item.get("node_id") for item in (record.get("reused_nodes") or ())
                    if isinstance(item, dict)}):
                semantic = len(ids) or None
            else:
                semantic = local
        prior = None
        if mapped and isinstance(semantic, int) and semantic > 0:
            prior = max(0, semantic - (local or 0))
        revision = None
        reviews = _REVISION_REVIEWS.get(node_id)
        if (mapped and started_current and isinstance(semantic, int) and semantic >= 2
                and reviews):
            total = 0
            label = next((review for review in reviews if review in _record_nodes(record)), None)
            for predecessor_id in lineage.get("chain", []):
                predecessor = scope.records.get(predecessor_id)
                if not predecessor:
                    continue
                present = [review for review in reviews if review in _record_nodes(predecessor)]
                if present:
                    total += max(
                        len(_completed_attempt_ids(
                            (scope.node_evidence.get(predecessor_id, {}) or {}).get(review),
                        )) for review in present
                    )
            if total >= 1 and label:
                revision = {"node": label, "round": total}
        result["nodes"][node_id] = {
            "attempt_round": semantic,
            "route_attempt_round": local,
            "prior_attempt_rounds": prior,
            "revision_of": revision,
        }
    scope._memo[key] = result
    return result


def revision_evidence_text(node):
    revision = node.get("revision_of") if isinstance(node, dict) else None
    attempt_round = node.get("attempt_round") if isinstance(node, dict) else None
    if (not isinstance(revision, dict) or not isinstance(revision.get("round"), int)
            or revision.get("round", 0) < 1 or not isinstance(attempt_round, int)
            or attempt_round < 2):
        return None
    node_id = node.get("round_node_id", node.get("id"))
    return "%s R%d → %s R%d" % (revision.get("node"), revision.get("round"), node_id, attempt_round)


def node_display_label(node):
    """Return a node's fixed-shape label, adding only verified retry evidence."""
    node_id = node.get("id") if isinstance(node, dict) else None
    round_node_id = node.get("round_node_id", node_id) if isinstance(node, dict) else None
    attempt_round = node.get("attempt_round") if isinstance(node, dict) else None
    if (round_node_id in _ROUND_NODE_IDS and isinstance(attempt_round, int)
            and not isinstance(attempt_round, bool) and attempt_round > 0):
        parallel_width = node.get("parallel_width")
        if (isinstance(parallel_width, int) and not isinstance(parallel_width, bool)
                and parallel_width > 1):
            return "%s(R%d·%d-way)" % (round_node_id, attempt_round, parallel_width)
        return "%s(R%d)" % (round_node_id, attempt_round)
    return node_id
_MARKER_CACHE = {}   # {abspath: (mtime, size, marker|None)} — same shape, separate namespace


@dataclass(frozen=True)
class RouteDiagnostic:
    """Stable result for explicit route evidence; parser details stay private."""
    record: object = None
    valid: bool = False
    ambiguity: str = "route-record-mismatch"


def load_diagnostic(path, expect_hash=None, expect_id=None):
    """Load a route while distinguishing absence from explicit invalid evidence."""
    record = load(path, expect_hash=expect_hash, expect_id=expect_id)
    if record is not None:
        return RouteDiagnostic(record=record, valid=True, ambiguity=None)
    if not path:
        return RouteDiagnostic(ambiguity="route-record-mismatch")
    try:
        if not os.path.exists(os.path.abspath(path)):
            return RouteDiagnostic(ambiguity="route-record-missing")
    except (OSError, TypeError, ValueError):
        pass
    return RouteDiagnostic(ambiguity="route-record-mismatch")


# --- hashing (P1 — utilities/capability-route.py:21-26, reproduced exactly) ---
def _canonical(payload):
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def route_hash(record):
    bare = {
        k: v for k, v in record.items()
        if k not in ("route_hash", "route_id", "owner_attempt_id", "route_family_key")
        and not k.startswith("_fleet_")
    }
    return "sha256:" + hashlib.sha256(_canonical(bare)).hexdigest()


def clear_cache():
    """Test hermeticity: drop the mtime+size caches (model.reset_state_tracker() precedent)."""
    _CACHE.clear()
    _MARKER_CACHE.clear()
    _OUTCOME_CACHE.clear()


# --- outcome sidecar (F-<next> route chain, plan §3 Phase A A-2) — read-only, NEVER writes ---
def _outcome_path(route_file):
    p = Path(route_file)
    return str(p.with_name(p.stem + ".outcome.json"))


_UNREAD = object()   # a file that is there and could not be read this once: never kept for its generation


def _load_outcome_uncached(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except OSError:
        return _UNREAD
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    if "terminal_gate_proven" not in data:
        tgp = "absent"
    else:
        value = data.get("terminal_gate_proven")
        tgp = value if value in (True, False, None) else "absent"
    return {
        "terminal_gate_proven": tgp,
        "closed_at": data.get("closed_at") if isinstance(data.get("closed_at"), str) else None,
        "route_id": data.get("route_id"),
        "route_hash": data.get("route_hash"),
    }


_ROUTE_HEADERS = {}
_ROUTE_HEADER_LIMIT = 16384


def _route_header(route_file):
    """``(route_id, artifact_root, route_id or "")`` of a route document, re-read only when its
    full file generation changes; the document itself is not retained."""
    path = os.fspath(route_file)
    info = os.stat(path)
    generation = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    cached = _ROUTE_HEADERS.get(path)
    if cached is not None and cached[0] == generation:
        return cached[1]
    held = _CACHE.get(os.path.abspath(path))      # ``load`` holds the document this same file is
    route = (held[1] if held is not None and held[0] == generation and held[1] is not None
             else json.loads(Path(route_file).read_text(encoding="utf-8")))
    header = (route.get("route_id"), route.get("artifact_root", ""), route.get("route_id", ""))
    if len(_ROUTE_HEADERS) >= _ROUTE_HEADER_LIMIT and path not in _ROUTE_HEADERS:
        _ROUTE_HEADERS.pop(next(iter(_ROUTE_HEADERS)))
    _ROUTE_HEADERS[path] = (generation, header)
    return header


def load_outcome(route_file, expect_id=None, expect_hash=None):
    """`{"present": False}` | `{"present": True, "terminal_gate_proven": True|False|None|"absent",
    "closed_at": str|None, "match": bool}` — read-only sidecar reader for the
    `<route>.outcome.json` file next to `route_file` (capability-route.py:~3895 naming, reproduced
    here for reading only). Never raises, never writes."""
    if not route_file or not isinstance(route_file, (str, bytes, os.PathLike)):
        return {"present": False}
    try:
        path = _outcome_path(route_file)
        st = os.stat(path)
        key = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    except (OSError, TypeError, ValueError):
        path = _outcome_path(route_file)
        key = None
        outcome = None
    else:
        cached = _OUTCOME_CACHE.get(path)
        if cached is not None and cached[0] == key:
            outcome = cached[1]
        else:
            outcome = _load_outcome_uncached(path)
            if outcome is _UNREAD:
                outcome = None
            else:
                _OUTCOME_CACHE[path] = (key, outcome)
    finish_pending = None
    try:
        route_id, artifact_root, pending_route_id = _route_header(route_file)
        if route_id == expect_id or expect_id is None:
            import sys
            utilities = str(Path(__file__).resolve().parents[2] / "utilities")
            if utilities not in sys.path:
                sys.path.insert(0, utilities)
            import inline_finish
            pending = inline_finish.pending_state(Path(artifact_root), pending_route_id)
            if pending and pending.get("state") != "finished":
                finish_pending = pending.get("state")
    except (OSError, ValueError, TypeError):
        finish_pending = None
    if outcome is None:
        if finish_pending:
            return {"present": True, "match": True, "terminal_gate_proven": False,
                    "finish_pending": True, "finish_state": finish_pending}
        return {"present": False}
    result = dict(outcome)
    if finish_pending:
        result["finish_pending"] = True
        result["finish_state"] = finish_pending
        result["terminal_gate_proven"] = False
    match = True
    if expect_id is not None and result.get("route_id") != expect_id:
        match = False
    if expect_hash is not None and result.get("route_hash") != expect_hash:
        match = False
    result["present"] = True
    result["match"] = match
    del result["route_id"]
    del result["route_hash"]
    return result


def result_projection(record, outcome):
    """A proven route result, using its recorded close event, never disk mtime.

    A false terminal gate means unproven, not failure. Missing/conflicting or
    pending results produce no claim. Failure observations retain their own
    explicit source (for example a resource exit code).
    """
    if (not isinstance(outcome, dict) or outcome.get("present") is not True
            or outcome.get("match") is not True or outcome.get("finish_pending")
            or outcome.get("terminal_gate_proven") is not True):
        return None
    try:
        dt = datetime.fromisoformat(outcome["closed_at"].replace("Z", "+00:00"))
        if dt.tzinfo is None:
            return None
        timestamp = dt.timestamp()
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        return None
    name = record.get("slug")
    if not isinstance(name, str) or not name.strip():
        return None
    return {"name": readable(record.get("display_title")) or readable(record.get("title")) or readable(name),
            "result": "success", "at": timestamp, "source": "route-outcome",
            "route_id": record.get("route_id"), "artifact_root": record.get("artifact_root")}


def _valid_attempt_axes(marker, node):
    """Validate the schema-2 attempt tuple before it can publish a gate."""
    depth = marker.get("dispatch_depth")
    transport = marker.get("transport")
    surface = marker.get("execution_surface")
    registered = marker.get("registered_worker")
    fallback = marker.get("fallback_hop")
    if depth != node.get("dispatch_depth") or depth not in {0, 1, 2}:
        return False
    if transport not in {"headless", "interactive"}:
        return False
    if surface not in {
        "registered-headless", "codex-native-subagent",
        "claude-subagent", "inline",
    }:
        return False
    if not isinstance(registered, bool):
        return False
    if registered != (surface == "registered-headless"):
        return False
    if depth == 0:
        return (
            transport == "interactive"
            and surface == "inline"
            and registered is False
            and fallback is None
        )
    if surface == "registered-headless":
        return (
            transport == "headless"
            and fallback in {
                "same-harness-headless", "cross-harness-headless",
            }
        )
    if surface in {"codex-native-subagent", "claude-subagent"}:
        return transport == "headless" and fallback == "native-subagent"
    return surface == "inline" and fallback == "inline"


def _load_uncached(abspath):
    try:
        with open(abspath, encoding="utf-8") as f:
            record = json.load(f)
    except OSError:
        return _UNREAD
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(record, dict):
        return None
    schema_version = record.get("schema_version", 1)
    if schema_version not in {1, 2}:
        return None
    digest = record.get("route_hash")
    if not isinstance(digest, str):
        return None
    try:
        if digest != route_hash(record):
            return None
    except Exception:
        return None
    expected_id = ("rt-" + digest.split(":", 1)[1][:16]) if digest.startswith("sha256:") else None
    if record.get("route_id") != expected_id:
        return None
    nodes = record.get("nodes")
    if not isinstance(nodes, list):
        return None
    for n in nodes:
        if not isinstance(n, dict) or not isinstance(n.get("id"), str):
            return None
    if schema_version == 2:
        if record.get("dispatch_contract_version") != 3:
            return None
        if record.get("owner_dispatch_depth") not in {0, 1}:
            return None
        if record.get("max_dispatch_depth") not in {0, 1, 2}:
            return None
        if any(key in record for key in ("depth", "owner_depth", "max_depth")):
            return None
        observed_dispatch_depths = [record["owner_dispatch_depth"]]
        for node in nodes:
            if node.get("kind") == "resource-runner":
                if any(
                    key in node
                    for key in (
                        "depth", "owner_depth", "max_depth", "dispatch_depth",
                        "transport", "fallback_hops",
                    )
                ):
                    return None
                if node.get("resource_transport") != "detached-process":
                    return None
                continue
            if (
                any(key in node for key in ("depth", "owner_depth", "max_depth"))
                or node.get("dispatch_depth") not in {0, 1, 2}
            ):
                return None
            observed_dispatch_depths.append(node["dispatch_depth"])
            if "dispatch_fallback" in node:
                return None
            for hop in node.get("fallback_hops", []):
                if not isinstance(hop, dict) or hop.get("fallback_hop") not in {
                    "same-harness-headless", "cross-harness-headless",
                    "native-subagent", "inline",
                }:
                    return None
        if record["max_dispatch_depth"] != max(observed_dispatch_depths):
            return None
    result = dict(record)
    result["_fleet_schema_status"] = (
        "current" if schema_version == 2 else "legacy-read-only"
    )
    return result


def _share_text(record):
    """Hold the strings that thousands of kept route records repeat only once."""
    if record is None:
        return None
    utilities = str(Path(__file__).resolve().parents[2] / "utilities")
    if utilities not in sys.path:
        sys.path.insert(0, utilities)
    try:
        from runtime_observation import share_text
    except ImportError:
        return record
    return share_text(record)


def load(path, expect_hash=None, expect_id=None):
    """record dict | None. Never raises — any failure (missing file, bad json, hash mismatch,
    future schema, malformed nodes[], pipe/record mismatch) is a quiet None → caller falls back
    to the existing pipe heuristic (F-28 v8 contract, unchanged)."""
    if not path or not isinstance(path, (str, bytes, os.PathLike)):
        return None   # I2: a non-path-like value (int/dict/list/...) is a caller bug, not a
                       # crash — a pipe field is always text, so this can only happen via a
                       # malformed caller, and "never raises" wins over surfacing that loudly.
    try:
        abspath = os.path.abspath(path)
        st = os.stat(abspath)
        key = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    except (OSError, TypeError, ValueError):
        return None
    cached = _CACHE.get(abspath)
    if cached is not None and cached[0] == key:
        record = cached[1]
    else:
        record = _load_uncached(abspath)
        if record is _UNREAD:
            return None
        record = _share_text(record)
        _CACHE[abspath] = (key, record)
    if record is None:
        return None
    if expect_hash is not None and record.get("route_hash") != expect_hash:
        return None
    if expect_id is not None and record.get("route_id") != expect_id:
        return None
    return record


# --- completion gate markers (prd.md:308, v10 minor #2 — read-only) ---
def _completion_home():
    """Agent home holding `.dispatch/completion/`. Delegates to the one canonical
    resolver (`utilities/dispatch_contract.resolve_agent_home`) instead of a local
    reimplementation: the prior four-line chain returned `~/agent_setting` whenever
    it existed and had no `core/CORE.md` check, so this reader landed on an empty
    directory in real deployments while the writer (`capability-route.py
    completion_dir()`, :1058-1059) used the validated resolver. `route.py` stays
    zero-third-party-dependency; this only imports the sibling stdlib-only module,
    located by walking up from this file's own resolved location so it works both
    from the canonical tree and the rsynced `adapters/claude/tools/fleet/` mirror.
    An explicit `AGENT_HOME`/`CLAUDE_HOME` env override is honored unconditionally
    (test fixtures and callers may point it at a bare directory); only the
    unset-env fallback chain goes through the validated resolver."""
    h = os.environ.get("AGENT_HOME") or os.environ.get("CLAUDE_HOME")
    if h:
        return h
    here = Path(__file__).resolve()
    for candidate in here.parents:
        utilities_dir = candidate / "utilities"
        if (utilities_dir / "dispatch_contract.py").is_file():
            if str(utilities_dir) not in sys.path:
                sys.path.insert(0, str(utilities_dir))
            from dispatch_contract import resolve_agent_home

            return str(resolve_agent_home())
    return os.path.expanduser("~/.claude")


def _dispatch_state_roots(home=None, jobs=None):
    """Read-order candidates for dispatch state: canonical state root
    (dirname of the resolved registry, honoring an inherited
    AGENT_DISPATCH_JOBS) first, then the legacy agent-home-relative tree
    (I-2 read-fallback). Falls back to the single legacy candidate if the
    canonical resolver cannot be located or fails for any reason -- this
    reader must stay tolerant, never raise."""

    agent_home = home or _completion_home()
    legacy = os.path.join(agent_home, ".dispatch")
    here = Path(__file__).resolve()
    for candidate in here.parents:
        utilities_dir = candidate / "utilities"
        if (utilities_dir / "dispatch_contract.py").is_file():
            if str(utilities_dir) not in sys.path:
                sys.path.insert(0, str(utilities_dir))
            try:
                from dispatch_contract import dispatch_state_roots, resolve_dangling_registry

                return [
                    str(root)
                    for root in dispatch_state_roots(Path(agent_home), jobs=jobs)
                ]
            except Exception:
                return [legacy]
    return [legacy]


def _load_marker_uncached(abspath):
    try:
        with open(abspath, encoding="utf-8") as f:
            marker = json.load(f)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(marker, dict):
        return None
    if (
        marker.get("schema_version") != 2
        or not isinstance(marker.get("route_id"), str)
        or not isinstance(marker.get("route_hash"), str)
        or not isinstance(marker.get("sequence"), int)
        or marker.get("sequence") < 1
    ):
        return None
    return marker


def _load_marker(abspath):
    """marker dict | None. Never raises — mtime+size cached exactly like load()'s record cache."""
    try:
        st = os.stat(abspath)
        key = (st.st_mtime, st.st_size)
    except (OSError, TypeError, ValueError):
        return None
    cached = _MARKER_CACHE.get(abspath)
    if cached is not None and (cached[0], cached[1]) == key:
        return cached[2]
    marker = _load_marker_uncached(abspath)
    _MARKER_CACHE[abspath] = (key[0], key[1], marker)
    return marker


def _latest_marker_path(directory, node_id):
    """The one authoritative marker file for a node, or None.

    `capability-route.py:241 write_completion_marker` writes an append-only history
    (`<node_id>.<seq>.json`) and then atomically replaces the canonical `<node_id>.json` with
    the newest of them — so canonical, when present, IS the latest and no glob is needed
    (prd.md:308 "이력 파일 중 최신만 authoritative"). The history scan is the fallback for the
    torn window between those two writes (history landed, canonical replace not yet done),
    where the highest sequence is the latest."""
    canonical = os.path.join(directory, node_id + ".json")
    if os.path.isfile(canonical):
        return canonical
    best = None
    try:
        entries = os.listdir(directory)
    except OSError:
        return None
    prefix = node_id + "."
    for name in entries:
        if not name.startswith(prefix) or not name.endswith(".json"):
            continue
        middle = name[len(prefix):-len(".json")]
        if not middle.isdigit():
            continue
        seq = int(middle)
        if best is None or seq > best[0]:
            best = (seq, os.path.join(directory, name))
    return best[1] if best else None


def gate_mark(record, node_id, home=None, state_roots=None):
    """`True` if this node's completion gate is PROVEN passed, else `None` — never `False`.

    prd.md:308: "marker 존재 + record의 route_id/route_hash 일치 = 통과 / marker 부재 =
    무주장(실패·미통과로 표시 금지)". Every other failure mode (route_id mismatch, route_hash
    mismatch, garbage json, unreadable dir) collapses to that same no-claim `None` — a marker
    we cannot tie to THIS record is not counter-evidence, it is silence."""
    if not isinstance(record, dict) or not isinstance(node_id, str) or not node_id:
        return None
    route_id = record.get("route_id")
    route_hash_val = record.get("route_hash")
    if not isinstance(route_id, str) or not isinstance(route_hash_val, str):
        return None
    if os.sep in node_id or (os.altsep and os.altsep in node_id):
        return None   # a node id is an identifier, never a path — refuse to traverse
    if record.get("schema_version") != 2 or record.get("dispatch_contract_version") != 3:
        return None
    node = next(
        (candidate for candidate in record.get("nodes", []) if candidate.get("id") == node_id),
        None,
    )
    if node is None:
        return None
    marker = None
    path = None
    for state_root in state_roots or _dispatch_state_roots(home):
        directory = os.path.join(state_root, "completion", route_id)
        path = os.path.join(directory, node_id + ".json")
        marker = _load_marker(path)
        if marker is not None:
            break
    if marker is None:
        return None
    if (
        marker.get("route_id") != route_id
        or marker.get("route_hash") != route_hash_val
        or marker.get("registry_digest") != record.get("registry_digest")
        or marker.get("node_id") != node_id
        or marker.get("completion_gate") != node.get("completion_gate")
    ):
        return None
    history_path = os.path.join(directory, "%s.%d.json" % (node_id, marker["sequence"]))
    history = _load_marker(history_path)
    if history != marker:
        return None
    evidence = marker.get("evidence")
    if not isinstance(evidence, dict) or not os.path.isabs(str(evidence.get("path", ""))):
        return None
    try:
        from fleet.explorer.output import utility
        resolved = utility("artifact_journal_migration").evidence_path(record, evidence["path"])
        if utility("dispatch_contract_gates").evidence_digest(resolved) != evidence.get("sha256"):
            return None
    except (OSError, ValueError):
        return None
    if node.get("kind") == "resource-runner":
        if (
            marker.get("attempt_id") is not None
            or marker.get("dispatch_depth") is not None
            or marker.get("transport") is not None
            or marker.get("execution_surface") is not None
            or marker.get("registered_worker") is not False
            or marker.get("fallback_hop") is not None
        ):
            return None
        return True
    attempt_id = marker.get("attempt_id")
    if not isinstance(attempt_id, str) or not attempt_id:
        return None
    if marker.get("dispatch_depth") != node.get("dispatch_depth"):
        return None
    if not _valid_attempt_axes(marker, node):
        return None
    safe_attempt = "".join(
        character if character.isalnum() or character in "._-" else "_"
        for character in attempt_id
    )
    link_path = os.path.join(directory, "%s.%s.attempt.json" % (node_id, safe_attempt))
    try:
        with open(link_path, encoding="utf-8") as handle:
            link = json.load(handle)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    expected_link = {
        "schema_version": 2,
        "route_id": route_id,
        "node_id": node_id,
        "attempt_id": attempt_id,
        "dispatch_depth": marker.get("dispatch_depth"),
        "transport": marker.get("transport"),
        "execution_surface": marker.get("execution_surface"),
        "registered_worker": marker.get("registered_worker"),
        "fallback_hop": marker.get("fallback_hop"),
        "evidence_sha256": evidence.get("sha256"),
    }
    if any(link.get(key) != value for key, value in expected_link.items()):
        return None
    # The two self-referential paths may be recorded in pointer or resolved
    # spelling of the same directory (review Q-2, F-2 family); compare by
    # resolved identity, not verbatim string, so a marker gate verdict does
    # not flip depending on which spelling AGENT_HOME happens to be. This
    # module stays stdlib-only (module docstring), so the comparison is
    # inlined rather than importing dispatch_contract.agent_home_equivalent.
    for key, value in (
        ("completion_marker", path),
        ("completion_marker_history", history_path),
    ):
        recorded = link.get(key)
        if not isinstance(recorded, str):
            return None
        try:
            if Path(recorded).resolve(strict=False) != Path(value).resolve(strict=False):
                return None
        except OSError:
            return None
    return True


def _resolve_dangling_registry(jobs):
    """Lazy, tolerant lookup of ``dispatch_contract.resolve_dangling_registry``.

    Mirrors ``_dispatch_state_roots``'s own on-demand ``sys.path`` wiring --
    this module stays stdlib-only until it actually needs the shared contract
    (module docstring). Any resolution failure returns ``None`` so the caller
    falls back to the full candidate list instead of guessing at a one-root
    reduction it cannot prove.
    """

    here = Path(__file__).resolve()
    for candidate in here.parents:
        utilities_dir = candidate / "utilities"
        if (utilities_dir / "dispatch_contract.py").is_file():
            if str(utilities_dir) not in sys.path:
                sys.path.insert(0, str(utilities_dir))
            try:
                from dispatch_contract import resolve_dangling_registry

                return resolve_dangling_registry(jobs)
            except Exception:
                return None
    return None


def _row_roots_for_registry(candidates, registry_path):
    """One row-owned root for an exact/aliased registry; the full read-order
    candidate list for a genuinely dangling row still inside the
    compatibility window, or when the classifier itself is unavailable.

    ``exact`` keeps the row's own directory (``candidates[0]``, already
    derived from ``registry_path``). ``aliased`` must NOT reuse that same
    stale directory -- it substitutes the alias record's live stable target
    instead, which is the whole point of the alias.
    """

    resolution = _resolve_dangling_registry(registry_path)
    if resolution is None:
        return candidates
    if resolution.status == "exact":
        return candidates[:1]
    if resolution.status == "aliased" and resolution.jobs_path is not None:
        return [str(resolution.jobs_path.parent)]
    return candidates


def _route_state_roots(route_id, jobs, home=None, node_evidence=None):
    """Return route-owned state roots, with observer state only as a last fallback.

    A standalone Fleet process may carry a different ``AGENT_DISPATCH_JOBS`` or
    ``AGENT_HOME`` than the managed parent.  Once a live row or terminal evidence
    names the registry that owns this route, mixing observer state back into the
    lookup would make the gate verdict depend on who launched Fleet.
    """
    roots = []
    for job in jobs or ():
        if getattr(job, "route_id", None) != route_id:
            continue
        launch_home = getattr(job, "_launch_home", None) or home or _completion_home()
        registry_path = getattr(job, "_registry_path", None)
        candidates = _dispatch_state_roots(launch_home, jobs=registry_path)
        if registry_path:
            roots.extend(_row_roots_for_registry(candidates, registry_path))
        else:
            roots.extend(candidates)
    for evidence in (node_evidence or {}).values():
        if not isinstance(evidence, dict):
            continue
        registry_path = evidence.get("_registry_path")
        if registry_path:
            candidates = _dispatch_state_roots(home, jobs=registry_path)
            roots.extend(_row_roots_for_registry(candidates, registry_path))
    if not roots:
        roots.extend(_dispatch_state_roots(home))
    result = []
    for value in roots:
        path = os.path.realpath(value)
        if path not in result:
            result.append(path)
    return result


def resolve_gate_marks(records, home=None, jobs=(), node_evidence=None):
    """{route_id: {node_id: True}} — the second impure entry point (sibling of resolve_records).
    Only PASSED nodes appear; a missing key is the no-claim default, so callers never have to
    distinguish "absent" from "False" (there is no False)."""
    marks = {}
    for rid, record in (records or {}).items():
        per_node = {}
        state_roots = _route_state_roots(
            rid, jobs, home=home,
            node_evidence=(node_evidence or {}).get(rid),
        )
        for n in (record.get("nodes") or []):
            if not isinstance(n, dict):
                continue
            nid = n.get("id")
            if isinstance(nid, str) and gate_mark(
                record, nid, home=home, state_roots=state_roots
            ):
                per_node[nid] = True
        if per_node:
            marks[rid] = per_node
    return marks


# --- DAG (Step 2/3 shared source) ---
def node_order(record):
    """[[node_id, ...], ...] — Kahn levels. Same-level order = record's `nodes[]` original
    order (the compiler's order, not sorted — deterministic across ticks). A cycle or an
    unresolvable `depends_on` reference never raises: the unresolved remainder is placed as one
    final level, in original order (tolerant — a slightly-off render beats a crash, plan §3.1)."""
    nodes = (record or {}).get("nodes") or []
    ids = [n.get("id") for n in nodes if isinstance(n, dict) and isinstance(n.get("id"), str)]
    id_set = set(ids)
    deps = {}
    for n in nodes:
        nid = n.get("id")
        if nid in id_set:
            deps[nid] = [x for x in (n.get("depends_on") or []) if isinstance(x, str)]
    remaining = list(ids)
    placed = set()
    levels = []
    while remaining:
        ready = [nid for nid in remaining
                 if all((d in placed) or (d not in id_set) for d in deps.get(nid, []))]
        if not ready:
            levels.append(remaining)   # cycle/unresolved remainder — dump as-is, tolerant
            break
        levels.append(ready)
        placed.update(ready)
        remaining = [nid for nid in remaining if nid not in placed]
    return levels


# --- node state (§3.3 single source — Step 2 breadcrumb AND Step 3 card both call this) ---
def _is_reconciling_attempt(job):
    """True only for the exact F-41 completion-marker reconciliation shape.

    The dispatch classifier deliberately projects a shared-observer
    ``reconcile-needed`` verdict to job liveness ``stale`` so the open registry row remains
    visible until its owner publishes the exact completion marker. Route state must retain
    that fail-closed lifecycle without mislabeling it as an established failure. Require the
    classifier-owned nested evidence and matching attempt axes; a note, stage label, or generic
    stale row can never mint this state.
    """
    evidence = getattr(job, "state_evidence", None)
    attempt = evidence.get("attempt") if isinstance(evidence, dict) else None
    observed = attempt.get("observed_liveness") if isinstance(attempt, dict) else None
    if not isinstance(observed, dict):
        return False
    if not (
        getattr(job, "liveness", None) == "stale"
        and attempt.get("state") == "stale"
        and attempt.get("source") == "shared-observer"
        and attempt.get("rule") == "terminal-observed/reconcile-needed"
        and observed.get("state") == "reconcile-needed"
    ):
        return False
    for field in ("attempt_id", "route_id", "route_node"):
        expected = getattr(job, field, None)
        if expected is not None and attempt.get(field) != expected:
            return False
    return True


def _owner_row(job):
    """True for a dispatch-depth-1 owner attempt row (portable topology, never a guess)."""
    depth = getattr(job, "dispatch_depth", None)
    if depth is None:
        depth = getattr(job, "depth", None)
    try:
        return int(depth) == 1
    except (TypeError, ValueError):
        return False


def _recovery_reason(node_id, route_jobs, failed_job):
    """Reason string | None — is a relaunch for this node already staged? (user 2026-08-13)

    A crashed attempt makes the node's row dead, but the route is not necessarily finished:
    the registry may already carry the recovery path. Two exact registry-owned shapes count,
    and nothing else — an inferred "probably coming back" would be the same fabrication SD-F2
    forbids:

    ``awaiting-resume``  the orphan classifier (SD-64/71, stamped by the dispatch collector,
                         never re-derived here) named THIS node as the route's resume boundary.
    ``relaunch-open``    a strictly newer registry attempt for this node (or a newer owner
                         attempt on the same route) is open/working rather than dead.

    With neither present the node keeps its established ``failed`` verdict — a dead end still
    renders ✕.
    """
    for j in route_jobs:
        if (getattr(j, "note", None) == "dead-parent-orphaned"
                and getattr(j, "resume_boundary", None) == node_id):
            return "awaiting-resume"
    order = getattr(failed_job, "registry_order", None)
    if not isinstance(order, int) or isinstance(order, bool):
        return None
    for j in route_jobs:
        if j is failed_job:
            continue
        other = getattr(j, "registry_order", None)
        if not isinstance(other, int) or isinstance(other, bool) or other <= order:
            continue
        if not (getattr(j, "route_node", None) == node_id or _owner_row(j)):
            continue
        if getattr(j, "liveness", None) == "working" or getattr(j, "status", None) in (
            "open", "running",
        ):
            return "relaunch-open"
    return None


def _node_state(node_id, route_jobs, ev_by_node, now, completion_marked=False, degradation=None):
    """One node's state, per the priority table (PRD F-41): active (live job) beats a
    published completion marker (done), except an exact unresolved conflict remains
    attention rather than clean completion; explicit killed/cancelled/fail-note evidence beats
    exact reconciliation; the current exact ``reconcile-needed`` attempt becomes
    ``reconciling``; a generic dead/stale row inside a registry-proven recovery window becomes
    ``recovering``, and only a dead row with NO recovery path becomes failed; a clean registry row becomes done;
    no evidence is pending. `now` is the ONLY clock input — never read internally, so this
    stays hermetically testable (T1-14/T1-15).

    `completion_marked`: an immutable, exactly validated completion marker is authoritative
    proof that the node is done, including marker-only inline fallback legs that never had a
    jobs.log row. `active` still wins: a live re-run outranks a past marker."""
    def _best(rows):
        return max(rows, key=current_attempt_rank)

    live = [j for j in route_jobs if getattr(j, "route_node", None) == node_id]
    active = [j for j in live if j.liveness == "working"]
    stalled = [j for j in live
               if isinstance(getattr(j, "stall_observation", None), dict)
               and not _is_reconciling_attempt(j)]
    if stalled and (active or not completion_marked):
        current = _best(stalled)
        observation = {**current.stall_observation, "observed_at": now}
        reason = observation.get("reason") or "attempt-stalled"
        return {"state": "attention", "elapsed_min": current.elapsed_min,
                "model": current.model, "harness": current.harness,
                "effort": current.effort, "pid": None,
                "note": reason, "job": current,
                "stall_observation": observation}
    if active:
        j = _best(active)
        return {"state": "active", "elapsed_min": j.elapsed_min, "model": j.model,
                "harness": j.harness, "effort": j.effort, "pid": j.pid, "note": None, "job": j}
    # The collector consumes the shared policy. A marker preserves historical
    # success; it cannot erase the current attempt's outstanding inspection.
    ev = ev_by_node.get(node_id) or {}
    reason = ev.get("attention_reason")
    if "attention_reason" not in ev and live:
        current = _best(live)
        reason = getattr(current, "attention_reason", None)
        if reason:
            return {"state": "attention", "elapsed_min": current.elapsed_min,
                    "model": current.model, "harness": current.harness,
                    "effort": current.effort, "pid": current.pid,
                    "note": reason, "job": current}
    if reason:
        return {"state": "attention", "elapsed_min": _ev_elapsed(ev, now),
                "model": ev.get("model"), "harness": ev.get("harness"),
                "effort": ev.get("effort"), "pid": ev.get("pid"),
                "note": reason, "job": None}
    if completion_marked:
        # F-41b: marker authority is independent of whether the successful execution
        # surface registered a worker. Preserve any terminal attempt/event telemetry,
        # but never synthesize a live job from marker or degradation evidence.
        candidates = [j for j in live if j.liveness in ("stale", "dead")]
        if candidates:
            src = _best(candidates)
            return {"state": "done", "elapsed_min": src.elapsed_min, "model": src.model,
                    "harness": src.harness, "effort": src.effort, "pid": None,
                    "note": (ev_by_node.get(node_id) or {}).get("note"), "job": None}
        ev = ev_by_node.get(node_id) or {}
        return {"state": "done", "elapsed_min": _ev_elapsed(ev, now), "model": ev.get("model"),
                "harness": ev.get("harness"), "effort": ev.get("effort"), "pid": None,
                "note": ev.get("note"), "job": None}
    failed_live = [j for j in live if j.liveness in ("stale", "dead")]

    ev = ev_by_node.get(node_id) or {}
    note = ev.get("note")
    fail_note = bool(note) and (str(note).startswith("fleet-kill") or str(note).startswith("dead-"))
    ev_status = ev.get("status")
    explicit_failure = (
        ev_status in ("killed", "cancelled")
        or (ev_status == "done" and fail_note)
    )
    if explicit_failure:
        if failed_live:
            j = _best(failed_live)
            return {"state": "failed", "elapsed_min": j.elapsed_min, "model": j.model,
                    "harness": j.harness, "effort": j.effort, "pid": j.pid,
                    "note": note, "job": j}
        return {"state": "failed", "elapsed_min": _ev_elapsed(ev, now), "model": ev.get("model"),
                "harness": ev.get("harness"), "effort": ev.get("effort"), "pid": ev.get("pid"),
                "note": note, "job": None}
    if failed_live:
        # Choose the same canonical/newest attempt used for telemetry. An older failed retry
        # must not turn a newer exact reconciliation attempt back into a red failure, while a
        # newer generic stale/dead attempt still wins and remains failed.
        j = _best(failed_live)
        if _is_reconciling_attempt(j):
            return {"state": "reconciling", "elapsed_min": j.elapsed_min, "model": j.model,
                    "harness": j.harness, "effort": j.effort, "pid": j.pid,
                    "note": getattr(j, "note", None) or note or "reconcile-needed", "job": j}
        # user 2026-08-13 (mem-pipeline-revival r3 crash): a dead row inside a registry-proven
        # recovery window is not an established pipeline failure. Explicit killed/cancelled
        # evidence above still wins — this only reclassifies the GENERIC dead/stale verdict.
        recovery = _recovery_reason(node_id, route_jobs, j)
        if recovery:
            return {"state": "recovering", "elapsed_min": j.elapsed_min, "model": j.model,
                    "harness": j.harness, "effort": j.effort, "pid": j.pid,
                    "note": recovery, "job": j}
        return {"state": "failed", "elapsed_min": j.elapsed_min, "model": j.model,
                "harness": j.harness, "effort": j.effort, "pid": j.pid,
                "note": note, "job": j}
    if ev_status == "done":
        return {"state": "done", "elapsed_min": _ev_elapsed(ev, now), "model": ev.get("model"),
                "harness": ev.get("harness"), "effort": ev.get("effort"), "pid": ev.get("pid"),
                "note": note, "job": None}
    if isinstance(degradation, dict) and degradation.get("route_node") == node_id:
        return {"state": "degraded", "elapsed_min": _ev_elapsed(degradation, now),
                "model": None, "harness": None, "effort": None, "pid": None,
                "note": degradation.get("reason"), "job": None}
    return {"state": "pending", "elapsed_min": None, "model": None, "harness": None,
            "effort": None, "pid": None, "note": None, "job": None}


def _ev_elapsed(ev, now):
    ts = ev.get("ts")
    if ts is None:
        return ev.get("elapsed_min")
    try:
        return max(0, int((now - ts) / 60))
    except Exception:
        return ev.get("elapsed_min")


def route_liveness(nodes, route_jobs, route_id=None):
    """``"unknown"`` when a route still looks in flight but nothing of it runs, else None.

    In flight means a node is ``active``, ``reconciling`` or ``recovering``. The verdict
    needs every such node to be ``reconciling`` -- the shared observer proved its
    attempt's process gone from this PID namespace while the registry row stayed open --
    and every route job settled: done, dead, or that exact reconcile shape. A live, idle,
    blocked, unobservable or merely quiet (heuristic ``stale``) job keeps the existing
    per-node/owner reading (None). This is the data verdict the operator view shows as
    "응답 없음" instead of working; it never closes the route."""
    own = [job for job in route_jobs
           if route_id is None or getattr(job, "route_id", route_id) in (route_id, None)]
    if any(getattr(job, "liveness", None) not in ("done", "dead")
           and not _is_reconciling_attempt(job) for job in own):
        return None
    in_flight = [node for node in nodes
                 if node.get("state") in ("active", "reconciling", "recovering")]
    if in_flight and all(node.get("state") == "reconciling" for node in in_flight):
        return "unknown"
    return None


def _heuristic_view(route_id, route_jobs):
    """Represent explicit-invalid evidence without fabricating a fixed pipeline."""
    return {"route_id": route_id, "route_hash": None, "source": "unknown",
            "capability": None, "capability_mode": None, "execution_topology": None,
            "unit_catalog_digest": None, "composed": False,
            "effective_intensity": None, "progress": None, "ambiguity": "route-record-mismatch",
            "nodes": [], "key": route_id}


def _record_view(record, route_id, route_jobs, ev_by_node, now, gate_marks_for_route=None,
                 degradations_for_route=None, round_scope=None):
    levels = node_order(record)
    node_by_id = {n["id"]: n for n in (record.get("nodes") or [])
                  if isinstance(n, dict) and isinstance(n.get("id"), str)}
    marks = gate_marks_for_route or {}
    nodes = []
    done = 0
    history = round_history(record, round_scope) if round_scope is not None else None
    for level_i, level in enumerate(levels):
        for nid in level:
            rn = node_by_id.get(nid, {})
            degradation_candidates = [item for item in (degradations_for_route or ())
                                      if isinstance(item, dict)
                                      and item.get("kind") == "degradation"
                                      and item.get("dispatch_depth") != 1
                                      and item.get("route_node") == nid
                                      and item.get("route_hash") == record.get("route_hash")]
            degradation = (max(degradation_candidates, key=lambda item: item.get("ts", 0))
                           if degradation_candidates else None)
            st = _node_state(nid, route_jobs, ev_by_node, now,
                             completion_marked=bool(marks.get(nid)), degradation=degradation)
            unit = rn.get("unit") if isinstance(rn.get("unit"), str) else None
            raw_unit_choices = rn.get("unit_choices")
            unit_choices = (
                list(raw_unit_choices)
                if isinstance(raw_unit_choices, list)
                and all(isinstance(choice, str) for choice in raw_unit_choices)
                else []
            )
            if st["state"] == "done":
                done += 1
            parallel_group = rn.get("parallel_group") or rn.get("replica_group")
            replica_group = rn.get("replica_group")
            round_values = ((history or {}).get("nodes") or {}).get(nid, {})
            route_attempt_round = (_verified_attempt_round(nid, ev_by_node.get(nid))
                                   if history is None else round_values.get("route_attempt_round"))
            nodes.append({
                "id": nid, "depends_on": list(rn.get("depends_on") or []), "level": level_i,
                "unit": unit, "unit_choices": unit_choices,
                "parallel_group": parallel_group if isinstance(parallel_group, str) else None,
                "replica_group": replica_group if isinstance(replica_group, str) else None,
                "model_profile": rn.get("model_profile") if isinstance(rn.get("model_profile"), str) else None,
                "perspective": rn.get("perspective") if isinstance(rn.get("perspective"), str) else None,
                "write_scope": rn.get("write_scope"),
                "state": st["state"], "gate": rn.get("completion_gate"),
                # True | None — a DIMENSION SEPARATE from `state` (prd.md:308). `state` says what
                # the runner is doing; `gate_passed` says whether the completion gate is proven
                # passed. They are not derivable from each other: a `done` node with no marker
                # stays no-claim, and a marker outlives the job row that produced it.
                "gate_passed": marks.get(nid) or None,
                "note": st["note"],
                "elapsed_min": st["elapsed_min"], "model": st["model"], "harness": st["harness"],
                "effort": st["effort"], "pid": st["pid"], "job": st["job"],
                "degradation": degradation if st["state"] == "degraded" else None,
                "attempt_round": (_verified_attempt_round(nid, ev_by_node.get(nid))
                                   if history is None else round_values.get("attempt_round")),
                "route_attempt_round": route_attempt_round,
                "prior_attempt_rounds": (None if history is None
                                          else round_values.get("prior_attempt_rounds")),
                "revision_of": (None if history is None
                                 else round_values.get("revision_of")),
            })
    result = {"route_id": route_id, "route_hash": record.get("route_hash"), "source": "record",
            "capability": record.get("capability"), "capability_mode": record.get("capability_mode"),
            "cwd": record.get("cwd"), "slug": record.get("slug"),
            "execution_topology": record.get("execution_topology"),
            "unit_catalog_digest": record.get("unit_catalog_digest"),
            "composed": bool(record.get("composed")),
            "effective_intensity": record.get("effective_intensity"),
            "progress": {"done": done, "total": len(nodes)}, "nodes": nodes, "key": route_id,
            "liveness": route_liveness(nodes, route_jobs, route_id)}
    if history is not None and history.get("lineage", {}).get("status") != "none":
        result["lineage"] = history["lineage"]
    return result


def build_views(jobs, node_evidence, records, now, gate_marks=None, degradations=None):
    """PURE — jobs/node_evidence/records/now/gate_marks are the entire input; no file I/O, no
    clock read. `gate_marks` (resolve_gate_marks()'s output) is optional and defaults to "no
    marks resolved" = every node no-claim, which is exactly the honest answer for a caller that
    never looked.
    One view per distinct route_id referenced by `jobs` (via job.route_id); a job without a
    route_id contributes nothing (prd.md:302 — record-less jobs keep the existing breadcrumb,
    they never enter the route summary)."""
    node_evidence = node_evidence or {}
    records = records or {}
    gate_marks = gate_marks or {}
    by_route = {}
    order = []
    for j in jobs:
        # A dispatch-depth-1 owner attempt binds its route through `owner_route_id` instead of a
        # stage job's `route_id` tuple. It still carries no `route_node`, so it can never become a
        # node's own live/failed row — but the recovery-window judge needs to SEE it (a relaunch
        # after a crash is registered as a new owner attempt on the same route).
        rid = getattr(j, "route_id", None) or getattr(j, "owner_route_id", None)
        if not rid:
            continue
        if rid not in by_route:
            by_route[rid] = []
            order.append(rid)
        by_route[rid].append(j)
    # A route with no LIVE job (every node done/failed, or a hermetic test exercising
    # evidence/records directly — T1-15/pending-only cases) still gets a view as long as a
    # record or terminal evidence names it — a route does not stop existing just because
    # nothing about it is currently running.
    for rid in list(records) + list(node_evidence):
        if rid not in by_route:
            by_route[rid] = []
            order.append(rid)
    views = []
    scope = RoundScope(records, node_evidence, tuple(jobs))
    for rid in order:
        route_jobs = by_route[rid]
        record = (records or {}).get(rid)
        if record is None:
            views.append(_heuristic_view(rid, route_jobs))
        else:
            views.append(_record_view(record, rid, route_jobs, node_evidence.get(rid) or {}, now,
                                      gate_marks.get(rid), (degradations or {}).get(rid), scope))
    return views


def resolve_records(jobs, node_evidence=None):
    """The one impure entry point: calls load() once per distinct (route_file, route_id,
    route_hash) tuple seen across `jobs` ∪ `node_evidence` (code-test verification.md §10 — a
    route whose every carrying job has already finished has NO live job left to carry
    route_file; `node_evidence` — `_scan_route_nodes`'s terminal-row pass — is the only
    remaining place that path survives). Best-effort — a job with route_id but no route_file
    (proc jobs never export AGENT_ROUTE_HASH — §3.2.2) still gets a load() attempt with
    expect_hash=None; a failed load simply omits that route_id from the result (build_views
    then produces a heuristic view instead of raising)."""
    records = {}
    seen = set()
    for j in jobs:
        rid = getattr(j, "route_id", None)
        rf = getattr(j, "route_file", None)
        if not rid or not rf or rid in records:
            continue
        rh = getattr(j, "route_hash", None)
        cache_key = (rf, rid, rh)
        if cache_key in seen:
            continue
        seen.add(cache_key)
        rec = load(rf, expect_hash=rh, expect_id=rid)
        if rec is not None:
            records[rid] = rec
    # ★ code-test verification.md §10 fix — jobs alone under-covers a route whose surviving
    # trace is entirely terminal (registry) evidence: every node's row is `done`/`killed`/
    # `cancelled`, so `_scan_jobs_log` dropped all of them before this function ever sees a
    # job for that route_id (the same "terminal rows vanish before classification" gap
    # `_scan_route_nodes` exists to patch for NODE STATE — this patches it for RECORD LOOKUP).
    # Any one node's evidence carrying `route_file` is enough; they all point at the same file.
    for rid, nodes in (node_evidence or {}).items():
        if rid in records:
            continue
        for node_ev in (nodes or {}).values():
            rf = (node_ev or {}).get("route_file")
            if not rf:
                continue
            rh = (node_ev or {}).get("route_hash")
            cache_key = (rf, rid, rh)
            if cache_key in seen:
                continue
            seen.add(cache_key)
            rec = load(rf, expect_hash=rh, expect_id=rid)
            if rec is not None:
                records[rid] = rec
                break
    return records


def collect_views(jobs, node_evidence=None, now=None, degradations=None):
    """Convenience wrapper used by fleet.py/render.py: resolve_records() (impure) + build_views
    (pure). `now` defaults to time.time() here — the ONLY place in this module that reads the
    clock — so build_views itself never needs to."""
    now = time.time() if now is None else now
    node_evidence = node_evidence or {}
    records = resolve_records(jobs, node_evidence)
    views = build_views(
        jobs,
        node_evidence,
        records,
        now,
        resolve_gate_marks(records, jobs=jobs, node_evidence=node_evidence),
        degradations,
    )
    return [with_review_dialogue(with_frame_corrections(view, records.get(view["route_id"]) or {}),
                                 records.get(view["route_id"]) or {}, now) for view in views]


def with_review_dialogue(view, record, now, scope=None):
    """Read an advisory report for a realized implementation-review stage."""
    if record.get("capability") != "autopilot-code":
        return view
    started = {node["id"] for node in view.get("nodes", ()) if node["state"] not in {"pending", "todo"}}
    members = [node.get("parallel_anchor") or node["id"] for node in record.get("nodes", ())
               if node.get("kind") == "review-worker" and node.get("completion_gate") == "code-impl-review"
               and node["id"] in started]
    if not members:
        return view
    try:
        utilities = str(Path(__file__).resolve().parents[2] / "utilities")
        if utilities not in sys.path:
            sys.path.insert(0, utilities)
        from review_dialogue import read_display
        sealed = {key: value for key, value in record.items() if key != "_fleet_schema_status"}
        def read():
            return read_display(sealed, members, now)
        reports = (scope.memoized("review-dialogue", (record["route_hash"], tuple(members)), read)
                   if scope is not None else read())
    except Exception:  # An unreadable optional report does not change the route view.
        return view
    for node in view.get("nodes", ()):
        if node["id"] in reports:
            node["review_dialogue"] = reports[node["id"]]
    return view


def with_frame_corrections(view, record):
    """Collection-time read only; use the existing stage note/detail, with no new screen."""
    if record.get("capability") != "route-frame":
        return view
    try:
        utilities = str(Path(__file__).resolve().parents[2] / "utilities")
        if utilities not in sys.path:
            sys.path.insert(0, utilities)
        import work_intent
        coverage = work_intent.frame_correction_view(record)
        items = coverage["requests"]
        if items:
            from fleet.explorer.view_model import _safe_text
            text = _safe_text(" · ".join(item["text"] for item in items)[:300], limit=300)
            for node in view.get("nodes", []):
                if node.get("id") == "frame":
                    node["says"] = work_intent.ui_translator()("route.frame.corrections", count=coverage["total"], text=text)
                    if coverage["truncated"]:
                        node["says"] += (f" · truncated: {len(items)}/{coverage['total']} recent entries shown; "
                                         f"full history: {coverage['reference']}")
    except (ImportError, OSError, ValueError, TypeError):
        pass
    return view


def summary(views):
    """--json `route` key shape (prd.md:302 — "요약: capability/topology/nodes 진행/route_id").
    Drops internal fields (`job` object refs, `key`) that never belong in a JSON snapshot.
    A view with no route_id is never emitted (§3.4 — no empty-key ghost entries)."""
    out = []
    for v in views:
        if not v.get("route_id"):
            continue
        nodes = [{"id": n["id"], "depends_on": n.get("depends_on") or [], "level": n.get("level"),
                  "unit": n.get("unit"), "unit_choices": n.get("unit_choices") or [],
                  "write_scope": n.get("write_scope"),
                  "state": n.get("state"), "gate": n.get("gate"),
                  "gate_passed": n.get("gate_passed"), "note": n.get("note"),
                  "elapsed_min": n.get("elapsed_min"), "model": n.get("model"),
                  "harness": n.get("harness"), "effort": n.get("effort")}
                 for n in v.get("nodes") or []]
        for node, source in zip(nodes, v.get("nodes") or []):
            if source.get("says"):
                node["says"] = source["says"]
            if source.get("degradation") is not None:
                node["degradation"] = source.get("degradation")
            if source.get("attempt_round") is not None:
                node["attempt_round"] = source.get("attempt_round")
            for key in ("route_attempt_round", "prior_attempt_rounds", "revision_of", "review_dialogue"):
                if source.get(key) is not None:
                    node[key] = source.get(key)
        lineage = v.get("lineage")
        out.append({"route_id": v.get("route_id"), "route_hash": v.get("route_hash"),
                    "source": v.get("source"), "capability": v.get("capability"),
                    "capability_mode": v.get("capability_mode"),
                    "execution_topology": v.get("execution_topology"),
                    "unit_catalog_digest": v.get("unit_catalog_digest"),
                    "composed": bool(v.get("composed")),
                    "effective_intensity": v.get("effective_intensity"),
                    "progress": v.get("progress"), "ambiguity": v.get("ambiguity"),
                    "nodes": nodes, **({"lineage": lineage} if lineage is not None else {})})
    return out
