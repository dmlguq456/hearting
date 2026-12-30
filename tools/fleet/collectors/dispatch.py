"""Dispatch section — per-project headless jobs, uncapped (PRD §4B, §6).

Two sources, merged:
  (a) process scan: Claude autopilot-*/loops jobs — the statusline job-scan logic ported
      verbatim EXCEPT the top-3 cap and the per-session related() cwd filter are removed
      (this is a global monitor, not a per-session statusline).
  (b) dispatch registries: the current neutral <agent-home> registry plus legacy
      ~/.claude/.dispatch/jobs.log when different. status ∈ {open, running} accepted;
      rows that are malformed (field count ≠ 6) are skipped and counted, never crash
      the reader.

codex/opencode headless dispatch appears ONLY via jobs.log (their argv has no /autopilot-,
01_tap §4d), so jobs.log rows not already covered by a live process are surfaced here.

live_stage() derives the real pipeline stage from plans/*_<slug>/ artifacts (ported from
statusline.sh:131-171) so the label reflects live progress, not the static argv.
"""
import bisect
import contextlib
from contextvars import ContextVar
import functools
from collections import OrderedDict
import json
import glob
import hashlib
import math
import os
import re
import shlex
import sqlite3
import stat
import sys
import threading
import time
from types import MappingProxyType
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path

_ROOT = next(
    parent
    for parent in Path(__file__).resolve().parents
    if (parent / "core" / "CORE.md").is_file()
    and (parent / "utilities" / "dispatch_contract.py").is_file()
)
sys.path.insert(0, str(_ROOT / "utilities"))
from dispatch_contract import (  # noqa: E402
    dispatch_state_root,
    dispatch_state_roots,
    observed_attempt_liveness,
    observed_supervised_owner_liveness,
    resolve_parent_extinction,
    resolve_agent_home,
    process_table_scan_scope,
    residue_live_pids,
    tagged_residue_receipt,
)
from claude_project_dir import resolve_session_transcript
try:
    from worker_home_retention import note_view as _note_worker_home_view
except Exception:  # a monitor must never fail to import over a bookkeeping helper
    _note_worker_home_view = None
from dispatch_completion_join import read_supervisor_phase_state, read_join_observation  # noqa: E402
from dispatch_subsession_advance import row_is_registered_only  # noqa: E402
from dispatch_attempt_policy import decide_attempt, terminal_conflict_pending  # noqa: E402
import dispatch_registry_cache as _dispatch_registry_cache  # noqa: E402
from runtime_observation import ProjectionCache, retained_size, observe_once, share_text  # noqa: E402
from codex_dispatch_terminal import terminal_envelope_observed  # noqa: E402
from claude_project_dir import encode_project_dir  # noqa: E402
from attempt_view import owned_attempt_log_path as _shared_owned_attempt_log_path  # noqa: E402
from session_identity import session_label as _session_label  # noqa: E402

try:  # W7D read-side layout resolver; absent on a pre-cutover checkout.
    import artifact_reader  # noqa: E402
except Exception:  # a monitor must never fail to import over a read helper
    artifact_reader = None

from .. import gitinfo
from .. import model
from ..model import (DONE_AFTERGLOW_MIN, ContextEvidence, DispatchJob,
                     etime_to_min, project_of)
from ..token_budget import (context_policy_snapshot, context_policy_used_pct,
                            opencode_context_tokens, opencode_context_used_pct,
                            parse_codex_token_count, telemetry_from_explicit)
from . import procscan, project_status
from . import parse_cache
from . import shell_jobs

_AUTOPILOT = re.compile(r"/autopilot-([a-z-]+)")
_LOOPS = re.compile(r"loops/(oncall|note|study|drill|runtime-watch)")
_LOOP_KEYS = ("oncall", "note", "study", "drill", "runtime-watch")
_DRILL_LOG_PATH = re.compile(r"(/[^\s'\";]*drill[^\s'\";]*\.log)")
_DRILL_CASE_LINE = re.compile(r"^▶\s+(.+?)\s+\(work=", re.MULTILINE)
_REGISTRY_METADATA_WHITESPACE_RE = re.compile(r"\s")
_REGISTRY_METADATA_MISSING_EQUALS_RE = re.compile(r"(?:^|,)[^=,]*(?:,|$)")
_REGISTRY_METADATA_INTERNAL_NAME_RE = re.compile(r"(?:^|,)_name=")
_REGISTRY_METADATA_WHITESPACE_RUN_RE = re.compile(r"\s+")
_ASCII_WHITESPACE = " \t\n\v\f\r\x1c\x1d\x1e\x1f"   # the ASCII characters ``\s`` matches
_MODE = re.compile(r"(?:^|\s)--mode(?:=|\s+)([a-z][a-z0-9-]*(?:/[a-z][a-z0-9-]*)?)")
_CAPABILITY_MODE = re.compile(r"(?:^|\s)--capability-mode(?:=|\s+)([a-z][a-z0-9-]*)")
_WORKER_MODE = re.compile(r"(?:^|\s)--worker-mode(?:=|\s+)([a-z][a-z0-9-]*/[a-z][a-z0-9-]*)")
_QA = re.compile(r"--qa ([a-z]+)")
# Valid qa levels — guards argv layer-1 (effective_qa) against contaminated matches:
# `\w+` is Unicode so `--qa (\w+)` would capture Korean/label text that merely mentions
# ``--qa`` inside a task description. Narrowing to [a-z]+ and
# filtering to real levels keeps the argv layer trustworthy, so the R3 layered resolver
# only falls through to jobs.log/plan/default when argv genuinely has no --qa.
_QA_LEVELS = ("quick", "light", "standard", "thorough", "adversarial")
_PIPE = re.compile(r"\s*([A-Za-z][\w-]*)(?::(\w+))?")
_SHELLS = ("zsh", "bash", "sh", "dash")
_PIPE_TOK = re.compile(r"[,\s]+")
_DRILL_SLUG_RE = re.compile(r"^drill-[a-z]+-(.+)-\d{14}-\d+$")   # registry slug → case
_DRILL_CWD_COMP_RE = re.compile(r"^drill-(.+)-[^-]+$")           # /tmp/drill-<case>-<rand> component to case
_MANAGED_SIDECAR_RE = re.compile(
    r"^(.*/\.harness/managed-sessions/[^/]+)/managed-sidecars/[^/]+$"
)
_TERMINAL_REGISTRY_STATUSES = frozenset(("done", "killed", "cancelled"))
_PID_HOST_NAMESPACE_PROOF = "nspid-procfs-root-v1"
_DEGRADATION_CACHE = {}
_DEGRADATION_CACHE_LIMIT = 128
_DEGRADATION_REQUIRED = {"schema_version", "kind", "ts", "route_id", "route_node",
                         "route_hash", "dispatch_depth", "fallback_hop",
                         "execution_surface", "writer"}


# A display producer may request only exact session route families. The shared
# RegistryView still owns the source generation; all job/evidence interpreters
# below receive the same selected rows, without another full metadata copy.
_ROUTE_DISPLAY_ROWS = ContextVar("fleet_route_display_rows", default=None)


@contextlib.contextmanager
def route_display_read_scope(sessions):
    from .. import route_chain
    aliases, route_ids, holders = set(), set(), set()
    for session in sessions:
        aliases.update(value for value in (session.session_id,
                       *(getattr(session, "session_aliases", None) or ())) if value)
        holders.update((session.harness, sid) for sid in
                       (session.session_id, *(getattr(session, "session_aliases", None) or ())) if sid)
        for line in route_chain.session_lines(session):
            if line.get("route_id"):
                route_ids.add(line["route_id"])
    token = _ROUTE_DISPLAY_ROWS.set({"aliases": aliases, "routes": route_ids, "rows": {}, "sources": {}, "holders": holders})
    try:
        yield
    finally:
        _ROUTE_DISPLAY_ROWS.reset(token)


def _prime_route_display_rows(paths, scope):
    # Discover parent-owned route families across every registry before looking
    # up their workers. A canonical child and legacy owner may be in different
    # files; path precedence must not make the child disappear.
    for path in paths:
        key = os.path.abspath(path)
        if key in scope["sources"]:
            continue
        try:
            view = _dispatch_registry_cache.current_registry_view(Path(path))
        except FileNotFoundError:
            scope["sources"][key] = (None, {})
            continue
        chosen = {}
        for sid in scope["aliases"]:
            for record in view.completion_parent_records(sid):
                chosen[record.order] = record
        for record in view.records if scope["aliases"] else ():
            if any(k in ("caller_sid", "parent_session_id") and v in scope["aliases"]
                   for k, v in record._completion_pairs):
                chosen[record.order] = record
        # A steward can hand a route to another exact native session without
        # rewriting its immutable parent row. Select through the same holder
        # interpreter Fleet's parent-edge join uses, never through pane/cwd.
        if scope["holders"]:
            from . import _parent_read_context
            from dispatch_seat_handover import job_holders
            context = _parent_read_context()
            owners = {}
            for attempt_key, record in view.answer_wait_owner_keyed():
                owners[attempt_key] = record
            asked = [record for record in owners.values() if record.order not in chosen]
            for record, answer in zip(asked, job_holders(asked, path, read_context=context)):
                if (answer.harness, answer.session_id) in scope["holders"]:
                    chosen[record.order] = record
        for record in chosen.values():
            scope["routes"].update(_route_display_row(key, record)[1])
        scope["sources"][key] = (view, chosen)


def _route_display_rows(path, scope):
    key = os.path.abspath(path)
    if key not in scope["rows"]:
        _prime_route_display_rows([path], scope)
        view, candidates = scope["sources"][key]
        chosen = dict(candidates)
        if view is not None:
            if scope["routes"]:
                for record in view.route_alias_candidates(*scope["routes"]):
                    chosen[record.order] = record
            # Retain exact parent history for the existing extinction classifier.
            parents = {_route_display_row(key, record)[2] for record in chosen.values()} - {None, ""}
            for parent in parents:
                for record in view.completion_attempt_records(parent):
                    chosen[record.order] = record
        kept = {order: _route_display_row(key, record) for order, record in sorted(chosen.items())}
        rows = tuple(held[3] for held in kept.values())
        with _PARSED_REGISTRY_CACHE_LOCK:
            sources, _old, last = _ROUTE_DISPLAY_KEPT.pop(key, (None, None, None))
            if (sources == _registry_parse_sources() and len(last) == len(rows)
                    and all(old is new for old, new in zip(last, rows))):
                rows = last  # the same rows are the same object, which is how their readers know it
            _ROUTE_DISPLAY_KEPT[key] = (_registry_parse_sources(), kept, rows)
            while len(_ROUTE_DISPLAY_KEPT) > _PARSED_REGISTRY_ROWS_LIMIT:
                _ROUTE_DISPLAY_KEPT.pop(next(iter(_ROUTE_DISPLAY_KEPT)))
        scope["rows"][key] = rows
    return scope["rows"][key]


# {registry path: (parsers, {order: row}, rows)}: what the last display pass selected there. A row
# is a function of its text and its place, so only a row that is new or changed is parsed.
_ROUTE_DISPLAY_KEPT = {}


def _route_display_row(key, record):
    """``(fields, route ids, parent attempt, parsed row)`` of one selected registry record."""
    sources, kept, _rows = _ROUTE_DISPLAY_KEPT.get(key, (None, {}, ()))
    held = kept.get(record.order)
    if held is not None and held[0] == record.fields and sources == _registry_parse_sources():
        return held
    meta = record.completion_metadata()
    routes = tuple(meta[name] for name in ("route_id", "owner_route_id") if meta.get(name))
    parent = meta.get("parent_attempt_id")
    metadata = _registry_record_metadata(record)
    if isinstance(metadata, RegistryMetadata):
        metadata = RegistryMetadata(share_text(metadata._values), metadata._raw_overrides)
    return record.fields, routes, parent, (record.order, record.fields, metadata)


def _pinned_registry_lines(path):
    """Text lines of the registry generation pinned for this Fleet pass.

    None outside a pass or when the pinned read failed, so each reader keeps
    its own missing/unreadable handling.
    """
    if not _dispatch_registry_cache.registry_scope_active():
        return None
    try:
        return _dispatch_registry_cache.registry_text_lines(Path(path))
    except OSError:
        return None


_COLLECTION_INPUTS = ContextVar("fleet_collection_inputs", default=None)
_LEDGER_PARSE_CACHE = None


def ledger_parse_cache():
    """The one parse cache of seat ledgers this process's passes share."""
    import session_tidy
    global _LEDGER_PARSE_CACHE
    if _LEDGER_PARSE_CACHE is None:
        _LEDGER_PARSE_CACHE = session_tidy.LedgerParseCache()
    return _LEDGER_PARSE_CACHE


@contextlib.contextmanager
def collection_read_scope():
    """Bound ledger and Codex identity reuse to one Fleet collection pass."""
    from contextlib import ExitStack
    import session_tidy
    import dispatch_supervision
    from . import codex
    from runtime_observation import observation_read_scope
    token = _COLLECTION_INPUTS.set({}) if _COLLECTION_INPUTS.get() is None else None
    try:
        with ExitStack() as stack:
            stack.enter_context(observation_read_scope())
            stack.enter_context(session_tidy.seat_ledger_read_scope(ledger_parse_cache()))
            stack.enter_context(codex.daemon_identity_read_scope())
            stack.enter_context(dispatch_supervision.route_attention_read_scope())
            yield
    finally:
        if token is not None:
            _COLLECTION_INPUTS.reset(token)


def _managed_parent_dir(sidecar_log):
    """Exact managed-session state dir from a registered sidecar path.

    The registry path is attribution evidence only when it is absolute and has the
    launcher-owned ``.harness/managed-sessions/<state>/managed-sidecars/<file>`` shape.
    Normalization removes harmless ``.`` components; malformed or out-of-tree values fail
    closed so render never falls back to cwd guessing.
    """
    if not isinstance(sidecar_log, str) or not os.path.isabs(sidecar_log):
        return None
    normalized = os.path.normpath(sidecar_log)
    match = _MANAGED_SIDECAR_RE.match(normalized)
    return match.group(1) if match else None


def _drill_case_from_slug(slug):
    """Extract a case from registry slug ``drill-<adapter>-<case>-<ts>-<pid>``."""
    m = _DRILL_SLUG_RE.match(slug or "")
    return m.group(1) if m else None


def _drill_case_from_cwd(cwd):
    """Extract a case from a ``/tmp/drill-<case>-<rand>`` cwd component."""
    if not (cwd or "").startswith("/tmp/"):
        return None
    for comp in (cwd or "").split("/"):
        if comp.startswith("drill-"):
            m = _DRILL_CWD_COMP_RE.match(comp)
            if m:
                case = m.group(1)
                return case[len("growing_"):] if case.startswith("growing_") else case
    return None


def _strip_autopilot_prefix(name):
    if name and name.startswith("autopilot-"):
        return name[len("autopilot-"):]
    return name


def _attempt_attention(meta):
    """Project the shared conflict verdict, without granting execution authority."""
    try:
        return "terminal-evidence-conflict" if terminal_conflict_pending(meta) else None
    except (ValueError, TypeError, UnicodeDecodeError):
        return "terminal-evidence-unreadable"


def _parse_pipe_meta(pipe):
    """Parse jobs.log pipe metadata; every registry row is re-read each tick."""
    if isinstance(pipe, str):
        return dict(_parse_pipe_meta_cached(pipe))
    return _parse_pipe_meta_uncached(pipe)


def _parse_pipe_meta_uncached(pipe):
    """Parse jobs.log pipe metadata.

    The registry stays six tab fields for backward compatibility; depth/parent/intensity
    live in this sixth ``pipe`` field as optional ``key=value`` pairs. OLD form
    ``autopilot-code:dev(...)`` still returns name/mode only.
    """
    head = pipe.split("(", 1)[0] if pipe else ""
    eq_pos = head.find("=")
    colon_pos = head.find(":")
    if eq_pos != -1 and (colon_pos == -1 or eq_pos < colon_pos):
        # continuation tokenizer (SD-F4, 2026-07-09 wild fixture): the writer
        # (dispatch-headless.py:260) emits a closed key= vocabulary, but a value can itself
        # contain spaces (e.g. `model_role=deep maker`) — a naive `,`-only or whitespace-only
        # split breaks one of the two forms. Tokenize on `[,\s]+`; a token WITH `=` starts a
        # new (k, v) pair, a token WITHOUT `=` is a continuation that space-joins onto the
        # PREVIOUS pair's value. This assumes every real field is written as `key=value`
        # (never a bare value) — see plan R8/N2 — so a stray `=`-free token can only be a
        # continuation, never a new field.
        fields = {}
        last_key = None
        for tok in _PIPE_TOK.split(head):
            if not tok:
                continue
            if "=" in tok:
                k, v = tok.split("=", 1)
                k = k.strip()
                fields[k] = v.strip()
                last_key = k
            elif last_key is not None:
                fields[last_key] = fields[last_key] + " " + tok
        fields["_name"] = _strip_autopilot_prefix(fields.get("capability"))
        return fields
    m = _PIPE.match(pipe or "")
    if not m:
        return {}
    return {"_name": _strip_autopilot_prefix(m.group(1)), "mode": m.group(2)}


_parse_pipe_meta_cached = functools.lru_cache(maxsize=8192)(_parse_pipe_meta_uncached)

_PARSED_REGISTRY_ROWS = OrderedDict()
_PARSED_REGISTRY_INDEXES = OrderedDict()
_PARSED_REGISTRY_LINE_COUNTS = {}
_PARSED_REGISTRY_SEGMENTS = {}
_PARSED_REGISTRY_SOURCES = {}
_PARSED_REGISTRY_PROOFS = {}
_PARSED_REGISTRY_DIAGNOSTICS = OrderedDict()
_PARSED_REGISTRY_PATH_ORDER = OrderedDict()
_PARSED_REGISTRY_ROWS_LIMIT = 32
_PARSED_REGISTRY_RAW_BYTES_LIMIT = 112 * 1024 * 1024
_PARSED_REGISTRY_CACHE_LOCK = threading.RLock()


def _registry_diagnostic_key(path, generation):
    return os.path.abspath(os.fspath(path)), generation


def _registry_generation_is_current(path, generation):
    """Reject cache ownership from an observation superseded on disk."""
    try:
        info = os.stat(path)
    except OSError:
        return generation is None
    if not isinstance(generation, tuple) or len(generation) < 5:
        return False
    return generation[:5] == (info.st_dev, info.st_ino, info.st_size,
                              info.st_mtime_ns, info.st_ctime_ns)


def _drop_registry_path_locked(absolute, *, preserve_projections=False):
    """Release every parsed-cache reference owned by one registry path."""
    for cache in (_PARSED_REGISTRY_ROWS, _PARSED_REGISTRY_INDEXES,
                  _PARSED_REGISTRY_LINE_COUNTS, _PARSED_REGISTRY_SEGMENTS,
                  _PARSED_REGISTRY_DIAGNOSTICS, _PARSED_REGISTRY_SOURCES,
                  _PARSED_REGISTRY_PROOFS):
        for key in tuple(cache):
            if key[0] == absolute:
                cache.pop(key, None)
    _PARSED_REGISTRY_PATH_ORDER.pop(absolute, None)
    # Intent rows borrow the parsed generation too; never retain a discarded
    # source through their identity proof or through an old metadata tuple.
    for key in tuple(_DELIVERY_INTENTS):
        if os.path.abspath(key) == absolute:
            _DELIVERY_INTENTS.pop(key, None)
    if not preserve_projections:
        _ORPHAN_ROW_PROJECTIONS.pop(absolute, None)
        _REGISTRY_MERGED_CACHE.clear()
        for key in tuple(_REGISTRY_EVIDENCE_CACHE):
            if os.path.abspath(key[1]) == absolute:
                _REGISTRY_EVIDENCE_CACHE.pop(key, None)


def _touch_registry_path_locked(absolute, key):
    _PARSED_REGISTRY_PATH_ORDER[absolute] = key
    _PARSED_REGISTRY_PATH_ORDER.move_to_end(absolute)


def _trim_registry_path_order_locked():
    def source_bytes():
        return sum(key[1][2] for key in _PARSED_REGISTRY_PATH_ORDER.values()
                   if key in _PARSED_REGISTRY_ROWS
                   and isinstance(key[1], tuple) and len(key[1]) >= 3)
    while len(_PARSED_REGISTRY_PATH_ORDER) > _PARSED_REGISTRY_ROWS_LIMIT:
        absolute, _key = _PARSED_REGISTRY_PATH_ORDER.popitem(last=False)
        _drop_registry_path_locked(absolute)
    while source_bytes() > _PARSED_REGISTRY_RAW_BYTES_LIMIT:
        absolute, key = next((path, key) for path, key in _PARSED_REGISTRY_PATH_ORDER.items()
                             if key in _PARSED_REGISTRY_ROWS)
        diagnostic = _PARSED_REGISTRY_DIAGNOSTICS.get(key)
        _drop_registry_path_locked(absolute)
        # The source no longer occupies the row cache, but this read's error
        # and malformed count must still reach its caller. The existing path
        # count bound also bounds these lightweight diagnostics-only entries.
        if diagnostic is not None:
            _PARSED_REGISTRY_DIAGNOSTICS[key] = diagnostic
            _touch_registry_path_locked(absolute, key)


def _remember_registry_diagnostics(path, generation, error, malformed):
    key = _registry_diagnostic_key(path, generation)
    absolute = key[0]
    if not _registry_generation_is_current(absolute, generation):
        return
    with _PARSED_REGISTRY_CACHE_LOCK:
        if not _registry_generation_is_current(absolute, generation):
            return
        # A diagnostic-only observation replaces the prior generation. A
        # diagnostic added to an existing parsed generation keeps its rows.
        if key not in _PARSED_REGISTRY_ROWS:
            _drop_registry_path_locked(absolute)
        _PARSED_REGISTRY_DIAGNOSTICS[key] = (error, malformed)
        _PARSED_REGISTRY_DIAGNOSTICS.move_to_end(key)
        _touch_registry_path_locked(absolute, key)
        _trim_registry_path_order_locked()


def _registry_diagnostics(path):
    if _ROUTE_DISPLAY_ROWS.get() is not None:
        return None, 0  # scoped reads raise at the source; no retained full-row diagnostic
    absolute = os.path.abspath(os.fspath(path))
    with _PARSED_REGISTRY_CACHE_LOCK:
        key = _PARSED_REGISTRY_PATH_ORDER.get(absolute)
        if key is None or key not in _PARSED_REGISTRY_DIAGNOSTICS:
            return None, 0
        _PARSED_REGISTRY_DIAGNOSTICS.move_to_end(key)
        _touch_registry_path_locked(absolute, key)
        return _PARSED_REGISTRY_DIAGNOSTICS[key]


def _cached_registry_rows(path, generation):
    """Return the exact current immutable snapshot, if it is still retained."""
    key = _registry_diagnostic_key(path, generation)
    absolute = key[0]
    if not _registry_generation_is_current(absolute, generation):
        return False, None
    with _PARSED_REGISTRY_CACHE_LOCK:
        if not _registry_generation_is_current(absolute, generation):
            return False, None
        if key not in _PARSED_REGISTRY_ROWS:
            return False, None
        if _PARSED_REGISTRY_SOURCES.get(key) != _registry_parse_sources():
            return False, None
        _PARSED_REGISTRY_ROWS.move_to_end(key)
        if key in _PARSED_REGISTRY_DIAGNOSTICS:
            _PARSED_REGISTRY_DIAGNOSTICS.move_to_end(key)
        _touch_registry_path_locked(absolute, key)
        return True, _PARSED_REGISTRY_ROWS[key]


def _registry_prefix_snapshot(path, generation, segments):
    """Get append-prefix data from the one retained generation for this path."""
    absolute = os.path.abspath(os.fspath(path))
    if generation is None or not _registry_generation_is_current(absolute, generation):
        return None
    identity = (generation[0], generation[1])
    new_segments = tuple(segments)
    with _PARSED_REGISTRY_CACHE_LOCK:
        if not _registry_generation_is_current(absolute, generation):
            return None
        for candidate in reversed(_PARSED_REGISTRY_ROWS):
            candidate_path, candidate_generation = candidate
            if (candidate_path != absolute or not isinstance(candidate_generation, tuple)
                    or len(candidate_generation) < 3):
                continue
            if ((candidate_generation[0], candidate_generation[1]) != identity
                    or candidate_generation[2] >= generation[2]):
                continue
            old_segments = _PARSED_REGISTRY_SEGMENTS.get(candidate)
            if _PARSED_REGISTRY_SOURCES.get(candidate) != _registry_parse_sources():
                continue
            if (old_segments is None or len(old_segments) > len(new_segments)
                    or not all(old is new for old, new in zip(old_segments, new_segments))):
                continue
            _PARSED_REGISTRY_ROWS.move_to_end(candidate)
            _touch_registry_path_locked(absolute, candidate)
            prefix_lines = _PARSED_REGISTRY_LINE_COUNTS.get(candidate, 0)
            prefix_rows = tuple(row for row in _PARSED_REGISTRY_ROWS[candidate]
                                if row[0] < prefix_lines)
            diagnostics = _PARSED_REGISTRY_DIAGNOSTICS.get(candidate)
            return candidate, prefix_rows, prefix_lines, diagnostics
    return None


def _raise_registry_read_error(path, *, ignore_missing=False):
    error, _malformed = _registry_diagnostics(path)
    if error is not None and not (ignore_missing and isinstance(error, FileNotFoundError)):
        raise error


_ORPHAN_ROW_PROJECTIONS = ProjectionCache(max_bytes=80 * 1024 * 1024)


class _RegistryRowsProof:
    """Identity and append proof without retaining the parsed metadata graph."""
    __slots__ = ('token', 'rows', 'policy', 'owned')

    def __init__(self, rows, policy=None):
        self.owned = policy is not None
        self.token = object() if self.owned else rows
        self.policy = policy
        self.rows = (tuple((order, hashlib.sha256('\t'.join(fields).encode('utf-8')).digest())
                           for order, fields, _meta in rows) if self.owned else rows)

    @property
    def _projection_storage(self):
        return self.token, self.rows, self.policy


def _registry_rows_proof(path, rows):
    absolute = os.path.abspath(os.fspath(path))
    with _PARSED_REGISTRY_CACHE_LOCK:
        key = _PARSED_REGISTRY_PATH_ORDER.get(absolute)
        if key is not None and _PARSED_REGISTRY_ROWS.get(key) is rows:
            proof = _PARSED_REGISTRY_PROOFS.get(key)
            if proof is None:
                proof = _RegistryRowsProof(rows, _PARSED_REGISTRY_SOURCES[key])
                _PARSED_REGISTRY_PROOFS[key] = proof
            return proof
    return _RegistryRowsProof(rows)


def _native_registry_converter(converter):
    filename = getattr(getattr(converter, '__code__', None), 'co_filename', None)
    return (isinstance(filename, str) and os.path.realpath(filename) ==
            str(_ROOT / 'utilities' / 'dispatch-registry.py'))


def _orphan_projection_charge(parsed, converted, projection, proof):
    """Charge native-owned tables/text, borrowing only the retained input graph.

    Source eviction releases these projections too. A replacement recharges
    the old projection against its new input before allowing row reuse, so a
    removed row's formerly shared strings become owned bytes immediately.
    Flat native row metadata needs no recursive walk over the history graph.
    """
    source = {order: (fields, meta) for order, fields, meta in parsed}
    charge = retained_size(proof) + sys.getsizeof(converted) + sys.getsizeof(projection) + 1024
    field_names = dict(timestamp=0, status=1, repo=2, worktree=3, slug=4, pipe=5)
    for order, held in converted.items():
        fields, row = held
        input_fields, input_meta = source.get(order, ((), {}))
        charge += sys.getsizeof(order) + sys.getsizeof(held)
        if fields is not input_fields:
            charge += sys.getsizeof(fields)
            charge += sum(sys.getsizeof(value) for index, value in enumerate(fields)
                          if index >= len(input_fields) or value is not input_fields[index])
        if row is None:
            continue
        values = row._values
        charge += sys.getsizeof(row) + sys.getsizeof(values) + 256
        source_keys = {name: name for name in input_meta}
        for name, value in values.items():
            charge += sys.getsizeof(name)
            if name == 'meta':
                charge += sys.getsizeof(value)
                for key, text in value.items():
                    if source_keys.get(key) is not key:
                        charge += sys.getsizeof(key)
                    if input_meta.get(key) is not text:
                        charge += sys.getsizeof(text)
            elif name not in field_names or (len(input_fields) <= field_names[name]
                                              or value is not input_fields[field_names[name]]):
                charge += sys.getsizeof(value)
    return charge


def _orphan_registry_rows(path, registry, *, read_only=False):
    """Adapt parsed rows to dispatch-registry's established row contract."""
    parsed = parsed_registry_rows(path)
    _raise_registry_read_error(path, ignore_missing=True)
    key = os.path.abspath(os.fspath(path))
    converter = registry._row_from_fields
    native = _native_registry_converter(converter)
    converter_options = {'defer_raw': True} if native else {}
    proof = _registry_rows_proof(path, parsed)
    with _PARSED_REGISTRY_CACHE_LOCK:
        held = _ORPHAN_ROW_PROJECTIONS.get(key)
    if held is not None and held[0] is converter and held[1].token is proof.token:
        if read_only:
            return held[3]
        return [dict(row, meta=dict(row["meta"])) for _fields, row in held[2].values()
                if row is not None]
    previous = held[2] if held is not None and held[0] is converter else {}
    converted = {}
    raw_records = iter(())
    if _dispatch_registry_cache.registry_scope_active():
        try:
            view = _dispatch_registry_cache.current_registry_view(Path(path))
            if view._prefix_reuse_eligible:
                raw_records = iter(view.records)
        except (OSError, ValueError):
            pass
    record = next(raw_records, None)
    rows = []
    for physical_order, fields, parsed_meta in parsed:
        old = previous.get(physical_order)
        if old is not None and old[0] == fields:
            converted[physical_order] = old
            if old[1] is not None:
                rows.append(old[1])
            continue
        if isinstance(parsed_meta, RegistryMetadata):
            # Reconstruct the comma-parser view from the same owned strings.
            # Re-reading the small native parse LRU in historical order evicted
            # its earlier rows and split the whole registry a second time.
            raw_meta = parsed_meta.raw_copy()
            row = registry._row_from_fields(
                physical_order, fields, meta=raw_meta, meta_owned=True,
                **converter_options)
            converted[physical_order] = (fields, row)
            if row is not None:
                rows.append(row)
            continue
        while record is not None and record.order < physical_order:
            record = next(raw_records, None)
        if (record is not None and record.order == physical_order
                and record.fields == fields):
            # The registry record exposes the exact comma parser values before
            # Fleet's display normalization. Transfer its fresh dict directly;
            # _row_from_fields still owns schema validation and row construction.
            raw_meta = record.completion_metadata()
            # The comma parser and display parser agree on most strings. Keep
            # the exact raw values where whitespace normalization differs, but
            # borrow equal immutable keys/values instead of retaining a second
            # copy of the whole history after the parser's small LRU has moved on.
            parsed_keys = {name: name for name in parsed_meta}
            raw_meta = {parsed_keys.get(name, name):
                        (parsed_meta[name] if name in parsed_meta
                         and parsed_meta[name] == value else value)
                        for name, value in raw_meta.items()}
            row = registry._row_from_fields(
                physical_order, fields, meta=raw_meta, meta_owned=True,
                **converter_options)
            converted[physical_order] = (fields, row)
            record = next(raw_records, None)
            if row is not None:
                rows.append(row)
            continue
        raw_meta = fields[5] or ""
        eq_pos, colon_pos = raw_meta.find("="), raw_meta.find(":")
        simple = (not _REGISTRY_METADATA_WHITESPACE_RE.search(raw_meta)
                  and "(" not in raw_meta and eq_pos >= 0
                  and (colon_pos < 0 or colon_pos > eq_pos)
                  and not _REGISTRY_METADATA_MISSING_EQUALS_RE.search(raw_meta)
                  and not _REGISTRY_METADATA_INTERNAL_NAME_RE.search(raw_meta))
        meta = None
        if simple:
            meta = dict(parsed_meta)
            meta.pop("_name", None)
        row = registry._row_from_fields(
            physical_order, fields, meta=meta, meta_owned=simple,
            **converter_options,
        )
        converted[physical_order] = (fields, row)
        if row is not None:
            rows.append(row)
    projection = tuple(rows)
    with _PARSED_REGISTRY_CACHE_LOCK:
        weight = (_orphan_projection_charge(parsed, converted, projection, proof)
                  if native and proof.owned else None)
        _ORPHAN_ROW_PROJECTIONS.remember(key, (converter, proof, converted, projection), weight=weight)
        if key in _ORPHAN_ROW_PROJECTIONS:
            _ORPHAN_ROW_PROJECTIONS.move_to_end(key)
        while len(_ORPHAN_ROW_PROJECTIONS) > _PARSED_REGISTRY_ROWS_LIMIT:
            _ORPHAN_ROW_PROJECTIONS.popitem(last=False)
    return projection if read_only else [dict(row, meta=dict(row["meta"])) for row in rows]


_ORPHAN_ROWS_PASS_CACHE_LIMIT = 128


def _orphan_registry_rows_for_pass(path, registry, cache):
    """Share orphan rows only inside the caller's pinned collection pass."""
    if cache is None:
        return _orphan_registry_rows(path, registry)
    key = os.path.abspath(os.fspath(path))
    if key in cache:
        return cache[key]
    # These two internal classifiers only inspect rows and never publish them.
    rows = _orphan_registry_rows(path, registry, read_only=True)
    if len(cache) < _ORPHAN_ROWS_PASS_CACHE_LIMIT:
        cache[key] = rows
    return rows


def _parse_registry_lines(path, lines, generation, *, first_line=0,
                          complete_line_count=None, segments=None, remember=True):
    """Parse registry rows once, retaining physical line positions."""
    rows = []
    malformed = 0
    # Match the legacy registry_order contract: enumerate the physical lines from
    # zero, including blank and malformed lines, before filtering invalid rows.
    for line_number, line in enumerate(lines, first_line):
        if complete_line_count is not None and line_number >= complete_line_count:
            break
        fields = tuple(line.split("\t"))
        if len(fields) != 6:
            malformed += bool(line.strip())
            continue
        metadata = MappingProxyType(dict(_parse_pipe_meta(fields[5] or "")))
        rows.append((line_number, fields, metadata))
    result = tuple(rows)
    complete_count = (first_line + len(lines) if complete_line_count is None
                      else complete_line_count)
    if remember:
        return _remember_parsed_registry_rows(
            path, generation, result, complete_count, segments, malformed)
    return result


def _remember_parsed_registry_rows(path, generation, rows, complete_count,
                                   segments, malformed):
    result = tuple(rows)
    if generation is None:
        return result
    key = _registry_diagnostic_key(path, generation)
    absolute = key[0]
    if not _registry_generation_is_current(absolute, generation):
        return result
    with _PARSED_REGISTRY_CACHE_LOCK:
        if not _registry_generation_is_current(absolute, generation):
            return result
        if (key in _PARSED_REGISTRY_ROWS
                and _PARSED_REGISTRY_SOURCES.get(key) == _registry_parse_sources()):
            _PARSED_REGISTRY_ROWS.move_to_end(key)
            _touch_registry_path_locked(absolute, key)
            return _PARSED_REGISTRY_ROWS[key]
        _drop_registry_path_locked(absolute, preserve_projections=True)
        _PARSED_REGISTRY_ROWS[key] = result
        _PARSED_REGISTRY_LINE_COUNTS[key] = complete_count
        _PARSED_REGISTRY_SEGMENTS[key] = tuple(segments) if segments is not None else None
        _PARSED_REGISTRY_SOURCES[key] = _registry_parse_sources()
        _PARSED_REGISTRY_DIAGNOSTICS[key] = (None, malformed)
        held = _ORPHAN_ROW_PROJECTIONS.get(absolute)
        if held is not None and held[1].owned and _native_registry_converter(held[0]):
            _ORPHAN_ROW_PROJECTIONS.remember(absolute, held, weight=
                _orphan_projection_charge(result, held[2], held[3], held[1]))
        _touch_registry_path_locked(absolute, key)
        _trim_registry_path_order_locked()
        return result


