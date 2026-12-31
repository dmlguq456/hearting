#!/usr/bin/env python3
"""Read-only rolling attempt counters and deterministic harness ranking."""

from __future__ import annotations

import argparse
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


_TAIL_BLOCK = 1024 * 1024


def _newest_lines(path):
    """The registry's lines from the last one back, reading the file from its end only as far as asked."""
    try:
        with open(path, "rb") as registry:
            left, held = registry.seek(0, 2), b""
            while left > 0:
                size = min(_TAIL_BLOCK, left)
                left -= size
                registry.seek(left)
                held = registry.read(size) + held
                # The first line of what is held may begin in the block before it.
                cut = held.find(b"\n") + 1 if left else 0
                if left and not cut:
                    continue
                rows, held = held[cut:], held[:cut]
                yield from reversed(rows.decode("utf-8", errors="replace").splitlines())
    except OSError:
        return


def _attempt_counts_by_partition(jobs, *, window, partitions, lines=None):
    if not isinstance(window, int) or window <= 0:
        raise ValueError("allocation window must be a positive integer")
    recent = {partition: [] for partition in partitions}
    # Only each partition's newest rows count, so the walk starts at the end and stops once it has them.
    for line in _newest_lines(Path(jobs)) if lines is None else reversed(lines):
        if all(len(rows) == window for rows in recent.values()):
            break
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
        partition = "light" if metadata.get("model_profile") == "light" else "other"
        for held in (None, partition):
            if held in recent and len(recent[held]) < window:
                recent[held].append(harness)
    return {
        partition: {harness: rows.count(harness) for harness in HARNESSES}
        for partition, rows in recent.items()
    }


def attempt_counts(jobs: str | Path, *, window: int, allocation=None, profile=None, lines=None) -> dict[str, int]:
    """Recent registered attempts per harness. `lines` are registry rows this process already
    read (the same text the file holds); without them the file is read."""
    partition = _history_partition(allocation, profile)
    return _attempt_counts_by_partition(jobs, window=window, partitions=(partition,), lines=lines)[partition]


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
    return rank_harnesses_with_reason(candidates, counts, declared_order=declared_order)[0]


def rank_harnesses_with_reason(candidates, counts, *, declared_order=HARNESSES):
    """`rank_harnesses` and why its head leads: fewer recent attempts, else the set order."""
    unique = list(dict.fromkeys(candidates))
    if any(harness not in HARNESSES for harness in unique):
        raise ValueError("unknown allocation candidate")
    order = {harness: index for index, harness in enumerate(declared_order)}
    tail = len(order)
    key = lambda harness: (
        int(counts.get(harness, 0)),
        order.get(harness, tail + HARNESSES.index(harness)),
    )
    ranked = sorted(unique, key=key)
    if not ranked:
        return ranked, None
    facts = {"chosen": ranked[0], "counts": {name: int(counts.get(name, 0)) for name in ranked[:2]}}
    if len(ranked) == 1:
        return ranked, {"codes": ["only-one"], "facts": {**facts, "step": ["only"], "against": []}}
    # With the counts set equal the order decides, so fewer attempts decided when they differ.
    facts["against"] = [ranked[1]]
    if key(ranked[0])[0] != key(ranked[1])[0]:
        return ranked, {"codes": ["fewer-recent"], "facts": {**facts, "step": ["count"]}}
    return ranked, {"codes": ["tie-order"], "facts": {**facts, "step": ["order"]}}


