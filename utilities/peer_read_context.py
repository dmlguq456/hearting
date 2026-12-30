#!/usr/bin/env python3
"""Per-scan reuse of immutable registry and handover read inputs.

Instances are short lived and owned by one peer-message scan. They cache no
delivery state, claim, acknowledgement, or authority across a state-changing
operation.

Lifetime is one discovery pass plus one context per post-claim effect group: a
claim is an effect boundary, so the group that hands records over observes
current lineage again instead of inheriting the discovery pass's view. The
pre-claim ``currently_addressed`` check belongs to the discovery context, so
one complete registry snapshot per jobs path is memoized for that same
lifetime and is never shared across a claim.
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path

_UNOBSERVED = object()


class PeerReadContext:
    def __init__(self, *, registry_append_only: bool = False, compact_lineage: bool = False,
                 one_lineage_look: bool = False):
        self.registry_append_only = registry_append_only
        # Relation readers can opt into the runner-published rows. Request
        # display uses a scoped context if it needs them. History readers use
        # a plain context with every ledger row.
        self.compact_lineage = compact_lineage
        self._registry_views = {}
        self._registry_snapshots = {}
        self._jobs_keys = {}
        self._handover_ledgers = {}
        self._lineage_graphs = {}
        self._lineage_hot = None     # (the signature object the held graph was built for, that graph)
        # A context made for one scan is pinned (``pinned_lineage``) for its whole life.
        self._lineage_pin = _UNOBSERVED if one_lineage_look else None
        self._lineage_summary = None
        self._recipient_censuses = {}
        self._transfer_roots = None
        self._peer_notice_records = None
        self._end_observation = _UNOBSERVED
        self._native_sessions = _UNOBSERVED
        self._process_scan = {}
        # The question files one display pass read (``human_wait_state.PanelQuestionReads``), when it shares them.
        self.question_reads = None

    def native_sessions(self, loader):
        """Reuse one native-session census (a ``/proc`` walk) for this read pass.

        Like ``end_observation`` it is an observation of live processes, never
        delivery state, a claim or an acknowledgement. Only a successful reading is
        kept; a caller that acts on absence proves the death on its own."""
        if self._native_sessions is _UNOBSERVED:
            self._native_sessions = loader()
        return self._native_sessions

    def end_observation(self, loader):
        """Reuse one lazy session-holder reading for every lifetime question of this pass.

        It is an observation of live processes, never delivery state, a claim or an
        acknowledgement; a settlement that acts on it re-checks lifetime afresh."""
        if self._end_observation is _UNOBSERVED:
            self._end_observation = loader()
        return self._end_observation

    def process_scan(self):
        """One ``/proc`` walk for every notice this pass asks about: whether it still holds.

        An observation like ``end_observation``; what is sent or closed on it is checked afresh."""
        from dispatch_contract import process_table_scan_scope
        return process_table_scan_scope(kept=self._process_scan)

    def transfer_roots(self, loader):
        """Reuse candidate ledger roots for exact per-message transfer reads.

        The root list only narrows where each transfer record is read. It does
        not cache transfer contents or any delivery/recipient authority.
        """
        if self._transfer_roots is None:
            roots, _source = loader()
            self._transfer_roots = tuple(Path(root) for root in roots)
        return self._transfer_roots

    def peer_notice_records(self, loader):
        """Reuse the append-only peer receipt scan within this runner pass."""
        if self._peer_notice_records is None:
            self._peer_notice_records = tuple(loader())
        return self._peer_notice_records

    def recipient_census(self, endpoint, loader):
        """Reuse one endpoint's recipient listing within a single read pass."""
        key = str(endpoint or "default")
        if key not in self._recipient_censuses:
            self._recipient_censuses[key] = loader()
        return self._recipient_censuses[key]

    def current_attempt_row(self, jobs: Path, attempt_id: str, *, append_only=None):
        """Return the latest exact attempt row from this scan's registry view."""
        from dispatch_completion_join import ChildRow, JoinContractError

        jobs = Path(jobs)
        try:
            view = self.registry_view(jobs, append_only=append_only)
        except OSError as exc:
            raise JoinContractError("registry-unreadable") from exc
        if view is None:
            return None
        record, error = view.completion_attempt(attempt_id)
        if error:
            raise JoinContractError(error)
        if record is None:
            return None
        return ChildRow(record.order, record.status, record.slug, attempt_id,
                        record.raw, record.completion_metadata())

    def registry_view(self, jobs: Path, *, append_only=None):
        """Reuse one generation-checked registry view during this runner pass."""
        from dispatch_registry_cache import registry_view

        jobs = Path(jobs)
        key = self.jobs_key(jobs)
        if key not in self._registry_views:
            try:
                self._registry_views[key] = registry_view(
                    jobs, append_only=(self.registry_append_only if append_only is None else append_only))
            except FileNotFoundError:
                self._registry_views[key] = None
        return self._registry_views[key]

    def registry_snapshot(self, jobs: Path):
        """Reuse one complete registry generation (view and exact text) per pass.

        The snapshot carries no authority of its own: it is the observation the
        pre-claim ``currently_addressed`` check and the member's recipient
        projection read. A claim creates a new context, so the handed-over
        group never inherits the discovery generation.
        """
        jobs = Path(jobs)
        key = self.jobs_key(jobs)
        if key not in self._registry_snapshots:
            view = None
            if self.registry_append_only:
                # The runner's append-only contexts already assert the writer
                # protocol for their views; serving the snapshot from that
                # same tail-read view keeps one generation per pass without
                # re-reading the whole registry for the snapshot's sake.
                # Writer-protocol assertion (R2): append or atomic replace only;
                # a same-inode rewrite of the prefix is outside that contract.
                import dispatch_registry_cache as registry_cache

                try:
                    candidate = self.registry_view(jobs, append_only=True)
                except FileNotFoundError:
                    candidate = None
                if candidate is not None:
                    # Re-verify the generation just before promoting the view:
                    # an atomic replace or shrink since the view was built
                    # must re-observe, never serve the old generation. Only a
                    # view whose descriptor is still open can vouch for it: the
                    # open descriptor pins the inode, so an equal path/fd stat
                    # cannot be a reused inode with coarse timestamps (R2
                    # review); a view the cache already closed re-observes.
                    # The eligibility mirror matches _observe_generation's own
                    # condition for trusting view.lines as the exact text.
                    with registry_cache._LOCK:
                        same_generation = candidate._fd >= 0 and registry_cache._path_matches_fd(
                            jobs, candidate.resolved_path, tuple(candidate.signature), candidate._fd)
                    if (same_generation and candidate._prefix_reuse_eligible
                            and not candidate.has_invalid_utf8):
                        view = candidate
            if view is not None:
                self._registry_snapshots[key] = registry_cache.RegistrySnapshot(
                    path_identity=str(jobs.absolute()), resolved_path=view.resolved_path,
                    signature=tuple(view.signature), view=view, _pinned=[view, None],
                    complete=not view.completeness_reason,
                    reason=view.completeness_reason)
            else:
                # Changed since the view, or text the view path cannot serve
                # exactly: fall back to the ordinary full snapshot below.
                from dispatch_registry_cache import registry_snapshot

                try:
                    self._registry_snapshots[key] = registry_snapshot(jobs)
                except FileNotFoundError:
                    self._registry_snapshots[key] = None
        return self._registry_snapshots[key]

    def jobs_key(self, jobs) -> str:
        """A registry path resolved once per pass, not once per row.

        A scan resolves the same jobs path for every row it judges; each
        resolution lstats every path component (~1,600 rows per Bash call).
        """
        raw = str(jobs)
        if raw not in self._jobs_keys:
            self._jobs_keys[raw] = str(Path(jobs).resolve(strict=False))
        return self._jobs_keys[raw]

    def handover_rows(self, seat, loader):
        key = (str(getattr(seat, "kind", "")), str(getattr(seat, "key", "")))
        if key not in self._handover_ledgers:
            self._handover_ledgers[key] = tuple(loader())
        return self._handover_ledgers[key]

    def lineage_signature(self, observe):
        """Observe the lineage directory; inside ``pinned_lineage`` only once."""
        if self._lineage_pin is None:
            return observe()
        if self._lineage_pin is _UNOBSERVED:
            self._lineage_pin = observe()
        return self._lineage_pin

    def needs_pinned_lineage_graph(self):
        """Whether the active pinned pass still needs its first graph."""
        return self._lineage_pin is not None and (
            self._lineage_pin is _UNOBSERVED or self._lineage_hot is None)

    @contextmanager
    def pinned_lineage(self):
        """Resolve one loop of recipients against a single lineage observation.

        Re-stating every ledger for each of a sweep's ~1,700 recipients made a
        10s prompt hook time out (2026-10-30). Outside the loop each read still
        observes writer changes, and effect boundaries read fresh lineage.
        """
        if self._lineage_pin is not None:
            yield
            return
        self._lineage_pin = _UNOBSERVED
        try:
            yield
        finally:
            self._lineage_pin = None

    def lineage_graph(self, signature, loader):
        """Reuse this read-only pass's graph; normal observations replace it.

        The signature detects writer changes inside the pass. Current authority
        at an effect boundary comes from a fresh readable lineage observation,
        even when that boundary was preceded by this same context's discovery.
        """
        hot = self._lineage_hot
        if hot is not None and hot[0] is signature and self._lineage_graphs:
            # The very signature object (an immutable tuple) the held graph was built for: no need
            # to hash its every ledger entry again for each of a sweep's thousands of lookups.
            return hot[1]
        key = tuple(signature)
        if key not in self._lineage_graphs:
            self._lineage_graphs = {key: loader()}
            self._lineage_summary = None
        graph = self._lineage_graphs[key]
        self._lineage_hot = (signature, graph)
        return graph

    def lineage_summary(self, graph, loader):
        """Derived history index belongs to the exact readable graph, only for this pass."""
        if self._lineage_summary is None or self._lineage_summary[0] is not graph:
            self._lineage_summary = (graph, loader())
        return self._lineage_summary[1]

    def replace_lineage_graph(self, signature, graph):
        """A fresh normal observation replaces this pass's graph.

        Inside ``pinned_lineage`` the pin moves to that same observation, so
        the rest of the loop reuses it instead of re-stating every ledger.
        """
        self.invalidate_lineage_graph()
        self.lineage_graph(signature, lambda: graph)
        if self._lineage_pin is not None:
            self._lineage_pin = tuple(signature)

    def invalidate_lineage_graph(self):
        """An unavailable current dependency cannot leave authority cached."""
        self._lineage_graphs.clear()
        self._lineage_hot = None
        if self._lineage_pin is not None:
            self._lineage_pin = _UNOBSERVED
        self._lineage_summary = None