def _registry_metadata_analysis(raw):
    """Classify legacy metadata and find only canonical values needing cleanup."""
    eq_pos, colon_pos = raw.find("="), raw.find(":")
    if ("(" in raw or eq_pos < 0
            or (colon_pos >= 0 and colon_pos < eq_pos)):
        return True, ()
    if raw.isascii() and not any(ch in raw for ch in _ASCII_WHITESPACE):
        # Pure computation of the string alone: with no whitespace anywhere there is
        # nothing to clean up, so only "every comma piece has an '='" is left to
        # decide (a piece without one needs the legacy parser). Non-ASCII text takes
        # the full path below, whose ``\s`` also matches Unicode spaces.
        return any("=" not in part for part in raw.split(",")), ()
    whitespace_keys = set()
    for part in raw.split(","):
        field_eq = part.find("=")
        if field_eq < 0:
            return True, ()
        match = _REGISTRY_METADATA_WHITESPACE_RUN_RE.search(part)
        if match is None:
            continue
        # Inspect each field once, not once per word in a long value. Any
        # later '=' has a final whitespace run before it, so the legacy
        # tokenizer would interpret it as a new field rather than a value.
        if match.start() <= field_eq + 1 or part.find("=", match.end()) >= 0:
            return True, ()
        whitespace_keys.add(part[:field_eq])
    return False, tuple(whitespace_keys)


def _registry_metadata_shape(raw):
    """Boolean-shape oracle retained for boundary tests and diagnostic callers."""
    needs_legacy, whitespace_keys = _registry_metadata_analysis(raw)
    has_whitespace = (bool(_REGISTRY_METADATA_WHITESPACE_RE.search(raw))
                      if needs_legacy else bool(whitespace_keys))
    return needs_legacy, has_whitespace


def _registry_metadata_needs_legacy_parser(raw):
    """Keep the established boolean predicate for parser-oracle callers."""
    return _registry_metadata_analysis(raw)[0]


class RegistryMetadata(Mapping):
    """One normalized view with the exact raw differences retained alongside it."""
    __slots__ = ('_values', '_raw_overrides', 'get')

    def __init__(self, values, raw_overrides):
        self._values, self._raw_overrides = values, raw_overrides
        self.get = values.get

    def __getitem__(self, key):
        return self._values[key]

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)

    def __repr__(self):
        return 'mappingproxy(' + repr(self._values) + ')'

    def copy(self):
        return self._values.copy()

    def raw_copy(self):
        raw = self._values.copy()
        if '_name' not in self._raw_overrides:
            raw.pop('_name', None)
        raw.update(self._raw_overrides)
        return raw

    @property
    def _projection_storage(self):
        return self._values, self._raw_overrides, self.get


def _registry_record_metadata(record):
    """Reuse the pinned registry's parsed key/value metadata when formats agree."""
    raw = record.fields[5] or ""
    needs_legacy, whitespace_keys = _registry_metadata_analysis(raw)
    if needs_legacy:
        return _parse_pipe_meta(raw)
    metadata = record.completion_metadata()
    raw_overrides = {'_name': metadata['_name']} if '_name' in metadata else {}
    for key in whitespace_keys:
        value = metadata.get(key)
        if value is not None:
            normalized = " ".join(value.split())
            if normalized != value:
                raw_overrides[key] = value
                metadata[key] = normalized
    metadata["_name"] = _strip_autopilot_prefix(metadata.get("capability"))
    return RegistryMetadata(metadata, raw_overrides)


def _registry_parse_sources():
    return (_registry_record_metadata, _registry_metadata_analysis, _parse_pipe_meta,
            _parse_pipe_meta_cached, _strip_autopilot_prefix,
            _dispatch_registry_cache.RegistryRecord.completion_metadata)


def _index_registry_rows_by_attempt(rows):
    """Index rows once while preserving read_rows' first-match duplicate behavior."""
    indexed = {}
    for row in rows:
        indexed.setdefault(row["meta"].get("attempt_id"), row)
    return indexed


def _registry_segments_of(path, rows):
    """``(absolute path, segments)`` of the registry generation ``rows`` was parsed from, or None."""
    absolute = os.path.abspath(os.fspath(path))
    with _PARSED_REGISTRY_CACHE_LOCK:
        rows_key = _PARSED_REGISTRY_PATH_ORDER.get(absolute)
        if rows_key is None or _PARSED_REGISTRY_ROWS.get(rows_key) is not rows:
            return None
        segments = _PARSED_REGISTRY_SEGMENTS.get(rows_key)
    if not segments or not all(hasattr(segment, "records") and hasattr(segment, "order_start")
                               for segment in segments):
        return None
    return absolute, segments


def _index_segment_part(segment_rows):
    """What ``_build_registry_derived_index`` collects from one segment's rows (immutable values)."""
    all_by_attempt, latest_by_attempt, children, latest_jobs = {}, {}, {}, {}
    for registry_order, fields, metadata in segment_rows:
        attempt_id = metadata.get("attempt_id")
        if attempt_id:
            all_by_attempt.setdefault(attempt_id, []).append((fields, metadata))
            latest_by_attempt[attempt_id] = (registry_order, fields, metadata)
            parent = metadata.get('parent_attempt_id')
            if parent:
                children.setdefault(parent, set()).add(attempt_id)
        if not "\t".join(fields).strip():
            continue
        latest_jobs[attempt_id or fields[4]] = (registry_order, fields, metadata)
    return ({attempt: tuple(items) for attempt, items in all_by_attempt.items()}, latest_by_attempt,
            {parent: frozenset(attempts) for parent, attempts in children.items()}, latest_jobs)


def _segmented_derived_index(path, rows):
    """``_build_registry_derived_index(rows)`` from per-segment parts, or None when not usable.

    The same keying as ``_segmented_evidence``: a segment's part is a pure function of its rows, which
    are a pure function of its ``records`` tuple. Parts merge in file order: later rows win in
    ``latest_*``, an attempt's rows concatenate, a parent's children union; first-seen order of
    jobs and attempts is the dict insertion order."""
    found = _registry_segments_of(path, rows)
    if found is None:
        return None
    absolute, segments = found
    with _PARSED_REGISTRY_CACHE_LOCK:
        reusable = _REGISTRY_INDEX_PARTS.get(absolute) or {}
    current, parts, covered = {}, [], 0
    for segment in segments:
        low = bisect.bisect_left(rows, segment.order_start, key=_row_order)
        high = bisect.bisect_left(rows, segment.order_end, key=_row_order)
        covered += high - low
        key = id(segment.records)
        entry = reusable.get(key) or current.get(key)
        if entry is None or entry[0] is not segment.records:
            entry = (segment.records, _index_segment_part(rows[low:high]))
            _REGISTRY_FOLD_STATS["index_segment_builds"] += 1
        else:
            _REGISTRY_FOLD_STATS["index_segment_reuses"] += 1
        current[key] = entry
        parts.append(entry[1])
    if covered != len(rows):
        return None
    all_by_attempt, latest_by_attempt, children_by_parent, latest_jobs = {}, {}, {}, {}
    for part_all, part_latest, part_children, part_jobs in parts:
        for attempt, items in part_all.items():
            held = all_by_attempt.get(attempt)
            all_by_attempt[attempt] = items if held is None else held + items
        latest_by_attempt.update(part_latest)
        for parent, attempts in part_children.items():
            held = children_by_parent.get(parent)
            children_by_parent[parent] = attempts if held is None else held | attempts
        latest_jobs.update(part_jobs)
    with _PARSED_REGISTRY_CACHE_LOCK:
        _REGISTRY_INDEX_PARTS[absolute] = current
        while len(_REGISTRY_INDEX_PARTS) > _PARSED_REGISTRY_ROWS_LIMIT:
            _REGISTRY_INDEX_PARTS.pop(next(iter(_REGISTRY_INDEX_PARTS)))
    return MappingProxyType({
        "token": object(),
        "job_order": tuple(latest_jobs),
        "latest_jobs": MappingProxyType(latest_jobs),
        "all_by_attempt": MappingProxyType(all_by_attempt),
        "attempt_positions": MappingProxyType({attempt: position for position, attempt in enumerate(all_by_attempt)}),
        "children_by_parent": MappingProxyType(children_by_parent),
        "latest_by_attempt": MappingProxyType(latest_by_attempt),
    })


def _registry_derived_index(path, rows):
    """Reuse immutable row indexes only while their parsed generation is retained."""
    absolute = os.path.abspath(os.fspath(path))
    with _PARSED_REGISTRY_CACHE_LOCK:
        key = next((candidate for candidate in reversed(_PARSED_REGISTRY_ROWS)
                    if candidate[0] == absolute
                    and _PARSED_REGISTRY_ROWS[candidate] is rows), None)
        if key is not None and _registry_generation_is_current(absolute, key[1]):
            cached = _PARSED_REGISTRY_INDEXES.get(key)
            if cached is not None:
                _PARSED_REGISTRY_INDEXES.move_to_end(key)
                _PARSED_REGISTRY_ROWS.move_to_end(key)
                _touch_registry_path_locked(absolute, key)
                return cached
    if key is None:
        return _build_registry_derived_index(rows)
    index = _segmented_derived_index(path, rows) or _build_registry_derived_index(rows)
    with _PARSED_REGISTRY_CACHE_LOCK:
        if (key in _PARSED_REGISTRY_ROWS
                and _PARSED_REGISTRY_ROWS[key] is rows
                and _registry_generation_is_current(absolute, key[1])):
            cached = _PARSED_REGISTRY_INDEXES.get(key)
            if cached is None:
                _PARSED_REGISTRY_INDEXES[key] = index
                cached = index
            _PARSED_REGISTRY_INDEXES.move_to_end(key)
            _PARSED_REGISTRY_ROWS.move_to_end(key)
            _touch_registry_path_locked(absolute, key)
            return cached
    return index


def _build_registry_derived_index(rows):
    """Build lookup views without changing the parser's row order or duplicate rules."""
    latest_jobs = {}
    job_order = []
    all_by_attempt = {}
    latest_by_attempt = {}
    children_by_parent = {}
    for registry_order, fields, metadata in rows:
        attempt_id = metadata.get("attempt_id")
        if attempt_id:
            all_by_attempt.setdefault(attempt_id, []).append((fields, metadata))
            latest_by_attempt[attempt_id] = (registry_order, fields, metadata)
            parent = metadata.get('parent_attempt_id')
            if parent:
                children_by_parent.setdefault(parent, set()).add(attempt_id)
        if not "\t".join(fields).strip():
            continue
        slug = fields[4]
        key = attempt_id or slug
        if key not in latest_jobs:
            job_order.append(key)
        latest_jobs[key] = (registry_order, fields, metadata)
    return MappingProxyType({
        "token": object(),
        "job_order": tuple(job_order),
        "latest_jobs": MappingProxyType(latest_jobs),
        "all_by_attempt": MappingProxyType(
            {attempt: tuple(items) for attempt, items in all_by_attempt.items()}),
        "attempt_positions": MappingProxyType(
            {attempt: position for position, attempt in enumerate(all_by_attempt)}),
        "children_by_parent": MappingProxyType(
            {parent: frozenset(attempts) for parent, attempts in children_by_parent.items()}),
        "latest_by_attempt": MappingProxyType(latest_by_attempt),
    })


def _row_order(row):
    return row[0]


def _carried_segment_rows(old_rows, old_segments, new_segments):
    """Converted rows of every new segment whose rows are the very records of an old one.

    A converted row is a pure function of its record and the physical order it stands at, and
    ``records`` is the identity of a segment's content: a segment object that a rewrite recognised
    again (``_RegistrySegment.resynced``) is a new object holding the old segment's own ``records``
    tuple at the same physical orders. So the rows already converted for that range are the rows of
    that segment now, whatever else the new generation changed. A segment of other records, or the
    same records at other orders, is not carried; ``by_fields`` of ``_parse_registry_view`` proves
    those row by row. Returns ``(carried, used)``: the rows by new segment, and the index ranges of
    ``old_rows`` that were handed over (a row at an order a carried segment owns cannot be the
    answer for a segment that was not carried).

    The key is ``id(records)``, which names one object only while the old segments are held (and
    the tuple itself is compared): ``_PARSED_REGISTRY_SEGMENTS`` keeps them for as long as
    ``old_rows`` is kept.
    """
    if not old_rows or not old_segments:
        return {}, []
    spans = {}
    start = 0
    for segment in old_segments:
        spans[id(segment.records)] = (start, segment.order_end, segment.records)
        start = segment.order_end
    carried, used = {}, []
    for segment in new_segments:
        span = spans.get(id(segment.records))
        if (span is not None and span[2] is segment.records
                and span[0] == segment.order_start and span[1] == segment.order_end):
            low = bisect.bisect_left(old_rows, span[0], key=_row_order)
            high = bisect.bisect_left(old_rows, span[1], key=_row_order)
            carried[id(segment)] = old_rows[low:high]
            used.append((low, high))
    return carried, used


def _parse_registry_view(path, view, generation):
    """Adapt already parsed immutable records without splitting the same rows again."""
    absolute = os.path.abspath(os.fspath(path))
    with _PARSED_REGISTRY_CACHE_LOCK:
        previous = _PARSED_REGISTRY_PATH_ORDER.get(absolute)
        current_sources = _PARSED_REGISTRY_SOURCES.get(previous) == _registry_parse_sources()
        old_rows = _PARSED_REGISTRY_ROWS.get(previous, ()) if current_sources else ()
        old_segments = _PARSED_REGISTRY_SEGMENTS.get(previous) if current_sources else None
    carried, carried_ranges = _carried_segment_rows(old_rows, old_segments, view._segments)
    # A replacement carries a new file generation; exact fields still prove
    # an unchanged row conversion, independently of its new physical order.
    by_fields = None
    rows = []
    for segment in view._segments:
        held = carried.get(id(segment))
        if held is not None:
            rows.extend(held)
            _REGISTRY_FOLD_STATS["rows_carried_by_segment"] += len(held)
            continue
        if by_fields is None:
            # Only the old rows nobody carried over can answer for a segment that was not carried
            # (the others stand at the orders of the carried segments).
            by_fields, start = {}, 0
            for low, high in sorted(carried_ranges):
                for row in old_rows[start:low]:
                    by_fields[row[1]] = row
                start = high
            for row in old_rows[start:]:
                by_fields[row[1]] = row
            _REGISTRY_FOLD_STATS["by_fields_rows"] += len(by_fields)
        _REGISTRY_FOLD_STATS["rows_proved_by_fields"] += len(segment.records)
        for record in segment.records:
            old = (by_fields.get(record.fields)
                   if type(record) is _dispatch_registry_cache.RegistryRecord else None)
            if old is not None and old[0] == record.order:
                rows.append(old)
                continue
            if old is None:
                metadata = _registry_record_metadata(record)
                if not isinstance(metadata, RegistryMetadata):
                    metadata = MappingProxyType(metadata)
            else:
                metadata = old[2]
            rows.append((record.order, record.fields, metadata))
    complete_count = view.line_count - int(view.has_partial_tail)
    malformed = sum(1 for segment in view._segments
                    for _order, line in segment.malformed_lines if line.strip())
    return _remember_parsed_registry_rows(
        path, generation, rows, complete_count, view._segments, malformed)


def parsed_registry_rows(path):
    """Return an immutable parsed snapshot of valid six-field registry rows.

    During a collector pass the shared pinned registry generation is used; direct
    callers read the path once. Metadata uses the existing pipe parser so current
    legacy and key/value forms retain their established meaning.
    """
    display_scope = _ROUTE_DISPLAY_ROWS.get()
    if display_scope is not None:
        return _route_display_rows(path, display_scope)
    # Observe the pinned generation before asking for its text. Unchanged rows
    # and their diagnostics need no reconstruction of every historical raw line.
    if _dispatch_registry_cache.registry_scope_active():
        try:
            current = _dispatch_registry_cache.current_registry_view(Path(path))
            current_generation = tuple(current.signature)
            found, cached = _cached_registry_rows(path, current_generation)
            diagnostic_key = _registry_diagnostic_key(path, current_generation)
            if found:
                with _PARSED_REGISTRY_CACHE_LOCK:
                    if diagnostic_key in _PARSED_REGISTRY_DIAGNOSTICS:
                        _PARSED_REGISTRY_DIAGNOSTICS.move_to_end(diagnostic_key)
                        return cached
            if (current._prefix_reuse_eligible and not current.has_partial_tail
                    and not current.has_invalid_utf8):
                return _parse_registry_view(path, current, current_generation)
        except (OSError, ValueError):
            pass
    lines = _pinned_registry_lines(path)
    generation = None
    view = None
    if lines is None:
        # Outside a pass the shared view is still the one parse of this file: a
        # direct caller adapts it like a pass does instead of splitting the text again.
        try:
            shared = _dispatch_registry_cache.registry_view(Path(path))
        except (OSError, ValueError):
            shared = None
        if shared is not None:
            shared_generation = tuple(shared.signature)
            found, cached = _cached_registry_rows(path, shared_generation)
            if found:
                return cached
            if (shared._prefix_reuse_eligible and not shared.has_partial_tail
                    and not shared.has_invalid_utf8):
                return _parse_registry_view(path, shared, shared_generation)
        try:
            source = Path(path)
            before = source.stat()
            generation = (before.st_dev, before.st_ino, before.st_size,
                          before.st_mtime_ns, before.st_ctime_ns)
            found, cached = _cached_registry_rows(path, generation)
            if found:
                return cached
            lines = source.read_text(encoding="utf-8", errors="replace").splitlines()
            after = source.stat()
            if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns,
                    before.st_ctime_ns) == (after.st_dev, after.st_ino, after.st_size,
                                            after.st_mtime_ns, after.st_ctime_ns):
                generation = (after.st_dev, after.st_ino, after.st_size,
                              after.st_mtime_ns, after.st_ctime_ns)
            else:
                generation = None
        except OSError as exc:
            try:
                current = os.stat(path)
            except OSError:
                _remember_registry_diagnostics(path, None, exc, 0)
            else:
                current_generation = (current.st_dev, current.st_ino, current.st_size,
                                      current.st_mtime_ns, current.st_ctime_ns)
                if (isinstance(generation, tuple) and len(generation) >= 5
                        and generation[:5] == current_generation):
                    _remember_registry_diagnostics(path, generation, exc, 0)
            return ()
    else:
        try:
            view = _dispatch_registry_cache.current_registry_view(Path(path))
            generation = tuple(view.signature)
        except (OSError, ValueError):
            pass
    if generation is not None:
        found, cached = _cached_registry_rows(path, generation)
    else:
        found, cached = False, None
    if found:
        key = _registry_diagnostic_key(path, generation)
        if key in _PARSED_REGISTRY_DIAGNOSTICS:
            with _PARSED_REGISTRY_CACHE_LOCK:
                if key in _PARSED_REGISTRY_DIAGNOSTICS:
                    _PARSED_REGISTRY_DIAGNOSTICS.move_to_end(key)
        else:
            complete_count = view.line_count - int(view.has_partial_tail) if view is not None else len(lines)
            malformed = sum(1 for line in lines[:complete_count]
                            if line.strip() and len(line.split("\t")) != 6)
            _remember_registry_diagnostics(path, generation, None, malformed)
        return cached
    # The shared registry cache already retains append-only byte segments. Reuse
    # the parsed prefix too, so a generation append parses only newly added rows.
    prefix = (_registry_prefix_snapshot(path, generation, view._segments)
              if view is not None and generation is not None and len(generation) >= 3
              else None)
    if prefix is not None:
        _prefix_key, prefix_rows, prefix_lines, prefix_diagnostics = prefix
    else:
        prefix_rows, prefix_lines, prefix_diagnostics = (), 0, None
    if prefix is not None and prefix_lines <= len(lines):
        prefix_malformed = (prefix_diagnostics[1] if prefix_diagnostics is not None else
                            sum(1 for line in lines[:prefix_lines]
                                if line.strip() and len(line.split("\t")) != 6))
        complete_count = view.line_count - int(view.has_partial_tail)
        suffix = _parse_registry_lines(
            path, lines[prefix_lines:], generation, first_line=prefix_lines,
            complete_line_count=complete_count, segments=view._segments,
            remember=False)
        suffix_malformed = sum(
            1 for line in lines[prefix_lines:complete_count]
            if line.strip() and len(line.split("\t")) != 6)
        result = tuple(prefix_rows) + tuple(suffix)
        return _remember_parsed_registry_rows(
            path, generation, result, complete_count, view._segments,
            prefix_malformed + suffix_malformed)
    if (view is not None and view._prefix_reuse_eligible):
        return _parse_registry_view(path, view, generation)
    if view is not None:
        result = _parse_registry_lines(
            path, lines, generation,
            complete_line_count=view.line_count - int(view.has_partial_tail),
            segments=view._segments)
    else:
        result = _parse_registry_lines(path, lines, generation)
    return result


def _parse_pipe(pipe):
    """Parse a jobs.log pipe field, dual-form → (name, mode, qa, profile)."""
    fields = _parse_pipe_meta(pipe)
    return fields.get("_name"), fields.get("mode"), fields.get("qa"), fields.get("profile")


def _dispatch_mode_axes(meta, worker_type=None, unit=None):
    """Project current and legacy mode metadata without laundering conflicts.

    Canonical fields always win. A scalar legacy ``mode`` can backfill only the
    capability axis; a slash form can backfill only a non-owner worker axis.
    The historically invalid owner + stage-mode row stays visible as a conflict
    and is never presented as the owner's capability mode.
    """

    capability_mode = meta.get("capability_mode") or None
    worker_mode = meta.get("worker_mode") or None
    legacy_mode = meta.get("mode") or None
    owner_row = bool(
        worker_type == "owner"
        or unit == "_kernel/owner"
        or (meta.get("worker_role") or "").endswith("orchestrator")
    )
    conflict = False
    if legacy_mode:
        if "/" in legacy_mode:
            if owner_row:
                conflict = True
            elif worker_mode is None:
                worker_mode = legacy_mode
            elif worker_mode != legacy_mode:
                conflict = True
        elif capability_mode is None:
            capability_mode = legacy_mode
        elif capability_mode != legacy_mode:
            conflict = True
    if owner_row and worker_mode:
        conflict = True
    if worker_mode and unit and not unit.startswith("_kernel/") and worker_mode != unit:
        conflict = True
    return capability_mode, worker_mode, conflict


def _pid_namespace_identity(pid="self"):
    if sys.platform == "darwin":  # one process table: what dispatch records on every row there
        from process_row import MACOS_PID_NAMESPACE
        return MACOS_PID_NAMESPACE
    observed = _COLLECTION_INPUTS.get() if pid == "self" else None
    key = ("pid-namespace",)
    if observed is not None and key in observed:
        return observed[key]
    try:
        value = os.readlink("/proc/%s/ns/pid" % pid)
    except OSError:
        value = None
    if observed is not None:
        observed[key] = value
    return value


def _authoritative_registry_pid(meta):
    """Resolve the registry identity valid in Fleet's current PID namespace.

    This is intentionally equivalent to
    ``dispatch_contract.authoritative_process_identities``.  Fleet's portable
    copy cannot treat an equal numeric PID as cross-namespace proof: local
    evidence needs the launch observer namespace, while ``pid_host`` needs the
    recorded procfs-root namespace plus the explicit NSpid proof marker.
    """
    current_namespace = _pid_namespace_identity()
    raw_local = meta.get("pid", "")
    local_start = meta.get("pid_start", "") or meta.get("proc_start", "")
    recorded_observer = meta.get("pid_observer_ns", "")
    pid_scope = meta.get("pid_scope", "host-visible")
    local_authoritative = (
        bool(recorded_observer and current_namespace == recorded_observer)
        or (not recorded_observer and pid_scope != "namespace-local")
    )
    if raw_local.isdigit() and local_start and local_authoritative:
        return int(raw_local), local_start, "local"

    raw_host = meta.get("pid_host", "")
    host_start = meta.get("pid_host_start", "") or local_start
    if (
        raw_host.isdigit()
        and host_start
        and meta.get("pid_host_proof") == _PID_HOST_NAMESPACE_PROOF
        and current_namespace
        and current_namespace == meta.get("pid_host_ns", "")
    ):
        return int(raw_host), host_start, "host"
    return None, None, None


def _terminal_row_process_alive(meta, live_attempt_ids=None):
    """True when a terminal registry row is contradicted by process truth (F-64).

    Two independent proofs, either suffices:
    ① the row's own authoritative pid identity is alive with a matching start
      (namespace-safe; a bare numeric pid never revives a row), or
    ② a live harness process carries this row's attempt id in its environment —
      needed because a detached launch records the (already exited) governor
      wrapper pid, not the worker it detached (observed 2026-08-14: wrapper pid
      dead, `codex exec` worker alive for hours, row closed done).
    """
    pid, start, _source = _authoritative_registry_pid(meta)
    if pid and start:
        observed = procscan.read_proc_start(pid)
        if bool(observed) and str(observed) == str(start):
            return True
    attempt = meta.get("attempt_id")
    return bool(attempt and live_attempt_ids and attempt in live_attempt_ids)


_NATIVE_TERMINAL_PROOF = _terminal_row_process_alive
_JOB_SELECTION_CACHE = ProjectionCache(max_entries=32, max_bytes=12 * 1024 * 1024)


# What the selection index needs from one job's latest row is a pure function of that row (its
# fields and parsed metadata) under the PID namespace and the policy functions of the pass. The
# row tuples of a registry generation come from per-segment parts, so a segment a rewrite did not
# rebuild still holds the very same tuples: their facts are kept per tuple object (and the tuple
# is held beside them, so an id that is reused never answers for another row). Nothing that
# changes with the clock or the processes is kept here: those are read per pass below.
_SELECTION_FACTS = {"scope": None, "rows": {}}
_JOB_SELECTION_BYTES_PER_JOB = 450


def _selection_facts(fields, meta):
    status = fields[1]
    identity = _authoritative_registry_pid(meta)
    if status in ('open', 'running'):
        return (identity, True, None, None, None, False, False, False)
    pid, start, _source = identity
    pid_entry = (pid, str(start)) if pid and start else None
    attempt = meta.get('attempt_id') or None
    stamp = _iso_elapsed_start(fields[0], datetime) if isinstance(fields[0], str) else None
    dead = bool(_dead_terminal_owner_row(status, meta))
    dead_dated = dead and stamp is not None and meta.get('intensity') != 'quick'
    done_dated = not dead and status == 'done' and stamp is not None
    return (identity, False, pid_entry, attempt, stamp, dead, dead_dated, done_dated)


def _job_selection(derived, live_attempt_ids, *, include_stall):
    """Reuse the whole generation's selection index, observing PID/time afresh."""
    if (_COLLECTION_INPUTS.get() is None
            or 'token' not in derived
            or _terminal_row_process_alive is not _NATIVE_TERMINAL_PROOF
            or procscan.read_proc_start is not getattr(procscan, '_NATIVE_START_READER', None)):
        return derived['job_order'], None, (), None
    visible = procscan._visible_pids()
    if visible is None:
        return derived['job_order'], None, (), None
    namespace = _pid_namespace_identity()
    policy = (_authoritative_registry_pid, _dead_terminal_owner_row,
              _iso_elapsed_start, datetime)
    key = (derived['token'], namespace, policy)
    with _PARSED_REGISTRY_CACHE_LOCK:
        compiled = _JOB_SELECTION_CACHE.get(key)
        if compiled is not None:
            _JOB_SELECTION_CACHE.move_to_end(key)
    if compiled is None:
        fixed, dated, dead_dates, pids, attempts, identities, positions = set(), [], [], {}, {}, {}, {}
        scope = (namespace, policy)
        with _PARSED_REGISTRY_CACHE_LOCK:
            if _SELECTION_FACTS["scope"] != scope:
                _SELECTION_FACTS["scope"], _SELECTION_FACTS["rows"] = scope, {}
            known = _SELECTION_FACTS["rows"]
        kept = {}
        for position, job_key in enumerate(derived['job_order']):
            latest_row = derived['latest_jobs'][job_key]
            held = known.get(id(latest_row))
            if held is None or held[0] is not latest_row:
                held = (latest_row, _selection_facts(latest_row[1], latest_row[2]))
                _REGISTRY_FOLD_STATS["selection_fact_builds"] += 1
            else:
                _REGISTRY_FOLD_STATS["selection_fact_reuses"] += 1
            kept[id(latest_row)] = held
            identity, is_open, pid_entry, attempt, stamp, dead, dead_dated, done_dated = held[1]
            positions[job_key] = position
            identities[job_key] = identity
            if is_open:
                fixed.add(job_key)
                continue
            if pid_entry is not None:
                pids.setdefault(pid_entry[0], []).append((job_key, pid_entry[1]))
            if attempt:
                attempts.setdefault(attempt, []).append(job_key)
            if dead:
                fixed.add(job_key)
                if dead_dated:
                    dead_dates.append((stamp, position, job_key))
            elif done_dated:
                dated.append((stamp, position, job_key))
        with _PARSED_REGISTRY_CACHE_LOCK:
            if _SELECTION_FACTS["scope"] == scope:
                _SELECTION_FACTS["rows"] = kept
        compiled = dict(fixed=frozenset(fixed), dated=tuple(sorted(dated)),
                        dead_dates=tuple(sorted(dead_dates)), pids=pids, attempts=attempts,
                        identities=identities, positions=positions)
        with _PARSED_REGISTRY_CACHE_LOCK:
            # Charged by schema (measured 377 bytes per job at 15,444 jobs) instead of walking
            # the whole compiled index to size it, which cost as much as building it.
            _JOB_SELECTION_CACHE.remember(
                key, compiled, weight=_JOB_SELECTION_BYTES_PER_JOB * len(compiled['positions']) + 8192)
    alive = set()
    for pid in compiled['pids'].keys() & visible:
        start = procscan.read_proc_start(pid)
        if start:
            alive.update(job_key for job_key, expected in compiled['pids'][pid]
                         if str(start) == expected)
    for attempt in live_attempt_ids or ():
        alive.update(compiled['attempts'].get(attempt, ()))
    from bisect import bisect_right
    from datetime import timedelta
    clock = datetime.now(timezone.utc)
    first_recent = bisect_right(compiled['dated'], clock - timedelta(minutes=DONE_AFTERGLOW_MIN + 1),
                                key=lambda row: row[0])
    candidates = compiled['fixed'] | alive | {
        row[2] for row in compiled['dated'][first_recent:]}
    expired = ()
    if not include_stall:
        last_expired = bisect_right(compiled['dead_dates'], clock - timedelta(minutes=361),
                                    key=lambda row: row[0])
        expired = {row[2] for row in compiled['dead_dates'][:last_expired]}
    return sorted(candidates, key=compiled['positions'].__getitem__), alive, expired, compiled['identities']


def _live_attempt_ids():
    """Attempt ids carried by live harness processes' environments.

    One ps sweep + one environ read per harness process (the same taps procscan
    already uses each tick). Unreadable environs contribute nothing — a row is
    only ever revived on positive evidence.
    """
    ids = set()
    try:
        for line in procscan._ps_lines():
            parts = line.strip().split(None, 3)
            if len(parts) < 3 or parts[1] not in procscan.HARNESSES:
                continue
            try:
                env = procscan.read_environ(int(parts[0]))
            except (TypeError, ValueError):
                continue
            attempt = env.get("AGENT_DISPATCH_ATTEMPT_ID")
            if attempt:
                ids.add(attempt)
    except Exception:
        return ids
    return ids


def _parse_depth(value):
    try:
        depth = int(value or 1)
    except (TypeError, ValueError):
        return 1
    return max(1, depth)