# ---------------------------------------------------------------------------
# Why a harness was chosen: one closed code list, shared by every selecting path
# ---------------------------------------------------------------------------
# A line names a fact only when setting that fact equal between the chosen harness
# and the one it is compared with (ties going against the chosen) changes the pick,
# and only when the code's words are true of the values the selection used
# (`harness-capacity.words_hold`, one table): `harness-capacity.choose` judges both
# for the shared selection. A rule that outranks the automatic order (a person's
# pin, a closure check, checks without a sandbox, the stage's set harness) names
# itself where it is applied, even when the automatic order agreed; a parallel
# placement's legs record only such a rule or their one candidate. A code is shown
# through `allocation.reason.<code>` in the user's language; a path that cannot name
# its reason carries none and reads "automatic allocation". A new fact (for example
# a sentence of the user's own allocation text) is a new code here, its own key in
# `facts`, and its line in the words table.
REASON_CODES = (
    # the shared selector (`harness-capacity.choose`)
    "only-one", "others-near-limit", "limit-lifted-by-reset", "all-near-limit", "more-usage-left",
    "resets-soon", "other-resets-later", "usage-unknown", "set-share", "fewer-recent", "tie-order",
    "first-in-order", "first-choice-low", "owner-order", "owner-preference", "worker-preference", "env-bias",
    # the paths around it
    "light-even", "named", "frame-other-harness", "retry-without-refused", "fallback-outside-set",
    "closure-reviewer", "unsandboxed-checks", "stage-affinity", "quality-peer", "review-other-model",
    "next-after-start-failure", "same-as-last-turn",
)
# The codes a rule around the shared selection writes, each with when it is true; the place
# that writes it checks that condition. The selection's own codes are checked on its values,
# one line each, by `harness-capacity.words_hold`.
RULE_CODES = {
    "light-even": "light work leaves out the set shares, and with them kept another harness would go first",
    "named": "a person's pin or --owner placed this harness first",
    "frame-other-harness": "the second frame leg moved off the first leg's harness",
    "retry-without-refused": "a retry left out the harness that refused the attempt before it",
    "fallback-outside-set": "no set candidate could run, so a harness outside the set ran",
    "closure-reviewer": "the harness whose review blocked was put first to check again",
    "unsandboxed-checks": "checks that need no sandbox put a harness that runs them first",
    "stage-affinity": "the stage's set harness was put first (not held back by the usage limit)",
    "quality-peer": "only a harness that keeps the review tier was kept ahead",
    "review-other-model": "the review moved to a harness whose model differs from the producer's",
    "next-after-start-failure": "the harness picked first could not start; this later one did",
    "same-as-last-turn": "a later turn stayed on the harness that ran the turn before it, which another would have replaced",
}
REASON_NONE = "none"
# Codes about a reset time: the line shows how long until that side resets.
RESET_CODES = frozenset({"resets-soon", "other-resets-later", "limit-lifted-by-reset"})


def reason_codes(reason) -> list[str]:
    """The known codes of a reason (`{"codes": [...]}`), in order; [] for none."""
    codes = reason.get("codes") if isinstance(reason, dict) else None
    return [code for code in codes if code in REASON_CODES] if isinstance(codes, list) else []


def reason_value(reason) -> str:
    """The receipt/ledger form: `code+code`, or `none`."""
    return "+".join(reason_codes(reason)) or REASON_NONE


def parse_reason_value(value) -> dict | None:
    """A reason from `reason_value`'s form; None for `none`, empty or unknown codes."""
    codes = [code for code in str(value or "").split("+") if code in REASON_CODES]
    return {"codes": codes, "facts": {}} if codes else None


def reason_against(reason) -> list[str]:
    """The harnesses a reason compared the chosen one with (a list; an older single name reads as one)."""
    against = ((reason or {}).get("facts") or {}).get("against") if isinstance(reason, dict) else None
    if isinstance(against, str):
        return [against] if against else []
    return [name for name in against or () if isinstance(name, str) and name]


def reason_receipt_lines(reason) -> list[str]:
    """`allocation_reason=` and, when there is one, `allocation_reason_against=` (comma list) and
    `allocation_reason_reset_hours=` (`<harness>:<hours|unknown>`) for a launch receipt."""
    lines = [f"allocation_reason={reason_value(reason)}"]
    against = reason_against(reason)
    if against and reason_codes(reason):
        lines.append("allocation_reason_against=" + ",".join(against))
    hours = ((reason or {}).get("facts") or {}).get("reset_hours") if isinstance(reason, dict) else None
    if isinstance(hours, dict) and hours:
        lines.append("allocation_reason_reset_hours=" + ",".join(
            f"{name}:{'unknown' if value is None else value}" for name, value in hours.items()))
    return lines


