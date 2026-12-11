#!/usr/bin/env python3
"""Read-only rolling attempt counters and deterministic harness ranking."""

from __future__ import annotations

import argparse
from collections import deque
from pathlib import Path


HARNESSES = ("claude", "codex", "opencode")
STRATEGY = "least-recent-attempts"
BALANCED_STRATEGY = "balanced"

# Which optional `allocation.*` keys each strategy actually reads. A key that
# is present in a user config but absent here is *inert*: the file validates,
# the route seals it, and nothing changes at dispatch time. That silent shape
# is exactly the 2026-08-13 -> 2026-08-29 drift (balanced-first decided, local
# file left on capacity-aware, depth-affinity keys appended on top), so the
# table is the single source for validator warnings, install drift reports,
# and the per-attempt allocation receipt.
_STRATEGY_READS = {
    "least-recent-attempts": frozenset(),
    "capacity-aware": frozenset({"depth_affinity", "depth_affinity_weight", "kind_lean"}),
    "balanced": frozenset({
        "usage_gate_used_percent", "depth_affinity",
        "depth_affinity_weight", "usage_headroom_exponent",
        "harness_weights", "field_weights", "kind_lean",
    }),
}
_OPTIONAL_ALLOCATION_KEYS = (
    "usage_gate_used_percent", "depth_affinity",
    "depth_affinity_weight", "usage_headroom_exponent",
    "harness_weights", "field_weights", "kind_lean",
)
_DEGRADED_UNDER = {
    # capacity-aware only hoists the preferred harness inside a headroom
    # margin of (weight-0.5)*200 points; it never changes a target share.
    ("capacity-aware", "depth_affinity_weight"): "headroom-margin tie-break only (no share weighting)",
}


def with_light_history(allocation):
    """Stamp new balanced dispatch allocations. Older route seals omit the key."""
    if allocation["strategy"] != BALANCED_STRATEGY:
        return allocation
    return {**allocation, "split_light_history": True}


def _history_partition(allocation, profile):
    if profile and isinstance(allocation, dict) and allocation.get("split_light_history") is True:
        return "light" if profile == "light" else "other"
    return None


def allocation_for_profile(allocation, profile):
    """Use headroom and recent light attempts to size each light peer's share."""
    if _history_partition(allocation, profile) != "light":
        return allocation
    return {
        key: value for key, value in allocation.items()
        if key not in {"harness_weights", "field_weights", "depth_affinity", "kind_lean"}
    }


def effective_harness_weights(allocation):
    """The one product of the user's `harness_weights` and the route's sealed
    `field_weights` (the applied per-field row), per harness.

    Every caller that hands weights to `harness-capacity.select` goes through
    here. A route sealed without `field_weights` (no field, a neutral row, or
    sealed before the key existed) returns `harness_weights` untouched, so its
    ordering is exactly what it was.
    """
    if not isinstance(allocation, dict):
        return None
    base = allocation.get("harness_weights")
    row = allocation.get("field_weights")
    if not isinstance(row, dict) or not row:
        return base
    base = base if isinstance(base, dict) else {}
    return {name: float(base.get(name, 1.0)) * float(row.get(name, 1.0))
            for name in [*base, *(n for n in row if n not in base)]}


def inert_allocation_keys(allocation) -> dict[str, str]:
    """Map each explicitly configured allocation key to why it has no effect.

    Returns an empty mapping when every present key is read by the configured
    strategy. Values are short reasons: ``ignored under <strategy>`` for keys
    the strategy never reads, or the degraded-semantics note for keys it only
    partially honors. Unknown strategies report nothing (the validator owns
    that error).
    """
    if not isinstance(allocation, dict):
        return {}
    strategy = allocation.get("strategy")
    reads = _STRATEGY_READS.get(strategy)
    if reads is None:
        return {}
    inert: dict[str, str] = {}
    for key in _OPTIONAL_ALLOCATION_KEYS:
        if key not in allocation:
            continue
        if key not in reads:
            inert[key] = f"ignored under {strategy}"
            continue
        note = _DEGRADED_UNDER.get((strategy, key))
        if note:
            inert[key] = note
    return inert


def _metadata(value: str) -> dict[str, str]:
    return {
        key: item
        for part in value.split(",")
        if "=" in part
        for key, item in (part.split("=", 1),)
    }


def _attempt_counts_by_partition(jobs, *, window, partitions):
    if not isinstance(window, int) or window <= 0:
        raise ValueError("allocation window must be a positive integer")
    recent = {partition: deque(maxlen=window) for partition in partitions}
    path = Path(jobs)
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        lines = []
    for line in lines:
        fields = line.split("\t")
        if len(fields) != 6:
            continue
        metadata = _metadata(fields[5])
        harness = metadata.get("harness", "")
        if (
            harness not in HARNESSES
            or not metadata.get("attempt_id")
            or metadata.get("attempt_schema_version") != "2"
            or metadata.get("registered_worker") not in {"1", "true"}
        ):
            continue
        if None in recent:
            recent[None].append(harness)
        partition = "light" if metadata.get("model_profile") == "light" else "other"
        if partition in recent:
            recent[partition].append(harness)
    return {
        partition: {harness: rows.count(harness) for harness in HARNESSES}
        for partition, rows in recent.items()
    }


def attempt_counts(jobs: str | Path, *, window: int, allocation=None, profile=None) -> dict[str, int]:
    partition = _history_partition(allocation, profile)
    return _attempt_counts_by_partition(jobs, window=window, partitions=(partition,))[partition]


def attempt_counts_for_profiles(jobs: str | Path, allocation, profiles):
    """Count every leg's window against the same registry snapshot."""
    partitions = {profile: _history_partition(allocation, profile) for profile in profiles}
    counts = _attempt_counts_by_partition(
        jobs, window=allocation["window"], partitions=set(partitions.values()),
    )
    return {profile: counts[partition] for profile, partition in partitions.items()}


def rank_harnesses(
    candidates: list[str] | tuple[str, ...],
    counts: dict[str, int],
    *,
    declared_order: list[str] | tuple[str, ...] = HARNESSES,
) -> list[str]:
    unique = list(dict.fromkeys(candidates))
    if any(harness not in HARNESSES for harness in unique):
        raise ValueError("unknown allocation candidate")
    order = {harness: index for index, harness in enumerate(declared_order)}
    tail = len(order)
    return sorted(
        unique,
        key=lambda harness: (
            int(counts.get(harness, 0)),
            order.get(harness, tail + HARNESSES.index(harness)),
        ),
    )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("counts", "rank"))
    from dispatch_contract import inherited_jobs_argument
    parser.add_argument("--jobs", type=Path, **inherited_jobs_argument())
    parser.add_argument("--window", type=int, default=30)
    parser.add_argument("--candidates", default=",".join(HARNESSES))
    parser.add_argument("--declared-order", default=",".join(HARNESSES))
    args = parser.parse_args(argv)
    candidates = [item for item in args.candidates.split(",") if item]
    declared = [item for item in args.declared_order.split(",") if item]
    try:
        counts = attempt_counts(args.jobs, window=args.window)
        ranked = rank_harnesses(candidates, counts, declared_order=declared)
    except ValueError as exc:
        parser.error(str(exc))
    print(f"allocation_strategy={STRATEGY}")
    print(f"allocation_window={args.window}")
    for harness in HARNESSES:
        print(f"attempt_count.{harness}={counts[harness]}")
    if args.operation == "rank":
        print("rank=" + ",".join(ranked))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