def _parse_optional_int(value):
    try:
        return int(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


_KNOWN_HARNESSES = {"claude", "codex", "opencode"}
_TRANSPORTS = {"headless", "interactive"}
_EXECUTION_SURFACES = {
    "registered-headless",
    "codex-native-subagent",
    "claude-subagent",
    "claude-agent-team-teammate",
    "inline",
}
_FALLBACK_HOPS = {
    "same-harness-headless",
    "cross-harness-headless",
    "native-subagent",
    "inline",
}


def _attempt_contract(meta):
    """Project independent attempt axes without mutating historical rows."""
    raw_version = meta.get("attempt_schema_version")
    try:
        version = int(raw_version) if raw_version not in (None, "") else 1
    except (TypeError, ValueError):
        version = None
    if version != 2:
        legacy = version == 1
        return {
            "attempt_schema_version": version,
            "dispatch_depth": None,
            "transport": None,
            "execution_surface": None,
            "registered_worker": None,
            "fallback_hop": None,
            "legacy_read_only": legacy,
            "attempt_contract_status": (
                "legacy-read-only" if legacy else "invalid:schema-version"
            ),
        }

    try:
        dispatch_depth = int(meta.get("dispatch_depth"))
    except (TypeError, ValueError):
        dispatch_depth = None
    transport = meta.get("transport")
    surface = meta.get("execution_surface")
    fallback_hop = meta.get("fallback_hop", "")
    registered_raw = str(meta.get("registered_worker", "")).lower()
    registered = (
        True if registered_raw in {"1", "true"}
        else False if registered_raw in {"0", "false"}
        else None
    )
    violations = []
    if (
        any(key in meta for key in ("depth", "owner_depth", "max_depth"))
        or dispatch_depth not in {0, 1, 2}
    ):
        violations.append("dispatch_depth")
    if transport not in _TRANSPORTS:
        violations.append("transport")
    if surface not in _EXECUTION_SURFACES:
        violations.append("execution_surface")
    if registered is None or registered != (surface == "registered-headless"):
        violations.append("registered_worker")
    if fallback_hop not in _FALLBACK_HOPS and not (
        dispatch_depth == 0 and fallback_hop == ""
    ):
        violations.append("fallback_hop")
    if dispatch_depth == 0 and (
        transport != "interactive"
        or surface != "inline"
        or registered is not False
        or fallback_hop
    ):
        violations.append("direct_axes")
    if surface == "registered-headless" and (
        transport != "headless"
        or fallback_hop not in {
            "same-harness-headless", "cross-harness-headless"
        }
    ):
        violations.append("headless_axes")
    if surface in {"codex-native-subagent", "claude-subagent"} and (
        transport != "headless"
        or registered is not False
        or fallback_hop != "native-subagent"
    ):
        violations.append("native_axes")
    if surface == "claude-agent-team-teammate":
        violations.append("teammate_not_dispatch_attempt")
    if surface == "inline" and dispatch_depth in {1, 2} and fallback_hop != "inline":
        violations.append("inline_axes")
    return {
        "attempt_schema_version": version,
        "dispatch_depth": dispatch_depth,
        "transport": transport,
        "execution_surface": surface,
        "registered_worker": registered,
        "fallback_hop": fallback_hop or None,
        "legacy_read_only": False,
        "attempt_contract_status": (
            "invalid:" + ",".join(dict.fromkeys(violations))
            if violations else "current"
        ),
    }


def _infer_harness(meta, slug=None):
    """Return dispatch runtime from explicit metadata or legacy model fields."""
    h = (meta.get("harness") or "").strip().lower()
    if h in _KNOWN_HARNESSES:
        return h
    if meta.get("reasoning") or meta.get("approval"):
        return "codex"
    if meta.get("variant") or meta.get("agent"):
        return "opencode"
    if meta.get("effort"):
        return "claude"
    s = slug or ""
    for h in _KNOWN_HARNESSES:
        if s.startswith(h + "-") or ("-" + h + "-") in s:
            return h
    return None


def _same_path(a, b):
    if not a or not b:
        return False
    return a == b or os.path.abspath(a) == os.path.abspath(b)


def _codex_home():
    return os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")


_STAT_MEMO_LIMIT = 8192
_TRANSCRIPT_CWD_CACHE = {}       # path -> (stat stamp, cwd)
_TERMINAL_ENVELOPE_CACHE = {}    # path -> (stat stamp, observed)


def _stat_stamp(path):
    return _stat_info_stamp(os.stat(path))


def _stat_info_stamp(st):
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _stat_memo(cache, path, read, *, keep_none=True):
    """Reuse ``read(path)`` while the file's stat stamp is unchanged; any change rereads.

    ``keep_none=False``: the reader says None for a read that failed too, so None is not kept."""
    try:
        stamp = _stat_stamp(path)
    except (OSError, TypeError, ValueError):
        cache.pop(path, None)
        return read(path)
    cached = cache.get(path)
    if cached is not None and cached[0] == stamp:
        return cached[1]
    value = read(path)
    if value is None and not keep_none:
        cache.pop(path, None)
        return None
    cache[path] = (stamp, value)
    if len(cache) > _STAT_MEMO_LIMIT:
        cache.pop(next(iter(cache)))
    return value


def _codex_transcript_cwd(path):
    return _stat_memo(_TRANSCRIPT_CWD_CACHE, path, _read_codex_transcript_cwd)


def _read_codex_transcript_cwd(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"cwd"' not in line:
                    continue
                try:
                    payload = (json.loads(line).get("payload") or {})
                except Exception:
                    continue
                cwd = payload.get("cwd")
                if isinstance(cwd, str) and cwd:
                    return cwd
    except OSError:
        return None
    return None


def _row_state_roots(job=None, agent_home=None):
    """Reuse path resolution within this passive scan, never across scans."""
    observed = _COLLECTION_INPUTS.get()
    if observed is None:
        return _read_row_state_roots(job, agent_home)
    key = (str(agent_home or getattr(job, "_launch_home", None) or ""),
           str(getattr(job, "_registry_path", None) or ""))
    if key not in observed:
        observed[key] = _read_row_state_roots(job, agent_home)
    return observed[key]


def _read_row_state_roots(job=None, agent_home=None):
    """Return mutable dispatch-state roots for one registry row.

    The row's registry parent is canonical. ``launch_home/.dispatch`` is a
    bounded read-only fallback for attempts created before the state-root
    contract was unified. Fleet's packaged source root is never state
    authority.
    """

    home = agent_home or getattr(job, "_launch_home", None) or _registry_home()
    jobs = getattr(job, "_registry_path", None)
    if not jobs:
        # A row always carries its scanned registry path. Calls without a row
        # are compatibility helpers and must not become dependent on whatever
        # registry the observer process happened to inherit.
        jobs = os.path.join(str(home), ".dispatch", "jobs.log")
    try:
        candidates = tuple(str(path) for path in dispatch_state_roots(Path(home), jobs=jobs))
    except (OSError, TypeError, ValueError):
        legacy = os.path.join(str(home), ".dispatch")
        if jobs:
            canonical = os.path.dirname(os.path.realpath(jobs))
            return (canonical,) if canonical == legacy else (canonical, legacy)
        return (legacy,)
    # The row (or its home-derived default) owns exactly one write root; a
    # legacy/stable read-window fallback belongs to the dangling-registry
    # classifier (route.py's _route_state_roots), not to this profile/session
    # home lookup, which must stay pinned to the row's own registry.
    return candidates[:1]


def _codex_sessions_dirs_for_profile(profile, slug, job=None):
    return [
        os.path.join(root, "homes", "%s.%s" % (slug, profile), "sessions")
        for root in _row_state_roots(job)
    ]


def _codex_sessions_dir(profile=None, slug=None, job=None):
    actual_home = (getattr(job, "_registry_metadata", None) or {}).get("runtime_home") if job is not None else None
    if actual_home:
        return os.path.join(actual_home, "sessions")
    if profile and slug:
        return _codex_sessions_dirs_for_profile(profile, slug, job=job)[0]
    return os.path.join(_codex_home(), "sessions")


def _codex_sessions_dirs(cwd, profile=None, slug=None, job=None):
    """Return every session store that can own this Codex dispatch.

    Nested Codex conductors commonly launch a stage worker with a worktree-local
    CODEX_HOME. The registry records the worktree but not that inherited environment,
    so inspect the deterministic local projection before the Fleet process' own home.
    Profile jobs remain isolated to their explicit profile home.
    """
    actual_home = (getattr(job, "_registry_metadata", None) or {}).get("runtime_home") if job is not None else None
    if actual_home:
        return [os.path.join(actual_home, "sessions")]
    if profile and slug:
        return _codex_sessions_dirs_for_profile(profile, slug, job=job)

    candidates = []
    if cwd:
        candidates.append(os.path.join(cwd, ".dispatch", "codex-home", "sessions"))
    candidates.append(_codex_sessions_dir())

    result = []
    seen = set()
    for path in candidates:
        key = os.path.abspath(path)
        if key in seen:
            continue
        seen.add(key)
        result.append(path)
    return result


def _build_codex_rollout_index(jobs):
    """Build one root-scoped cwd/newest-mtime index for this dispatch collection."""
    roots = []
    seen_roots = set()
    for job in jobs:
        if getattr(job, "harness", None) != "codex" or not getattr(job, "cwd", None):
            continue
        if model.has_attempt_identity(vars(job)):
            continue
        row_kwargs = (
            {"job": job}
            if getattr(job, "_registry_path", None) or getattr(job, "_launch_home", None)
            else {}
        )
        for candidate in _codex_sessions_dirs(
            job.cwd, getattr(job, "profile", None), getattr(job, "slug", None), **row_kwargs
        ):
            root = os.path.abspath(candidate)
            if root in seen_roots:
                continue
            seen_roots.add(root)
            roots.append(root)

    result = {}
    parsed_files = {}
    for sessions_root in roots:
        by_cwd = result.setdefault(sessions_root, {})
        try:
            walker = os.walk(sessions_root)
            for root, _dirs, names in walker:
                for name in names:
                    if not (name.startswith("rollout-") and name.endswith(".jsonl")):
                        continue
                    path = os.path.join(root, name)
                    physical = os.path.realpath(path)
                    if physical not in parsed_files:
                        try:
                            cwd = _codex_transcript_cwd(path)
                            mtime = os.path.getmtime(path)
                        except OSError:
                            parsed_files[physical] = None
                        else:
                            parsed_files[physical] = (
                                (os.path.abspath(cwd), mtime)
                                if isinstance(cwd, str) and cwd else None
                            )
                    parsed = parsed_files[physical]
                    if parsed is None:
                        continue
                    cwd, mtime = parsed
                    newest = by_cwd.get(cwd)
                    if newest is None or mtime > newest:
                        by_cwd[cwd] = mtime
        except OSError:
            continue
    return result


def _codex_job_liveness(cwd, now, stale_min=15, profile=None, slug=None,
                        codex_index=None, job=None):
    if not cwd:
        return "unknown"
    newest = None
    if isinstance(codex_index, dict):
        wanted_cwd = os.path.abspath(cwd)
        for sessions in _codex_sessions_dirs(cwd, profile, slug, job=job):
            mtime = codex_index.get(os.path.abspath(sessions), {}).get(wanted_cwd)
            if mtime is not None and (newest is None or mtime > newest):
                newest = mtime
    else:
        actual_home = (getattr(job, "_registry_metadata", None) or {}).get("runtime_home") if job is not None else None
        if actual_home and not _native_home_admitted(job):
            return "unknown"
        for sessions in _codex_sessions_dirs(cwd, profile, slug, job=job):
            try:
                for root, _dirs, names in os.walk(sessions):
                    for name in names:
                        if not (name.startswith("rollout-") and name.endswith(".jsonl")):
                            continue
                        path = os.path.join(root, name)
                        if not _same_path(_codex_transcript_cwd(path) or "", cwd):
                            continue
                        mtime = os.path.getmtime(path)
                        if newest is None or mtime > newest:
                            newest = mtime
            except OSError:
                continue
    if newest is None:
        return "dead"
    return "working" if (now - newest) / 60.0 <= stale_min else "stale"


def _opencode_db():
    if str(_ROOT / "utilities") not in sys.path:
        sys.path.insert(0, str(_ROOT / "utilities"))
    import opencode_runtime
    return str(opencode_runtime.opencode_db_path())


def _opencode_to_seconds(ts):
    if ts is None:
        return 0.0
    return float(ts) / 1000.0 if ts > 10_000_000_000 else float(ts)


def _opencode_heartbeat_age(slug, now, job=None):
    if not slug:
        return None
    for root in _row_state_roots(job):
        path = os.path.join(root, "logs", slug + ".heartbeat")
        try:
            return (now - os.path.getmtime(path)) / 60.0
        except OSError:
            continue
    return None


def _opencode_job_liveness(cwd, now, stale_min=15, slug=None, job=None):
    if not cwd:
        return "unknown"
    if job is not None and not _native_home_admitted(job):
        return "unknown"
    db = _opencode_db()
    runtime_dir = (getattr(job, "_registry_metadata", None) or {}).get("opencode_runtime_dir") if job is not None else None
    if runtime_dir:
        db = os.path.join(runtime_dir, "data", "opencode", "opencode.db")
    if not os.path.exists(db):
        return "unknown"
    try:
        import opencode_runtime
        session_id = ""
        attempt_id = getattr(job, "attempt_id", None)
        registry_path = getattr(job, "_registry_path", None)
        if attempt_id and registry_path:
            try:
                from opencode_session_runtime import read_binding
                from types import SimpleNamespace
                session_id = read_binding(SimpleNamespace(
                    jobs=registry_path, parent_attempt_id=attempt_id, worktree=cwd))
            except Exception:
                session_id = ""
        if not session_id and job is not None:
            try:
                from opencode_server_log import bind_session
                session_id = bind_session(getattr(job, "log_file", None)) or ""
            except Exception:
                session_id = ""
        if session_id:
            observation = opencode_runtime.read_session_observation(session_id, db_path=db)
        else:
            candidates = opencode_runtime.list_session_candidates(cwd, db_path=db, limit=2)
            if len(candidates) != 1:
                observation = {"state": "unknown", "reason": "session-ambiguous-or-unobserved"}
            else:
                candidate = candidates[0]
                observation = opencode_runtime.read_session_observation(
                    candidate["id"], db_path=db, generation=candidate.get("generation"))
        if observation.get("state") != "observed":
            newest = None
        else:
            session = observation.get("session") or {}
            if session.get("directory") and not _same_path(session["directory"], cwd):
                return "unknown"
            stamp = session.get("time_updated") or 0
            for message in observation.get("messages") or ():
                stamp = max(stamp, message.get("updated") or message.get("created") or 0)
            newest = _opencode_to_seconds(stamp) if stamp else None
    except Exception:
        newest = None
    if newest:
        return "working" if (now - newest) / 60.0 <= stale_min else "stale"
    hb_age = _opencode_heartbeat_age(slug, now, job=job)
    if hb_age is not None and hb_age <= stale_min:
        return "working"
    return "unknown"


# F-15c: an `open` registry row with no transcript yet, within this startup grace window,
# is genuinely "not started" (queued) rather than dead — past the window with still no
# transcript, it's dead. Canonical value lives in model.JOB_QUEUED_GRACE_MIN (F-25 removed
# the constant duplication); re-exported here for existing callers.
_QUEUED_GRACE_MIN = model.JOB_QUEUED_GRACE_MIN


def _job_transcript_signal(job, now, codex_index=None):
    """tier-3 evidence only: what the transcript/rollout/db mtime says, per harness.
    Returns working | stale | dead | unknown. No judgment — that is classify_job's job."""
    if job.harness == "codex":
        return _codex_job_liveness(
            job.cwd, now, profile=job.profile, slug=job.slug,
            codex_index=codex_index, job=job,
        )
    if job.harness == "opencode":
        return _opencode_job_liveness(job.cwd, now, slug=job.slug, job=job)
    return _job_liveness(job.cwd, now, profile=job.profile, slug=job.slug, job=job)


def _attempt_state_record(job, bucket):
    """Read one bounded attempt record from row-authoritative state roots."""

    attempt_id = getattr(job, "attempt_id", None)
    if not attempt_id or bucket not in {"heartbeats", "watchdog"}:
        return None
    # Heartbeat, terminal and stall classifiers consume the same observed
    # record, with independent mutable return values. Controls outside this
    # explicit collection scope still read the file on every call.
    return _observed_attempt_state_record(
        attempt_id, bucket, tuple(_row_state_roots(job)),
        (open, json.load, json.loads, os.path.realpath, os.path.islink,
         os.path.getsize, os.path.commonpath))


@observe_once
def _observed_attempt_state_record(attempt_id, bucket, roots, _reader_policy):
    name = str(attempt_id).replace("/", "_") + ".json"
    for root in roots:
        directory = os.path.realpath(os.path.join(root, bucket))
        raw_path = os.path.join(directory, name)
        path = os.path.realpath(raw_path)
        try:
            if os.path.commonpath((directory, path)) != directory or os.path.islink(raw_path):
                continue
            if os.path.getsize(path) > 8192:
                continue
            with open(path, encoding="utf-8") as handle:
                value = json.load(handle)
        except (OSError, ValueError):
            continue
        if isinstance(value, dict):
            return value
    return None


def _attempt_heartbeat(job):
    """Read the bounded SD-58 record for one exact attempt, if present."""
    return _attempt_state_record(job, "heartbeats")


def _attempt_terminal_observation(job):
    attempt_id, route_id, route_node = job.attempt_id, job.route_id, job.route_node
    if not attempt_id or not route_id or not route_node:
        return None
    value = _attempt_state_record(job, "watchdog")
    if not isinstance(value, dict) or not value.get("terminal_action"):
        return None
    return {
        **value,
        "attempt_id": attempt_id,
        "route_id": route_id,
        "route_node": route_node,
    }


def _attempt_stall_attention(job):
    """Read an exact retained advisory; Fleet never advances its observer."""
    value = _attempt_state_record(job, "watchdog")
    stall = value.get("stall_observation") if isinstance(value, dict) else None
    route_id = getattr(job, "route_id", None) or getattr(job, "owner_route_id", None)
    route_node = getattr(job, "route_node", None) or ("_owner" if getattr(job, "worker_type", None) == "owner" else None)
    if (not isinstance(stall, dict) or stall.get("state") not in {"stalled", "unknown"}
            or stall.get("attempt_id") != getattr(job, "attempt_id", None)
            or stall.get("route_id") != route_id
            or stall.get("route_node") != route_node):
        return None
    delivery_id = stall.get("delivery_id")
    digest = stall.get("notice_digest")
    owner_attempt_id = stall.get("delivery_owner_attempt_id")
    storage = stall.get("delivery_recipient_thread_id")
    recipient_digest = stall.get("delivery_recipient_digest")
    recipient_kind = stall.get("delivery_recipient_kind")
    registry = Path(getattr(job, "_registry_path", ""))
    if (not all(isinstance(value, str) and value for value in (
            delivery_id, digest, owner_attempt_id, storage, recipient_digest, recipient_kind))
            or not re.fullmatch(r"delivery-[0-9a-f]{64}", delivery_id)
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest)
            or not re.fullmatch(r"[0-9a-f]{64}", recipient_digest)
            or len(storage) > 512 or any(ord(char) < 32 for char in storage)
            or not registry.is_absolute()):
        return None
    try:
        import dispatch_pending_delivery as pending
        record = pending.read(registry.parent, storage, delivery_id)
        receipt = (record or {}).get("receipt")
        if (not record or not isinstance(receipt, dict)
                or record.get("delivery_id") != delivery_id
                or record.get("receipt_digest") != digest
                or record.get("recipient_digest") != recipient_digest
                or recipient_digest != pending.recipient_digest(storage)
                or record.get("recipient_kind") != recipient_kind
                or receipt.get("owner_attempt_id") != owner_attempt_id
                or receipt.get("recipient_thread_id") != storage
                or receipt.get("pending_delivery_id") != delivery_id
                or receipt.get("reason") != "attempt-stalled"
                or job.attempt_id not in (receipt.get("monitored_attempt_ids") or [])):
            return None
        import dispatch_supervision
        if not _notice_current_in_pass(dispatch_supervision, record, delivery_id, digest,
                                       recipient_digest):
            return None
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        return None
    result = {key: stall.get(key) for key in (
        "state", "reason", "attempt_id", "route_id", "route_node",
        "execution_state", "execution_reason", "last_progress_at", "quiet_windows",
        "observed_at", "episode_id", "delivery_id", "notice_digest")}
    result["observed_at"] = time.time()
    return result


def _notice_current_in_pass(supervision, record, delivery_id, digest, recipient_digest):
    """One currency verdict per exact delivery record in one collection pass.

    Several monitored attempts point at the same stall delivery. Its receipt
    (identified by delivery, receipt digest and recipient) is evaluated once
    per pass; the next pass evaluates it again. A raised verdict is shared too.
    The verdict is that pass's snapshot (see ``_stall_observation_for_notice``): a display input,
    never the verdict a carrier or hook acts on, which asks ``notice_is_current`` itself.
    """
    from ..pass_scope import cached

    def evaluate():
        try:
            return True, supervision.notice_is_current(record)
        except Exception as exc:  # noqa: BLE001 -- re-raised to every reader below
            return False, exc

    ok, value = cached(("notice-current", delivery_id, digest, recipient_digest,
                        record.get("receipt_digest")), evaluate)
    if not ok:
        raise value
    return value


def _parent_extinction_rows(paths, parent_ids=None):
    """Read one bounded registry snapshot for exact parent-proof lookups.

    The first registry containing an attempt owns that attempt, but duplicate
    rows inside that registry remain visible so the proof resolver can reject
    ambiguity instead of silently selecting the last row.
    """
    if parent_ids is not None and not parent_ids:
        return ()
    rows, seen = {}, set()
    for path in paths:
        try:
            parsed = parsed_registry_rows(path)
        except OSError:
            continue
        derived = _registry_derived_index(path, parsed)
        per_path = derived["all_by_attempt"]
        candidates = per_path
        if parent_ids is not None:
            selected = set(parent_ids).intersection(per_path)
            for parent in parent_ids:
                selected.update(derived['children_by_parent'].get(parent, ()))
            candidates = sorted(selected, key=derived['attempt_positions'].__getitem__)
        for attempt_id in candidates:
            if attempt_id in seen:
                continue
            evidence = per_path[attempt_id]
            # The resolver reads only the exact parent and its siblings for
            # route conflicts. Keep every duplicate of those attempts, with
            # first-registry precedence even for attempts excluded here.
            rows[attempt_id] = tuple((fields, dict(meta)) for fields, meta in evidence)
        # Even an unselected earlier record owns precedence over a later file.
        seen.update(per_path)
    return tuple(item for evidence in rows.values() for item in evidence)


def _dispatch_liveness(job, now, track=True, codex_index=None):
    """Job → state string. Signature/return preserved; the verdict now comes from the
    single F-25 classifier. Stamps `job.state_evidence` as a side effect.

    track=False skips the cross-tick tracker (and thus hysteresis): used when the call is
    only deriving EVIDENCE for another row, so a row that is about to be dropped never
    leaves a tracker entry behind.
    """
    is_loop = job.source == "proc" and job.key in _LOOP_KEYS
    pid_alive = None
    proc_start_match = None
    actual_proc_start = None
    if job.pid is not None:
        visible = (procscan.pid_visible(job.pid) if sys.platform == "darwin"
                   else os.path.exists("/proc/%s" % job.pid))
        if not visible:
            pid_alive = False
            proc_start_match = False if job.proc_start else None
        elif job.proc_start:
            observed_start = procscan.read_proc_start(job.pid)
            if observed_start is not None:
                actual_proc_start = str(observed_start)
                pid_alive = True
                proc_start_match = str(observed_start) == str(job.proc_start)
    terminal_observation = _attempt_terminal_observation(job)
    common_observation = None
    registry_metadata = getattr(job, "_registry_metadata", None)
    if (
        isinstance(registry_metadata, dict)
        and job.attempt_contract_status == "current"
        and job.registered_worker is True
    ):
        log_file = getattr(job, "_log_file", None)
        terminal_seen = bool(terminal_observation) or bool(log_file) and _stat_memo(
            _TERMINAL_ENVELOPE_CACHE, log_file, terminal_envelope_observed
        )
        registry_path = getattr(job, "_registry_path", None)
        phase = ""
        if (
            registry_path
            and job.dispatch_depth == 1
            and job.worker_type == "owner"
            and job.attempt_id
        ):
            state = read_supervisor_phase_state(
                dispatch_state_root(registry_path)
                / "supervisor-state"
                / f"{job.attempt_id}.json",
                job.attempt_id,
            )
            phase = state.phase if state is not None else ""
            common_observation = observed_supervised_owner_liveness(
                registry_path,
                job.status,
                registry_metadata,
                supervisor_phase=phase,
                terminal_envelope=terminal_seen,
            )
        else:
            common_observation = observed_attempt_liveness(
                job.status,
                registry_metadata,
                terminal_envelope=terminal_seen,
            )
    ev_in = {
        "source": job.source,
        "key": job.key,
        "is_loop": is_loop,
        "harness": job.harness,
        "status": job.status,
        "elapsed_min": job.elapsed_min,
        "slug": job.slug,
        "pid": job.pid,
        "proc_start": job.proc_start,
        "pid_scope": job.pid_scope,
        "pid_authoritative": bool(
            job.pid is not None
            and (
                job.source == "proc"
                or job.pid_scope != "namespace-local"
                or bool(job.pid_identity_source)
            )
        ),
        "pid_identity_source": job.pid_identity_source,
        "pid_local": job.pid_local,
        "pid_local_start": job.pid_local_start,
        "pid_host": job.pid_host,
        "pid_host_start": job.pid_host_start,
        "pid_host_ns": job.pid_host_ns,
        "pid_ns": job.pid_ns,
        "pid_observer_ns": job.pid_observer_ns,
        "pid_host_proof": job.pid_host_proof,
        "pgid": job.pgid,
        "actual_proc_start": actual_proc_start,
        "pid_alive": pid_alive,
        "proc_start_match": proc_start_match,
        "attempt_id": job.attempt_id,
        "route_id": job.route_id,
        "route_node": job.route_node,
        "registry_transition": {"status": job.status},
        "heartbeat": _attempt_heartbeat(job),
        "terminal_observation": terminal_observation,
        "observed_liveness": (
            {
                "state": common_observation.state,
                "reason": common_observation.reason,
                "process_state": common_observation.process_state,
                "process_reason": common_observation.process_reason,
            }
            if common_observation
            else None
        ),
        "parent_extinction": getattr(job, "_parent_extinction", None),
        # A loop proc row is decided by tier-2 evidence; skip the mtime probe entirely
        # (it was never consulted on that path pre-F-25 either).
        "transcript": (
            None if is_loop or model.has_attempt_identity(vars(job)) else _job_transcript_signal(
                job, now, codex_index=codex_index
            )
        ),
        "proc_liveness": getattr(job, "_proc_liveness", None),
        "exec_child": getattr(job, "exec_child", None),
        "runtime_activity": getattr(job, "_runtime_activity", None),
        "runtime_session_id": getattr(job, "_runtime_session_id", None),
        "row_terminal_mismatch": bool(getattr(job, "row_terminal_mismatch", False)),
    }
    state, evidence = model.classify_job(ev_in, now,
                                         key=("j", job.slug) if track else None)
    job.state_evidence = evidence
    if (common_observation and common_observation.process_state == "live"
            and isinstance(registry_metadata, dict)
            and tagged_residue_receipt(registry_metadata)):
        # The worker finished but left a tagged process running: say which one
        # so a person knows what to stop. The state itself is not changed.
        pids = residue_live_pids(registry_metadata)
        if pids:
            job.residue_pids = list(pids[:4])
            job.state_evidence = {**evidence, "residue_pids": job.residue_pids}
    if common_observation and common_observation.state == "reconcile-needed":
        job.stage = "reconcile-needed"
        job.note = "reconcile-needed"
    elif common_observation and common_observation.state == "parked-supervised":
        job.stage = "parked-supervised"
        job.note = "parked-supervised"
        if registry_path and job.attempt_id:
            observation = read_join_observation(
                Path(registry_path), {"parent_attempt_id": job.attempt_id}, now=now
            )
            if observation.get("state") == "attention":
                job.stage = "supervision-attention"
                job.note = "process-unverifiable"
                job.state_evidence = {**evidence, "join_observation": observation}
                return "blocked"
    return state


# --- jobs.log path ---
def _registry_home():
    """Canonical dispatch-registry home — reproduces utilities/agent-home.sh resolution
    (AGENT_HOME → CLAUDE_HOME → $HOME/hearting → legacy $HOME/agent_setting → ~/.claude). Holds
    .dispatch/jobs.log and .dispatch/homes/ (profile masked homes). Distinct from the
    runtime telemetry home (_proj_home). See core/OPERATIONS.md §5.10."""
    h = os.environ.get("AGENT_HOME") or os.environ.get("CLAUDE_HOME")
    if h:
        return h
    return str(resolve_agent_home())


def _jobs_path(override=None):
    if override:
        return override
    env = os.environ.get("AGENT_DISPATCH_JOBS")
    if env:
        return env
    home = _registry_home()
    try:
        return str(dispatch_state_roots(Path(home))[0] / "jobs.log")
    except (OSError, TypeError, ValueError):
        # A packaged/minimal environment missing HOME/XDG_STATE_HOME/
        # HARNESS_STATE_ROOT cannot resolve the stable per-user root; fall back
        # to the legacy home-relative default so Fleet degrades instead of
        # raising out of a read-only scan.
        return os.path.join(str(home), ".dispatch", "jobs.log")


def _opencode_config_home():
    """OpenCode global config home (docs/INSTALL_LAYOUT.md target layout)."""
    return os.path.expanduser("~/.config/opencode")


def _registry_file(path):
    """Only absence is an empty source; inaccessible registry paths fail observation."""
    try:
        return stat.S_ISREG(os.stat(path).st_mode)
    except FileNotFoundError:
        return False


def _installed_registry_paths():
    """Installed per-runtime-home dispatch registries that exist as files.

    An activated harness install roots its agent home at `<runtime-home>/.harness/`
    (docs/INSTALL_LAYOUT.md activation record), so that install's SD-49 canonical registry
    is `<runtime-home>/.harness/dispatch/jobs.log`, NOT the maintainer checkout's
    `<agent-home>/.dispatch/jobs.log`. A managed Codex parent therefore registers its
    dispatch children under ~/.codex/.harness/; without reading these, fleet reports
    jobs=0 and — because the worker session row is hidden as a dispatch child
    (collectors/__init__.py:_mark_dispatch_child_sessions) — the whole dispatch
    disappears from the screen (user 2026-07-29: "분사 세션이 fleet에 안 보여").
    Read-only and existence-gated: a runtime that was never activated adds nothing.
    """
    out = []
    for home in (_codex_home(), _proj_home(), _opencode_config_home()):
        if not home:
            continue
        path = os.path.join(home, ".harness", "dispatch", "jobs.log")
        if _registry_file(path):
            out.append(path)
    return out


def _is_versioned_source_home(path):
    """Whether ``path`` is an activated immutable release directory."""

    try:
        resolved = Path(path).expanduser().resolve(strict=False)
    except (OSError, TypeError, ValueError):
        return False
    return resolved.parent.name == "releases" and resolved.parent.parent.name == "hearting"


def _candidate_jobs_paths(override=None):
    """Dispatch registries to read, in precedence order.

    Explicit override/env means the caller intentionally selected one registry. The default
    path follows the neutral <agent-home> resolution, then adds legacy ~/.claude only when
    it is a distinct existing file, then every installed per-runtime-home registry that
    exists. This keeps old long-running drill/Claude jobs visible during migration and
    surfaces installed-harness dispatch, without duplicating rows for normal projected
    installs.
    """
    if override:
        return [override]
    env = os.environ.get("AGENT_DISPATCH_JOBS")
    if env:
        return [env]
    default = _jobs_path()
    # A packaged AGENT_HOME is versioned source. It must never become mutable
    # registry authority merely because Fleet was launched from that release.
    default_home = Path(default).expanduser().parent.parent
    paths = [] if _is_versioned_source_home(default_home) else [default]
    legacy = os.path.expanduser("~/.claude/.dispatch/jobs.log")
    if legacy and not any(_same_path(legacy, path) for path in paths) and _registry_file(legacy):
        paths.append(legacy)
    paths.extend(_installed_registry_paths())
    if not paths:
        # Keep a deterministic, harmless read candidate for a fresh install;
        # the scanner treats a missing legacy file as empty.
        paths.append(legacy)
    result = []
    seen = set()
    for path in paths:
        key = os.path.realpath(path)
        if key in seen:
            continue
        seen.add(key)
        result.append(path)
    return result


def human_gate_registry_paths(override=None):
    """Exact read-only registry candidates for route-bound human-gate observation."""
    return tuple(_candidate_jobs_paths(override))


# --- job liveness = transcript mtime (dispatch-liveness.sh reuse, PRD §7) ---
def _proj_home():
    """Runtime telemetry home (projects/sessions/.statusline) — Claude Code config dir.
    DISTINCT from the registry home (_registry_home): telemetry dirs live only here, not
    under Hearting. CLAUDE_CONFIG_DIR override honored, else ~/.claude."""
    return os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")


_CLAUDE_STREAM_TAIL_BYTES = 512 * 1024
_CLAUDE_STREAM_HEAD_BYTES = 64 * 1024
_CLAUDE_SUPERVISOR_HEAD_BYTES = 64 * 1024
_CLAUDE_SUBAGENT_SCAN_BYTES = 8 * 1024 * 1024
_CLAUDE_STREAM_CACHE = {}       # path -> ((mtime_ns, size, dev, ino), parsed)
_CODEX_ATTEMPT_CACHE = {}       # path -> ((mtime_ns, size, dev, ino), parsed)
_OPENCODE_ATTEMPT_CACHE = {}    # path -> ((mtime_ns, size, dev, ino), parsed)
# The attempt logs a pass reads are those of the jobs ``_job_selection`` selects (an open or live
# attempt, a recent one, a dead owner inside its window), not every registry attempt: a finished
# attempt older than that is no job at all. The FIFO bound only has to exceed that selected set, so
# a smaller bound would evict an entry before its next hit; 4,096 is well above it and unchanged.
_ATTEMPT_PARSE_CACHE_LIMIT = 4096


def _owned_attempt_log_path(job):
    """Fleet adapter for the portable shared exact-path validator."""
    return _shared_owned_attempt_log_path(job, fallback_home=_registry_home())


def _owned_claude_stream_path(job):
    """Return one current-attempt Claude stream log, or fail closed."""
    if getattr(job, "harness", None) != "claude":
        return None
    return _owned_attempt_log_path(job)


def _attempt_summary_sid(job):
    attempt_id = getattr(job, "attempt_id", None)
    if not isinstance(attempt_id, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", attempt_id):
        return None
    return "dispatch-" + attempt_id


def _note_home_view(job, jobs_path=None):
    """Admit a displayed native home; mark an actual retention candidate.

    A candidate's marker (at most one write per home per five minutes) keeps
    retention from detaching it during a read. An admitted read using a cached
    marker retains at least 55 minutes of the one-hour view window. Excluded
    homes need no retention writes.
    Only displayed rows call this, so dropped historical rows never pin a home.
    """
    home = (getattr(job, "_registry_metadata", None) or {}).get("runtime_home")
    registry = getattr(job, "_registry_path", None) or jobs_path
    if not home:
        return True
    if not registry or _note_worker_home_view is None:
        return False
    try:
        return bool(_note_worker_home_view(registry, home))
    except Exception:
        return False


def _native_home_admitted(job):
    """Revalidate at the read site, including direct detail/enricher calls."""
    return _note_home_view(job)


def _enrich_attempt_summary(job, fast_first=False):
    """Attach an attempt-owned summary sidecar produced by dispatch.

    A registered job does not always materialize as a separately collectible
    ``Session``.  The exact attempt log is still a conversational transcript, so
    expose its exact path for attribution and read the dispatch owner's sidecar
    under an attempt-scoped key. Fleet never starts the producer. This never
    guesses by cwd or pid and therefore cannot borrow another child's NOW.

    Basic live snapshots retain the small exact summary sidecar: NOW is basic
    state, not campaign detail. ``fast_first`` defers the title only.
    """
    path = _owned_attempt_log_path(job)
    sid = _attempt_summary_sid(job)
    if path is None or sid is None:
        return
    job._transcript_path = path
    job._summary_sid = sid
    try:
        from .. import titles
        if not fast_first and not getattr(job, "title", None):
            job.title = titles.fresh_title(sid, harness=job.harness)
        if not getattr(job, "summary", None):
            job.summary, job.summary_ts = titles.fresh_summary_with_ts(sid, harness=job.harness)
            if not job.summary and getattr(job, "_native_now", None):
                job.summary, job.summary_ts = job._native_now
    except Exception:
        pass


def _counter(value):
    if (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value >= 0):
        return int(value)
    return None


def _shell_command_label(command):
    """Return one privacy-minimal executable label, never the full command."""
    return _shell_summary(command)[0]


def _tool_label(name, tool_input=None, command=None):
    if name in ("Bash", "bash", "command_execution", "exec"):
        raw = command
        if raw is None and isinstance(tool_input, dict):
            raw = tool_input.get("command")
        return _shell_command_label(raw) or name
    return str(name)[:48] if isinstance(name, str) and name else None


# What a tool call acts on reaches the public model only as an allow-listed summary:
# a file tool's path, or a shell command's executable and at most one first argument
# that is either an action listed for that executable in ``_KNOWN_ACTIONS`` or a file in
# the worktree. A word's shape never admits it (``mysql secretword`` shows ``mysql``).
# No other argument, option value,
# assignment, quoted text, heredoc, pipe tail or URL is carried, and nothing the worker
# wrote in its own words is either (masking free text cannot be made complete).
_FILE_TOOLS = frozenset({"read", "edit", "write", "multiedit", "notebookedit", "notebookread"})
_FILE_FIELDS = ("file_path", "notebook_path", "filePath", "path")
_SHELL_WRAPPERS = frozenset({"sh", "bash", "zsh", "dash"})
_SHELL_PREFIXES = frozenset({"env", "command", "sudo", "nohup", "exec", "time"})
# Commands that only set up the shell for the next one (``cd x && cmd``).
_SHELL_SETUP = frozenset({"cd", "pushd", "popd", "set", "export", "unset", "source", ".",
                          "umask", "shopt", "trap", "true", ":"})
_EXECUTABLE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,31}")
# The only first arguments carried as an action: an executable listed here and a word that
# equals one of its actions exactly. Anything else shows only the executable name.
_KNOWN_ACTIONS = {
    "git": frozenset({"status", "diff", "add", "commit", "push", "pull", "fetch", "merge",
                      "rebase", "checkout", "switch", "log", "worktree", "stash", "show",
                      "branch", "restore", "reset", "tag", "clone", "init", "remote",
                      "cherry-pick", "revert", "blame", "grep", "rev-parse", "ls-files"}),
    "gh": frozenset({"pr", "run", "issue", "api", "repo", "release", "workflow"}),
    "cargo": frozenset({"build", "test", "check", "run", "clippy", "fmt"}),
    "npm": frozenset({"install", "ci", "run", "test", "exec"}),
    "pnpm": frozenset({"install", "run", "test", "add", "exec"}),
    "yarn": frozenset({"install", "run", "test", "add"}),
    "pip": frozenset({"install", "uninstall", "list", "show", "freeze"}),
    "pip3": frozenset({"install", "uninstall", "list", "show", "freeze"}),
    "uv": frozenset({"install", "run", "sync", "pip", "add", "venv"}),
    "docker": frozenset({"build", "run", "ps", "exec", "logs", "pull", "push", "compose",
                         "images"}),
    "kubectl": frozenset({"get", "apply", "describe", "logs", "delete"}),
    "go": frozenset({"build", "test", "run", "vet"}),
    "make": frozenset(),
    "hearting": frozenset({"run"}),
}
_PATH_LIKE = re.compile(r"(?=[^-])[A-Za-z0-9._/+-]{1,240}")
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_SHELL_OPERATORS = ";&|<>()"


def _shell_words(line):
    try:
        lexer = shlex.shlex(line, posix=True, punctuation_chars=_SHELL_OPERATORS)
        lexer.whitespace_split = True
        lexer.commenters = ""
        return list(lexer)
    except (ValueError, TypeError):
        return None


def _shell_summary(command, depth=0):
    """``(executable, first_argument)`` of the command a shell call runs, else ``(None, None)``.

    The argument is only a candidate (a listed action or a path-shaped word); the public
    boundary keeps a path only when it names a file in the worktree. Unclear input yields
    less: an unparsable line, a heredoc or anything past the first command stops the read.
    """
    if not isinstance(command, str) or len(command) > 16384 or depth > 2:
        return None, None
    for line in command.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        words = _shell_words(line)
        if not words:
            return None, None
        segment = []
        for word in words + [";"]:
            if word and all(char in _SHELL_OPERATORS for char in word):
                if word.startswith("<") or word.startswith(">") or word.startswith("("):
                    if segment:
                        break       # a redirect or heredoc ends what is read of this command
                    return None, None
                if segment:
                    exe, arg = _segment_summary(segment, depth)
                    if exe == "":
                        segment = []
                        if word in ("&&", ";", "||"):
                            continue
                        return None, None
                    return exe, arg
                if word not in ("&&", ";", "||"):
                    return None, None
                continue
            segment.append(word)
        if segment:
            exe, arg = _segment_summary(segment, depth)
            if exe != "":
                return exe, arg
        if "<<" in line:
            return None, None
    return None, None


def _segment_summary(words, depth):
    """One simple command's ``(exe, arg)``; ``("", None)`` for a setup-only command."""
    words = list(words)
    while words and (_ASSIGNMENT.match(words[0]) or words[0] in _SHELL_PREFIXES):
        words.pop(0)
    if not words:
        return "", None
    exe = os.path.basename(words[0])
    if exe in _SHELL_SETUP:
        return "", None
    if exe in _SHELL_WRAPPERS and len(words) >= 3 and re.fullmatch(r"-[a-z]*c", words[1]):
        return _shell_summary(words[2], depth + 1)
    if not _EXECUTABLE.fullmatch(exe):
        return None, None
    arg = words[1] if len(words) > 1 else None
    if arg is not None and not (_known_action(exe, arg)
                                or ("://" not in arg and _PATH_LIKE.fullmatch(arg))):
        arg = None
    return exe, arg


def _known_action(exe, arg):
    return isinstance(arg, str) and arg in _KNOWN_ACTIONS.get(exe, ())


def _tool_subject(name, tool_input=None, command=None):
    """The allow-listed subject of one tool call, kept in the parse result until the job's
    worktree is known: ``{"path"}`` for a file tool, ``{"exe", "arg"}`` for a shell call."""
    lowered = name.lower() if isinstance(name, str) else ""
    if lowered in ("bash", "command_execution", "exec", "shell") or command is not None:
        raw = command if command is not None else (
            tool_input.get("command") if isinstance(tool_input, Mapping) else None)
        exe, arg = _shell_summary(raw)
        return {"exe": exe, "arg": arg} if exe else {}
    if lowered in _FILE_TOOLS and isinstance(tool_input, Mapping):
        path = next((tool_input[key] for key in _FILE_FIELDS
                     if isinstance(tool_input.get(key), str) and tool_input[key].strip()), None)
        if path and len(path) <= 4096 and path.isprintable():
            return {"path": path.strip()}
    return {}


def _in_worktree(path, cwd):
    """``path`` relative to the worktree ``cwd`` when it lies inside it, else None."""
    if not cwd or not isinstance(path, str):
        return None
    root = os.path.normpath(cwd)
    full = os.path.normpath(path if os.path.isabs(path) else os.path.join(root, path))
    if full != root and full.startswith(root.rstrip("/") + "/"):
        return os.path.relpath(full, root)
    return None


def _public_tool(tool, cwd):
    """The public form of one parsed tool call: ``{"name", "target"?, "since"?}`` only."""
    if not isinstance(tool, Mapping) or not isinstance(tool.get("name"), str):
        return None
    out = {"name": tool["name"][:48]}
    target = None
    path = tool.get("path")
    if isinstance(path, str):
        target = _in_worktree(path, cwd) or os.path.basename(path.rstrip("/")) or None
    exe = tool.get("exe")
    if isinstance(exe, str) and _EXECUTABLE.fullmatch(exe):
        arg = tool.get("arg")
        if isinstance(arg, str) and not _known_action(exe, arg):
            relative = _in_worktree(arg, cwd)
            arg = (relative if relative and os.path.isfile(os.path.join(cwd, relative))
                   and _PATH_LIKE.fullmatch(relative) else None)
        words = ([] if exe == out["name"] else [exe]) + ([arg] if isinstance(arg, str) else [])
        target = " ".join(words) or None
    if target and target != out["name"] and target.isprintable():
        out["target"] = target[:120]
    since = tool.get("since")
    if isinstance(since, (int, float)) and not isinstance(since, bool) and math.isfinite(since):
        out["since"] = since
    return out


def _job_activity(job, exec_tool, last_tool, observed=True):
    """Attach the open and the last finished tool call in their public form, and record
    that this job's own native activity was read (the only ground for "no tool")."""
    cwd = (getattr(job, "cwd", None) or "").rstrip("/") or None
    job.exec_tool = _public_tool(exec_tool, cwd)
    done = _public_tool(last_tool, cwd)
    job.last_tool = {key: done[key] for key in ("name", "target") if key in done} if done else None
    job._tool_observed = bool(observed)


def _tool_call(label, name=None, tool_input=None, stamp=None, command=None):
    """One parsed tool call: its label, allow-listed subject and native start time."""
    tool = {"name": label, **_tool_subject(name, tool_input, command)}
    since = shell_jobs.parse_time(stamp)
    if since is not None:
        tool["since"] = since
    return tool


def _codex_tool_call(label, command, stamp=None):
    return _tool_call(label, "command_execution", stamp=stamp, command=command)


def _supervised_claude_transcript(job, receipt_path):
    """Resolve one supervisor-announced transcript, never a cwd/session neighbour.

    A supervised Claude owner writes a receipt stream whose first row binds the exact
    runtime session to the exact worktree.  Accept only that shape, require it to agree
    with the attempt-owned job cwd, and construct the single canonical project path.
    Missing, malformed, repeated, or mismatched announcements fail closed.
    """
    try:
        with open(receipt_path, "rb") as stream:
            raw = stream.read(_CLAUDE_SUPERVISOR_HEAD_BYTES)
    except OSError:
        return None, None
    rows = []
    for line in raw.decode("utf-8", "replace").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except Exception:
            return None, None
        if not isinstance(row, dict):
            return None, None
        rows.append(row)
    if not rows or rows[0].get("type") != "dispatch.supervisor.session":
        return None, None
    announcements = [
        row for row in rows if row.get("type") == "dispatch.supervisor.session"
    ]
    if len(announcements) != 1:
        return None, "multiple-supervisor-session-events"
    announcement = announcements[0]
    session_id = announcement.get("session_id")
    announced_cwd = announcement.get("cwd")
    job_cwd = getattr(job, "cwd", None)
    runtime_home = (getattr(job, "_registry_metadata", None) or {}).get("runtime_home")
    transcript, reason = resolve_session_transcript(
        session_id, announced_cwd, expected_cwd=job_cwd,
        runtime_home=runtime_home or _proj_home(),
    )
    return (str(transcript), None) if transcript else (None, reason)


def _parse_claude_stream_tail(path):
    """Read one bounded exact-attempt tail for identity, context, and open tool.

    "No tool" (``tool_observed``) is settled only when the whole file was read. Past an
    unread middle the only tool state shown is a call opened in the tail whose close never
    follows; calls opened or closed in the head are not carried across the gap, and an
    empty or gapped log settles no "no tool" (a sub-agent's rows can fill the tail while
    the parent's call stays open).
    """
    try:
        st = os.stat(path)
    except OSError:
        return None
    cache_key = (st.st_mtime_ns, st.st_size, st.st_dev, st.st_ino)
    cached = _CLAUDE_STREAM_CACHE.get(path)
    if cached and cached[0] == cache_key:
        return cached[1]
    disk_key = parse_cache.key("claude-attempt", path, cache_key,
                               (_CLAUDE_STREAM_HEAD_BYTES, _CLAUDE_STREAM_TAIL_BYTES,
                                _CLAUDE_SUPERVISOR_HEAD_BYTES, "native-context-policy-v2", "tool-subject-v4"))
    parsed = parse_cache.load(disk_key)
    if isinstance(parsed, dict):
        _CLAUDE_STREAM_CACHE[path] = (cache_key, parsed)
        if len(_CLAUDE_STREAM_CACHE) > _ATTEMPT_PARSE_CACHE_LIMIT:
            _CLAUDE_STREAM_CACHE.pop(next(iter(_CLAUDE_STREAM_CACHE)))
        return parsed
    tail_start = st.st_size
    try:
        with open(path, "rb") as stream:
            head = stream.read(_CLAUDE_STREAM_HEAD_BYTES)
            tail = b""
            if st.st_size > len(head):
                tail_start = max(len(head), st.st_size - _CLAUDE_STREAM_TAIL_BYTES)
                stream.seek(tail_start)
                tail = stream.read(_CLAUDE_STREAM_TAIL_BYTES)
    except OSError:
        return None
    gap = tail_start > len(head)
    if not gap:
        # Head and tail are contiguous: read them as one, so no row at the seam is lost.
        head, tail = head + tail, b""
    head_lines = head.decode("utf-8", "replace").splitlines()
    if gap and head_lines and not head.endswith(b"\n"):
        head_lines.pop()  # the last head item may be a partial JSON line
    tail_lines = tail.decode("utf-8", "replace").splitlines()
    if gap and tail_lines:
        tail_lines = tail_lines[1:]  # the first tail item may be a partial JSON line
    lines = head_lines + tail_lines
    tail_from = len(head_lines) if gap else None
    session_ids = set()
    latest_usage = None
    latest_model = None
    latest_result_usage = None
    runtime_version = None
    model_windows = {}
    model_max_output = {}
    open_tools = {}
    last_tool = None
    rows = 0
    for index, line in enumerate(lines):
        if index == tail_from:
            open_tools.clear()   # a head call may have closed in the unread middle
            last_tool = None
        try:
            payload = json.loads(line)
        except Exception:
            continue
        if not isinstance(payload, dict):
            continue
        rows += 1
        sid = payload.get("session_id") or payload.get("sessionId")
        if isinstance(sid, str) and sid:
            session_ids.add(sid)
        row_type = payload.get("type")
        message = payload.get("message")
        if row_type == "system" and payload.get("subtype") == "init":
            if isinstance(payload.get("model"), str) and payload["model"].startswith("claude-"):
                latest_model = payload["model"]
            if isinstance(payload.get("claude_code_version"), str):
                runtime_version = payload["claude_code_version"][:32]
        if row_type == "assistant" and isinstance(message, dict):
            usage = message.get("usage")
            if isinstance(usage, dict):
                latest_usage = usage
            if isinstance(message.get("model"), str) and message["model"].startswith("claude-"):
                latest_model = message["model"]
            content = message.get("content")
            if isinstance(content, list):
                for item in content:
                    if not isinstance(item, dict) or item.get("type") != "tool_use":
                        continue
                    tool_id = item.get("id")
                    label = _tool_label(item.get("name"), item.get("input"))
                    if isinstance(tool_id, str) and label:
                        # Raw here; only the open and the last finished call are summarized.
                        open_tools[tool_id] = (label, item.get("name"), item.get("input"),
                                               payload.get("timestamp"))
        elif row_type == "user" and isinstance(message, dict):
            content = message.get("content")
            if isinstance(content, list):
                for item in content:
                    if isinstance(item, dict) and item.get("type") == "tool_result":
                        done = open_tools.pop(item.get("tool_use_id"), None)
                        last_tool = done or last_tool
        elif row_type == "result":
            usage = payload.get("usage")
            if isinstance(usage, dict):
                latest_result_usage = usage
            model_usage = payload.get("modelUsage")
            if isinstance(model_usage, dict):
                for model_id, values in model_usage.items():
                    if not isinstance(model_id, str) or not isinstance(values, dict):
                        continue
                    window = _counter(values.get("contextWindow"))
                    if window:
                        model_windows[model_id] = window
                    max_output = _counter(values.get("maxOutputTokens"))
                    if max_output:
                        model_max_output[model_id] = max_output
    window = model_windows.get(latest_model)
    max_output = model_max_output.get(latest_model)
    active = None
    if latest_usage is not None:
        parts = [_counter(latest_usage.get(key)) for key in (
            "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")]
        if any(value is not None for value in parts):
            active = sum(value or 0 for value in parts)
    cumulative = latest_result_usage or {}
    ambiguity = "multiple-stream-session-ids" if len(session_ids) > 1 else None
    parsed = {
        "session_id": next(iter(session_ids)) if len(session_ids) == 1 else None,
        "ambiguity": ambiguity,
        "model": latest_model,
        "runtime_version": runtime_version,
        "max_output_tokens": max_output,
        "active_context_tokens": active,
        "context_window_tokens": window,
        "session_input_tokens": _counter(cumulative.get("input_tokens")),
        "session_cached_input_tokens": _counter(cumulative.get("cache_read_input_tokens")),
        "session_output_tokens": _counter(cumulative.get("output_tokens")),
        "exec_tool": (_tool_call(*next(reversed(open_tools.values())))
                      if open_tools else None),
        "last_tool": _tool_call(*last_tool) if last_tool else None,
        "tool_observed": bool(rows) and not gap,
    }
    _CLAUDE_STREAM_CACHE[path] = (cache_key, parsed)
    parse_cache.save(disk_key, parsed, path, cache_key)
    if len(_CLAUDE_STREAM_CACHE) > _ATTEMPT_PARSE_CACHE_LIMIT:
        _CLAUDE_STREAM_CACHE.pop(next(iter(_CLAUDE_STREAM_CACHE)))
    return parsed


_CLAUDE_STANDARD_WINDOW = 200_000
_CLAUDE_EXTENDED_WINDOW = 1_000_000
_CLAUDE_MIN_CONFIGURED_WINDOW = 100_000


def _claude_own_window(metadata, model_id, active_tokens=None):
    """This attempt's own Claude context window before its first turn result, or None.

    ``CLAUDE_CODE_DISABLE_1M_CONTEXT`` holds a Claude 4+ model at its standard 200K window
    (each has at least 200K), so that switch as this attempt's launch recorded it
    (``claude_compaction_disable_1m``, the home settings value beside it) settles the
    window from the first observation. Otherwise the window is 200K or 1M: this attempt's
    own active context above 200K cannot sit in a 200K window, so it is the 1M window.
    At or under 200K it stays unknown until the attempt's own result reports it; nothing
    comes from another attempt (#1514 F1). A disagreeing pair stays unknown too.
    """
    from ..context_policy import _claude_model_output_floor, _truthy
    if _claude_model_output_floor(model_id) is None:
        return None, None
    values = {metadata.get(key) for key in ("claude_compaction_disable_1m",
                                            "claude_settings_disable_1m")} - {None, "", "absent"}
    if len(values) == 1 and _truthy(next(iter(values))):
        return _CLAUDE_STANDARD_WINDOW, "claude-launch-disable-1m"
    # Its own usage above 200K is its own evidence and wins over a configured value.
    if type(active_tokens) is int and active_tokens > _CLAUDE_STANDARD_WINDOW:
        return _CLAUDE_EXTENDED_WINDOW, "claude-own-usage-over-standard"
    # Spec E9 rule 33 (a), narrowed: the window this attempt's launch requested
    # (`CLAUDE_CODE_AUTO_COMPACT_WINDOW` in its launch env), when its settings `env` does
    # not set another one (Claude assigns that over the launch env), for the model the
    # launch chose. That variable is the compaction threshold, the smaller of it and the
    # model's own window; this assumes a model the launch requested a window for runs with
    # that window (Claude 4+ models here run with 1M). No request, a disagreeing setting or
    # another model than the launch chose (one that may hold only 200K) stays unknown.
    request = str(metadata.get("claude_context_window_request") or "").strip()
    setting = str(metadata.get("claude_settings_window") or "").strip()
    family = lambda value: (re.match(r"(?:claude-)?([a-z]+)", str(value or "").strip().lower()) or [None, None])[1]
    launched = family(metadata.get("resolved_model") or metadata.get("model"))
    if (request.isdigit() and setting in ("", "absent", request)
            and launched is not None and launched == family(model_id)):
        return (max(_CLAUDE_MIN_CONFIGURED_WINDOW, min(int(request), _CLAUDE_EXTENDED_WINDOW)),
                "claude-launch-configured-window")
    return None, None


def _claude_attempt_policy(metadata, *, runtime_version, model_id, raw_window, max_output,
                           session_id, attempt_id):
    """Applied Claude trigger for one registered attempt from its launch-recorded env inputs.

    Claude assigns settings `env` over the inherited environment, so a settings value and a
    launch env value that disagree leave the applied window unproven.
    """
    from ..context_policy import claude_applied_policy
    fields = (("window", "claude_context_window_request", "claude_settings_window"),
              ("pct_override", "claude_compaction_pct_override", "claude_settings_pct_override"),
              ("disable_auto_compact_env", "claude_compaction_disable_auto_compact_env",
               "claude_settings_disable_auto_compact_env"),
              ("disable_compact_env", "claude_compaction_disable_compact_env",
               "claude_settings_disable_compact_env"),
              ("max_output_env", "claude_compaction_max_output_env",
               "claude_settings_max_output_env"))
    request = {}
    conflict = False
    recorded = False
    for field, launch_key, settings_key in fields:
        launch = metadata.get(launch_key)
        settings = metadata.get(settings_key)
        launch = None if launch in (None, "", "absent") else str(launch)
        settings = None if settings in (None, "", "absent") else str(settings)
        recorded = recorded or launch_key in metadata
        if launch is not None and settings is not None and launch != settings:
            conflict = True
        request[field] = settings if settings is not None else launch
    if not recorded:
        return context_policy_snapshot(
            source="claude-attempt-launch", runtime_version=runtime_version,
            session_id=session_id, attempt_id=attempt_id,
            reason="launch-compaction-inputs-not-recorded")
    if conflict:
        return context_policy_snapshot(
            source="claude-attempt-launch", runtime_version=runtime_version,
            session_id=session_id, attempt_id=attempt_id,
            configured_request=request.get("window"),
            configured_request_tokens=int(request["window"])
            if str(request.get("window") or "").isdigit() else None,
            reason="launch-env-and-settings-env-disagree")
    return claude_applied_policy(
        runtime_version=runtime_version, model_id=model_id, raw_window_tokens=raw_window,
        request=request, session_id=session_id, attempt_id=attempt_id,
        max_output_tokens=max_output)


def _enrich_claude_stream_session(job, fast_first=False):
    """Attach exact child identity, context/exec, and native sub-agents.

    ``fast_first`` keeps the exact session association (the field the single
    classifier reads) but skips the native sub-agent tail scan; those child
    details ride the independent detail refresh.
    """
    path = _owned_claude_stream_path(job)
    if path is None:
        return
    parsed = _parse_claude_stream_tail(path)
    if not parsed:
        return
    if parsed.get("ambiguity"):
        job.association_ambiguity = parsed["ambiguity"]
        return
    telemetry_path = path
    admitted = _native_home_admitted(job)
    transcript, ambiguity = _supervised_claude_transcript(job, path) if admitted else (None, None)
    if ambiguity:
        job.association_ambiguity = ambiguity
        return
    if transcript is not None:
        announced_session_id = parsed.get("session_id")
        resolved = _parse_claude_stream_tail(transcript)
        if not resolved:
            return
        if resolved.get("ambiguity"):
            job.association_ambiguity = resolved["ambiguity"]
            return
        if resolved.get("session_id") != announced_session_id:
            job.association_ambiguity = "supervisor-transcript-session-mismatch"
            return
        for fact in ("runtime_version", "max_output_tokens", "context_window_tokens"):
            if resolved.get(fact) is None and parsed.get(fact) is not None:
                resolved[fact] = parsed[fact]
        parsed = resolved
        telemetry_path = transcript
    receipt_key = _CLAUDE_STREAM_CACHE.get(path)
    transcript_key = _CLAUDE_STREAM_CACHE.get(telemetry_path)
    job._detail_activity_key = (receipt_key[0] if receipt_key else None,
                                transcript_key[0] if transcript_key else None)
    # User 2026-10-07: owner/worker aliases must show the actual logged version,
    # through render's existing model formatter, never a guessed alias mapping.
    model = parsed.get("model")
    if isinstance(model, str) and model.startswith("claude-"):
        job.resolved_model = model
    job._dispatch_context_owned = True
    active_context_tokens = parsed.get("active_context_tokens")
    context_window_tokens = parsed.get("context_window_tokens")
    job._context_window_source = "claude-result-model-usage" if context_window_tokens else None
    if not context_window_tokens:
        context_window_tokens, job._context_window_source = _claude_own_window(
            getattr(job, "_registry_metadata", None) or {}, parsed.get("model"),
            active_context_tokens)
    telemetry = telemetry_from_explicit(
        adapter="claude", session_id=parsed.get("session_id"),
        active_context_tokens=active_context_tokens,
        context_window_tokens=context_window_tokens,
        session_input_tokens=parsed.get("session_input_tokens"),
        session_cached_input_tokens=parsed.get("session_cached_input_tokens"),
        session_output_tokens=parsed.get("session_output_tokens"))
    for field_name in (
            "active_context_tokens", "context_window_tokens", "session_input_tokens",
            "session_cached_input_tokens", "session_output_tokens", "session_total_tokens"):
        setattr(job, field_name, getattr(telemetry, field_name))
    metadata = getattr(job, "_registry_metadata", None) or {}
    # The gauge may read 1M from this attempt's own usage over 200K; the compaction policy
    # (JSON ``ctx_pct``) keeps its reported or launch-settled raw window only.
    policy_window = (None if job._context_window_source in ("claude-own-usage-over-standard", "claude-launch-configured-window")
                     else context_window_tokens)
    policy = _claude_attempt_policy(
        metadata, runtime_version=parsed.get("runtime_version"), model_id=parsed.get("model"),
        raw_window=policy_window, max_output=parsed.get("max_output_tokens"),
        session_id=parsed.get("session_id"), attempt_id=job.attempt_id)
    job.context_policy = policy
    job.context_display_window_tokens = (
        policy["applied_trigger_tokens"] if policy["state"] == "applied" else None)
    job.ctx_pct = context_policy_used_pct(job.active_context_tokens, policy)
    job._context_evidence = None
    _job_activity(job, parsed.get("exec_tool"), parsed.get("last_tool"),
                  observed=parsed.get("tool_observed") is True)
    if job.ctx_pct is not None:
        try:
            st = os.stat(telemetry_path)
            sequence = (st.st_mtime_ns, st.st_size)
            job._context_evidence = ContextEvidence(
                used_pct=job.ctx_pct,
                source=("claude-session-transcript" if telemetry_path != path
                        else "claude-attempt-stream"),
                sequence=sequence, source_head_sequence=sequence,
                observed_at=st.st_mtime, fresh_until=st.st_mtime + 900)
        except OSError:
            pass
    # The attempt-owned log is an exact source even when the wrapper pid differs from
    # the runtime pid (and even when no persistent Claude transcript was created).
    # Reuse the parent-thread Agent lifecycle parser instead of inventing a second
    # launch/completion state machine. Keep the scan bounded for the 2s Fleet tick.
    # First publication skips it: child detail, not classification evidence.
    subagents = None
    if not fast_first and (admitted or telemetry_path == path):
        try:
            from . import claude as claude_collector
            subagents = claude_collector._tail_subagents(
                telemetry_path, max_scan=_CLAUDE_SUBAGENT_SCAN_BYTES)
        except Exception:
            subagents = None
    if subagents is not None:
        for subagent in subagents:
            subagent.source = (
                "claude-session-transcript" if telemetry_path != path
                else "claude-attempt-stream"
            )
        job.subagents = subagents
    session_id = parsed.get("session_id")
    if not session_id:
        return
    job._runtime_session_id = session_id
    if fast_first:
        job.shell_jobs = []
        job.shell_job_observation = {"state": "unobserved", "reason": "detail-refresh-deferred"}
    else:
        job.shell_jobs = shell_jobs.observe_jobs(
            shell_jobs.read_claude_jobs(telemetry_path, session_id=session_id,
                                        attempt_id=job.attempt_id),
            attempt_id=job.attempt_id)
        job.shell_job_observation = shell_jobs.source_status(
            telemetry_path, ("claude", os.path.abspath(telemetry_path), session_id, job.attempt_id))


def _codex_attempt_thread_ids(lines):
    """Read thread identity from native exec or supervised App Server events."""
    thread_ids = set()
    for line in lines:
        try:
            payload = json.loads(line)
        except Exception:
            continue
        if isinstance(payload, dict) and payload.get("type") in {
            "thread.started", "dispatch.supervisor.turn.started",
            "dispatch.supervisor.token_usage", "dispatch.supervisor.turn.completed",
        }:
            thread_id = payload.get("thread_id")
            if isinstance(thread_id, str) and thread_id:
                thread_ids.add(thread_id)
    return thread_ids


def _parse_codex_attempt_tail(path):
    """Read sanitized App Server telemetry and the currently open command item.

    Native exec writes ``thread.started`` once; supervisors carry thread identity
    on turn/usage events. A tail-only read loses early identity once the log outgrows
    the tail window, so a file bigger than head+tail also gets a bounded head read; the
    bytes read stay a constant independent of file size (F-51b/F-51d non-blocking tick).
    """
    try:
        st = os.stat(path)
    except OSError:
        return None
    cache_key = (st.st_mtime_ns, st.st_size, st.st_dev, st.st_ino)
    cached = _CODEX_ATTEMPT_CACHE.get(path)
    if cached and cached[0] == cache_key:
        return cached[1]
    disk_key = parse_cache.key("codex-attempt", path, cache_key,
                               (_CLAUDE_STREAM_TAIL_BYTES, _CLAUDE_SUPERVISOR_HEAD_BYTES, "tool-subject-v3"))
    parsed = parse_cache.load(disk_key)
    if isinstance(parsed, dict):
        _CODEX_ATTEMPT_CACHE[path] = (cache_key, parsed)
        if len(_CODEX_ATTEMPT_CACHE) > _ATTEMPT_PARSE_CACHE_LIMIT:
            _CODEX_ATTEMPT_CACHE.pop(next(iter(_CODEX_ATTEMPT_CACHE)))
        return parsed
    head_bytes = _CLAUDE_SUPERVISOR_HEAD_BYTES
    tail_bytes = _CLAUDE_STREAM_TAIL_BYTES
    head_thread_ids = set()
    # Past the unread middle a command opened there may still be open: "no command open"
    # is settled only by the whole file or a turn boundary read in the tail.
    settled = st.st_size <= head_bytes + tail_bytes
    rows = 0
    if st.st_size <= head_bytes + tail_bytes:
        try:
            with open(path, "rb") as stream:
                raw = stream.read()
        except OSError:
            return None
        lines = raw.decode("utf-8", "replace").splitlines()
    else:
        try:
            with open(path, "rb") as stream:
                head_raw = stream.read(head_bytes)
                stream.seek(st.st_size - tail_bytes)
                tail_raw = stream.read(tail_bytes)
        except OSError:
            return None
        head_lines = head_raw.decode("utf-8", "replace").splitlines()
        if head_lines:
            head_lines = head_lines[:-1]  # the last line may be truncated at the head boundary
        head_thread_ids = _codex_attempt_thread_ids(head_lines)
        lines = tail_raw.decode("utf-8", "replace").splitlines()
        if lines:
            lines = lines[1:]  # the first item is a partial JSON line
    latest_usage = None
    thread_ids = head_thread_ids | _codex_attempt_thread_ids(lines)
    open_commands = {}
    last_tool = None
    activity = None
    current_turn = None
    closed_turns = set()
    for line in lines:
        try:
            payload = json.loads(line)
        except Exception:
            continue
        if not isinstance(payload, dict):
            continue
        rows += 1
        row_type = payload.get("type")
        if row_type == "dispatch.supervisor.turn.started":
            current_turn = payload.get("turn_id")
            activity = None
            open_commands.clear()
            settled = True
        elif row_type in {
            "dispatch.supervisor.turn.completed", "dispatch.supervisor.parked",
            "dispatch.supervisor.resumed", "dispatch.supervisor.owner-boundary",
            "dispatch.supervisor.error", "turn.completed", "turn.failed",
        }:
            if payload.get("turn_id"):
                closed_turns.add(payload["turn_id"])
            activity = None
            open_commands.clear()
            settled = True
        if row_type == "thread.started":
            thread_id = payload.get("thread_id")
            if isinstance(thread_id, str) and thread_id:
                thread_ids.add(thread_id)
        elif row_type == "dispatch.supervisor.token_usage":
            usage = payload.get("token_usage")
            if isinstance(usage, dict):
                latest_usage = usage
                thread_id, turn_id = payload.get("thread_id"), payload.get("turn_id")
                try:
                    stamp = datetime.fromisoformat(payload["timestamp"].replace("Z", "+00:00"))
                    observed_at = stamp.timestamp() if stamp.tzinfo is not None else None
                except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
                    observed_at = None
                if (isinstance(thread_id, str) and thread_id and isinstance(turn_id, str)
                        and turn_id and turn_id not in closed_turns and observed_at is not None
                        and current_turn in (None, turn_id)):
                    current_turn = turn_id
                    activity = {"thread_id": thread_id, "turn_id": turn_id,
                                "observed_at": observed_at}
        elif row_type == "item.started":
            item = payload.get("item")
            if not isinstance(item, dict) or item.get("type") != "command_execution":
                continue
            item_id = item.get("id")
            label = _tool_label("command_execution", command=item.get("command"))
            if isinstance(item_id, str) and label:
                open_commands[item_id] = (label, item.get("command"), payload.get("timestamp"))
        elif row_type == "item.completed":
            item = payload.get("item")
            if isinstance(item, dict):
                done = open_commands.pop(item.get("id"), None)
                last_tool = done or last_tool
    parsed = {"token_usage": latest_usage,
              "thread_id": next(iter(thread_ids)) if len(thread_ids) == 1 else None,
              "thread_ambiguity": len(thread_ids) > 1,
              "activity": activity if len(thread_ids) == 1 else None,
              "exec_tool": _codex_tool_call(*next(reversed(open_commands.values())))
              if open_commands else None,
              "last_tool": _codex_tool_call(*last_tool) if last_tool and len(thread_ids) <= 1
              else None,
              "tool_observed": bool(rows) and settled}
    _CODEX_ATTEMPT_CACHE[path] = (cache_key, parsed)
    parse_cache.save(disk_key, parsed, path, cache_key)
    if len(_CODEX_ATTEMPT_CACHE) > _ATTEMPT_PARSE_CACHE_LIMIT:
        _CODEX_ATTEMPT_CACHE.pop(next(iter(_CODEX_ATTEMPT_CACHE)))
    return parsed


def _codex_attempt_rollout(job, thread_id):
    """Resolve a raw ``codex exec --json`` attempt to one exact projected rollout.

    A registered worker runs with its own CODEX_HOME, recorded as ``runtime_home``, and
    its rollout exists only there; that home is searched first. Callers read it only
    after ``_native_home_admitted`` has admitted the home for this read.
    """
    try:
        from . import codex as codex_collector
    except Exception:
        return None
    homes = []
    runtime_home = (getattr(job, "_registry_metadata", None) or {}).get("runtime_home")
    if isinstance(runtime_home, str) and os.path.isabs(runtime_home):
        homes.append(runtime_home)
    cwd = getattr(job, "cwd", None)
    if isinstance(cwd, str) and cwd:
        dispatch_dir = os.path.join(os.path.realpath(cwd), ".dispatch")
        homes.extend((
            os.path.join(dispatch_dir, "nested-codex-home"),
            os.path.join(dispatch_dir, "codex-home"),
        ))
    env_home = os.environ.get("CODEX_HOME")
    if env_home:
        homes.append(env_home)
    homes.append(os.path.expanduser("~/.codex"))
    return codex_collector.exact_rollout_for_session_id(thread_id, homes=homes)


def _enrich_codex_attempt_session(job, fast_first=False):
    """Attach exact thread identity, live activity, and context telemetry.

    ``fast_first`` keeps the exact thread/activity association (the fields the
    single classifier reads) but skips the rollout-file fallback discovery;
    the attempt-log telemetry already attached stays authoritative, and the
    passive detail collection re-resolves that display fallback.
    """
    job._runtime_activity = None
    path = _owned_attempt_log_path(job)
    if getattr(job, "harness", None) != "codex" or path is None:
        return
    parsed = _parse_codex_attempt_tail(path)
    cached = _CODEX_ATTEMPT_CACHE.get(path)
    job._detail_activity_key = cached[0] if cached else None
    if parsed is None:
        return
    job._dispatch_context_owned = True
    thread_id = parsed.get("thread_id")
    if parsed.get("thread_ambiguity"):
        job.association_ambiguity = "multiple-attempt-thread-ids"
        thread_id = None
        # Every payload item in this one attempt is thread-scoped, including the
        # supervisor usage event and open command item. Once the exact attempt log
        # contains multiple thread ids, none of its counters, activity, or exec
        # labels can be assigned to this worker without borrowing a thread's data.
        parsed = dict(parsed, token_usage=None, activity=None, exec_tool=None, last_tool=None)
        job._runtime_session_id = None
        job.context = None
        job.ctx_pct = None
        job.context_display_window_tokens = None
        job.context_policy = None
        job._context_evidence = None
    elif thread_id:
        job._runtime_session_id = thread_id
    activity = parsed.get("activity")
    job._runtime_activity = (
        dict(activity, attempt_id=job.attempt_id, source="codex-attempt-stream")
        if activity is not None and activity["thread_id"] == thread_id else None
    )
    usage = parsed.get("token_usage") or {}
    last = usage.get("last") if isinstance(usage.get("last"), dict) else {}
    total = usage.get("total") if isinstance(usage.get("total"), dict) else {}
    telemetry = telemetry_from_explicit(
        adapter="codex",
        active_context_tokens=last.get("total_tokens"),
        context_window_tokens=usage.get("model_context_window"),
        session_input_tokens=total.get("input_tokens"),
        session_cached_input_tokens=total.get("cached_input_tokens"),
        session_output_tokens=total.get("output_tokens"),
        session_reasoning_output_tokens=total.get("reasoning_output_tokens"),
        session_total_tokens=total.get("total_tokens"))
    evidence_path = path
    evidence_source = "codex-attempt-app-server"
    attempt_rollout, rollout_resolved = None, False   # at most one lookup; none on the fast pass
    admitted = _native_home_admitted(job)
    if telemetry.context_used_pct is None and thread_id and not fast_first and admitted:
        rollout = attempt_rollout = _codex_attempt_rollout(job, thread_id)
        rollout_resolved = True
        if rollout:
            try:
                from . import codex as codex_collector
                line = codex_collector._tail_token_count(rollout)
            except Exception:
                line = None
            if line:
                rollout_telemetry = parse_codex_token_count(line, session_id=thread_id)
                if rollout_telemetry.active_context_tokens is not None:
                    telemetry = rollout_telemetry
                    evidence_path = rollout
                    evidence_source = "codex-attempt-rollout"
    for field_name in (
            "active_context_tokens", "context_window_tokens", "session_input_tokens",
            "session_cached_input_tokens", "session_output_tokens",
            "session_reasoning_output_tokens", "session_total_tokens"):
        setattr(job, field_name, getattr(telemetry, field_name))
    policy_rollout = None
    if thread_id and not fast_first and admitted:
        if evidence_source == "codex-attempt-rollout":
            policy_rollout = evidence_path
        elif rollout_resolved:
            policy_rollout = attempt_rollout
        else:
            policy_rollout = _codex_attempt_rollout(job, thread_id)
    runtime_version = model = runtime_home = session_created_at = None
    if policy_rollout:
        try:
            from . import codex as codex_collector
            runtime_version = codex_collector._rollout_cli_version(policy_rollout)
            model = codex_collector._rollout_model_effort(policy_rollout)[0]
            runtime_home = codex_collector._rollout_home(policy_rollout)
            session_created_at = codex_collector._session_created(
                codex_collector._rollout_meta(policy_rollout))
        except Exception:
            pass
    from ..context_policy import codex_applied_policy
    metadata = getattr(job, "_registry_metadata", None) or {}
    runtime_home = metadata.get("runtime_home") or runtime_home
    execution_start = getattr(job, "_context_execution_started_at", None)
    try:
        from types import SimpleNamespace
        from .codex import _process_started_at
        execution_start = _process_started_at(SimpleNamespace(
            proc_start=metadata.get("pid_start") or job.proc_start)) or execution_start
    except (AttributeError, TypeError, ValueError):
        pass
    policy = codex_applied_policy(
        runtime_version=runtime_version, model=model,
        usable_window_tokens=telemetry.context_window_tokens,
        session_id=thread_id, attempt_id=job.attempt_id,
        home=runtime_home if admitted else None,
        execution_started_at=execution_start, execution_key=job.attempt_id,
        session_created_at=session_created_at,
        private_runtime_home=bool(metadata.get("runtime_home")) and admitted)
    if not policy_rollout and policy["state"] == "unknown":
        policy["reason"] = "rollout-runtime-facts-not-resolved"
    policy["source"] = evidence_source + ":" + policy["source"]
    job.context_policy = policy
    job.context_display_window_tokens = (
        policy["applied_trigger_tokens"] if policy["state"] == "applied" else None)
    job.ctx_pct = context_policy_used_pct(job.active_context_tokens, policy)
    job._context_evidence = None
    if job.ctx_pct is not None:
        try:
            st = os.stat(evidence_path)
            sequence = (st.st_mtime_ns, st.st_size)
            job._context_evidence = ContextEvidence(
                used_pct=job.ctx_pct, source=evidence_source,
                sequence=sequence, source_head_sequence=sequence,
                observed_at=st.st_mtime, fresh_until=st.st_mtime + 900)
        except OSError:
            pass
    # An ambiguous or thread-less attempt log is no ground for "no tool open".
    _job_activity(job, parsed.get("exec_tool"), parsed.get("last_tool"),
                  observed=bool(thread_id) and parsed.get("tool_observed") is True)
    if thread_id and not fast_first:
        job.shell_jobs = shell_jobs.observe_jobs(
            shell_jobs.read_codex_jobs(path, session_id=thread_id, attempt_id=job.attempt_id),
            attempt_id=job.attempt_id)
        job.shell_job_observation = shell_jobs.source_status(
            path, ("codex", os.path.abspath(path), thread_id, job.attempt_id))
    elif thread_id:
        job.shell_jobs = []
        job.shell_job_observation = {"state": "unobserved", "reason": "detail-refresh-deferred"}
    elif parsed.get("thread_ambiguity"):
        job.shell_jobs = []
        job.shell_job_observation = {"state": "unavailable", "reason": "multiple-attempt-thread-ids"}


def _parse_opencode_attempt_tail(path):
    """Read the last step's prompt size from an `opencode run --format json` attempt log.

    Every event is an envelope ``{"type":..., "sessionID":..., "part":{...}}``.  Only
    ``step_finish`` carries ``part.tokens``; a supervised owner's log keeps the same
    counters as ``dispatch.supervisor.step_tokens`` ``tokens``. Both are read with
    ``opencode_context_tokens`` (``tokens.total || input + output + cache.read +
    cache.write``); the per-step number is never summed across turns.

    No ``exec_tool`` is derived from the stream:
    opencode publishes a ``tool_use`` event only once the call has already finished.
    Across six real attempt logs every one of 400+ tool events carried a ``state.status``
    of ``completed`` or ``error`` and never an in-flight state, so claude's tool_use ↔
    tool_result pairing has no opencode counterpart.  Reporting the last finished tool as
    ``exec`` would assert it is still running, so the field stays absent instead.
    """
    try:
        st = os.stat(path)
    except OSError:
        return None
    cache_key = (st.st_mtime_ns, st.st_size, st.st_dev, st.st_ino)
    cached = _OPENCODE_ATTEMPT_CACHE.get(path)
    if cached and cached[0] == cache_key:
        return cached[1]
    disk_key = parse_cache.key("opencode-attempt", path, cache_key,
                               (_CLAUDE_STREAM_TAIL_BYTES, _CLAUDE_SUPERVISOR_HEAD_BYTES, "native-session-v4"))
    parsed = parse_cache.load(disk_key)
    if isinstance(parsed, dict):
        _OPENCODE_ATTEMPT_CACHE[path] = (cache_key, parsed)
        if len(_OPENCODE_ATTEMPT_CACHE) > _ATTEMPT_PARSE_CACHE_LIMIT:
            _OPENCODE_ATTEMPT_CACHE.pop(next(iter(_OPENCODE_ATTEMPT_CACHE)))
        return parsed
    start = max(0, st.st_size - _CLAUDE_STREAM_TAIL_BYTES)
    try:
        with open(path, "rb") as stream:
            head = stream.read(_CLAUDE_SUPERVISOR_HEAD_BYTES)
            stream.seek(start)
            raw = stream.read(_CLAUDE_STREAM_TAIL_BYTES)
    except OSError:
        return None
    lines = raw.decode("utf-8", "replace").splitlines()
    if start > 0 and lines:
        lines = lines[1:]                       # a seek mid-file truncates the first line
    session_ids = set()
    announced_attempts = set()
    announced_cwds = set()
    for line in head.decode("utf-8", "replace").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if (isinstance(event, dict) and event.get("type") == "dispatch.supervisor.session"
                and event.get("runtime") == "opencode"):
            sid = event.get("session_id")
            if isinstance(sid, str) and re.fullmatch(r"ses_[A-Za-z0-9]+", sid):
                session_ids.add(sid)
                if event.get("parent_attempt_id"):
                    announced_attempts.add(str(event["parent_attempt_id"]))
                if event.get("cwd"):
                    announced_cwds.add(str(event["cwd"]))
    active = None
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        sid = event.get("sessionID")
        if isinstance(sid, str) and sid:
            session_ids.add(sid)
        kind = event.get("type")
        if kind == "step_finish":
            part = event.get("part")
            tokens = part.get("tokens") if isinstance(part, dict) else None
        elif kind == "dispatch.supervisor.step_tokens":
            # A supervised owner's log keeps each step's counters under this type.
            tokens = event.get("tokens")
        else:
            continue
        # The prompt-size rule every OpenCode session uses; the last step wins.
        step = opencode_context_tokens(tokens)
        if step is not None:
            active = step
    parsed = {
        "session_id": next(iter(session_ids)) if len(session_ids) == 1 else None,
        "ambiguity": "multiple-stream-session-ids" if len(session_ids) > 1 else None,
        "active_context_tokens": active,
        "announced_attempts": sorted(announced_attempts),
        "announced_cwds": sorted(announced_cwds),
    }
    _OPENCODE_ATTEMPT_CACHE[path] = (cache_key, parsed)
    parse_cache.save(disk_key, parsed, path, cache_key)
    if len(_OPENCODE_ATTEMPT_CACHE) > _ATTEMPT_PARSE_CACHE_LIMIT:
        _OPENCODE_ATTEMPT_CACHE.pop(next(iter(_OPENCODE_ATTEMPT_CACHE)))
    return parsed


def _opencode_job_context_window(job):
    """Raw context capacity captured from this exact child launch, if present."""
    metadata = getattr(job, "_registry_metadata", None) or {}
    value = metadata.get("opencode_context_window_final_limit_context")
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None


_OPENCODE_ACTIVITY_CACHE = {}
_OPENCODE_ACTIVITY_BYTES = 32 * 1024 * 1024


def _enrich_opencode_native_activity(job, session_id, fast_first=False):
    """Observe only the attempt-private DB; first publication remains log-only.

    The same snapshot gives ``_native_context_tokens``, the newest request's prompt
    size, which includes the turn's last step the attempt log never receives."""
    job._native_context_tokens = None
    if fast_first:
        job.shell_jobs = []
        job.shell_job_observation = {"state": "unobserved", "reason": "detail-refresh-deferred"}
        return
    if not session_id:
        job.shell_jobs = []
        job.shell_job_observation = {"state": "unavailable", "reason": "exact-session-id-unresolved"}
        return
    if not _native_home_admitted(job):
        job.shell_jobs = []
        job.shell_job_observation = {"state": "unobserved", "reason": "private-runtime-not-admitted"}
        return
    runtime = (getattr(job, "_registry_metadata", None) or {}).get("opencode_runtime_dir")
    if not isinstance(runtime, str) or not os.path.isabs(runtime):
        job.shell_jobs = []
        job.shell_job_observation = {"state": "unavailable", "reason": "attempt-private-runtime-unresolved"}
        return
    db = os.path.join(runtime, "data", "opencode", "opencode.db")
    try:
        from .. import refresh_title
        signatures = refresh_title._opencode_source_signatures(db)
        if (not signatures[""] or signatures["-journal"] or
                sum(info[2] for suffix, info in signatures.items()
                    if info and suffix in ("", "-wal")) > _OPENCODE_ACTIVITY_BYTES):
            job.shell_jobs = []
            job.shell_job_observation = {"state": "unavailable",
                                         "reason": "private-db-missing-or-over-read-cap"}
            return
        from . import opencode as opencode_collector
        attempt_id = getattr(job, "attempt_id", None)
        key = (db, session_id, attempt_id)
        cached = _OPENCODE_ACTIVITY_CACHE.get(key)
        same_source = bool(cached and cached[0] == signatures)
        cached_shell = cached[2] if same_source and len(cached) > 2 else None
        shell_complete = bool(
            isinstance(cached_shell, dict)
            and (cached_shell.get("shell_cursor") or {}).get("caught_up"))
        if same_source and shell_complete:
            activity, shell_observation = cached[1], cached_shell
        else:
            with refresh_title._opencode_snapshot(db, max_bytes=_OPENCODE_ACTIVITY_BYTES) as connection:
                deadline = time.monotonic() + .05
                connection.set_progress_handler(lambda: time.monotonic() > deadline, 1000)
                activity = cached[1] if same_source else refresh_title.read_opencode_activity(
                    connection, session_id)
                opencode_runtime = opencode_collector._opencode_v2_runtime()
                page = opencode_runtime.read_session_shell_tasks(
                    connection, session_id,
                    after_seq=opencode_collector._v2_shell_cursor(db, session_id, attempt_id),
                    refresh_seqs=opencode_collector._v2_shell_refresh_seqs(
                        db, session_id, attempt_id))
                signature = signatures.get("")
                identity = ({"device": signature[0], "inode": signature[1]}
                            if isinstance(signature, tuple) and len(signature) >= 2 else None)
                shell_observation = dict(page, database_identity=identity)
            if signatures != refresh_title._opencode_source_signatures(db):
                job.shell_jobs = []
                job.shell_job_observation = {"state": "unavailable",
                                             "reason": "private-db-changed-during-snapshot"}
                return
            _OPENCODE_ACTIVITY_CACHE[key] = (signatures, activity, shell_observation)
            if len(_OPENCODE_ACTIVITY_CACHE) > _ATTEMPT_PARSE_CACHE_LIMIT:
                _OPENCODE_ACTIVITY_CACHE.pop(next(iter(_OPENCODE_ACTIVITY_CACHE)))
        job._native_context_tokens = activity.get("context_tokens")
        tool = activity.get("tool")
        label = _tool_label(tool.get("name"), tool.get("input")) if tool else None
        _job_activity(job, _tool_call(label, tool.get("name"), tool.get("input")) if label else None,
                      None)
        if activity.get("summary"):
            job._native_now = (activity["summary"], activity.get("summary_ts"))
        observed = shell_observation
        if observed.get("state") == "observed" and observed.get("generation") == "v2":
            opencode_collector._attach_v2_shell_tasks(
                job, observed, db, session_id,
                tree=getattr(job, "_proc_tree", None),
                kids=getattr(job, "_proc_kids", None),
                native_data_root=os.path.join(runtime, "data", "opencode"))
        else:
            job.shell_jobs = []
            job.shell_job_observation = {"state": observed.get("state", "unknown"),
                                         "reason": observed.get("reason", "private-v2-db-unavailable")}
    except (OSError, sqlite3.Error, TypeError, ValueError):
        job.shell_jobs = []
        job.shell_job_observation = {"state": "unavailable", "reason": "private-db-read-failed"}
        return


def _enrich_opencode_attempt_session(job, fast_first=False):
    """Attach exact session identity and prompt telemetry.

    ``fast_first`` retains the cached, bounded log association and defers the
    private native database snapshot until detail collection.
    """
    path = _owned_attempt_log_path(job)
    if getattr(job, "harness", None) != "opencode" or path is None:
        return
    parsed = _parse_opencode_attempt_tail(path)
    # Reuse the exact parse observation to reject delayed native NOW when the
    # attempt log has advanced; this adds no filesystem observation.
    cached = _OPENCODE_ATTEMPT_CACHE.get(path)
    job._detail_activity_key = cached[0] if cached else None
    if not parsed:
        return
    if parsed.get("ambiguity"):
        job.association_ambiguity = parsed["ambiguity"]
        return
    if (any(attempt != job.attempt_id for attempt in parsed.get("announced_attempts", ()))
            or any(not _same_path(cwd, job.cwd) for cwd in parsed.get("announced_cwds", ())
                   if getattr(job, "cwd", None))):
        job.association_ambiguity = "opencode-announcement-identity-mismatch"
        return
    job._dispatch_context_owned = True
    native_context = None
    if parsed.get("session_id"):
        job._runtime_session_id = parsed["session_id"]
        _enrich_opencode_native_activity(job, parsed["session_id"], fast_first=fast_first)
        native_context = getattr(job, "_native_context_tokens", None)
    metadata = getattr(job, "_registry_metadata", None) or {}
    raw_window = _opencode_job_context_window(job)
    record = None
    if parsed.get("session_id") and job.attempt_id and _native_home_admitted(job):
        try:
            from ..context_policy import read_policy
            model = getattr(job, "resolved_model", None) or getattr(job, "model", None)
            if isinstance(model, str) and model:
                record = read_policy(
                    harness="opencode", session_id=parsed["session_id"],
                    attempt_id=job.attempt_id, model=model)
        except Exception:
            record = None
    policy_data = record.get("policy") if isinstance(record, dict) else None
    try:
        log_mtime = os.stat(path).st_mtime
    except OSError:
        log_mtime = None
    pair_current = bool(
        isinstance(policy_data, dict) and isinstance(log_mtime, (int, float))
        and isinstance(record.get("observed_at"), (int, float))
        and record["observed_at"] <= log_mtime + 1.0
        and policy_data.get("session_id") in (None, parsed.get("session_id")))
    if pair_current:
        policy = context_policy_snapshot(
            source=policy_data.get("source") or "opencode-native-chat-params",
            runtime_version=policy_data.get("runtime_version"),
            configured_request_tokens=policy_data.get("configured_request_tokens"),
            configured_request=policy_data.get("configured_request"),
            effective_window_tokens=policy_data.get("effective_window_tokens"),
            applied_trigger_tokens=policy_data.get("applied_trigger_tokens"),
            output_allowance_tokens=policy_data.get("output_allowance_tokens"),
            compaction_reserve_tokens=policy_data.get("compaction_reserve_tokens"),
            disabled=policy_data.get("disabled"), enabled=policy_data.get("enabled"),
            enforced=policy_data.get("enforced"), session_id=parsed.get("session_id"),
            attempt_id=job.attempt_id, raw_percentage=policy_data.get("raw_percentage"),
            reason=policy_data.get("reason"))
        raw_window = policy["effective_window_tokens"] or raw_window
        if isinstance(record.get("model"), str) and record["model"]:
            job.resolved_model = record["model"]
    else:
        policy = context_policy_snapshot(
            source="opencode-attempt-stream", session_id=parsed.get("session_id"),
            attempt_id=job.attempt_id,
            configured_request=metadata.get("opencode_context_window_request"),
            effective_window_tokens=raw_window,
            reason="native-chat-params-policy-not-found-or-stale")
    telemetry = telemetry_from_explicit(
        adapter="opencode", session_id=parsed.get("session_id"),
        active_context_tokens=(parsed.get("active_context_tokens") if native_context is None
                               else native_context),
        context_window_tokens=raw_window)
    for field_name in ("active_context_tokens", "context_window_tokens"):
        setattr(job, field_name, getattr(telemetry, field_name))
    job.context_policy = policy
    job.context_display_window_tokens = (
        policy["applied_trigger_tokens"] if policy["state"] == "applied" else None)
    job.ctx_pct = opencode_context_used_pct(job.active_context_tokens, policy)
    job._context_evidence = None
    if job.ctx_pct is None:
        return
    try:
        st = os.stat(path)
        sequence = (st.st_mtime_ns, st.st_size)
        applied = (policy or {}).get("state") == "applied"
        job._context_evidence = ContextEvidence(
            used_pct=job.ctx_pct,
            source=("opencode-attempt-native-policy" if applied else "opencode-attempt-window"),
            sequence=sequence, source_head_sequence=sequence,
            observed_at=st.st_mtime, fresh_until=st.st_mtime + 900)
    except OSError:
        pass


def _enc(path):
    return encode_project_dir(path)


def _model_display(mid):
    """Wire model id → display form: family word + short dotted version, with date and
    context suffixes (-20251001, [1m]) dropped. A vendor id is not spelled out here —
    concrete ids live only in the adapter configs (check-model-config)."""
    parts = mid.split("[", 1)[0].replace("claude-", "").split("-")
    fam = parts[0].capitalize()
    ver = ".".join(p for p in parts[1:] if p.isdigit() and len(p) <= 2)
    return fam + ((" " + ver) if ver else "")


def _claude_job_model(pid_s, jcwd=None):
    """A claude dispatch (claude -p) has its own session — resolve its model via
    sessions/<pid>.json → sessionId → .statusline/<sid>.json (same path as claude.py).
    HEADLESS sessions never render a statusline, so fall back to the transcript's own
    "model" field (assistant entries carry the real model id) — without this a dispatch
    launched with --model opus showed the PARENT's model (user 2026-07-02: main=Fable /
    dispatch-model policy remains observable through fleet)."""
    # Runtime-home only (accepted asymmetry, plan A5/R7): a profile(masked) headless job's
    # own sessions/.statusline live under its registry-relative masked config home,
    # not here, so this lookup misses and degrades
    # to None while _job_liveness (which DOES branch on profile) stays correct. Deferred
    # fix recorded in R7.
    home = _proj_home()
    try:
        with open(os.path.join(home, "sessions", "%s.json" % pid_s)) as f:
            sid = json.load(f).get("sessionId")
    except Exception:
        return None
    if not sid:
        return None
    try:
        with open(os.path.join(home, ".statusline", "%s.json" % sid)) as f:
            m = json.load(f).get("model") or {}
        return m.get("display_name") or m.get("id")
    except Exception:
        pass
    if not jcwd:
        return None
    path = os.path.join(home, "projects", _enc(jcwd), sid + ".jsonl")
    try:
        sz = os.path.getsize(path)
        with open(path, "rb") as f:
            f.seek(max(0, sz - 65536))
            data = f.read().decode("utf-8", "replace")
    except OSError:
        return None
    ids = re.findall(r'"model":"(claude-[a-z0-9.\-]+)', data)
    return _model_display(ids[-1]) if ids else None


def _job_liveness(path, now, stale_min=15, profile=None, slug=None, job=None):
    """working (transcript ≤15min) / stale (hung) / dead (no transcript) / unknown (no path).

    profile-aware (isomorphic to dispatch-liveness.sh, spec §7): when `profile` is set
    (and `slug` available), the job's transcript is isolated under its masked config home
    (`.dispatch/homes/<slug>.<profile>/projects/<enc>`) under the REGISTRY home
    (`_registry_home()` — masked homes live under hearting/.dispatch/homes/, never
    under the runtime telemetry home), rather than the RUNTIME home's `projects/<enc>`
    (`_proj_home()`) used by the non-profile branch. Resolving the profile branch against
    the wrong root would always false-DEAD a profile job. profile None (the pre-existing,
    profile-less job case) → unchanged runtime-home path."""
    if not path:
        return "unknown"
    actual_home = (getattr(job, "_registry_metadata", None) or {}).get("runtime_home") if job is not None else None
    if actual_home and not _native_home_admitted(job):
        return "unknown"
    if actual_home:
        candidates = [os.path.join(actual_home, "projects", _enc(path))]
    elif profile and slug:
        candidates = [
            os.path.join(root, "homes", "%s.%s" % (slug, profile), "projects", _enc(path))
            for root in _row_state_roots(job)
        ]
    else:
        candidates = [os.path.join(_proj_home(), "projects", _enc(path))]
    newest = None
    for proj in candidates:
        try:
            for n in os.listdir(proj):
                if n.endswith(".jsonl"):
                    m = os.path.getmtime(os.path.join(proj, n))
                    if newest is None or m > newest:
                        newest = m
        except OSError:
            continue
    if newest is None:
        return "dead"
    return "working" if (now - newest) / 60.0 <= stale_min else "stale"


# --- live_stage (ported statusline.sh:131-171) ---
def _has_entries(p):
    try:
        with os.scandir(p) as entries:
            return any(True for _ in entries)
    except OSError:
        return False


def _scan_degradations(route_ids, agent_home=None, tail=64, jobs=()):
    """Read only resolved route shards; malformed evidence is non-fatal and skipped."""
    wanted = {str(rid) for rid in (route_ids or ()) if rid}
    state_roots = list(_row_state_roots(agent_home=agent_home))
    for job in jobs or ():
        if str(getattr(job, "route_id", "")) in wanted:
            state_roots.extend(_row_state_roots(job))
    roots = []
    for state_root in state_roots:
        root = os.path.realpath(os.path.join(state_root, "degradations"))
        if root not in roots:
            roots.append(root)
    out, seen = {}, set()
    paths = [os.path.join(root, rid + ".jsonl") for rid in wanted for root in roots]
    paths.extend(os.path.join(root, "_unattributed.jsonl") for root in roots)
    for path in paths:
        try:
            st = os.stat(path)
        except OSError:
            continue
        key = (st.st_mtime_ns, st.st_size)
        cached = _DEGRADATION_CACHE.get(path)
        if cached and cached[:2] == key:
            rows = cached[2]
        else:
            try:
                with open(path, "rb") as stream:
                    # One bounded candidate record can exceed the old 16KiB
                    # default window. Include that whole row, still bounded.
                    stream.seek(max(0, st.st_size - max(65536, 256 * tail)))
                    raw = stream.read().splitlines()[-tail:]
                rows = []
                for line in raw:
                    try:
                        row = json.loads(line.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        continue
                    if not isinstance(row, dict) or not _DEGRADATION_REQUIRED.issubset(row):
                        continue
                    if row.get("schema_version") != 1 or row.get("kind") not in {"degradation", "chain-exhausted", "leg-failure"}:
                        continue
                    if path.endswith("_unattributed.jsonl"):
                        row = dict(row)
                        row["_unattributed"] = True
                    rows.append(row)
            except OSError:
                continue
            _DEGRADATION_CACHE[path] = (key[0], key[1], rows)
            if len(_DEGRADATION_CACHE) > _DEGRADATION_CACHE_LIMIT:
                for old in sorted(_DEGRADATION_CACHE, key=lambda item: _DEGRADATION_CACHE[item][:2])[:-_DEGRADATION_CACHE_LIMIT]:
                    _DEGRADATION_CACHE.pop(old, None)
        for row in rows:
            event = row.get("event_id")
            if event and event in seen:
                continue
            if event:
                seen.add(event)
            rid = row.get("route_id")
            if row.get("_unattributed") or not rid:
                out.setdefault("_unattributed", []).append(row)
            elif rid in route_ids:
                out.setdefault(rid, []).append(row)
    return out


def _is_code_job(key=None, capability=None, worker_role=None):
    return (key or "").startswith("code") or (capability or "") == "autopilot-code" or (worker_role or "").startswith("code-")


def _find_plan_dir(jcwd, slug, key=None, capability=None, worker_role=None,
                   artifact_root=None):
    """Locate the plans/*_<slug>/ folder for (jcwd, slug): exact `_<slug>` suffix match,
    else the folder with max hyphen-token overlap (skipping done folders). abs path or None.
    Extracted from live_stage (REFACTOR, behavior-preserving — see plan Step 1.3).

    `artifact_root` (registry meta) wins over the cwd heuristic: a SOURCE-ONLY worktree
    (OPERATIONS §5.10) has no reports dir of its own — its plans/ live in the primary
    checkout's root the wrapper recorded. Without this, an inline conductor's breadcrumb
    never left `pre` (user 2026-07-20: "fleet이 여전히 pre에만 깜빡이는거야?")."""
    if not _is_code_job(key, capability, worker_role) or not jcwd or not slug:
        return None

    # W7D: plan cycles live under campaigns/*/cycles/*/artifacts/plans; the
    # top-level plans/ stays a read-only fallback and is searched last.
    def bases_for(root):
        if artifact_reader is not None:
            return [str(b) for b, _ in artifact_reader.bucket_dirs(Path(root), "plans")]
        legacy = os.path.join(root, "plans")
        return [legacy] if os.path.isdir(legacy) else []

    def children(base):
        try:
            return [os.path.join(base, d) for d in os.listdir(base)]
        except OSError:
            return []

    bases = bases_for(artifact_root) if artifact_root else []
    if not bases:
        root = project_status.artifact_root(jcwd)
        bases = bases_for(root) if root else []
    cand = sorted((d for base in bases for d in children(base)
                   if os.path.basename(d).endswith("_" + slug)), key=os.path.basename)
    if not cand:
        # slug mismatch fallback: pick the plan folder with max hyphen-token overlap
        stoks = set(t for t in slug.split("-") if t)
        dirs = [d for base in bases for d in children(base)
                if not os.path.basename(d).startswith(".") and os.path.isdir(d)]
        best, bestn, bestm = None, 0, -1.0
        for d in dirs:
            if os.path.exists(os.path.join(d, "pipeline_summary.md")):
                continue                      # skip done folders (avoid generic-token false "done")
            name = os.path.basename(d)
            dslug = name.split("_", 1)[-1] if "_" in name else name
            n = len(stoks & set(t for t in dslug.split("-") if t))
            try:
                mt = os.path.getmtime(d)
            except OSError:
                mt = 0.0
            if n > bestn or (n == bestn and n > 0 and mt > bestm):
                best, bestn, bestm = d, n, mt
        if not best or bestn == 0:
            return None
        cand = [best]
    return cand[-1]


def live_stage(jcwd, slug, fallback, capability=None, worker_role=None, artifact_root=None):
    """Derive plan→exec→test→done from plans/*_<slug>/ artifacts; fallback = argv key."""
    if not jcwd or not slug:
        return fallback
    pd = _find_plan_dir(jcwd, slug, fallback, capability, worker_role,
                        artifact_root=artifact_root)
    if not pd:
        return fallback
    if os.path.exists(os.path.join(pd, "pipeline_summary.md")):
        return "done"
    if _has_entries(os.path.join(pd, "test_logs")):
        return "test"
    if _has_entries(os.path.join(pd, "dev_logs")):
        return "exec"
    try:
        with open(os.path.join(pd, "plan", "checklist.md")) as f:
            if "[x]" in f.read().lower():
                return "exec"
    except OSError:
        pass
    if os.path.exists(os.path.join(pd, "plan", "plan.md")):
        return "plan"
    return "plan"


def resolve_plan_qa_artifact(job):
    """Read QA from one exact plan directory for QA only.

    Stage authority lives in WorkProjection. This resolver is intentionally
    exact-cardinality and never uses the old token-overlap/mtime selection.
    """
    def value(name, default=None):
        if isinstance(job, dict):
            return job.get(name, default)
        return getattr(job, name, default)

    slug = value("slug") or value("key")
    if not slug:
        return None
    roots = []
    for root in (value("artifact_root"), value("cwd")):
        if not root:
            continue
        root = os.path.realpath(os.path.expanduser(str(root)))
        roots.extend((root, os.path.join(root, ".agent_reports"),
                      os.path.join(root, ".claude_reports")))
    candidates = set()
    route_id = value("route_id") or value("owner_route_id")
    cycle_id = value("cycle_id") or value("cycle")

    def inside(path, root):
        try:
            return os.path.commonpath((os.path.realpath(path), os.path.realpath(root))) == os.path.realpath(root)
        except (OSError, ValueError):
            return False

    def add_cycle_plans(root):
        if not ((isinstance(route_id, str) and route_id)
                or (isinstance(cycle_id, str) and cycle_id)):
            return
        cycles_dir = os.path.join(root, ".runtime", "artifact-producer", "v1", "cycles")
        if not os.path.isdir(cycles_dir) or not inside(cycles_dir, root):
            return
        selected = []
        if cycle_id:
            if isinstance(cycle_id, str) and re.fullmatch(r"cyc_[A-Za-z0-9_-]+", cycle_id):
                selected.append(os.path.join(cycles_dir, cycle_id + ".json"))
        elif isinstance(route_id, str) and route_id:
            hint_path = os.path.join(cycles_dir, ".cycle-routes-index.json")
            hints = _read_cycle_hints(hint_path)
            names = hints.get(route_id, ()) if isinstance(hints, dict) else ()
            for name in names:
                if (not isinstance(name, str) or os.path.basename(name) != name
                        or not name.endswith(".json")):
                    continue
                selected.append(os.path.join(cycles_dir, name))
        for record_path in dict.fromkeys(selected):
            if not inside(record_path, cycles_dir):
                continue
            record = _read_cycle_record(record_path)
            if (not isinstance(record, dict)
                    or (route_id and record.get("route_id") != route_id)
                    or (cycle_id and record.get("cycle_id") != cycle_id)):
                continue
            campaign_id = record.get("campaign_id")
            cycle = record.get("cycle_id")
            if not isinstance(campaign_id, str) or not isinstance(cycle, str):
                continue
            campaign_path = os.path.join(root, ".runtime", "artifact-producer", "v1",
                                         "campaigns", campaign_id + ".json")
            campaign = _read_cycle_record(campaign_path)
            campaign_dirs = []
            campaigns_root = os.path.join(root, "campaigns")
            if (inside(campaigns_root, root) and isinstance(campaign, dict)
                    and campaign.get("campaign_id") == campaign_id
                    and isinstance(campaign.get("locator"), str)):
                campaign_dir = os.path.join(campaigns_root, campaign["locator"])
                if inside(campaign_dir, campaigns_root):
                    campaign_dirs.append(campaign_dir)
            # Legacy readable layout is derived only from the validated stable ID.
            legacy_campaign = os.path.join(campaigns_root, campaign_id)
            if inside(legacy_campaign, campaigns_root):
                campaign_dirs.append(legacy_campaign)
            for campaign_dir in dict.fromkeys(campaign_dirs):
                cpath = os.path.join(campaign_dir, "campaign.json")
                if os.path.isfile(cpath):
                    persisted = _read_cycle_record(cpath)
                    if isinstance(persisted, dict) and persisted.get("campaign_id") != campaign_id:
                        continue
                cycle_dirs = [os.path.join(campaign_dir, record["locator"])
                              if isinstance(record.get("locator"), str) else "",
                              os.path.join(campaign_dir, "cycles", cycle)]
                for cycle_dir in cycle_dirs:
                    if (not cycle_dir or not inside(cycle_dir, campaign_dir)
                            or not inside(cycle_dir, root)):
                        continue
                    plans = os.path.join(cycle_dir, "artifacts", "plans")
                    if (os.path.isdir(plans) and inside(plans, cycle_dir)
                            and inside(plans, root)):
                        try:
                            with os.scandir(plans) as entries:
                                for entry in entries:
                                    if (entry.name.endswith("_" + slug)
                                            and entry.is_dir(follow_symlinks=False)):
                                        candidates.add(os.path.realpath(entry.path))
                        except OSError:
                            pass

    for root in dict.fromkeys(roots):
        add_cycle_plans(root)
        legacy = os.path.join(root, "plans")
        if os.path.isdir(legacy) and inside(legacy, root):
            try:
                with os.scandir(legacy) as entries:
                    for entry in entries:
                        if entry.name.endswith("_" + slug) and entry.is_dir(follow_symlinks=False):
                            candidates.add(os.path.realpath(entry.path))
            except OSError:
                pass
    if len(candidates) != 1:
        return None
    pd = next(iter(candidates))
    for relpath in ("pipeline_state.yaml", os.path.join("plan", "plan.md")):
        try:
            with open(os.path.join(pd, relpath), encoding="utf-8", errors="replace") as f:
                for line in f:
                    s = line.strip()
                    if s.startswith("qa_level:"):
                        return s.split(":", 1)[1].strip()
        except OSError:
            continue
    return None


def _plan_qa(jcwd, slug, key=None, capability=None, worker_role=None):
    """Compatibility wrapper; QA resolution is now exact and separately named."""
    return resolve_plan_qa_artifact({"cwd": jcwd, "slug": slug, "key": key})


_QA_DEFAULT = {
    "code": "thorough",
    "spec": "thorough",
    "research": "thorough",
    "draft": "thorough",
    "refine": "thorough",
    "lab": "light",
    "note": "light",
}


def effective_qa(argv_qa, pipe_qa, jcwd, slug, key, capability=None, worker_role=None,
                 artifact_root=None, lookup_plan=True, *, job=None):
    """Layered qa resolver, first-hit precedence: argv > jobslog(pipe) > plan artifact >
    CONVENTIONS default. Returns (qa, source) — source in argv|jobslog|plan|default|None."""
    if argv_qa:
        return argv_qa, "argv"
    if pipe_qa:
        return pipe_qa, "jobslog"
    v = None
    if lookup_plan:
        context = (dict(job) if isinstance(job, dict) else {
            name: getattr(job, name, None)
            for name in ("route_id", "owner_route_id", "cycle_id", "cycle")
        })
        context.update({"cwd": jcwd, "slug": slug, "key": key,
                                      "artifact_root": artifact_root,
                                      "capability": capability, "worker_role": worker_role})
        v = resolve_plan_qa_artifact(context)
    if v:
        return v, "plan"
    v = _QA_DEFAULT.get(key)
    if v:
        return v, "default"
    return None, None


_STAGE_SUFFIX_RE = re.compile(r"-(?:code-)?(?:plan|exec|execute|test|report)$")


def _slug_stem(slug):
    """Strip a trailing dispatch-depth-2 stage-role suffix (F-15c dedup key): 'fleet-ui-v2-execute'
    -> 'fleet-ui-v2', 'x-code-plan' -> 'x', 'already' unchanged. Display/matching helper
    only — never mutates DispatchJob.slug itself."""
    if not slug:
        return slug
    return _STAGE_SUFFIX_RE.sub("", slug)


def _norm_cwd(p):
    """Normalize a cwd for cross-source string-equality matching (B1/B2, R6): the jobs.log
    `worktree` field is writer-verbatim (dispatch-headless.py:append_job — no
    canonicalization), while a process cwd resolved via `/proc/<pid>/cwd` is already
    symlink-canonical. Both match sides must pass through this SAME helper (realpath) so a
    symlinked or trailing-slash worktree still reconciles against the live process cwd."""
    return os.path.realpath(p)


def _live_claude_cwds(exclude_pids):
    """{normalized_cwd: pid} for live `claude -p` processes not already argv-matched.

    Targets tokenless headless dispatch (stdin-piped `claude -p < promptfile`, and
    session-limit `-p -c` resume — plan §5): argv carries no /autopilot- token, so
    `_scan_processes()` can never surface these as proc jobs. Gate: `comm == "claude"` AND
    an EXACT `-p` token in argv — token-equality via `args.split()` (`"-p" in args.split()`),
    never a substring test, so a `--print` long-form flag or an incidental "-p" inside the
    prompt body is rejected while interactive `claude --resume` sessions stay excluded too
    (R2). cwd is resolved via `os.readlink("/proc/<pid>/cwd")`, falling back to
    `sessions/<pid>.json`'s `cwd` field under the RUNTIME home (`_proj_home()`) if that
    fails (`_ps_lines()` carries no cwd column — procscan.py:53). Keys are normalized with
    `_norm_cwd` (os.path.realpath) so a symlinked/trailing-slash worktree still matches the
    jobs.log row (R6). Two live processes sharing one cwd → lowest pid wins, deterministic
    "earliest wins" (R3). Any per-process OS error is swallowed (skip that process); total
    scan failure (`_ps_lines()` → []) returns {}."""
    result = {}
    for line in procscan._ps_lines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 3)
        if len(parts) < 3:
            continue
        pid_s, comm = parts[0], parts[1]
        args = parts[3] if len(parts) > 3 else ""
        if comm != "claude":
            continue
        if "-p" not in args.split():
            continue
        if not pid_s.isdigit():
            continue
        pid = int(pid_s)
        if pid in exclude_pids:
            continue
        jcwd = None
        try:
            jcwd = os.readlink("/proc/%s/cwd" % pid_s)
            if jcwd.endswith(" (deleted)"):
                jcwd = jcwd[: -len(" (deleted)")]
        except OSError:
            try:
                with open(os.path.join(_proj_home(), "sessions", "%s.json" % pid_s)) as f:
                    jcwd = json.load(f).get("cwd")
            except Exception:
                jcwd = None
        if not jcwd:
            continue
        key = _norm_cwd(jcwd)
        if key not in result or pid < result[key]:
            result[key] = pid
    return result


def _drill_current_case_from_log(path):
    try:
        sz = os.path.getsize(path)
        with open(path, "rb") as f:
            f.seek(max(0, sz - 65536))
            data = f.read().decode("utf-8", "replace")
    except OSError:
        return None
    matches = _DRILL_CASE_LINE.findall(data)
    if not matches:
        return None
    return matches[-1].strip().replace("growing:", "")


def _loop_current_case(args):
    for path in reversed(_DRILL_LOG_PATH.findall(args or "")):
        case_id = _drill_current_case_from_log(path)
        if case_id:
            return case_id
    return None


def _iso_to_epoch(ts):
    """ISO8601 jobs.log timestamp -> epoch seconds (float) | None. Sibling of
    `_iso_elapsed_min` (:806) but returns the raw instant instead of a pre-computed elapsed —
    route.py's `build_views` takes `now` as an argument (purity, §3.3), so the elapsed-minutes
    math for a route-node's `done` row happens there, not here."""
    try:
        dt = datetime.fromisoformat((ts or "").strip())
    except Exception:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


_REGISTRY_EVIDENCE_CACHE = ProjectionCache(max_bytes=48 * 1024 * 1024)
_REGISTRY_FINGERPRINT_CACHE = ProjectionCache(max_entries=16384, max_bytes=16 * 1024 * 1024)
_REGISTRY_MERGED_CACHE = ProjectionCache(max_entries=1, max_bytes=512 * 1024)


class RegistryRouteEvidence(dict):
    """Producer-owned history, unchanged after publication (updates copy it)."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._fingerprint_token = object()

    def fingerprint(self):
        with _PARSED_REGISTRY_CACHE_LOCK:
            held = _REGISTRY_FINGERPRINT_CACHE.get(self._fingerprint_token)
            if held is not None:
                _REGISTRY_FINGERPRINT_CACHE.move_to_end(self._fingerprint_token)
                return held
        value = json.dumps(self, sort_keys=True, default=str)
        with _PARSED_REGISTRY_CACHE_LOCK:
            _REGISTRY_FINGERPRINT_CACHE.remember(self._fingerprint_token, value,
                                               weight=sys.getsizeof(value) + 128)
        return value


class RegistryEvidence(dict):
    """A published registry graph whose route histories have copy-on-write ownership."""


# Per-segment partial folds of ``_registry_evidence_for_path`` (see ``_segmented_evidence``): the
# partial of a segment is a pure function of its rows, which are a pure function of the segment's
# ``records`` tuple (the same object means the same bytes at the same orders; a rewrite that
# recognised a segment keeps that tuple) and of the four classifying functions. One generation per
# path is held (each entry keeps its ``records`` alive, so the id cannot name another tuple).
_REGISTRY_FOLD_PARTS = {}
_REGISTRY_FOLD_STATS = {"segment_folds": 0, "segment_fold_reuses": 0,
                        "index_segment_builds": 0, "index_segment_reuses": 0,
                        "selection_fact_builds": 0, "selection_fact_reuses": 0,
                        "rows_carried_by_segment": 0, "rows_proved_by_fields": 0,
                        "by_fields_rows": 0}
_REGISTRY_INDEX_PARTS = {}


def registry_fold_metrics():
    return dict(_REGISTRY_FOLD_STATS)


def _fold_registry_segment(rows, path):
    """What folding these rows one by one (``_registry_evidence_for_path``) adds, kept apart.

    Returns ``(nodes, attempts)``: ``nodes[route_id][route_node] = (attempt history, values)`` where
    the values are the keys the rows set on the node in file order (later rows win) and the history
    is the entries they appended; ``attempts[attempt_id]`` is the evidence of that attempt's last row.
    """
    nodes = {}
    for registry_order, fields, meta in rows:
        ts, status, _repo, _worktree, slug, _pipe = fields
        route_id = meta.get("route_id")
        route_node = meta.get("route_node")
        attempt_id = meta.get("attempt_id")
        if not attempt_id and (not route_id or not route_node):
            continue
        attempt_contract = _attempt_contract(meta)
        harness = _infer_harness(meta, slug) if attempt_id else None
        if not route_id or not route_node:
            continue
        pid_s = meta.get("pid")
        pid = int(pid_s) if (pid_s or "").isdigit() else None
        attention_reason = _attempt_attention(meta)
        per_route = nodes.get(route_id)
        if per_route is None:
            per_route = nodes[route_id] = {}
        cell = per_route.get(route_node)
        if cell is None:
            cell = per_route[route_node] = ([], {})
        history, values = cell
        history.append({
            "attempt_id": attempt_id,
            "status": status,
            "pid": pid,
            "dispatch_depth": attempt_contract["dispatch_depth"],
            "transport": attempt_contract["transport"],
            "execution_surface": attempt_contract["execution_surface"],
            "registered_worker": attempt_contract["registered_worker"],
            "fallback_hop": attempt_contract["fallback_hop"],
            "contract_status": attempt_contract["attempt_contract_status"],
            "parent_attempt_id": meta.get("parent_attempt_id"),
            "note": meta.get("note"),
            "registry_order": registry_order,
            "attention_reason": attention_reason,
        })
        values.update({
            "route_file": meta.get("route_file"),
            "route_hash": meta.get("route_hash"),
            "parent": meta.get("parent") or meta.get("parent_slug"),
            "parent_attempt_id": meta.get("parent_attempt_id"),
            "registry_order": registry_order,
            "_registry_path": path,
            "attempt_id": attempt_id,
            "attention_reason": (attention_reason
                                 if attempt_contract["attempt_contract_status"] == "current"
                                 else None),
        })
        if attempt_contract["attempt_contract_status"] != "current":
            continue
        values.update({
            "status": status, "slug": slug, "ts": _iso_to_epoch(ts),
            "pid": pid,
            "harness": harness if harness is not None else _infer_harness(meta, slug),
            "model": meta.get("model"),
            "effort": meta.get("effort") or meta.get("reasoning"),
            "completion_gate": meta.get("completion_gate"),
            "note": meta.get("note"),
        })
    latest = {}
    for registry_order, fields, meta in rows:
        if meta.get("attempt_id"):
            latest[meta["attempt_id"]] = (registry_order, fields, meta)
    attempts = {}
    for attempt_id, (registry_order, fields, meta) in latest.items():
        _ts, status, _repo, _worktree, slug, _pipe = fields
        attempts[attempt_id] = {
            "attempt_id": attempt_id,
            "status": status,
            "route_id": meta.get("route_id"),
            "route_node": meta.get("route_node"),
            "harness": _infer_harness(meta, slug),
            "slug": slug,
            "registry_order": registry_order,
            **_attempt_contract(meta),
        }
    return nodes, attempts


def _segmented_evidence(path, rows, functions):
    """The evidence of ``rows`` from per-segment partial folds, or None when they cannot be used.

    The registry's segments are immutable ranges of whole rows; a rewrite recognises the segments
    whose bytes and first order did not change and keeps their ``records``. The partial of such a
    segment is kept, and only new or changed segments are folded; the partials are merged in file
    order with the rules of the row-by-row fold (later rows win per key, histories concatenate,
    an attempt's last row decides). The merge copies, so nothing a kept partial holds is mutated.
    """
    found = _registry_segments_of(path, rows)
    if found is None:
        return None
    absolute, segments = found
    with _PARSED_REGISTRY_CACHE_LOCK:
        held = _REGISTRY_FOLD_PARTS.get(absolute)
    reusable = held[1] if held is not None and all(a is b for a, b in zip(functions, held[0])) else {}
    current, parts, covered = {}, [], 0
    for segment in segments:
        low = bisect.bisect_left(rows, segment.order_start, key=_row_order)
        high = bisect.bisect_left(rows, segment.order_end, key=_row_order)
        covered += high - low
        key = id(segment.records)
        entry = reusable.get(key) or current.get(key)
        if entry is None or entry[0] is not segment.records:
            entry = (segment.records, _fold_registry_segment(rows[low:high], path))
            _REGISTRY_FOLD_STATS["segment_folds"] += 1
        else:
            _REGISTRY_FOLD_STATS["segment_fold_reuses"] += 1
        current[key] = entry
        parts.append(entry[1])
    if covered != len(rows):
        return None
    routes, path_attempts = {}, {}
    for nodes, attempts in parts:
        for route_id, per_route in nodes.items():
            target = routes.get(route_id)
            if target is None:
                target = routes[route_id] = {}
            for route_node, (history, values) in per_route.items():
                cell = target.get(route_node)
                if cell is None:
                    cell = target[route_node] = ([], {})
                cell[0].extend(history)
                cell[1].update(values)
        path_attempts.update(attempts)
    path_result = {}
    for route_id, per_route in routes.items():
        evidence = RegistryRouteEvidence()
        for route_node, (history, values) in per_route.items():
            node = {"attempt_history": history}
            node.update(values)
            evidence[route_node] = node
        path_result[route_id] = evidence
    with _PARSED_REGISTRY_CACHE_LOCK:
        _REGISTRY_FOLD_PARTS[absolute] = (functions, current)
        while len(_REGISTRY_FOLD_PARTS) > _PARSED_REGISTRY_ROWS_LIMIT:
            _REGISTRY_FOLD_PARTS.pop(next(iter(_REGISTRY_FOLD_PARTS)))
    return path_result, path_attempts


def _registry_evidence_for_path(path, rows):
    """Fold only appended records, without mutating any published history graph."""
    key = (type(path), os.fspath(path))
    functions = (_attempt_contract, _infer_harness, _attempt_attention, _iso_to_epoch)
    proof = _registry_rows_proof(path, rows)
    with _PARSED_REGISTRY_CACHE_LOCK:
        held = _REGISTRY_EVIDENCE_CACHE.get(key)
    same_functions = held is not None and all(a is b for a, b in zip(functions, held[1]))
    if same_functions and held[0].token is proof.token:
        return held[2], held[3]
    # The merged view borrows these path-owned graphs. Retire it before a
    # producer replacement/eviction can transfer their ownership to that view.
    with _PARSED_REGISTRY_CACHE_LOCK:
        _REGISTRY_MERGED_CACHE.clear()
    prefix = (same_functions and held[0].owned == proof.owned
              and held[0].policy == proof.policy and len(rows) >= len(held[0].rows)
              and all(old is new or old == new for old, new in zip(held[0].rows, proof.rows)))
    path_result = dict(held[2]) if prefix else {}
    path_attempts = dict(held[3]) if prefix else {}
    suffix = rows[len(held[0].rows):] if prefix else rows
    if not prefix:
        # A rewrite, not an append: only the segments that changed are folded again.
        segmented = _segmented_evidence(path, rows, functions)
        if segmented is not None:
            path_result, path_attempts = segmented
            suffix = ()
    changed_routes, changed_nodes = set(), set()
    for registry_order, fields, parsed_meta in suffix:
        # Parsed metadata is immutable and every consumer below is read-only.
        # Avoid copying every key/value in the large registry for this pass.
        meta = parsed_meta
        ts, status, _repo, _worktree, slug, pipe = fields
        route_id = meta.get("route_id")
        route_node = meta.get("route_node")
        attempt_id = meta.get("attempt_id")
        if not attempt_id and (not route_id or not route_node):
            continue
        attempt_contract = _attempt_contract(meta)
        harness = _infer_harness(meta, slug) if attempt_id else None
        if not route_id or not route_node:
            continue
        pid_s = meta.get("pid")
        pid = int(pid_s) if (pid_s or "").isdigit() else None
        attention_reason = _attempt_attention(meta)
        if route_id not in changed_routes:
            path_result[route_id] = RegistryRouteEvidence(path_result.get(route_id, {}))
            changed_routes.add(route_id)
        if (route_id, route_node) not in changed_nodes:
            node = dict(path_result[route_id].get(route_node, {}))
            node["attempt_history"] = list(node.get("attempt_history", ()))
            path_result[route_id][route_node] = node
            changed_nodes.add((route_id, route_node))
        node_evidence = path_result[route_id][route_node]
        node_evidence.setdefault("attempt_history", []).append({
            "attempt_id": attempt_id,
            "status": status,
            "pid": pid,
            "dispatch_depth": attempt_contract["dispatch_depth"],
            "transport": attempt_contract["transport"],
            "execution_surface": attempt_contract["execution_surface"],
            "registered_worker": attempt_contract["registered_worker"],
            "fallback_hop": attempt_contract["fallback_hop"],
            "contract_status": attempt_contract["attempt_contract_status"],
            "parent_attempt_id": meta.get("parent_attempt_id"),
            "note": meta.get("note"),
            "registry_order": registry_order,
            "attention_reason": attention_reason,
        })
        # route_file/route_hash/parent name WHERE the sealed record lives and who the
        # conductor is — raw registry fields, independent of whether this particular
        # attempt row's OWN dispatch-contract metadata validates as "current". Gating
        # them behind attempt-contract validity silently defeated the code-test
        # verification.md §10 fix for any legacy-schema terminal row: route.
        # resolve_records() found no route_file at all, so a fully-finished route with a
        # perfectly valid sealed record still degraded to an unresolved view.
        node_evidence.update({
            "route_file": meta.get("route_file"),
            "route_hash": meta.get("route_hash"),
            "parent": meta.get("parent") or meta.get("parent_slug"),
            # F-88 gap correction (2026-08-29): keep the exact owner
            # generation and the row's stable registry position after the
            # live child disappears.  Fleet can then retain a verified
            # successor route between stage attempts without relying on a
            # reused display slug or on terminal-update time.
            "parent_attempt_id": meta.get("parent_attempt_id"),
            "registry_order": registry_order,
            # Keep route-owned state identity after the live row disappears.
            # A standalone Fleet must not fall back to its ambient registry
            # when resolving a terminal-only route's completion markers.
            "_registry_path": path,
            "attempt_id": attempt_id,
            "attention_reason": (attention_reason
                                 if attempt_contract["attempt_contract_status"] == "current"
                                 else None),
        })
        if attempt_contract["attempt_contract_status"] != "current":
            continue
        node_evidence.update({
            "status": status, "slug": slug, "ts": _iso_to_epoch(ts),
            "pid": pid,
            "harness": harness if harness is not None else _infer_harness(meta, slug),
            "model": meta.get("model"),
            "effort": meta.get("effort") or meta.get("reasoning"),
            "completion_gate": meta.get("completion_gate"),
            "note": meta.get("note"),
        })
    latest = {}
    for registry_order, fields, meta in suffix:
        if meta.get("attempt_id"):
            latest[meta["attempt_id"]] = (registry_order, fields, meta)
    for attempt_id, (registry_order, fields, meta) in latest.items():
        _ts, status, _repo, _worktree, slug, _pipe = fields
        attempt_contract = _attempt_contract(meta)
        path_attempts[attempt_id] = {
            "attempt_id": attempt_id,
            "status": status,
            "route_id": meta.get("route_id"),
            "route_node": meta.get("route_node"),
            "harness": _infer_harness(meta, slug),
            "slug": slug,
            "registry_order": registry_order,
            **attempt_contract,
        }
    with _PARSED_REGISTRY_CACHE_LOCK:
        # A schema-derived charge (about 3 KB of evidence per row, measured on the live shape):
        # measuring the exact graph walks every row's evidence again on every new generation.
        _REGISTRY_EVIDENCE_CACHE.remember(key, (proof, functions, path_result, path_attempts),
                                          weight=len(rows) * 3000 + 4096)
        if key in _REGISTRY_EVIDENCE_CACHE:
            _REGISTRY_EVIDENCE_CACHE.move_to_end(key)
        while len(_REGISTRY_EVIDENCE_CACHE) > _PARSED_REGISTRY_ROWS_LIMIT:
            _REGISTRY_EVIDENCE_CACHE.popitem(last=False)
    return path_result, path_attempts


def _scan_registry_evidence(paths):
    """Return terminal-surviving route evidence and an exact-attempt drain index.

    Both projections come from one registry snapshot. Route nodes keep their existing
    last-occurrence-wins behavior, while attempts are keyed by ``attempt_id`` rather than
    slug/cwd/PID. The second result contains only current, terminal registered stages;
    a still-live proc row for one of those exact attempts is a runtime drain, not a new
    stage row.

    The return shape is ``(route_nodes, terminal_registered_attempts)``.
    """
    result = RegistryEvidence()
    latest_attempts = {}
    if isinstance(paths, (str, bytes, os.PathLike)):
        paths = [paths]
    pieces = []
    for path in paths:
        rows = parsed_registry_rows(path)
        path_result, path_attempts = _registry_evidence_for_path(path, rows)
        proof = _registry_rows_proof(path, rows)
        pieces.append(((type(path), os.fspath(path)), proof, path_result, path_attempts))
    signature = ((tuple((key, proof.token) for key, proof, _result, _attempts in pieces),
                  frozenset(_TERMINAL_REGISTRY_STATUSES), _registry_evidence_for_path)
                 if all(proof.owned for _key, proof, _result, _attempts in pieces) else None)
    with _PARSED_REGISTRY_CACHE_LOCK:
        cached = _REGISTRY_MERGED_CACHE.get(signature) if signature is not None else None
        if cached is not None:
            # Callers own the outer mappings, as before. Their immutable
            # per-route histories already have producer ownership.
            return RegistryEvidence(cached[0]), dict(cached[1])
    overlays = {}
    for _key, _proof, path_result, path_attempts in pieces:
        # Candidate paths are precedence-ordered (canonical first). Preserve
        # last-occurrence-wins inside each file, but never let a later legacy
        # registry overwrite canonical terminal evidence or attempt identity.
        for route_id, nodes in path_result.items():
            if route_id not in result:
                result[route_id] = nodes
            elif any(node not in result[route_id] for node in nodes):
                target = result[route_id] = RegistryRouteEvidence(result[route_id])
                for route_node, evidence in nodes.items():
                    target.setdefault(route_node, evidence)
                overlays[route_id] = target
        for attempt_id, evidence in path_attempts.items():
            latest_attempts.setdefault(attempt_id, evidence)

    terminal_attempts = {
        attempt_id: evidence
        for attempt_id, evidence in latest_attempts.items()
        if evidence["status"] in _TERMINAL_REGISTRY_STATUSES
        and evidence["attempt_contract_status"] == "current"
        and evidence["transport"] == "headless"
        and evidence["execution_surface"] == "registered-headless"
        and evidence["registered_worker"] is True
        and evidence["dispatch_depth"] in (1, 2)
        and evidence["route_id"]
        and evidence["route_node"]
    }
    with _PARSED_REGISTRY_CACHE_LOCK:
        owned = all(proof.owned and (held := _REGISTRY_EVIDENCE_CACHE.get(key)) is not None
                    and held[0].token is proof.token and held[2] is part and held[3] is attempts
                    for key, proof, part, attempts in pieces)
        if owned:
            # Own the outer tables and merged overlays. Path-cache changes
            # release their borrowed child graphs before their producer.
            weight = (sys.getsizeof(result) + sys.getsizeof(terminal_attempts)
                      + sys.getsizeof(signature) + sys.getsizeof(signature[0]) + 1024
                      + sum(sys.getsizeof(item) + sys.getsizeof(item[0]) for item in signature[0])
                      + sum(sys.getsizeof(item) + sys.getsizeof(item.__dict__) + 32
                            for item in overlays.values()))
            _REGISTRY_MERGED_CACHE.remember(
                signature, (RegistryEvidence(result), dict(terminal_attempts)), weight=weight)
    return result, terminal_attempts


def _scan_route_nodes(paths):
    """{route_id: {node_id: {...}}} — F-28a (§3.3): unlike `_scan_jobs_log`, this pass keeps
    TERMINAL rows (done/killed/cancelled). A route node that just finished has no live job row
    left (`_scan_jobs_log` drops terminal rows before classification, dispatch.py:845-846), so
    without this separate pass a completed node could never render `✓` (plan §3.3's "설계상 가장
    놓치기 쉬운 지점"). Rereads the same jobs.log files (§3.2.3 — `_jobs_log_fields` precedent,
    not a new I/O pattern); last-occurrence-wins per (route_id, route_node), same reconciliation
    idiom as `_scan_jobs_log`'s per-slug dedup."""
    return _scan_registry_evidence(paths)[0]


def _suppress_terminal_attempt_proc_jobs(proc_jobs, terminal_attempts):
    """Drop only duplicate proc jobs for exact terminal registered stages.

    The semantic stage remains in ``last_route_nodes``. Sessions are deliberately not
    accepted by this helper, so native subagents and unrelated same-cwd harness sessions
    cannot disappear through registry reconciliation.
    """
    kept = []
    for job in proc_jobs:
        evidence = terminal_attempts.get(getattr(job, "attempt_id", None))
        exact_stage = (
            getattr(job, "source", None) == "proc"
            and evidence is not None
            and getattr(job, "route_id", None) == evidence.get("route_id")
            and getattr(job, "route_node", None) == evidence.get("route_node")
            and (
                not evidence.get("harness")
                or not getattr(job, "harness", None)
                or job.harness == evidence["harness"]
            )
        )
        if not exact_stage:
            kept.append(job)
    return kept


# --- source (a): process scan (uncapped, no related() filter) ---
def _dispatch_env_candidate(comm, args):
    """Bound /proc environ reads to plausible runtime/dispatch processes."""

    executable = os.path.basename((args.split(None, 1) or [""])[0])
    return (
        os.path.basename(comm) in _KNOWN_HARNESSES
        or executable in _KNOWN_HARNESSES
        or "app-server" in args
        or "dispatch" in args
    )


def _proc_parent_session_id(env):
    """The session a scanned process runs under: the registered parent, else the
    session id the process inherited from whichever harness started it."""

    return (
        env.get("AGENT_DISPATCH_PARENT_SESSION_ID")
        or _session_label(env, default="")
        or None
    )


def _scan_processes():
    jobs = []
    seen = set()
    observed_registries = {}
    for line in procscan._ps_lines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 3)
        if len(parts) < 3:
            continue
        pid_s, _comm, etime = parts[0], parts[1], parts[2]
        args = parts[3] if len(parts) > 3 else ""
        ms = _AUTOPILOT.findall(args)
        loop = _LOOPS.search(args)
        env = (
            procscan.read_environ(pid_s)
            if (ms or loop or _dispatch_env_candidate(_comm, args))
            else {}
        )
        observed_attempt = env.get("AGENT_DISPATCH_ATTEMPT_ID")
        observed_registry = env.get("AGENT_DISPATCH_JOBS")
        if observed_attempt and observed_registry and os.path.isabs(observed_registry):
            observed_registries.setdefault(observed_registry, set()).add(observed_attempt)
        # Session-end distillers and Fleet title refreshers can inherit dispatch
        # metadata and even contain `/autopilot-*` as prompt data. They are support
        # workers, not dispatch jobs; procscan exposes them only through the dedicated
        # mem-worker path when `a` is enabled.
        if env.get("MEM_DISTILL") == "1" or env.get("FLEET_TITLE_REFRESH") == "1":
            continue
        # F-71 (user-reported misattribution): the gate used to be `"claude" in args`,
        # so ANY harness worker whose argv/prompt merely mentioned the word claude —
        # an OpenCode dispatch carrying a hearting prompt, for instance — became a
        # hardcoded `harness="claude"` proc row and the board showed three Claude
        # sessions where one was OpenCode. The process's own comm is the identity.
        proc_harness = _comm if _comm in procscan.HARNESSES else None
        if ms and (proc_harness or "claude" in args):
            if os.path.basename(args.split(None, 1)[0]) in _SHELLS:
                continue                      # launcher shell wrapper, not the harness process
            try:
                jcwd = os.readlink("/proc/%s/cwd" % pid_s)
            except OSError:
                jcwd = ""
            if jcwd.endswith(" (deleted)"):
                jcwd = jcwd[: -len(" (deleted)")]
            key = ms[-1]
            env_capability_mode = env.get("AGENT_DISPATCH_CAPABILITY_MODE") or None
            env_worker_mode = env.get("AGENT_DISPATCH_WORKER_MODE") or None
            mode = (
                None
                if env_capability_mode or env_worker_mode
                else (_MODE.findall(args) or [None])[-1]
            )
            worker_type = env.get("AGENT_DISPATCH_WORKER_TYPE")
            unit = env.get("AGENT_DISPATCH_UNIT") or None
            capability_mode, worker_mode, mode_axis_conflict = _dispatch_mode_axes(
                {
                    "capability_mode": env_capability_mode
                    or (_CAPABILITY_MODE.findall(args) or [None])[-1],
                    "worker_mode": env_worker_mode
                    or (_WORKER_MODE.findall(args) or [None])[-1],
                    "mode": mode,
                    "worker_role": env.get("AGENT_DISPATCH_WORKER_ROLE"),
                },
                worker_type=worker_type,
                unit=unit,
            )
            qa_hits = [q for q in _QA.findall(args) if q in _QA_LEVELS]
            qa = qa_hits[-1] if qa_hits else None
            slug = os.path.basename(jcwd.rstrip("/")) if jcwd else ""
            dkey = "%s:%s" % (key, slug)
            if dkey in seen:
                continue
            seen.add(dkey)
            parent_sid = _proc_parent_session_id(env)
            parent_slug = env.get("AGENT_DISPATCH_PARENT_SLUG")
            depth = _parse_depth(env.get("AGENT_DISPATCH_DEPTH"))
            attempt_contract = _attempt_contract({
                "attempt_schema_version": env.get(
                    "AGENT_DISPATCH_ATTEMPT_SCHEMA_VERSION"
                ),
                "dispatch_depth": env.get("AGENT_DISPATCH_DEPTH"),
                "transport": env.get("AGENT_DISPATCH_TRANSPORT"),
                "execution_surface": env.get("AGENT_DISPATCH_EXECUTION_SURFACE"),
                "registered_worker": env.get("AGENT_DISPATCH_REGISTERED_WORKER"),
                "fallback_hop": env.get("AGENT_DISPATCH_FALLBACK_HOP"),
            })
            is_child = env.get("AGENT_SESSION_ROLE", "").lower() == "worker" or env.get("CLAUDE_CODE_CHILD_SESSION") == "1" or bool(parent_slug or parent_sid)
            q, qsrc = effective_qa(qa, None, jcwd, slug, key,
                                   artifact_root=env.get("AGENT_ARTIFACT_ROOT"), lookup_plan=False)
            jobs.append(DispatchJob(
                key=key, stage=None, mode=mode,
                capability_mode=capability_mode, worker_mode=worker_mode,
                mode_axis_conflict=mode_axis_conflict, qa=q,
                elapsed_min=etime_to_min(etime), slug=slug, cwd=jcwd,
                parent_sid=parent_sid, parent_slug=parent_slug, is_child=is_child,
                qa_source=qsrc, source="proc", harness=proc_harness or "claude",
                artifact_root=env.get("AGENT_ARTIFACT_ROOT"),
                pid=int(pid_s) if pid_s.isdigit() else None,
                proc_start=procscan.read_proc_start(pid_s) if pid_s.isdigit() else None,
                model=_claude_job_model(pid_s, jcwd), depth=depth,
                **attempt_contract,
                intensity=env.get("AGENT_DISPATCH_INTENSITY"),
                worker_type=worker_type,
                assigned_contract=env.get("AGENT_DISPATCH_ASSIGNED_CONTRACT"),
                unit=unit,
                worker_role=env.get("AGENT_DISPATCH_WORKER_ROLE"),
                capability_owner=env.get("AGENT_DISPATCH_OWNER"),
                effort=env.get("AGENT_DISPATCH_EFFORT"),
                model_role=env.get("AGENT_DISPATCH_MODEL_ROLE"),
                route_file=env.get("AGENT_ROUTE_FILE") or None,
                route_id=env.get("AGENT_ROUTE_ID") or None,
                route_node=env.get("AGENT_ROUTE_NODE") or None,
                attempt_id=env.get("AGENT_DISPATCH_ATTEMPT_ID") or None,
                # AGENT_ROUTE_HASH is not exported by the headless launcher (§3.2.2) — a proc
                # job's route_hash stays None; integrity still rests on the record's own
                # recomputed hash (route.py P1), so this is not a weaker check.
            ))
        elif loop:
            key = loop.group(1)
            current_case = _loop_current_case(args)
            if current_case:
                dkey = "%s:%s" % (key, current_case)
            else:
                if any(k.startswith(key + ":") for k in seen):
                    continue
                dkey = key
            if dkey in seen:
                continue
            seen.add(dkey)
            try:
                jcwd = os.readlink("/proc/%s/cwd" % pid_s)
            except OSError:
                jcwd = ""
            if jcwd.endswith(" (deleted)"):
                jcwd = jcwd[: -len(" (deleted)")]
            parent_sid = _proc_parent_session_id(env)
            parent_slug = env.get("AGENT_DISPATCH_PARENT_SLUG")
            parent_cwd = env.get("AGENT_DISPATCH_PARENT_CWD") or (env.get("PWD") if parent_sid else None)
            is_child = env.get("AGENT_SESSION_ROLE", "").lower() == "worker" or env.get("CLAUDE_CODE_CHILD_SESSION") == "1" or bool(parent_slug or parent_sid)
            jobs.append(DispatchJob(
                key=key, stage="running", mode="loop/%s" % key,
                elapsed_min=etime_to_min(etime), slug=current_case or key, cwd=jcwd,
                parent_sid=parent_sid, parent_cwd=parent_cwd, parent_slug=parent_slug,
                is_child=is_child, source="proc", harness="claude" if env.get("CLAUDECODE") or "claude" in args else None,
                pid=int(pid_s) if pid_s.isdigit() else None,
                proc_start=procscan.read_proc_start(pid_s) if pid_s.isdigit() else None,
                worker_role=current_case,
                capability_owner=key,
                effort=env.get("AGENT_DISPATCH_EFFORT"),
                model_role=env.get("AGENT_DISPATCH_MODEL_ROLE"),
                attempt_id=env.get("AGENT_DISPATCH_ATTEMPT_ID") or None,
            ))
    _scan_processes.observed_registries = observed_registries
    return jobs


_scan_processes.observed_registries = {}


def _validated_split_registry_paths(canonical_paths, observed=None, session_rows=()):
    """Return live process-selected registries outside Fleet's canonical set.

    A path is admitted only when the same-user process environment names an exact
    attempt, that file contains its latest row, and its parent is a session Fleet
    actually collected. This keeps fixture workers out of the read-only visibility
    fallback while real launch defects remain marked ``registry-split``. Canonical
    registry rows do not depend on parent visibility.
    """

    observed = (
        getattr(_scan_processes, "observed_registries", {})
        if observed is None
        else observed
    )
    canonical = {os.path.realpath(path) for path in canonical_paths}
    parent_ids = {s.session_id for s in session_rows if s.session_id}
    result = {}
    for raw_path, attempts in observed.items():
        if not isinstance(raw_path, str) or not os.path.isabs(raw_path):
            continue
        real = os.path.realpath(raw_path)
        if real in canonical or not _registry_file(raw_path):
            continue
        parsed = parsed_registry_rows(raw_path)
        error, _malformed = _registry_diagnostics(raw_path)
        if isinstance(error, FileNotFoundError):
            continue
        if error is not None:
            raise error
        derived = _registry_derived_index(raw_path, parsed)
        latest = {attempt: meta for attempt, (_order, _fields, meta)
                  in derived["latest_by_attempt"].items() if attempt in attempts}
        matched = {attempt for attempt, meta in latest.items()
                   if (meta.get("parent_sid") or meta.get("parent_session_id")) in parent_ids}
        if matched:
            result[raw_path] = matched
    return result


# --- source (b): jobs.log tolerant merge ---
@functools.lru_cache(maxsize=8192)
def _iso_elapsed_start(ts, parser):
    try:
        raw = ts.strip()
        # Registry rows stamp `…Z`; fromisoformat only learned that suffix in 3.11.
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = parser.fromisoformat(raw)
    except Exception:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _iso_elapsed_min(ts):
    if not isinstance(ts, str):
        return None
    dt = _iso_elapsed_start(ts, datetime)
    if dt is None:
        return None
    return max(0, int((datetime.now(timezone.utc) - dt).total_seconds() // 60))


def _scan_jobs_log(path, seen_slugs, seen_keys=None, registry_priority=0,
                    live_attempt_ids=None, canonical_attempts=None,
                    proc_attempts_by_slug=None, proc_pid_identities=None,
                    seen_attempts=None, allowed_attempt_ids=None, include_stall=True):
    jobs = []
    malformed = 0
    seen_attempts = set() if seen_attempts is None else seen_attempts
    rows = parsed_registry_rows(path)
    error, malformed = _registry_diagnostics(path)
    if isinstance(error, FileNotFoundError):
        return jobs, 0
    if error is not None:
        raise error
    # Reconcile each job to its LATEST row before deciding live-ness. Identity key = slug,
    # NOT the worktree path: a terminal (done/killed/cancelled) row drops the worktree to '-'
    # after harvest, so a path key would never match the earlier running row and the job would
    # zombie forever at its running timestamp. A slug appears running→done chronologically
    # (append order), so last-occurrence wins. (Bug: an `open/running`-first filter let a later
    # `done` never cancel the running row — 290h phantom jobs. User report 2026-07-01.)
    # F-97e (2026-09-02): identity is the ATTEMPT, not the slug. An owner and its
    # dispatch-depth-2 children share one jobs.log slug, so slug-keyed latest-wins
    # DESTROYED the open depth-1 owner row before any liveness or render logic ran
    # (measured: rows 331/335/338/339/341 of jobs.log, owner att-c981df61 vanished).
    # The 290h phantom fix above needs last-occurrence-wins WITHIN one job, which
    # attempt_id satisfies exactly: it is stable across a job's running→done rows and
    # distinct between jobs. Rows predating attempt_id fall back to the slug, so their
    # behaviour is byte-identical.
    derived = _registry_derived_index(path, rows)
    latest = derived["latest_jobs"]
    selected, alive_keys, expired, observed_identities = _job_selection(
        derived, live_attempt_ids, include_stall=include_stall)
    # A unit worker a worker started (`caller_attempt_id`) hangs below that worker's own row. Its `parent_slug` is
    # only that hang for the older job list; the route readers follow `caller_attempt_id` itself (the job's own
    # field), and the owner-child link (`projection._owner_children`) ignores a called row.
    slug_of_attempt = {value[2].get("attempt_id"): value[1][4] for value in latest.values()
                       if value[2].get("attempt_id")}
    for key in selected:
        registry_order, fields, parsed_meta = latest[key]
        if (allowed_attempt_ids is not None
                and parsed_meta.get("attempt_id") not in allowed_attempt_ids):
            continue
        meta = parsed_meta
        ts, status, repo, worktree, slug, pipe = fields
        row_age_min = (361 if key in expired and key not in alive_keys
                       and meta.get('attempt_id') not in (canonical_attempts or ())
                       else _iso_elapsed_min(ts))
        afterglow = False
        dead_terminal_owner = False
        row_terminal_mismatch = False
        if status not in ("open", "running"):
            # F-64: before dropping a terminal row, let process truth veto the registry
            # word — a row whose own authoritative pid identity is still alive is a live
            # dispatch wearing a wrong state (observed 2026-08-14: a completion supervisor
            # closed a multi-turn codex attempt at its first turn.completed; the worker ran
            # on for hours while the session row hid as a dispatch child and the job row
            # dropped as done — the whole dispatch vanished from the screen).
            if ((key in alive_keys) if alive_keys is not None else
                    _terminal_row_process_alive(meta, live_attempt_ids=live_attempt_ids)):
                row_terminal_mismatch = True
            # F-46: `done` within the afterglow window survives as a display-only row
            # (status stays the verbatim registry word `done`; `afterglow=True` is the
            # additive display marker — `--json` consumers see no changed key meaning).
            # Every other terminal word — and any `done` older than the window — is dropped
            # exactly as before, so the row self-clears on the next tick past the window.
            elif status != "done" or row_age_min is None or row_age_min > DONE_AFTERGLOW_MIN:
                # F-83: a dispatch-depth-1 owner the supervisor closed as `dead-*` keeps its
                # row past the afterglow window while its bound route still has open work.
                # Dropping it left the owning main session with no card, so the route fell
                # back to the legacy multi-line stage surface (user 2026-08-26 "stage 형식이
                # old 스타일로 박스없이 남아있잖아"). `_retain_dead_terminal_owners` drops
                # it again once the route closes or a newer owner binds the same route.
                if not _dead_terminal_owner_row(status, meta):
                    continue                  # newest state is terminal → not live
                dead_terminal_owner = True
            else:
                afterglow = True
        cwd = worktree if worktree not in ("-", "(main-tree)") else ""
        row_attempt = meta.get("attempt_id")
        # F-71: when a proc row and this registry row describe the SAME attempt, the
        # registry row is the canonical identity (it carries the launch's own harness,
        # unit and route), so it must survive slug dedup — collect() then drops the
        # proc twin. Without this the proc row's guessed identity won the display.
        attempt_owned = bool(row_attempt and canonical_attempts is not None
                             and row_attempt in canonical_attempts)
        _registry_pid_tuple = (observed_identities[key] if observed_identities is not None
                               else _authoritative_registry_pid(meta))
        registry_pid_identity = _registry_pid_tuple[:2]
        # F-97e: a registry row is the twin of a proc row only when they are the SAME job.
        # Evidence, strongest first: same attempt id (attempt_owned), same authoritative
        # pid identity, or — for rows predating attempt_id — the legacy slug heuristic.
        # A row carrying an attempt id that the proc side demonstrably does not hold is a
        # DISTINCT job and must never be vetoed by a shared slug (owner vs. its children).
        proc_claims = (proc_attempts_by_slug or {}).get(slug) or set()
        if attempt_owned:
            twin_of_proc = False                    # registry row is canonical; F-71 drops the proc twin
        elif row_attempt and proc_claims and row_attempt not in proc_claims:
            twin_of_proc = False                    # proc side names other attempts → distinct job
        elif registry_pid_identity[0] and proc_pid_identities and registry_pid_identity in proc_pid_identities:
            twin_of_proc = True
        elif row_attempt and proc_claims:
            twin_of_proc = True
        else:
            twin_of_proc = not row_attempt          # legacy row with no attempt id → slug heuristic
        if twin_of_proc and slug in seen_slugs:
            continue                          # already shown as a live process job
        # F-15c: (normalized cwd, slug-stem) dedup — a stage-worker registry row
        # (fleet-ui-v2-execute) reconciles against its already-shown proc job
        # (fleet-ui-v2) ONLY when both cwd and stem match; a different worktree (conductor
        # vs its own dispatch-depth-2 child, OPERATIONS §5.10) never collapses, so both stay visible.
        if (twin_of_proc and cwd and seen_keys
                and (_norm_cwd(cwd), _slug_stem(slug)) in seen_keys):
            continue
        if key in seen_attempts:
            continue                          # this attempt already emitted from another registry root
        seen_attempts.add(key)
        seen_slugs.add(slug)                  # kept: legacy rows without attempt_id still need it
        # The merged observer will apply F-83's existing six-hour bound. Avoid
        # constructing thousands of already-expired owner objects first, while
        # preserving their registry-order deduplication effects. Quick grouping
        # still sees its historical rows, as in the original classifier.
        if (not include_stall and not attempt_owned and dead_terminal_owner and (row_age_min or 0) > 360
                and meta.get('intensity') != 'quick'):
            continue
        meta = dict(meta)
        attempt_contract = _attempt_contract(meta)
        pname = meta.get("_name") or repo or "job"
        # _parse_pipe_meta already strips any `autopilot-` prefix on a successful parse; this
        # covers the fallback-name path (parse failure) where pname = repo or "job".
        if pname.startswith("autopilot-"):
            pname = pname[len("autopilot-"):]   # normalize to proc key form (code/spec/…)
        capability = meta.get("capability")
        worker_role = meta.get("worker_role")
        q, qsrc = effective_qa(None, meta.get("qa"), cwd, slug, pname, capability, worker_role,
                               artifact_root=meta.get("artifact_root"), lookup_plan=False)
        parent_slug = meta.get("parent") or meta.get("parent_slug") or None
        parent_sid = meta.get("parent_sid") or meta.get("parent_session_id") or None
        parent_cwd = meta.get("parent_cwd") or meta.get("parent_worktree") or None
        parent_managed_dir = _managed_parent_dir(meta.get("managed_sidecar_log"))
        called_by = slug_of_attempt.get(meta.get("caller_attempt_id")) if meta.get("caller_attempt_id") else None
        if called_by and not parent_slug:
            parent_slug = called_by
        harness = _infer_harness(meta, slug)
        worker_type = meta.get("worker_type")
        unit = meta.get("unit") or None
        capability_mode, worker_mode, mode_axis_conflict = _dispatch_mode_axes(
            meta, worker_type=worker_type, unit=unit
        )
        pid_s = meta.get("pid", "")
        pid_local = int(pid_s) if pid_s.isdigit() else None
        pid_local_start = meta.get("pid_start") or meta.get("proc_start")
        registry_pid, registry_start, identity_source = _registry_pid_tuple
        pid_host_s = meta.get("pid_host", "")
        pgid_s = meta.get("pgid", "")
        job = DispatchJob(
            key=pname, stage=status, mode=meta.get("mode"),
            capability_mode=capability_mode, worker_mode=worker_mode,
            mode_axis_conflict=mode_axis_conflict, qa=q,
            elapsed_min=row_age_min, slug=slug or worktree or repo,
            cwd=cwd, parent_sid=parent_sid, parent_cwd=parent_cwd,
            caller_sid=meta.get("caller_sid") or None, caller_harness=meta.get("caller_harness") or None,
            caller_pane=meta.get("caller_pane") or None, caller_cwd=meta.get("caller_cwd") or None,
            parent_managed_dir=parent_managed_dir,
            parent_slug=parent_slug,
            caller_attempt_id=meta.get("caller_attempt_id") or None,
            is_child=bool(parent_slug or parent_sid or parent_cwd or parent_managed_dir),
            qa_source=qsrc, source="jobs", status=status,
            harness=harness, model=meta.get("model"), resolved_model=meta.get("resolved_model"),
            pid=registry_pid, proc_start=registry_start,
            pid_scope=meta.get("pid_scope"),
            pid_local=pid_local, pid_local_start=pid_local_start,
            pid_host=int(pid_host_s) if pid_host_s.isdigit() else None,
            pid_host_start=meta.get("pid_host_start"),
            pid_host_ns=meta.get("pid_host_ns"), pid_ns=meta.get("pid_ns"),
            pid_observer_ns=meta.get("pid_observer_ns"),
            pid_host_proof=meta.get("pid_host_proof"),
            pgid=int(pgid_s) if pgid_s.isdigit() else None,
            pid_identity_source=identity_source,
            profile=meta.get("profile"),
            # The route-relative depth stays 1 in the registry; Fleet nests a called worker one level below its caller.
            depth=max(_parse_depth(meta.get("dispatch_depth", meta.get("depth"))), 2 if called_by else 1),
            **attempt_contract,
            intensity=meta.get("intensity"),
            worker_type=worker_type,
            assigned_contract=meta.get("assigned_contract"),
            unit=unit,
            worker_role=worker_role,
            capability_owner=meta.get("owner") or meta.get("capability_owner"),
            effort=meta.get("effort") or meta.get("reasoning") or meta.get("variant"),
            model_role=meta.get("model_role"),
            model_profile=meta.get("model_profile"), model_tier=meta.get("model_tier"),
            profile_granularity=meta.get("profile_granularity"),
            profile_selection_source=meta.get("profile_selection_source"),
            profile_resolver_version=meta.get("profile_resolver_version"),
            profile_demand_digest=meta.get("profile_demand_digest"),
            profile_selection_digest=meta.get("profile_selection_digest"),
            profile_judgment_floor=meta.get("profile_judgment_floor"),
            parallel_group=meta.get("parallel_group") or meta.get("replica_group"),
            replica_group=meta.get("replica_group"),
            perspective=meta.get("perspective") or meta.get("batch_perspective"),
            parallel_leg_index=_parse_optional_int(meta.get("batch_parallel_leg_index")),
            parallel_leg_count=_parse_optional_int(meta.get("batch_declared_size")),
            route_file=meta.get("route_file"), route_id=meta.get("route_id"),
            route_hash=meta.get("route_hash"), route_node=meta.get("route_node"),
            owner_route_file=meta.get("owner_route_file"),
            owner_route_id=meta.get("owner_route_id"),
            owner_route_hash=meta.get("owner_route_hash"),
            attempt_id=meta.get("attempt_id"),
            artifact_root=meta.get("artifact_root"),
            registry_order=registry_order,
            registry_priority=registry_priority,
            afterglow=afterglow,
            row_terminal_mismatch=row_terminal_mismatch,
        )
        job._log_file = meta.get("log_file")
        job._launch_home = meta.get("launch_home")
        job._registry_path = path
        job._dead_terminal_owner = dead_terminal_owner
        if dead_terminal_owner:
            job.note = meta.get("note") or "dead-runtime-exit"
        job._registry_metadata = dict(meta)
        job._registered_only = row_is_registered_only(status, meta)
        job._context_execution_started_at = _iso_to_epoch(ts)
        job.attention_reason = _attempt_attention(meta)
        if include_stall:
            _attach_stall_observation(job)
        job._registry_repo = repo
        job._registry_worktree = cwd
        jobs.append(job)
    quick_groups = {}
    for job in jobs:
        # F-46: an afterglow row is a finished attempt, not a live one — it must never make a
        # legitimate successor look like `quick-multiple-live`, and its own contract shape is
        # already settled history.
        if job.afterglow:
            continue
        # A serial owner row: a quick route's rows, and the owner of any route that makes its work itself
        # (the node `one-shot`; the middle cell `solo·standard` is one). Its depth-2 review is not held to this shape.
        serial_owner = job.worker_type == "owner" and job.route_node == "one-shot"
        if not (job.intensity == "quick" or serial_owner) or not job.route_id or not job.route_node:
            continue
        key = (job.route_id, job.route_node)
        quick_groups.setdefault(key, []).append(job)
        violations = []
        # (a unit leg a worker called hangs below that worker for the older job list through `parent_slug`, which is no
        # owner link: that one is not held to the owner-child shape; its depth still is: `caller_attempt_receipt` writes the
        # field only on a depth-1 unit leg, so a called row at another depth is a wrong row)
        if job.dispatch_depth != 1 or (job.parent_slug and not job.caller_attempt_id):
            violations.append("quick-shape")
        if (
            job.execution_surface != "registered-headless"
            or job.registered_worker is not True
        ):
            violations.append("quick-surface")
        # N4: display must mirror the registration contract, not a stale copy of
        # it. Quick's same-harness pin applies to the WORK node (`one-shot`)
        # only; its two frame legs are an advisory pair whose one mandatory
        # independence axis IS cross-harness. Without this exception Fleet
        # paints a healthy cross-harness frame leg as broken, and an operator
        # cancels a working round trip.
        if job.fallback_hop != "same-harness-headless" and not (
            job.worker_type == "frame"
            and job.route_node in ("frame", "frame-alternative")
        ):
            violations.append("quick-fallback")
        if violations:
            job.attempt_contract_status = "invalid:" + ",".join(violations)
    for group in quick_groups.values():
        if len(group) > 1:
            for job in group:
                job.attempt_contract_status = "invalid:quick-multiple-live"
    return jobs, malformed


def _attach_stall_observation(job):
    job.stall_observation = _attempt_stall_attention(job)
    if job.stall_observation and not job.attention_reason:
        job.attention_reason = ("attempt-stalled" if job.stall_observation.get("state") == "stalled"
                                else "attempt-check")


def _jobs_log_fields(paths, *, slugs=None, attempts=None):
    """Return slug and exact-attempt metadata indexes from jobs.log.

    The slug index preserves the legacy latest-row-wins behavior.  The attempt
    index is separate because a proc row for an older live retry must not inherit
    route, transcript, or artifact fields from a newer row with the same slug.
    Both indexes are tolerant of missing files and malformed rows, and preserve
    first-registry-wins precedence across registry files.
    """
    if isinstance(paths, (str, bytes, os.PathLike)):
        paths = [paths]
    fields_by_slug = {}
    fields_by_attempt = {}
    for path in paths:
        path_fields = {}
        rows = parsed_registry_rows(path)
        error, _malformed = _registry_diagnostics(path)
        if isinstance(error, FileNotFoundError):
            continue
        if error is not None:
            raise error
        path_attempts = {}
        for _order, fields, parsed_meta in rows:
            slug = fields[4]
            attempt_id = parsed_meta.get("attempt_id")
            want_slug = slugs is None or slug in slugs
            want_attempt = attempts is None or attempt_id in attempts
            if not (want_slug or want_attempt) or not any(field.strip() for field in fields):
                continue
            value = dict(parsed_meta)
            value["_registry_path"] = path
            if want_slug:
                path_fields[slug] = value
            if want_attempt and attempt_id:
                path_attempts[attempt_id] = value
        for slug, value in path_fields.items():
            if slug not in fields_by_slug:
                fields_by_slug[slug] = value         # first registry wins across files
        for attempt_id, value in path_attempts.items():
            if attempt_id not in fields_by_attempt:
                fields_by_attempt[attempt_id] = value  # first registry wins across files
    return fields_by_slug, fields_by_attempt


def _reconcile_drill_rows(jobs, now=None, codex_index=None):
    """Merge duplicate registry and process rows for the same drill run.

    Keep the registry row, absorb the process PID and its liveness as tier-2 EVIDENCE,
    and never write the registry.

    F-25: this used to overwrite `r.liveness` directly, which made it a second, competing
    classifier. It now stashes the proc row's state as `_proc_liveness` evidence and the
    single classifier (model.classify_job) decides — same outcome, one decision point.
    """
    # Index registry drill rows by validated case.
    reg_by_case = {}
    reg_by_runner_pid = {}
    for r in jobs:
        if r.source != "jobs":
            continue
        case = _drill_case_from_slug(r.slug)
        if not case:
            continue
        if _drill_case_from_cwd(r.cwd) != case:      # Validate the cwd case component.
            continue
        reg_by_case.setdefault(case, r)              # First registry row is canonical.
        pid_match = re.search(r"-(\d+)$", r.slug or "")
        if pid_match:
            reg_by_runner_pid.setdefault(int(pid_match.group(1)), r)
    if not reg_by_case:
        return jobs
    drop = set()
    for p in jobs:
        if p.source != "proc" or p.key != "drill":
            continue
        case = _drill_case_from_cwd(p.cwd) or p.worker_role or (p.slug if p.slug != "drill" else None)
        r = reg_by_case.get(case)
        if r is None and p.pid is not None:
            # run.sh itself runs from the harness worktree, not the fixture cwd,
            # so it may have no case signal. Registry slugs end in run.sh's $$;
            # use that exact PID to collapse the proc/control row deterministically.
            r = reg_by_runner_pid.get(p.pid)
        if r is None:
            continue
        # Absorb process PID and liveness into the canonical registry row as evidence.
        if r.pid is None and r.pid_scope != "namespace-local":
            r.pid = p.pid
            r.proc_start = p.proc_start      # pid and its start-time travel together, always
        if r.elapsed_min is None:
            r.elapsed_min = p.elapsed_min
        # Reconciliation runs BEFORE the classify loop (so there is exactly one place a
        # liveness is assigned), which means a proc row normally has no state yet — derive
        # it here. A caller that already classified (or a test that pins one) is honored.
        pl = p.liveness
        if pl in (None, "unknown"):
            # track=False: this row is about to be dropped, so it must not occupy a
            # tracker slot (and its verdict is evidence, not a rendered state).
            pl = _dispatch_liveness(
                p, time.time() if now is None else now, track=False,
                codex_index=codex_index,
            )
        if pl in ("working", "idle"):
            r._proc_liveness = pl                    # tier-2 evidence; classify_job weighs it
        drop.add(id(p))
    if not drop:
        return jobs
    return [j for j in jobs if id(j) not in drop]


_ORPHAN_REGISTRY_MOD = None


def _orphan_registry_module():
    """Lazily load utilities/dispatch-registry.py in-process (SD-64/71).

    Reuses the exact same classify()/route_incomplete()/resume_boundary()
    primitives dispatch-liveness.sh and preflight.sh status call out to, so
    Fleet never re-derives the orphan classification on its own. In-process
    import (not a subprocess) since collect() runs on every Fleet tick.
    """
    global _ORPHAN_REGISTRY_MOD
    if _ORPHAN_REGISTRY_MOD is None:
        import importlib.util
        path = os.path.join(os.path.dirname(__file__), "..", "..", "..", "utilities", "dispatch-registry.py")
        try:
            spec = importlib.util.spec_from_file_location("_fleet_dispatch_registry", path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
        except Exception:
            mod = False
        _ORPHAN_REGISTRY_MOD = mod
    return _ORPHAN_REGISTRY_MOD or None


def _dead_terminal_owner_row(status, meta):
    """F-83: a `done` dispatch-depth-1 owner row whose closure was a typed death."""
    if status != "done" or not isinstance(meta, Mapping):
        return False
    if meta.get("worker_type") != "owner":
        return False
    if _parse_depth(meta.get("dispatch_depth", meta.get("depth"))) != 1:
        return False
    if not meta.get("attempt_id"):
        return False
    note = meta.get("note") or ""
    return note.startswith("dead-") or meta.get("failure_class") == "runtime"


def _route_lineage(route_id, route_file, limit=32):
    """Return {route_id, every source route it supersedes via SD-104 continuation edges}.
    Follows `source_route_supersession.from_route_id` through sibling route files in the
    same `.runtime/routes/` directory; unreadable links just end the walk."""
    out = set()
    if not route_id:
        return out
    out.add(route_id)
    path = route_file
    for _ in range(limit):
        if not path or not os.path.isfile(path):
            break
        try:
            with open(path, encoding="utf-8") as fh:
                edge = (json.load(fh).get("source_route_supersession") or {})
        except (OSError, ValueError):
            break
        parent = edge.get("from_route_id")
        if not parent or parent in out:
            break
        out.add(parent)
        path = os.path.join(os.path.dirname(path), "%s.json" % parent)
    return out


def _retain_dead_terminal_owners(jobs, now, jobs_path=None, *, orphan_rows_cache=None):
    """F-83: keep a supervisor-closed dead owner visible only while its route is
    incomplete and no newer owner attempt binds the same route; otherwise drop it.
    Read-only against the registry the row came from (SD-64/71 primitives via
    dispatch-registry.py) — never the first candidate path, which may be another
    harness home's registry."""
    dead = [j for j in jobs if getattr(j, "_dead_terminal_owner", False)]
    if not dead:
        return jobs
    # F-83c bound: a dead owner the operator abandoned without a lineage/worktree successor
    # (fresh route in a fresh worktree) would otherwise linger forever; six hours keeps the
    # card actionable while recent and folds it behind --all afterwards.
    RETAIN_DEAD_OWNER_MAX_MIN = 360
    registry = _orphan_registry_module()
    if registry is None:
        return [j for j in jobs if not getattr(j, "_dead_terminal_owner", False)]
    from pathlib import Path as _Path
    rows_by_path = {}
    rows_by_attempt = {}
    route_lineage_by_source = {}

    def route_lineage_for(route_id, route_file):
        key = (route_id, route_file)
        cached = route_lineage_by_source.get(key)
        if cached is not None:
            return cached
        value = frozenset(_route_lineage(route_id, route_file))
        # This memo belongs to one retention pass and stays small even if the
        # registry contains a large number of distinct historical routes.
        if len(route_lineage_by_source) < 256:
            route_lineage_by_source[key] = value
        return value

    def _rows_for(path):
        if path not in rows_by_path:
            try:
                rows = _orphan_registry_rows_for_pass(path, registry, orphan_rows_cache)
            except Exception:
                rows = []
            rows_by_path[path] = rows
            rows_by_attempt[path] = _index_registry_rows_by_attempt(rows)
        return rows_by_path[path]

    class _Args:
        pass

    drop = set()
    for j in dead:
        path = getattr(j, "_registry_path", None) or jobs_path
        rows = _rows_for(path) if path else []
        row = rows_by_attempt.get(path, {}).get(j.attempt_id)
        if row is None:
            drop.add(id(j)); continue
        if (j.elapsed_min or 0) > RETAIN_DEAD_OWNER_MAX_MIN:
            drop.add(id(j)); continue
        route_id = row["meta"].get("owner_route_id") or row["meta"].get("route_id") or ""
        # A newer owner attempt supersedes this dead one when it binds the same route, a
        # continuation route whose SD-104 supersession chain leads back to it, or — F-83c —
        # the same worktree and capability under a freshly compiled route: an operator who
        # re-routes instead of continuing has moved on, and the dead card would otherwise
        # accumulate forever (observed 2026-08-27: four ✕ owners stacked in home-app while a
        # fifth live owner worked the same worktree on new route ids).
        worktree = row.get("worktree") or ""
        capability = row["meta"].get("capability") or row["meta"].get("owner") or ""
        superseded = any(
            r["order"] > row["order"]
            and r["meta"].get("worker_type") == "owner"
            and r["meta"].get("attempt_id") not in (None, "", j.attempt_id)
            and (
                route_id in route_lineage_for(
                    r["meta"].get("owner_route_id") or r["meta"].get("route_id"),
                    r["meta"].get("owner_route_file") or r["meta"].get("route_file"),
                )
                or (
                    worktree
                    and (r.get("worktree") or "") == worktree
                    and (r["meta"].get("capability") or r["meta"].get("owner") or "") == capability
                )
            )
            for r in rows
        )
        if superseded or not route_id:
            drop.add(id(j)); continue
        args = _Args()
        args.agent_home = _Path(_registry_home())
        args.jobs = _Path(path)
        args.integration_ref = None
        args.now = now
        try:
            incomplete, record_status = registry.route_incomplete(
                row, args.agent_home, rows, args.jobs
            )
        except Exception:
            incomplete, record_status = None, "error"
        if record_status != "ok" or not incomplete:
            drop.add(id(j)); continue
        j.liveness = "dead"
        try:
            _, route_file, _ = registry.resolve_owner_route(row, rows, args.jobs)
            j.resume_boundary = registry.resume_boundary(route_file, incomplete) or "-"
        except Exception:
            j.resume_boundary = "-"
    return [j for j in jobs if id(j) not in drop]


def _annotate_orphan_conductors(jobs, now, jobs_path=None, *, orphan_rows_cache=None):
    """SD-64/71: stamp note/resume_boundary on a dead dispatch-depth-1 owner row that is a
    detected orphan (route incomplete + a registered open child or a ready
    un-started successor). Read-only — never mutates the registry."""
    dead_owners = [j for j in jobs if j.liveness == "dead" and int(getattr(j, "depth", 1) or 1) == 1
                   and not getattr(j, "route_node", None)
                   and getattr(j, "attempt_id", None)]
    if not dead_owners:
        return
    registry = _orphan_registry_module()
    if registry is None:
        return
    paths = _candidate_jobs_paths(jobs_path)
    jobs_path = next((p for p in paths if p and os.path.isfile(p)), None)
    if not jobs_path:
        return
    try:
        from pathlib import Path as _Path
        rows = _orphan_registry_rows_for_pass(jobs_path, registry, orphan_rows_cache)
    except Exception:
        return
    newest = {}
    for row in rows:
        key = (row["meta"].get("route_id"), row["meta"].get("route_node"))
        if all(key):
            newest[key] = row["order"]
    rows_by_attempt = _index_registry_rows_by_attempt(rows)

    class _Args:
        pass

    args = _Args()
    args.agent_home = _Path(_registry_home())
    args.jobs = _Path(jobs_path)
    args.integration_ref = None
    args.now = now
    for j in dead_owners:
        row = rows_by_attempt.get(j.attempt_id)
        if row is None:
            continue
        try:
            _, _, note = registry.classify(row, args, newest, rows)
        except Exception:
            continue
        if note == "dead-parent-orphaned":
            try:
                _, route_file, _ = registry.resolve_owner_route(row, rows, args.jobs)
                incomplete, _ = registry.route_incomplete(
                    row, args.agent_home, rows, args.jobs
                )
                boundary = registry.resume_boundary(route_file, incomplete)
            except Exception:
                boundary = None
            j.note = "dead-parent-orphaned"
            j.resume_boundary = boundary or "-"


_DELIVERY_DOCUMENTS = OrderedDict()
_DELIVERY_DOCUMENT_BYTES = 0
_DELIVERY_INTENTS = OrderedDict()


def _delivery_document(path):
    """Reuse a pure display document only while its observed generation agrees."""
    global _DELIVERY_DOCUMENT_BYTES
    before = _stat_stamp(path)
    key = os.fspath(path)
    with _PARSED_REGISTRY_CACHE_LOCK:
        held = _DELIVERY_DOCUMENTS.get(key)
        if (held is not None and held[0] == before
                and held[1] == (json.loads, Path.read_text)):
            _DELIVERY_DOCUMENTS.move_to_end(key)
            return held[3]
    raw = path.read_text(encoding="utf-8")
    value = json.loads(raw)
    if before == _stat_stamp(path):
        size = len(raw.encode("utf-8"))
        with _PARSED_REGISTRY_CACHE_LOCK:
            old = _DELIVERY_DOCUMENTS.pop(key, None)
            if old is not None:
                _DELIVERY_DOCUMENT_BYTES -= old[2]
            if size <= 1024 * 1024:
                _DELIVERY_DOCUMENTS[key] = (before, (json.loads, Path.read_text), size, value)
                _DELIVERY_DOCUMENT_BYTES += size
            while len(_DELIVERY_DOCUMENTS) > 4096 or _DELIVERY_DOCUMENT_BYTES > 16 * 1024 * 1024:
                _key, old = _DELIVERY_DOCUMENTS.popitem(last=False)
                _DELIVERY_DOCUMENT_BYTES -= old[2]
    return value


def _delivery_intents(path, parsed):
    key = os.fspath(path)
    proof = _registry_rows_proof(path, parsed)
    with _PARSED_REGISTRY_CACHE_LOCK:
        held = _DELIVERY_INTENTS.get(key)
        if held is not None and held[0] is proof.token:
            return held[1]
    intents = tuple(meta for _order, _fields, meta in parsed if meta.get("delivery_intent") == "1")
    if not proof.owned:
        return intents
    with _PARSED_REGISTRY_CACHE_LOCK:
        _DELIVERY_INTENTS[key] = (proof.token, intents)
        _DELIVERY_INTENTS.move_to_end(key)
        while len(_DELIVERY_INTENTS) > 32:
            _DELIVERY_INTENTS.popitem(last=False)
    return intents


_DELIVERY_COUNTS_CACHE = None


def _delivery_counts_generation(paths):
    """Inputs of the optional count-only projection; no recipient authority is reused."""
    inputs, parsed = [], []
    for path in paths:
        rows = parsed_registry_rows(path)
        _raise_registry_read_error(path)
        parsed.append(rows)
        inputs.append((os.fspath(path), id(rows)))
    roots = tuple(dict.fromkeys(dispatch_state_root(path) for path in paths))
    for root in roots:
        inputs.append(os.fspath(root))
        for directory, pattern, limit in (
                (root / 'supervisor-state' / 'obligations', 'batch-*.json', 128),
                (root / 'pending-delivery', None, None)):
            try:
                info = directory.stat()
            except FileNotFoundError:
                inputs.append((os.fspath(directory), None))
                continue
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError('delivery-directory-unusable')
            inputs.append((os.fspath(directory), _stat_info_stamp(info)))
            if pattern is not None:
                with os.scandir(directory) as entries:
                    files = sorted((entry for entry in entries
                                    if entry.name.startswith('batch-') and entry.name.endswith('.json')),
                                   key=lambda entry: entry.name)[:limit]
            else:
                files = []
                with os.scandir(directory) as entries:
                    children = sorted(entries, key=lambda entry: entry.name)
                for child in children:
                    child_info = child.stat()
                    if stat.S_ISDIR(child_info.st_mode):
                        inputs.append((child.path, _stat_info_stamp(child_info)))
                        with os.scandir(child.path) as entries:
                            files.extend(sorted((entry for entry in entries if entry.name.endswith('.json')),
                                                key=lambda entry: entry.name))
            inputs.extend((entry.path, _stat_info_stamp(entry.stat())) for entry in files)
    inputs.append((Path.read_text, Path.stat, Path.iterdir, os.scandir, json.loads,
                   parsed_registry_rows, _pending_delivery_counts_uncached))
    return tuple(inputs), tuple(parsed)


def _pending_delivery_counts(paths, *, session_observation=None):
    global _DELIVERY_COUNTS_CACHE
    if session_observation is not None or _COLLECTION_INPUTS.get() is None:
        return _pending_delivery_counts_uncached(paths, session_observation=session_observation)
    try:
        before, held_inputs = _delivery_counts_generation(paths)
        with _PARSED_REGISTRY_CACHE_LOCK:
            held = _DELIVERY_COUNTS_CACHE
            if held is not None and held[0] == before:
                return dict(held[2])
    except (OSError, TypeError, ValueError):
        return _pending_delivery_counts_uncached(paths)
    value = _pending_delivery_counts_uncached(paths)
    try:
        after, _inputs = _delivery_counts_generation(paths)
        if before == after:
            with _PARSED_REGISTRY_CACHE_LOCK:
                _DELIVERY_COUNTS_CACHE = (before, held_inputs, dict(value))
    except (OSError, TypeError, ValueError):
        pass
    return value


def _pending_delivery_counts_uncached(paths, *, session_observation=None):
    """SD-111 P6: read-only pending/expired visibility. Never transitions
    any state -- it mirrors the `dispatch_completion_join.reconcile_pending_delivery()`
    enumeration pattern (`pending_root.glob("*/*.json")`) and validates
    observed path identity before using a row for no-recipient accounting.
    Fleet's F-27 control module is the only fleet surface with write authority;
    this collector has none.

    `pending` is the sum of two terms (plan §1.6-1, §9 R-9 -- both are
    mandatory): rows that stamped `delivery_intent` but have no
    materialized record yet (the crash window between the terminal commit
    and trigger 1/2, or a state root this collector cannot see), plus
    records already on disk in `pending`/`claimed`/`sent-ambiguous`.
    Omitting the first term would make an un-materialized completion
    silently invisible -- reproducing in miniature the exact problem
    SD-111 exists to fix. `expired` is exposed as its own count; expired
    records are never deleted, so this only counts, never removes.
    `retained_batch_duties` counts unfinished registered-batch obligation
    records (`supervisor-state/obligations/batch-*.json` in an observing,
    delivery-pending, or unknown state): duties the existing controller
    resumes after an observer restart, shown here so a retained
    late-completion duty is never invisible while it has no delivery
    record yet.

    Enumeration failure fails open: a bad line, an unreadable directory, or
    a corrupt record is skipped, never raised -- the caller keeps every row
    it already had either way.
    """

    # Keep the original registry and all current metadata until after recipient
    # resolution. Equal delivery identities in other roots can have different
    # authority; numeric deduplication must not hide those observations.
    intent_rows = []
    intent_views = {}
    registry_unknown = False
    unavailable_registries = set()
    for path in paths:
        try:
            with _dispatch_registry_cache.registry_read_scope():
                view = _dispatch_registry_cache.registry_view(Path(path))
                parsed = parsed_registry_rows(path)
        except OSError:
            unavailable_registries.add(path)
            continue
        registry_unknown |= bool(view.completeness_reason)
        intent_views[path] = view
        # A stamped intent survives later metadata updates. Its original
        # delivery/storage identity stays fixed; authority uses the current row.
        # Reuse this exact generation's display parse instead of tokenizing
        # the whole historical registry again on every optional-detail pass.
        # Preserve the old intent reader's handling of an incomplete final row.
        if view.has_partial_tail and view.lines:
            fields = view.lines[-1].split("\t")
            if len(fields) == 6:
                parsed = (*parsed, (None, fields, _parse_pipe_meta(fields[5] or "")))
        for observed in _delivery_intents(path, parsed):
            intent_rows.append((path, observed))

    pending = 0
    expired = 0
    retained_batch_duties = 0
    no_recipient = None
    live_sessions = None
    graph = None
    from peer_read_context import PeerReadContext
    read_context = PeerReadContext()
    if (isinstance(session_observation, dict)
            and session_observation.get("complete") is True
            and session_observation.get("herdr_complete") is True
            and session_observation.get("process_complete") is True
            and session_observation.get("native_sid_complete") is True):
        observed_live = session_observation.get("live")
        if isinstance(observed_live, (set, frozenset, tuple, list)):
            normalized_live = set()
            try:
                for item in observed_live:
                    harness, sid = item
                    if not isinstance(harness, str) or not isinstance(sid, str) or not harness or not sid:
                        raise ValueError("invalid live session identity")
                    normalized_live.add((harness.lower(), sid))
            except (TypeError, ValueError):
                normalized_live = None
            if normalized_live is not None:
                live_sessions = normalized_live
                no_recipient = 0
                try:
                    from dispatch_seat_handover import lineage_graph
                    graph = lineage_graph(read_context=read_context)
                except Exception:
                    graph = None
                    no_recipient = None
    all_records = set()
    open_records = set()
    seen_roots = set()
    seen_no_recipient = {}
    seen_record_identity = {}
    registry_free_roots = set()
    no_recipient_unknown = registry_unknown
    try:
        from dispatch_pending_delivery import record_path as pending_record_path
        from dispatch_pending_delivery import recipient_digest as pending_recipient_digest
        from dispatch_pending_delivery import received_ack_identity as pending_record_identity
    except Exception:
        pending_record_path = None
        pending_recipient_digest = None
        pending_record_identity = None

    def _matches_recipient_digest(sid, expected_digest):
        if pending_recipient_digest is None or not isinstance(sid, str) or not sid:
            return False
        try:
            return pending_recipient_digest(sid) == expected_digest
        except (UnicodeError, RuntimeError, TypeError, ValueError):
            return False

    for path in paths:
        try:
            root = dispatch_state_root(path)
        except (OSError, TypeError, ValueError):
            no_recipient_unknown = True
            continue
        if root in seen_roots:
            continue
        seen_roots.add(root)
        obligation_root = root / "supervisor-state" / "obligations"
        try:
            duty_files = sorted(obligation_root.glob("batch-*.json"))[:128]
        except OSError:
            duty_files = []
        for duty_file in duty_files:
            try:
                if duty_file.is_symlink():
                    continue
                duty = _delivery_document(duty_file)
            except (OSError, ValueError):
                continue
            if isinstance(duty, dict) and duty.get("state") in {
                    "observing", "delivery-pending", "unknown"}:
                retained_batch_duties += 1
        pending_root = root / "pending-delivery"
        try:
            info = pending_root.stat()
        except FileNotFoundError:
            continue
        except OSError:
            no_recipient_unknown = True
            continue
        if not stat.S_ISDIR(info.st_mode):
            no_recipient_unknown = True
            continue
        record_files = []
        try:
            # Explicit enumeration preserves failures that glob can suppress.
            for recipient_dir in sorted(pending_root.iterdir()):
                try:
                    if stat.S_ISDIR(recipient_dir.stat().st_mode):
                        record_files.extend(sorted(path for path in recipient_dir.iterdir()
                                                   if path.suffix == ".json"))
                except OSError:
                    no_recipient_unknown = True
        except OSError:
            no_recipient_unknown = True
        for record_file in record_files:
            try:
                record = _delivery_document(record_file)
            except (OSError, ValueError):
                no_recipient_unknown = True
                continue
            if not isinstance(record, dict):
                no_recipient_unknown = True
                continue
            delivery_id = record.get("delivery_id")
            recipient_digest = record.get("recipient_digest")
            if (isinstance(delivery_id, str) and delivery_id
                    and isinstance(recipient_digest, str) and recipient_digest):
                all_records.add((delivery_id, recipient_digest))
            state = record.get("state")
            receipt = record.get("receipt")
            is_notice = isinstance(receipt, dict) and receipt.get("kind") == "notice"
            if isinstance(state, str) and state in {"pending", "claimed", "sent-ambiguous"}:
                pending += 1
                if is_notice:
                    registry_free_roots.add(root)
                if (isinstance(delivery_id, str) and delivery_id
                        and isinstance(recipient_digest, str) and recipient_digest):
                    open_records.add((delivery_id, recipient_digest))
                if no_recipient is not None and graph is not None:
                    # Validate each observed row before deduplication; a
                    # misplaced duplicate must not disappear behind a valid
                    # row with the same immutable delivery identity.
                    if (not isinstance(delivery_id, str)
                            or not delivery_id.startswith("delivery-")
                            or not isinstance(recipient_digest, str)
                            or record_file.parent.name != recipient_digest
                            or record_file.name != f"{delivery_id}.json"):
                        no_recipient_unknown = True
                        continue
                    kind = record.get("recipient_kind")
                    if not isinstance(kind, str):
                        no_recipient_unknown = True
                        continue
                    harness = kind.split("-", 1)[0].lower()
                    if harness not in {"claude", "codex", "opencode"}:
                        no_recipient_unknown = True
                        continue
                    storage_candidates = {
                        sid for candidate_harness, sid in graph.ledger_keys
                        if candidate_harness == harness
                        and _matches_recipient_digest(sid, recipient_digest)
                    }
                    storage_candidates.update(
                        sid for candidate_harness, sid in live_sessions
                        if candidate_harness == harness
                        and _matches_recipient_digest(sid, recipient_digest)
                    )
                    if len(storage_candidates) != 1:
                        no_recipient_unknown = True
                        continue
                    storage_sid = next(iter(storage_candidates))
                    if pending_record_path is None or pending_recipient_digest is None:
                        no_recipient_unknown = True
                        continue
                    try:
                        storage_digest = pending_recipient_digest(storage_sid)
                        expected_path = pending_record_path(root, storage_sid, delivery_id)
                    except (UnicodeError, RuntimeError, TypeError, ValueError):
                        no_recipient_unknown = True
                        continue
                    if (storage_digest != recipient_digest
                            or record_file.parent.name != storage_digest
                            or record_file.name != f"{delivery_id}.json"
                            or record_file != expected_path):
                        no_recipient_unknown = True
                        continue

                    identity = (delivery_id, recipient_digest)
                    try:
                        body_identity = pending_record_identity(record, storage_sid, delivery_id)
                        if (identity in seen_record_identity
                                and seen_record_identity[identity] != body_identity):
                            no_recipient_unknown = True
                        seen_record_identity[identity] = body_identity
                        from dispatch_seat_handover import record_recipient_binding
                        from dispatch_session_sweep import record_jobs
                        jobs = record_jobs(root, record, observed_jobs=path)
                        if jobs is None and not is_notice:
                            no_recipient_unknown = True
                            continue
                        if jobs is not None:
                            try:
                                registry = _dispatch_registry_cache.registry_view(jobs)
                                no_recipient_unknown |= bool(registry.completeness_reason)
                            except OSError:
                                if not is_notice:
                                    no_recipient_unknown = True
                        recipient = record_recipient_binding(
                            record, storage_sid, harness=harness, jobs=jobs, read_context=read_context)
                    except Exception:
                        recipient = None
                    if recipient is None:
                        no_recipient_unknown = True
                    elif identity in seen_no_recipient:
                        # Every observed body must resolve, even when its count
                        # is deduplicated. Conflicting bindings stay unknown.
                        if seen_no_recipient[identity] != recipient:
                            no_recipient_unknown = True
                    else:
                        seen_no_recipient[identity] = recipient
                        if recipient not in live_sessions:
                            no_recipient += 1
            elif state == "expired":
                expired += 1
            elif not isinstance(state, str) or state not in {"acked", "rejected"}:
                no_recipient_unknown = True

    for path in unavailable_registries:
        # Route-free notices have their own stored lineage and need no jobs
        # file. All other missing registry observations remain unknown.
        try:
            if dispatch_state_root(path) not in registry_free_roots:
                no_recipient_unknown = True
        except (OSError, TypeError, ValueError):
            no_recipient_unknown = True

    unmaterialized = set()
    seen_intent_authority = {}
    for path, observed in intent_rows:
        parent_sid, delivery_id = observed.get("parent_sid"), observed.get("delivery_id")
        if parent_sid and delivery_id:
            recipient_digest = hashlib.sha256(parent_sid.encode("utf-8")).hexdigest()
            identity = (delivery_id, recipient_digest)
        else:
            identity = (path, observed.get("attempt_id"), parent_sid, delivery_id)
        if identity not in all_records:
            unmaterialized.add(identity)
        # A terminal materialized delivery has no remaining absence to count.
        # Open bodies and intents are both checked before count deduplication.
        if identity in all_records and identity not in open_records:
            continue
        if no_recipient is None:
            continue
        current = intent_views[path].handover_attempt(observed.get("attempt_id"))
        meta = current[1] if current else None
        try:
            from dispatch_seat_handover import _effective, _registered_parent_harness, eligible_row, route_identity
            if (not delivery_id or not delivery_id.startswith("delivery-")
                    or not meta or meta.get("parent_sid") != parent_sid
                    or not eligible_row(meta) or not _registered_parent_harness(meta)):
                no_recipient_unknown = True
                continue
            sid, harness = _effective(meta, path, read_context=read_context)
            if not sid or harness not in {"claude", "codex", "opencode"}:
                no_recipient_unknown = True
                continue
            recipient = (harness, sid)
            authority = (parent_sid, _registered_parent_harness(meta), route_identity(meta),
                         meta.get("delivery_receipt_digest"), meta.get("delivery_row_revision"))
            if identity in seen_intent_authority and seen_intent_authority[identity] != authority:
                no_recipient_unknown = True
            seen_intent_authority[identity] = authority
            if identity in seen_no_recipient:
                if seen_no_recipient[identity] != recipient:
                    no_recipient_unknown = True
            else:
                seen_no_recipient[identity] = recipient
                if recipient not in live_sessions:
                    no_recipient += 1
        except Exception:
            no_recipient_unknown = True

    if no_recipient_unknown:
        no_recipient = None
    return {"pending": pending + len(unmaterialized), "expired": expired,
            "retained_batch_duties": retained_batch_duties,
            "no_recipient": no_recipient}


def _fill_locations(jobs):
    """F-97a: classify each job's cwd against its parent's checkout — snapshot-owned,
    tick-local, never raises. Never touches the network or blocks on git subprocess."""
    memo = {}

    def _resolve(cwd):
        if cwd not in memo:
            try:
                memo[cwd] = gitinfo.resolve_gitdir(cwd)
            except Exception:
                memo[cwd] = (None, None)
        return memo[cwd]

    for job in jobs:
        try:
            cwd = getattr(job, "cwd", None)
            parent_cwd = getattr(job, "parent_cwd", None)
            if not cwd or not parent_cwd:
                job.location_kind = "unknown"
                continue
            linked_j, main_j = _resolve(cwd)
            linked_p, main_p = _resolve(parent_cwd)
            if not main_j or not main_p:
                job.location_kind = "unknown"
                continue
            if main_j == main_p and linked_j == main_j:
                job.location_kind = "primary"
            elif main_j == main_p:
                job.location_kind = "isolated-wt"
                job.location_wt = os.path.basename(cwd.rstrip("/"))
            else:
                job.location_kind = "foreign-repo"
                job.location_repo = project_of(cwd)
        except Exception:
            job.location_kind = "unknown"


def _label_route_id(job):
    """Return the route used for campaign labels, preferring the job route."""
    return getattr(job, "route_id", None) or getattr(job, "owner_route_id", None)


_CYCLE_RECORD_CACHE = {}         # path -> (stat stamp, parsed cycle record or None)
_TITLE_VALIDATION_CACHE = None


@observe_once(immutable=True)
def _observed_legacy_campaign_title(root, campaign, reader):
    """Many cycle labels share one current legacy declaration in this pass."""
    return reader(root, campaign)[0]


def _read_cycle_record(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return share_text(json.load(fh))
    except Exception:
        return None


def _read_cycle_hints(path):
    """Reuse the producer's compact filename projection without repairing it."""
    try:
        import directory_record_index
        held = directory_record_index._load(Path(path))
        return held
    except (ImportError, OSError, TypeError, ValueError):
        return None


_CYCLE_LABEL_INVENTORIES = {}  # root -> (directory stamp, names, next offset)
_CYCLE_ROUTE_PATHS = {}       # (root, route id) -> exact observed cycle path


_CYCLE_ROUTE_INVENTORIES = OrderedDict()


def _cycle_inventory_matches(root, directory, wanted, projection, read_json):
    """Reuse classifications of unchanged atomic records, reading at most 200 changes."""
    import directory_record_index as index
    listing = index._listing(Path(directory), ())
    entries = {name: value for name, value in _CYCLE_ROUTE_INVENTORIES.get(root, {}).items()
               if name in listing}
    # Even a stale complete producer index can identify the unchanged files;
    # one new publication need not force every old payload through JSON again.
    known_listing = projection.get('listing', {})
    if isinstance(known_listing, dict):
        inverse = {}
        for rid, names in projection.get('groups', {}).items():
            for name in names:
                inverse.setdefault(name, []).append(rid)
        for name, inode in known_listing.items():
            if (listing.get(name) == inode
                    and (name not in entries or entries[name][0] != inode)):
                entries[name] = (inode, tuple(inverse.get(name, ())), True)
    names = sorted(listing)
    pending = {name for name in names if name not in entries
               or entries[name][0] != listing[name] or not entries[name][2]}
    previous = _CYCLE_LABEL_INVENTORIES.get(root)
    # Keep the cursor in the complete inventory: the pending set shrinks after
    # each batch, so applying the old offset to it would skip the next block.
    offset = previous[2] % len(names) if previous and names else 0
    ordered = names[offset:] + names[:offset]
    batch = [name for name in ordered if name in pending][:200]
    for name in batch:
        record = read_json(os.path.join(directory, name))
        entries[name] = (listing[name], tuple(index.cycle_keys(name, record)), record is not None)
    _CYCLE_LABEL_INVENTORIES[root] = (None, names,
        (names.index(batch[-1]) + 1) % len(names) if batch else offset)
    found = {}
    for name in names:
        value = entries.get(name)
        if (value is None or value[0] != listing[name] or not value[2]
                or not wanted.intersection(value[1])):
            continue
        path = os.path.join(directory, name)
        record = read_json(path)
        entries[name] = (listing[name], tuple(index.cycle_keys(name, record)), record is not None)
        if isinstance(record, dict) and record.get('route_id') in wanted:
            found.setdefault(record['route_id'], (path, record))
    _CYCLE_ROUTE_INVENTORIES[root] = entries
    _CYCLE_ROUTE_INVENTORIES.move_to_end(root)
    while len(_CYCLE_ROUTE_INVENTORIES) > 32:
        _CYCLE_ROUTE_INVENTORIES.popitem(last=False)
    return found


def _campaign_labels(jobs):
    if artifact_reader is None:
        return _campaign_labels_read(jobs)
    with artifact_reader.read_scope(_ARTIFACT_READ_CACHE):
        return _campaign_labels_read(jobs)


def _campaign_labels_read(jobs):
    """Read exact labels through compact producer hints or the bounded cache.

    Open cycles may precede admission. Their fallback inventories names once,
    reads at most 200 records per pass, and continues on the next detail tick.
    Never stat every historical record merely to select that bounded batch.
    """
    from ..work_titles import cycle_title, TitleReadCache
    global _TITLE_VALIDATION_CACHE
    if _TITLE_VALIDATION_CACHE is None:
        _TITLE_VALIDATION_CACHE = TitleReadCache()
    # Install-follow may preserve a prior collector cache. Retire only the full
    # admission documents that this display reader no longer uses.
    for path in list(_CYCLE_RECORD_CACHE):
        if os.fspath(path).endswith(os.path.join(".runtime", "artifact-admission", "v1", "index.json")):
            _CYCLE_RECORD_CACHE.pop(path, None)
    observed, campaign_checks = {}, {}
    def read_json(path):
        if path not in observed:
            observed[path] = _stat_memo(_CYCLE_RECORD_CACHE, path, _read_cycle_record, keep_none=False)
        return observed[path]
    by_root = {}
    for job in jobs:
        rid, root = _label_route_id(job), getattr(job, "artifact_root", None)
        if isinstance(rid, str) and rid and isinstance(root, str) and root:
            by_root.setdefault(root, set()).add(rid)
    titles = {}
    for root, route_ids in by_root.items():
        cycles_dir = os.path.join(root, ".runtime", "artifact-producer", "v1", "cycles")
        remaining = set(route_ids)
        hint_path = os.path.join(cycles_dir, ".cycle-routes-index.json")
        projection = _stat_memo(_CYCLE_RECORD_CACHE, hint_path, _read_cycle_hints, keep_none=False) or {}
        hints = projection.get("groups", projection)
        for rid in route_ids:
            for name in hints.get(rid, ()):
                path = os.path.join(cycles_dir, name)
                rec = _stat_memo(_CYCLE_RECORD_CACHE, path, _read_cycle_record, keep_none=False)
                if isinstance(rec, dict) and rec.get("route_id") == rid:
                    _CYCLE_ROUTE_PATHS[(root, rid)] = path
                    break
            path = _CYCLE_ROUTE_PATHS.get((root, rid))
            if path:
                rec = _stat_memo(_CYCLE_RECORD_CACHE, path, _read_cycle_record, keep_none=False)
                if isinstance(rec, dict) and rec.get("route_id") == rid:
                    titles[(root, rid)] = cycle_title(root, rec, read_json,
                                                    validation_cache=_TITLE_VALIDATION_CACHE,
                                                    campaign_checks=campaign_checks)
                    remaining.discard(rid)
                else:
                    _CYCLE_ROUTE_PATHS.pop((root, rid), None)
        if remaining and isinstance(projection.get("listing"), dict):
            # The existing index protocol binds filenames/inodes to their
            # atomic publications. Selected records above are still read;
            # unchanged negative locators need no historical-record sweep.
            try:
                import directory_record_index
                if directory_record_index._listing(Path(cycles_dir), ()) == projection["listing"]:
                    remaining.intersection_update(hints)
            except (OSError, ValueError, TypeError):
                pass
        if not remaining:
            continue
        try:
            matches = _cycle_inventory_matches(root, cycles_dir, remaining, projection, read_json)
            for rid, (path, rec) in matches.items():
                _CYCLE_ROUTE_PATHS[(root, rid)] = path
                titles[(root, rid)] = cycle_title(root, rec, read_json,
                                                validation_cache=_TITLE_VALIDATION_CACHE,
                                                    campaign_checks=campaign_checks)
        except (OSError, TypeError, ValueError):
            continue
    for job in jobs:
        key = (getattr(job, "artifact_root", None), _label_route_id(job))
        job.campaign_label = titles.get(key)
    # These are display caches, with the same bounded lifetime as record parsing.
    for cache in (_CYCLE_ROUTE_PATHS, _CYCLE_LABEL_INVENTORIES):
        while len(cache) > _STAT_MEMO_LIMIT:
            cache.pop(next(iter(cache)))


def _attach_execution_evidence(jobs, session_rows):
    """Join only an exact attempt's verified execution; no cwd/title fallback."""
    by_attempt = {}
    by_process = {}
    for session in session_rows:
        child = getattr(session, "exec_child", None)
        attempt = getattr(session, "attempt_id", None)
        if getattr(session, "liveness", None) == "dead":
            continue
        if model.owned_exec_work({"pid": session.pid, "proc_start": session.proc_start,
                                  "exec_child": child}) is None:
            continue
        by_process.setdefault((session.harness, session.pid, session.proc_start), []).append(child)
        if attempt and child.get("attempt_id") == attempt:
            by_attempt.setdefault(attempt, []).append(child)
    for job in jobs:
        candidates = (by_attempt.get(job.attempt_id, []) if job.attempt_id else
                      by_process.get((job.harness, job.pid, job.proc_start), []))
        if len(candidates) == 1:
            job.exec_child = candidates[0]


NO_PROCESS_PROOF_REASON = "no-exact-process-proof"


def attempt_decision_payload(status, metadata, state_evidence=None):
    """The one mapping from a registry row plus its observed evidence to ``attempt_decision``.

    Process evidence is the row's ``observed_liveness``; without it the process state is
    ``unknown`` (never inferred from the registry word), so a finished row still gets the
    same outcome the policy gives a frozen record. Terminal observation and the result state
    come from the same ``state_evidence`` the classifier read. ``None`` only when the
    metadata is absent or the policy rejects it.
    """
    if not isinstance(metadata, dict):
        return None
    evidence = state_evidence if isinstance(state_evidence, dict) else {}
    inputs = evidence.get("inputs") or {}
    observed = inputs.get("observed_liveness") or {}
    process_state = observed.get("process_state")
    if isinstance(process_state, str) and process_state:
        process_reason = str(observed.get("process_reason") or "")
    else:
        process_state, process_reason = "unknown", NO_PROCESS_PROOF_REASON
    try:
        decision = decide_attempt(
            str(status or ""), metadata, process_state=process_state,
            process_reason=process_reason,
            terminal_observed=bool(inputs.get("terminal_observation")),
            result_state=evidence.get("result_state"))
    except (TypeError, ValueError, KeyError):
        # Preserve the Fleet row if historical metadata is incomplete.
        return None
    return {
        "outcome": decision.outcome, "action": decision.action,
        "responsible": decision.responsible, "reason": decision.reason,
        "retry_kind": decision.retry_kind, "retry_allowed": decision.retry_allowed,
    }


def _collect(jobs_path=None, harness_filter=None, session_rows=(), fast_first=False,
             session_observation=None):
    """Return merged [DispatchJob]. harness_filter does not restrict dispatch — the section
    is cross-harness by design (jobs, not sessions).

    ``fast_first`` serves basic live publications: exact PID/start,
    registry tuples, and every field the single classifier reads are attached
    exactly as in a full pass, but display-only detail fills (sidecar
    titles, rollout fallback, native sub-agent scans) fill independently.
    Exact NOW summary sidecars stay in this path. ``--once``/JSON use the full
    pass, so their final
    output is unchanged."""
    proc_jobs = _scan_processes()
    paths = _candidate_jobs_paths(jobs_path)
    split_registries = _validated_split_registry_paths(paths, session_rows=session_rows)
    paths.extend(split_registries)
    display_scope = _ROUTE_DISPLAY_ROWS.get()
    if display_scope is not None:
        _prime_route_display_rows(paths, display_scope)
    orphan_rows_cache = ({} if _dispatch_registry_cache.registry_scope_active()
                         else None)
    try:
        route_nodes, terminal_attempts = _scan_registry_evidence(paths)
    except Exception:
        # Registry evidence is an enrichment surface. On read/parse failure keep the
        # process row visible rather than hiding it without exact terminal proof.
        route_nodes, terminal_attempts = {}, {}
    proc_jobs = _suppress_terminal_attempt_proc_jobs(proc_jobs, terminal_attempts)
    seen = set(j.slug for j in proc_jobs if j.slug)
    seen_keys = set((_norm_cwd(j.cwd), _slug_stem(j.slug)) for j in proc_jobs if j.cwd and j.slug)
    log_jobs = []
    malformed = 0
    live_attempts = _live_attempt_ids()
    proc_attempts = {getattr(j, "attempt_id", None) for j in proc_jobs}
    proc_attempts.discard(None)
    proc_attempts_by_slug = {}
    for j in proc_jobs:
        if j.slug and getattr(j, "attempt_id", None):
            proc_attempts_by_slug.setdefault(j.slug, set()).add(j.attempt_id)
    proc_pid_identities = {(j.pid, getattr(j, "proc_start", None))
                           for j in proc_jobs if j.pid}
    seen_attempts = set()
    for registry_priority, path in enumerate(paths):
        path_jobs, path_malformed = _scan_jobs_log(
            path, seen, seen_keys, registry_priority=registry_priority,
            live_attempt_ids=live_attempts, canonical_attempts=proc_attempts,
            proc_attempts_by_slug=proc_attempts_by_slug,
            proc_pid_identities=proc_pid_identities,
            seen_attempts=seen_attempts,
            include_stall=False,
            **({"allowed_attempt_ids": split_registries[path]} if path in split_registries else {}),
        )
        if path in split_registries:
            for job in path_jobs:
                job.note = "registry-split"
        log_jobs.extend(path_jobs)
        malformed += path_malformed
    # F-71: one attempt = one row. A registry row that reached us for an attempt a
    # proc row also claims is the canonical twin; carry the proc row's live pid
    # identity onto it and drop the guess. Rows without an attempt id are untouched.
    registry_attempts = {j.attempt_id: j for j in log_jobs if getattr(j, "attempt_id", None)}
    if registry_attempts:
        kept_proc = []
        for job in proc_jobs:
            twin = registry_attempts.get(getattr(job, "attempt_id", None))
            if twin is None:
                kept_proc.append(job)
                continue
            if twin.pid is None and job.pid is not None:
                twin.pid, twin.proc_start = job.pid, job.proc_start
            if not getattr(twin, "_proc_liveness", None):
                twin._proc_liveness = getattr(job, "liveness", None)
        proc_jobs = kept_proc
    jobs = proc_jobs + log_jobs
    registry_objects = {id(job) for job in log_jobs}
    # F-83 retention uses registry/route evidence, never stream telemetry. Apply
    # that existing rule before any location/title/log reads for discarded owners.
    jobs = _retain_dead_terminal_owners(
        jobs, time.time(), jobs_path=jobs_path,
        orphan_rows_cache=orphan_rows_cache)
    for job in jobs:
        if id(job) in registry_objects:
            _attach_stall_observation(job)
    # The first display can perform native reads too. Admission is nonblocking;
    # a failed mark leaves the row on its already collected observations.
    for j in jobs:
        j._worker_home_admitted = _note_home_view(j, jobs_path)
    # A route display (a session's popup or panel cache) draws no location, campaign label or
    # pending-delivery count; the campaign label is still read once by `work_titles.annotate`.
    if not fast_first and display_scope is None:
        _fill_locations(jobs)      # explanatory metadata, filled by live details
        _campaign_labels(jobs)
    # Typed-mode+profile backfill for proc jobs whose argv/env omitted metadata.
    # Legacy mode backfill is read-only; profile=None backfill IS spec §7-mandated —
    # a proc-scanned profile job has no argv signal for --profile at all).
    if any(
        j.mode is None or j.capability_mode is None
        or j.worker_mode is None or j.profile is None
        or (j.attempt_id and not getattr(j, "_log_file", None))
        or (j.attempt_id and j.worker_type == "owner"
            and not all((j.owner_route_file, j.owner_route_id, j.owner_route_hash)))
        for j in proc_jobs
    ):
        log_fields, attempt_fields = _jobs_log_fields(
            paths, slugs={job.slug for job in proc_jobs if job.slug},
            attempts={job.attempt_id for job in proc_jobs if job.attempt_id})
        for j in proc_jobs:
            if j.slug:
                metadata = log_fields.get(j.slug, {})
                exact_metadata = attempt_fields.get(j.attempt_id, {}) if j.attempt_id else {}
                if j.mode is None:
                    j.mode = metadata.get("mode")
                if j.capability_mode is None:
                    j.capability_mode = metadata.get("capability_mode")
                if j.worker_mode is None:
                    j.worker_mode = metadata.get("worker_mode")
                if j.profile is None:
                    j.profile = metadata.get("profile")
                if j.attempt_id and exact_metadata:
                    if not getattr(j, "_log_file", None):
                        j._log_file = exact_metadata.get("log_file")
                        j._launch_home = exact_metadata.get("launch_home")
                        j._registry_path = exact_metadata.get("_registry_path")
                    if not j.artifact_root:
                        j.artifact_root = exact_metadata.get("artifact_root")
                if j.attempt_id and exact_metadata and j.worker_type == "owner":
                    j.owner_route_file = j.owner_route_file or exact_metadata.get("owner_route_file")
                    j.owner_route_id = j.owner_route_id or exact_metadata.get("owner_route_id")
                    j.owner_route_hash = j.owner_route_hash or exact_metadata.get("owner_route_hash")
                cap_mode, worker_mode, conflict = _dispatch_mode_axes(
                    {
                        "capability_mode": j.capability_mode,
                        "worker_mode": j.worker_mode,
                        "mode": j.mode,
                        "worker_role": j.worker_role,
                    },
                    worker_type=j.worker_type,
                    unit=j.unit,
                )
                j.capability_mode = cap_mode
                j.worker_mode = worker_mode
                j.mode_axis_conflict = j.mode_axis_conflict or conflict
    # cwd-fallback enrichment for tokenless headless dispatch (stdin-piped `claude -p`,
    # `-p -c` resume — plan Phase B): these jobs.log rows have harness=None because their
    # argv carries no /autopilot- token, so _scan_processes() never argv-matched them.
    # Additive only — enriches log_jobs whose harness is still None (disjoint from the
    # mode+profile backfill above, which touches proc_jobs), so already-argv-matched proc
    # jobs are never affected. Order-independent w.r.t. the liveness loop below (j.cwd /
    # j.profile, which liveness reads, are unchanged by this block).
    # Guard the extra `ps` spawn: only scan for live processes when there is at least one
    # unenriched log job to match (fleet re-collects every ~2s, so skipping the second `ps`
    # when nothing needs it saves a subprocess per tick in the common all-argv-matched case).
    candidates = [
        j for j in log_jobs
        if j.harness is None and j.cwd and not j.attempt_id
    ]
    if candidates:
        exclude = {j.pid for j in proc_jobs if j.pid}
        cwd_index = _live_claude_cwds(exclude)
        consumed = set()
        for j in candidates:
            pid = cwd_index.get(_norm_cwd(j.cwd))
            if pid and pid not in consumed:
                j.harness = "claude"
                j.pid = pid
                j.proc_start = procscan.read_proc_start(pid)   # identity, not just a number
                consumed.add(pid)
                j.model = _claude_job_model(str(pid), j.cwd)
                j.stage = None
    now = time.time()
    parent_ids = {str(meta.get("parent_attempt_id") or "") for job in jobs
                  if job.dispatch_depth == 2
                  and isinstance(meta := getattr(job, "_registry_metadata", None), dict)} - {""}
    parent_rows = _parent_extinction_rows(paths, parent_ids)
    for j in jobs:
        metadata = getattr(j, "_registry_metadata", None)
        if not isinstance(metadata, dict) or j.dispatch_depth != 2:
            continue
        child_metadata = {
            **metadata,
            "parent": j.parent_slug,
            "worktree": j.cwd,
            "repo": getattr(j, "_registry_repo", ""),
        }
        proof = resolve_parent_extinction(child_metadata, parent_rows)
        if proof.state == "proven":
            j._parent_extinction = {
                "state": proof.state,
                "reason": proof.reason,
                "parent_attempt_id": proof.parent_attempt_id,
            }
    try:
        codex_index = _build_codex_rollout_index(
            [j for j in jobs if getattr(j, "_worker_home_admitted", True)])
    except Exception:
        codex_index = None
    # F-18a correlation merges proc evidence onto canonical registry rows BEFORE
    # classification, so every row is decided exactly once, by the single classifier.
    # One tick = one /proc walk: every liveness verdict below reaches both
    # `dispatch_contract.process_group_observation` and `attempt_tagged_descendants`,
    # each a full /proc walk per call (2026-09-08 audit: 187 rows x two walks = 20 s of
    # a ~40 s tick). Inside this scope the rows share a single walk taken on entry; the
    # scope ends with the tick.
    with process_table_scan_scope():
        jobs = _reconcile_drill_rows(jobs, now, codex_index=codex_index)
        # The new keyword travels only on the fast path: every existing
        # single-argument caller and test double keeps working on the full pass.
        fast_kw = {"fast_first": True} if fast_first else {}
        for j in jobs:
            _enrich_claude_stream_session(j, **fast_kw)
            _enrich_codex_attempt_session(j, **fast_kw)
            _enrich_opencode_attempt_session(j, **fast_kw)
            _enrich_attempt_summary(j, **fast_kw)
        # Attach execution before the single classifier pass. The governed
        # leader and the tool's app-server can be different processes.
        _attach_execution_evidence(jobs, session_rows)
        # Collection may block on NAS. Events read above can legitimately be
        # newer than the tick's start; judge freshness at observation time.
        now = time.time()
        for j in jobs:
            j.liveness = _dispatch_liveness(j, now, codex_index=codex_index)
            j.attempt_decision = attempt_decision_payload(
                str(j.status or ""), getattr(j, "_registry_metadata", None), j.state_evidence)
        jobs = _retain_dead_terminal_owners(
            jobs, now, jobs_path=jobs_path, orphan_rows_cache=orphan_rows_cache)
        _annotate_orphan_conductors(
            jobs, now, jobs_path=jobs_path, orphan_rows_cache=orphan_rows_cache)
    # Plan QA is display detail. Resolve it only after dedup/retention and the
    # single liveness pass, never for old rows the normal board does not draw.
    for j in jobs:
        if (not fast_first and j.qa_source in (None, "default") and
                (j.liveness != "dead" or j.afterglow
                 or getattr(j, "_dead_terminal_owner", False))):
            j.qa, j.qa_source = effective_qa(
                None, None, j.cwd, j.slug, j.key,
                getattr(j, "capability_owner", None), j.worker_role,
                artifact_root=j.artifact_root, job=j)
    # F-15c(a): a registry-only row (source="jobs") that turns out to be genuinely working
    # re-derives its breadcrumb from the real plan artifacts instead of the raw jobs.log
    # status word ("open"/"running") — otherwise a live job with real progress shows a
    # Avoid leaving a static queued/running placeholder forever.
    for j in jobs:
        if j.source == "jobs" and j.cwd and j.liveness == "working":
            j.stage = None
    # stash malformed count on the module for the render header (optional signal)
    collect.last_malformed = malformed
    # F-28a (§3.3) — terminal route-node evidence, stashed the same way `last_malformed` is
    # (module attribute, not a return-signature change — every existing caller stays untouched).
    collect.last_route_nodes = route_nodes
    collect.last_terminal_attempts = terminal_attempts
    collect.last_registry_splits = {
        path: sorted(attempts) for path, attempts in split_registries.items()
    }
    if not fast_first:
        collect.last_degradations = _scan_degradations(
            set(route_nodes) | {
                getattr(j, "route_id", None) for j in jobs if getattr(j, "route_id", None)
            }, jobs=jobs)
    # SD-111 P6: same "stash on the module for the render header" pattern as
    # last_malformed/last_route_nodes above -- additive, no return-signature
    # change. Enumeration failure fails open: keep every job row, drop the count.
    try:
        if display_scope is not None:
            collect.last_pending_delivery = None
        elif not fast_first:
            collect.last_pending_delivery = _pending_delivery_counts(
                paths, session_observation=session_observation)
    except Exception:
        collect.last_pending_delivery = None
    return jobs


_ARTIFACT_READ_CACHE = artifact_reader.ReadCache() if artifact_reader is not None else None


def collect(jobs_path=None, harness_filter=None, session_rows=(), fast_first=False,
            session_observation=None, *, route_display=False):
    """One inventory observation per root/tick; unchanged records reuse it live."""
    from contextlib import ExitStack
    args = (jobs_path, harness_filter, session_rows, fast_first, session_observation)
    import artifact_producer
    with ExitStack() as stack:
        if artifact_reader is not None:
            stack.enter_context(artifact_reader.read_scope(_ARTIFACT_READ_CACHE))
        stack.enter_context(artifact_producer.artifact_index_observation_scope())
        stack.enter_context(_dispatch_registry_cache.registry_read_scope())
        # Stall advisories ask the same process questions as liveness below.
        # Include them in the existing observe-only pass, rather than walking
        # every process again for each notice before the old inner scope starts.
        stack.enter_context(process_table_scan_scope())
        if route_display:
            stack.enter_context(route_display_read_scope(session_rows))
        return _collect(*args)


collect.last_malformed = 0
collect.last_registry_splits = {}
collect.last_route_nodes = {}
collect.last_terminal_attempts = {}
collect.last_degradations = {}
collect.last_pending_delivery = None