def parse_reset_hours(value) -> dict:
    """`allocation_reason_reset_hours=`'s value as `{harness: hours or None}`."""
    hours = {}
    for cell in str(value or "").split(","):
        name, sep, number = cell.partition(":")
        if not sep or not name:
            continue
        try:
            hours[name] = None if number == "unknown" else int(float(number))
        except ValueError:
            hours[name] = None
    return hours


def reason_words(reason, t) -> str:
    """The reason in the user's language: its codes joined, or "automatic allocation"."""
    codes = reason_codes(reason)
    if not codes:
        return t("allocation.reason." + REASON_NONE)
    return " · ".join(t("allocation.reason." + code) for code in codes)


def replaced_reason(reason, code, chosen, **facts) -> dict:
    """The reason of a rule that placed the head after (or over) the shared selection: its own
    code, with the selection's codes kept as `facts["before"]`. It compares with nothing."""
    kept = {"chosen": chosen, "step": [code], "against": [], **facts}
    before = reason_codes(reason)
    if before:
        kept["before"] = before
    return {"codes": [code], "facts": kept}


def prefixed_reason(reason, code, **facts) -> dict | None:
    """`reason` with a leading `code` that qualifies the same choice (light work, a retry)."""
    if not isinstance(reason, dict):
        return reason
    return {"codes": [code, *[c for c in reason_codes(reason) if c != code]],
            "facts": {**(reason.get("facts") or {}), **facts}}


def light_reason(reason, allocation, profile, rerun=None):
    """Light work counts only against light work and leaves out the set shares
    (`allocation_for_profile`). Say so only when it decided: `rerun(allocation)` picks again
    with this allocation's shares kept, and a different pick makes "light work spread evenly"
    one of the reasons. Without a `rerun` nothing is added."""
    if (_history_partition(allocation, profile) != "light" or not isinstance(reason, dict)
            or rerun is None):
        return reason
    try:
        other = rerun(allocation)
    except Exception:  # noqa: BLE001 -- a reason never stops the launch
        return reason
    chosen = (reason.get("facts") or {}).get("chosen")
    if other is None or other == chosen:
        return reason
    return prefixed_reason(reason, "light-even", light=True, light_shares_pick=other)


def usage_words(names, usage, t, resets=None) -> str:
    """`claude 60% · codex 40%` from `{name: percent or None}`, an unknown gauge named as such;
    a name in `resets` (`{name: hours or None}`) also says how long until it resets."""
    cells = []
    for name in dict.fromkeys(names):
        value = usage.get(name) if isinstance(usage, dict) else None
        cell = (f"{name} {round(float(value))}%" if value is not None
                else f"{name} {t('allocation.usage_unknown')}")
        if isinstance(resets, dict) and name in resets:
            hours = resets[name]
            cell += (t("allocation.reset_unknown") if hours is None
                     else t("allocation.reset_within_hour") if hours < 1
                     else t("allocation.reset_in", hours=hours))
        cells.append(cell)
    return " · ".join(cells)


def automatic_line(target, harness, reason, t, *, planned=False) -> str:
    """`[경로]`'s line for an automatically chosen harness: the harness, why, and usage left."""
    facts = (reason.get("facts") or {}) if isinstance(reason, dict) else {}
    usage = facts.get("usage") or {}
    names = [harness] + reason_against(reason)
    resets = facts.get("reset_hours") if set(reason_codes(reason)) & RESET_CODES else None
    key = "route.card.harness_auto_planned" if planned else "route.card.harness_auto"
    return t(key, target=target, harness=harness, reason=reason_words(reason, t),
             usage=usage_words(names, usage, t, resets))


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
