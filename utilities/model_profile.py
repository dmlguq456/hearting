#!/usr/bin/env python3
"""Resolve route-sealed portable execution profiles through adapter config."""

from __future__ import annotations

import functools
import importlib.util
import re
import hashlib
import json
from pathlib import Path
from typing import Mapping


PORTABLE_PROFILES = ("deep", "balanced-deep", "balanced", "light", "mini")
# The exception profile above `deep` (2026-09-09 maintainer decision): each harness's top
# model is reserved by CFG_MAIN_SESSION_ONLY_MODELS outside route-sealed `top`
# and explicit model pins. The `top` profile can be sealed for a dispatch-depth-1 owner (see
# `TOP_WORKER_TYPES` and `require_top_route`), or, at intensity strong and above, for a
# stage node or review leg the person named (`TOP_STAGE_WORKER_TYPES`). It is not portable in the
# five-profile sense: no matrix cell resolves to it, no policy band names it,
# no capacity cascade enters or leaves it. OpenCode's omitted top declaration
# follows its installed balanced-deep collapse; other runtimes require an explicit top.
TOP_PROFILE = "top"
EXCEPTION_PROFILES = (TOP_PROFILE,)
KNOWN_PROFILES = PORTABLE_PROFILES + EXCEPTION_PROFILES
OPENCODE_CLEARABLE_PROFILES = (TOP_PROFILE, "deep", "balanced-deep")
PROFILE_OFF = "off"
# The two worker types a route may seal `top` for.
#
# `owner` is the original: the one worker a route seals a profile for.
#
# `frame` is the second, added by the frame bootstrap layer. Note that the
# older rationale here -- "a review worker has no route, so it cannot carry the
# judgment record the exception requires" -- is NOT why frame qualifies: a
# depth-1 frame leg is a registered node of a compiled route and carries route
# evidence exactly like an owner does, so that argument neither admits nor
# excludes it. The real reason is semantic: the frame pair is the one non-owner
# node class whose *direction* genuinely benefits from the strongest available
# reasoning. It runs once, before any owner exists, and every later node of the
# route inherits the framing it produces -- a bad frame is not a bad stage, it
# is a route pointed at the wrong problem. Bounded on both sides: only the
# anchor leg of the pair reaches `top` (`frame_profile_for_owner`), and
# `replica_batch_contract.MAX_TOP_LEGS` caps a group at one `top` leg.
TOP_WORKER_TYPES = frozenset({"owner", "frame"})
# The third place `top` is allowed (2026-11-23 maintainer decision): a depth-2 stage node or
# review/verification leg the person named with `--explicit-profiles`, on a route whose effective
# intensity is `top_stage_intensity` (strong and above). Never a default, matrix cell, policy band,
# automatic promotion, pair-rotation target or capacity cascade; the route seals it per node.
TOP_STAGE_WORKER_TYPES = frozenset({"stage", "review"})
TOP_STAGE_MIN_INTENSITY = "strong"
_TOP_STAGE_INTENSITIES = ("strong", "thorough", "adversarial")


def top_stage_intensity(intensity) -> bool:
    return intensity in _TOP_STAGE_INTENSITIES


def top_stage_node_type(node) -> str | None:
    """The worker type launch gives a route node (the same `kind` -> type map the launchers use), or
    None when the node has no model-worker kind."""
    from worker_bootstrap import WORKER_KIND_TYPES
    return WORKER_KIND_TYPES.get(node.get("kind")) if isinstance(node, dict) else None


def top_stage_node(node) -> bool:
    """The one place that says which route nodes may hold a person-named stage `top`: a dispatch-depth-2
    node whose launch worker type is `stage` or `review`. Compose, verify and launch share it, so a
    node compose accepts is one launch accepts (a fan-out `map-worker` leg launches as `support` and
    is not one)."""
    return (isinstance(node, dict) and node.get("dispatch_depth") == 2
            and top_stage_node_type(node) in TOP_STAGE_WORKER_TYPES)


# A stage the person sealed at `top` that runs on something other than a top model keeps going
# (2026-11-27 maintainer decision): the existing result lines -- the stage receipt, the degradation
# ledger, the batch leg, the completion summary and `workflow-supervisor status` -- carry one
# `tier_note`, `selected top, ran <what ran>`. Nothing is added where the stage was not a selected top
# or ran a top model, so those lines stay byte for byte as they were. The note is an observation and
# never a step of the work: whatever cannot be read leaves it out (or says `tier unknown`).
# A review leg whose tier was named and that ran one model down, off its producer's model or its paired
# review's, reads the same way in the two lines a person reads -- the completion summary and
# `workflow-supervisor status` -- as `selected <profile>, ran <harness> <profile>` with
# `reason=another-model` (`lowered_review_notes`). The record says `rotated` for either cause, so the
# words name both.
TIER_NOTE_KEY = "tier_note"
_TIER_NOTE_HEAD = f"selected {TOP_PROFILE}, ran "
_ANY_TIER_NOTE = re.compile(r"selected (\S+), ran (.+)")
ANOTHER_MODEL = "another-model"
_COLLAPSED = "collapsed-"
UNKNOWN_TIER = "tier unknown"


def top_stage_selected(node) -> bool:
    """Whether the route sealed `top` for this person-named depth-2 stage or review node."""
    return top_stage_node(node) and node.get("model_profile") == TOP_PROFILE


def ran_tier(observed) -> str | None:
    """The tier a launch resolved for a selected `top`: "" when it kept top, None when unobserved.

    ``observed`` is what the launch resolved -- a wrapper receipt's or a registry row's
    `model_profile`, `model_tier` and `profile_granularity`. A `collapsed-<profile>-to-<tier>`
    granularity names the tier the config folded the profile onto (OpenCode's top is its
    balanced-deep), whatever model that tier names. Otherwise `top`, and a `model/<name>` the config
    names for `top` itself, keep the selected tier; another profile ran that profile."""
    observed = observed if isinstance(observed, Mapping) else {}
    granularity = str(observed.get("profile_granularity") or "")
    if granularity.startswith(_COLLAPSED) and "-to-" in granularity:
        return granularity.split("-to-", 1)[1] or None
    profile, tier = observed.get("model_profile"), str(observed.get("model_tier") or "")
    if not tier:
        return None
    named = tier.startswith("model/")
    if profile and profile != TOP_PROFILE:
        return str(profile) if named else tier
    return "" if tier == TOP_PROFILE or named else tier


def tier_note(node, *, surface="registered", harness=None, observed=None) -> str:
    """`selected top, ran <what ran>` for a selected-top stage that ran below top; "" otherwise.

    ``surface`` is what ran it: ``registered`` (``<harness> <tier>`` from the worker's own
    ``observed`` launch), ``native`` (``<harness> native-subagent``: the native catalog has no top) or
    ``inline`` (``inline (owner <harness> <tier>)`` from the owner's ``observed`` launch, so an owner
    running a top model adds no note, and an owner whose tier was not recorded reads `tier unknown`).
    Nothing is read for a stage that was not selected at top, and nothing raises."""
    try:
        if not top_stage_selected(node):
            return ""
        if surface == "native":
            return f"{_TIER_NOTE_HEAD}{harness or '-'} native-subagent"
        tier = ran_tier(observed)
        if tier == "":
            return ""
        if surface == "inline":
            owner = f"{harness} {tier}" if harness and tier else (tier or (
                f"{harness}, {UNKNOWN_TIER}" if harness else UNKNOWN_TIER))
            return f"{_TIER_NOTE_HEAD}inline (owner {owner})"
        return f"{_TIER_NOTE_HEAD}{harness} {tier}" if harness and tier else ""
    except Exception:  # noqa: BLE001 -- an observation never stops or changes the work
        return ""


def tier_note_ran(note) -> str:
    """What ran, read back from a `tier_note`; "" for anything else."""
    return tier_note_parts(note)[1]


def tier_note_parts(note) -> tuple[str, str]:
    """`(selected, ran)` read back from a `tier_note`; `("", "")` for anything else."""
    match = _ANY_TIER_NOTE.fullmatch(note) if isinstance(note, str) else None
    return (match[1], match[2]) if match else ("", "")


def _started_alone(route, node) -> bool:
    """A code review started on its own (`compose --unit qa/code-review`): one leg that names no producer."""
    return route.get("capability") == "unit" and node.get("unit") == "qa/code-review"


def named_review_nodes(route) -> dict:
    """`{node id: tier}` for each review leg whose tier the caller named below `top`. A report-only route
    fills the same map with the recipe's own tiers, so nothing there reads as named."""
    named = (route or {}).get("explicit_profiles")
    if not isinstance(named, dict) or route.get("entry_execution_scope") == "report":
        return {}
    return {node["id"]: named[node["id"]] for node in route.get("nodes") or ()
            if isinstance(node, dict) and (top_stage_node_type(node) == "review" or _started_alone(route, node))
            and named.get(node.get("id")) not in (None, TOP_PROFILE)}


def lowered_review_notes(route, *, rows=()) -> list[dict]:
    """Every started run of a review leg that turned off its named tier so as not to share a model with its
    producer or its paired review, once each, in the shape of `top_stage_tier_notes` plus `reason`."""
    named = named_review_nodes(route)
    if not named:
        return []
    identity, latest, started = (route.get("route_id"), route.get("route_hash")), {}, set()
    for meta in rows:
        if (isinstance(meta, Mapping) and meta.get("route_node") in named and meta.get("attempt_id")
                and (meta.get("route_id"), meta.get("route_hash")) == identity):
            latest[meta["attempt_id"]] = meta
            if meta.get("launch_started") == "1":
                started.add(meta["attempt_id"])
    return [{"node": meta["route_node"], "attempt_id": attempt, "reason": ANOTHER_MODEL,
             TIER_NOTE_KEY: f"selected {named[meta['route_node']]}, ran {meta['harness']} {meta['model_profile']}"}
            for attempt, meta in latest.items()
            if attempt in started and meta.get("model_diversity") == "rotated" and meta.get("harness")
            and meta.get("model_profile") not in (None, "", named[meta["route_node"]])]


def top_stage_tier_notes(route, *, rows=(), degradations=()) -> list[dict]:
    """Every run where a selected-top stage of ``route`` ran below top, once each, in record order.

    The one rule (2026-11-28): a run is counted once, by the run id the writer of its line already
    knew -- a registered worker by its attempt id, a native-subagent run by the native attempt the
    launcher confirmed (the ledger's `attempt_id`), an inline run by the owner that ran it (the
    ledger's `parent_attempt_id`). Record times never split or join runs. ``rows`` are registry
    metadata dicts: an attempt reads from its latest row, first. ``degradations`` are
    degradation-ledger rows: each names its run and is passed over once that run is counted (a
    registered launch's own sole-gate row while its registry row is there, the same native or
    inline run confirmed again); a row naming no run -- a preview's, or one written before rows
    named their run -- is not a run. Each result is ``{"node", "attempt_id" | "fallback_hop",
    "tier_note"}``; an empty list for a route with no selected-top stage."""
    nodes = {node["id"]: node for node in (route or {}).get("nodes") or ()
             if isinstance(node, dict) and top_stage_selected(node)}
    if not nodes:
        return []
    identity = (route.get("route_id"), route.get("route_hash"))
    latest, started = {}, set()
    for meta in rows:
        if (not isinstance(meta, Mapping) or meta.get("route_node") not in nodes or not meta.get("attempt_id")
                or (meta.get("route_id"), meta.get("route_hash")) != identity):
            continue
        latest[meta["attempt_id"]] = meta
        if meta.get("launch_started") == "1":
            started.add(meta["attempt_id"])
    notes, counted = [], set()
    for attempt, meta in latest.items():
        note = tier_note(nodes[meta["route_node"]], harness=meta.get("harness"), observed=meta) \
            if attempt in started else ""
        if note:
            counted.add((meta["route_node"], attempt))
            notes.append({"node": meta["route_node"], "attempt_id": attempt, TIER_NOTE_KEY: note})
    for row in degradations:
        if (not isinstance(row, Mapping) or row.get("route_node") not in nodes
                or (row.get("route_id"), row.get("route_hash")) != identity
                or not tier_note_ran(row.get(TIER_NOTE_KEY))):
            continue
        run = (row["route_node"],
               row.get("parent_attempt_id" if row.get("fallback_hop") == "inline" else "attempt_id"))
        if not run[1] or run in counted:
            continue
        counted.add(run)
        ran = ({"fallback_hop": row.get("fallback_hop") or "-"} if str(row.get("registered_worker")) == "0"
               else {"attempt_id": run[1]})
        notes.append({"node": row["route_node"], **ran, TIER_NOTE_KEY: row[TIER_NOTE_KEY]})
    return notes
RESOLVER_VERSION = "profile-demand/v1"
CODE_ONE_SHOT_DEFAULT_RESOLVER = "profile-demand/v2"
CODE_ONE_SHOT_PROFILE_CONTRACT = 2   # `autopilot-code/dev` quick solo only; routes sealed so keep reading as such
QUICK_OWNER_PROFILE_CONTRACT = 3     # the same rule for every quick solo owner but the judgment-first ones
SHARED_ONE_SHOT_CONTRACTS = (CODE_ONE_SHOT_PROFILE_CONTRACT, QUICK_OWNER_PROFILE_CONTRACT)
DEMAND_SCHEMA_VERSION = 1
DEMAND_JUDGMENTS = ("predetermined", "important", "difficult-uncertain")
DEMAND_SCOPES = ("short-local", "extended-multistep")
DEMAND_FIELDS = frozenset({
    "schema_version", "judgment_requirement", "execution_scope",
    "judgment_reason", "execution_reason", "evidence_refs",
})
JUDGMENT_FLOORS = {
    "predetermined": ("light", "balanced"),
    "important": ("balanced-deep", "deep"),
    "difficult-uncertain": ("deep",),
}
MATRIX = {
    ("predetermined", "short-local"): "light",
    ("predetermined", "extended-multistep"): "balanced",
    ("important", "short-local"): "balanced-deep",
    ("important", "extended-multistep"): "balanced-deep",
    ("difficult-uncertain", "short-local"): "deep",
    ("difficult-uncertain", "extended-multistep"): "deep",
}
SUBSTANTIVE_WORKER_TYPES = frozenset({"owner", "stage", "review"})
SAFE_VALUE = re.compile(r"^[A-Za-z0-9._:/ |,-]+$")
SAFE_KEY = re.compile(r"^CFG_[A-Z0-9_]+$")


class ModelProfileError(ValueError):
    def __init__(self, message: str, reason: str = "invalid-profile-demand"):
        super().__init__(message)
        self.reason = reason


class ProfileNotSet(ModelProfileError):
    def __init__(self, adapter: str, profile: str):
        super().__init__(f"{adapter} profile {profile!r} has no model set "
                         "(that tier is off in its models.conf)", "profile-not-set")


def _digest(value: object) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":")).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def normalize_profile_demand(demand: Mapping[str, object]) -> dict[str, object]:
    """Validate and canonicalize the vendor-neutral two-axis demand object."""
    if not isinstance(demand, Mapping):
        raise ModelProfileError("profile_demand must be an object", "profile-demand-invalid")
    if set(demand) != DEMAND_FIELDS:
        raise ModelProfileError("profile_demand must contain exactly the schema v1 fields",
                                "profile-demand-partial")
    if type(demand.get("schema_version")) is not int or demand["schema_version"] != DEMAND_SCHEMA_VERSION:
        raise ModelProfileError("unsupported profile_demand schema_version",
                                "profile-demand-version-unsupported")
    judgment = demand.get("judgment_requirement")
    scope = demand.get("execution_scope")
    if judgment not in DEMAND_JUDGMENTS or scope not in DEMAND_SCOPES:
        raise ModelProfileError("unknown profile demand axis", "profile-demand-unknown-axis")
    reasons = (demand.get("judgment_reason"), demand.get("execution_reason"))
    if any(not isinstance(value, str) or not value.strip() for value in reasons):
        raise ModelProfileError("profile demand reasons must be non-empty strings",
                                "profile-demand-empty-reason")
    evidence = demand.get("evidence_refs")
    if (not isinstance(evidence, list) or not evidence or
            any(not isinstance(value, str) or not value.strip() for value in evidence)):
        raise ModelProfileError("profile demand evidence_refs must be non-empty strings",
                                "profile-demand-empty-evidence")
    return {
        "schema_version": DEMAND_SCHEMA_VERSION,
        "judgment_requirement": judgment,
        "execution_scope": scope,
        "judgment_reason": reasons[0].strip(),
        "execution_reason": reasons[1].strip(),
        "evidence_refs": [value.strip() for value in evidence],
    }


def resolve_profile_demand(
    demand: Mapping[str, object] | None,
    *,
    explicit_profile: str | None = None,
    legacy: bool = False,
    existing_versioned_stage: bool = False,
    code_one_shot_default: bool = False,
) -> dict[str, object]:
    """Resolve one demand into a sealed selection; no adapter/model knowledge."""
    if demand is None:
        if code_one_shot_default and explicit_profile is None:
            return {
                "schema_version": 1, "source": "product-default",
                "resolver_version": CODE_ONE_SHOT_DEFAULT_RESOLVER, "demand_digest": None,
                "resolved_profile": "balanced", "judgment_floor": "unknown",
                "reason": "no-difficulty-evidence",
            }
        if legacy and existing_versioned_stage and explicit_profile in PORTABLE_PROFILES:
            return {
                "schema_version": 1, "source": "legacy", "resolver_version": RESOLVER_VERSION,
                "demand_digest": None, "resolved_profile": explicit_profile, "judgment_floor": "unknown",
                "reason": "unannotated-existing-stage",
            }
        if explicit_profile in KNOWN_PROFILES:
            return {
                "schema_version": 1, "source": "explicit", "resolver_version": RESOLVER_VERSION,
                "demand_digest": None, "resolved_profile": explicit_profile,
                "judgment_floor": "unknown", "reason": "explicit-profile-choice",
            }
        raise ModelProfileError("new or ad-hoc stages require full profile_demand",
                                "profile-demand-required")
    normalized = normalize_profile_demand(demand)
    judgment = normalized["judgment_requirement"]
    scope = normalized["execution_scope"]
    matrix_profile = MATRIX[(judgment, scope)]
    if explicit_profile is None:
        resolved = matrix_profile
        source = "matrix"
        reason = "matrix-cell"
    else:
        if explicit_profile not in KNOWN_PROFILES:
            raise ModelProfileError("unknown explicit profile", "profile-explicit-unknown")
        resolved = explicit_profile
        source = "explicit"
        # The matrix recommends a budget; a caller's explicit choice owns it.
        # Retain the old receipts for choices the former recommendation admitted.
        recommended = (explicit_profile in JUDGMENT_FLOORS[judgment]
                       and (judgment != "predetermined" or explicit_profile == matrix_profile))
        reason = ("explicit-profile-choice" if not recommended and explicit_profile != TOP_PROFILE
                  else "explicit-top-exception" if explicit_profile == TOP_PROFILE
                  else "important-explicit-deep-additional-judgment-headroom"
                  if judgment == "important" and explicit_profile == "deep"
                  else "explicit-within-floor")
    return {
        "schema_version": 1,
        "source": source,
        "resolver_version": RESOLVER_VERSION,
        "demand_digest": _digest(normalized),
        "resolved_profile": resolved,
        "judgment_floor": {"predetermined": "none", "important": "balanced-deep",
                           "difficult-uncertain": "deep"}[judgment],
        "reason": reason,

    }


def validate_profile_selection(selection, demand=None, *, profile=None,
                               existing_versioned_stage=False, code_one_shot_default=False):
    """Recompute every semantic field, rather than trusting a supplied digest."""
    fields = {"schema_version", "source", "resolver_version", "demand_digest",
              "resolved_profile", "judgment_floor", "reason"}
    if (not isinstance(selection, Mapping) or set(selection) != fields
            or type(selection.get("schema_version")) is not int
            or selection["schema_version"] != 1):
        raise ModelProfileError("unsupported or invalid profile selection contract",
                                "profile-selection-version-unsupported")
    resolved = selection.get("resolved_profile")
    if profile is not None and resolved != profile:
        raise ModelProfileError("sealed profile differs from selection", "profile-selection-mismatch")
    version = selection["resolver_version"]
    if version == CODE_ONE_SHOT_DEFAULT_RESOLVER and code_one_shot_default:
        expected = resolve_profile_demand(demand, code_one_shot_default=True)
    elif version == RESOLVER_VERSION:
        source = selection.get("source")
        if source not in {"matrix", "explicit", "legacy"}:
            raise ModelProfileError("invalid profile selection source", "profile-selection-invalid")
        expected = resolve_profile_demand(
            demand, explicit_profile=resolved if source in {"explicit", "legacy"} else None,
            legacy=source == "legacy", existing_versioned_stage=existing_versioned_stage,
        )
    else:
        raise ModelProfileError("unsupported or invalid profile selection contract",
                                "profile-selection-version-unsupported")
    if dict(selection) != expected:
        raise ModelProfileError("sealed profile selection differs from resolver",
                                "profile-selection-mismatch")


def load_config(path: str | Path) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise ModelProfileError(f"model profile config unreadable: {exc}") from exc
    for lineno, raw in enumerate(lines, 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            if line.startswith("CFG_"):
                raise ModelProfileError(
                    f"model profile config line {lineno} is a malformed CFG_ declaration"
                )
            continue
        key, value = line.split("=", 1)
        value = value.split("#", 1)[0].strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        key = key.strip()
        if not key.startswith("CFG_"):
            continue
        if not SAFE_KEY.fullmatch(key):
            raise ModelProfileError(
                f"model profile config line {lineno} has an invalid CFG_ key: {key!r}"
            )
        if not value or not SAFE_VALUE.fullmatch(value):
            raise ModelProfileError(
                f"model profile config line {lineno} has an invalid value for {key}"
            )
        values[key] = value
    return values


def resolve_profile_values(
    adapter: str, config: Mapping[str, str], profile: str
) -> dict[str, str]:
    if profile not in KNOWN_PROFILES:
        raise ModelProfileError(f"unknown model profile: {profile!r}")
    if adapter not in {"claude", "codex", "opencode"}:
        raise ModelProfileError(f"unknown adapter: {adapter!r}")
    profile_key = "CFG_MODEL_PROFILE_" + profile.upper().replace("-", "_")
    spec = config.get(profile_key)
    if adapter == "opencode" and profile in OPENCODE_CLEARABLE_PROFILES and spec == PROFILE_OFF:
        raise ProfileNotSet(adapter, profile)
    if adapter == "opencode" and profile == TOP_PROFILE and profile_key not in config:
        # OpenCode ships top collapsed onto balanced-deep.
        # Older whole-file user copies retain that behavior without being rewritten
        # or borrowing a concrete model from the shipped config over their tiers.
        try:
            resolved = resolve_profile_values(adapter, config, "balanced-deep")
        except ProfileNotSet as exc:
            raise ProfileNotSet(adapter, profile) from exc
        return {**resolved, "profile": TOP_PROFILE,
                "granularity": "collapsed-top-to-balanced-deep"}
    if profile == TOP_PROFILE and not spec:
        # Opt-in only: the selected runtime file (the user's whole-file copy or
        # the shipped default) must say what `top` is; nothing is derived.
        raise ModelProfileError(
            "the selected runtime model config does not declare CFG_MODEL_PROFILE_TOP; "
            "the top exception profile is opt-in", "profile-top-undeclared")
    if not spec or spec.count(":") != 1:
        raise ModelProfileError(f"{profile_key} must declare tier:effort-or-variant")
    tier, budget = spec.split(":", 1)
    tier_key = tier.upper().replace("-", "_")
    model = tier[len("model/"):] if tier.startswith("model/") else config.get(f"CFG_TIER_{tier_key}_MODEL")
    budget_suffix = "VARIANT" if adapter == "opencode" else "EFFORT"
    declared_default = budget if tier.startswith("model/") else config.get(f"CFG_TIER_{tier_key}_{budget_suffix}")
    granularity_key = "CFG_MODEL_PROFILE_GRANULARITY_" + profile.upper().replace("-", "_")
    granularity = config.get(granularity_key) or config.get(
        "CFG_MODEL_PROFILE_GRANULARITY", "unknown"
    )
    if not model or not declared_default:
        if profile == TOP_PROFILE:
            raise ModelProfileError(
                f"{profile_key} names tier {tier!r} but CFG_TIER_{tier_key}_MODEL/"
                f"{budget_suffix} is not declared; the top exception profile is opt-in",
                "profile-top-undeclared")
        raise ModelProfileError(f"profile tier {tier!r} lacks model/{budget_suffix.lower()}")
    if not budget:
        raise ModelProfileError(f"profile {profile!r} has an empty execution budget")
    try:
        from model_config import resolve_context_window
    except ImportError:  # package import in focused unit tests
        from utilities.model_config import resolve_context_window
    try:
        context_window, context_window_source = resolve_context_window(config)
    except ValueError as exc:
        raise ModelProfileError(f"invalid common context window: {exc}") from exc
    return {
        "profile": profile,
        "tier": tier,
        "model": model,
        "budget": budget,
        "budget_kind": budget_suffix.lower(),
        "granularity": granularity,
        "context_window": context_window,
        "context_window_source": context_window_source,
    }


def resolve_declared_top(adapter: str, config: Mapping[str, str]) -> dict[str, str]:
    """Resolve a named `:top` model from the selected config without tier collapse."""
    if not config.get("CFG_MODEL_PROFILE_TOP"):
        raise ModelProfileError(
            "the selected runtime model config does not declare CFG_MODEL_PROFILE_TOP; "
            "the top exception profile is opt-in", "profile-top-undeclared")
    return resolve_profile_values(adapter, config, TOP_PROFILE)


def pair_model_rotation(
    adapter: str, config: Mapping[str, str], own_profile: str, sibling_model: str,
    *, avoid_models=(), one_step=False,
) -> dict[str, str] | None:
    """Return the next declared profile whose model differs from a pair sibling.

    This is a pure policy helper: callers supply the already selected complete
    config mapping and own the evidence and capacity checks around the result.
    Profile order is a deterministic selection order, not a quality ranking.
    ``avoid_models`` names further models the result must not be (a review's
    producer models, ``review_producer_models``), compared by ``model_identity``.
    ``one_step`` (a review's turn) goes at most one model down: the first lower profile whose model
    differs from the sealed one is the only candidate, so a `deep` review on Claude can turn from
    opus to sonnet but never on to haiku.
    """
    avoid = [str(model) for model in avoid_models or () if model]
    if own_profile not in KNOWN_PROFILES:
        raise ModelProfileError(f"unknown model profile: {own_profile!r}")
    if not isinstance(sibling_model, str) or not sibling_model:
        return None
    order = (TOP_PROFILE, "deep", "balanced-deep", "balanced", "light")
    try:
        start = order.index(own_profile) + 1
    except ValueError:
        return None
    try:
        sealed = resolve_profile_values(adapter, config, own_profile)
    except ModelProfileError:
        raise
    for candidate in order[start:]:
        try:
            resolved = resolve_profile_values(adapter, config, candidate)
        except ModelProfileError:
            continue
        # Never put a main-session-only model under a different profile name.
        try:
            from model_config import main_session_only_models
        except ImportError:
            from utilities.model_config import main_session_only_models
        if resolved["model"] == sealed["model"]:
            continue  # the same model under another profile name is no step at all
        if (resolved["model"] == sibling_model or same_model(resolved["model"], avoid)
                or resolved["model"] in main_session_only_models(config)):
            if one_step:
                return None  # the one model a step down is taken: no further descent
            continue
        return resolved
    return None


def model_identity(model) -> str:
    """The model a name runs, whichever provider route serves it: the name without its provider
    prefix, lower-cased ("" for no name). OpenCode's catalog lists a model it serves under both of
    its providers with the same family, release and limits (only the price differs), so the two
    prefixed names and the bare name are one model."""
    text = str(model or "").strip().lower()
    return text.rsplit("/", 1)[-1] if text else ""


def same_model(model, models) -> bool:
    """Whether ``model`` is one of ``models`` by ``model_identity``."""
    key = model_identity(model)
    return bool(key) and any(model_identity(other) == key for other in models or ())


def review_rotation_plan(legs, *, config_for) -> dict[str, dict]:
    """What each leg of one launch runs -- a single review leg, or a width-two pair -- so that no
    review judges with the model its producer ran and a same-harness pair keeps two models.

    ``legs``: one or two mappings with ``id``, ``harness``, ``profile``, ``index`` and
    ``producers`` (the producer models; empty for a leg that is not a review). The batch that
    places a pair and the launcher that starts each leg compute the same plan from the same route
    and registry, so neither trusts the other's word. Returns ``{id: {"status", "own",
    "candidate"}}``:

    - ``pair``: a same-harness pair on one model turns its lower leg, as before this rule (a review
      leg's turn also avoids its producer models);
    - ``producer``: a review leg on its producer's model turns to the next model down its harness's
      profiles, if that model differs from its producers and from the other leg;

    Every turn goes one model down at most (``pair_model_rotation(one_step=True)``): when both legs
    sit on the producer's model and the one model a step down is free for one leg only, only that
    leg turns.
    - ``same-model``: on its producer's model with no other model to turn to;
    - ``same-model-selected``: on its producer's model, but sealed at the person-selected `top`,
      which keeps its tier (only a pair clash turns a `top` leg, as before);
    - ``unavailable``: a pair clash with nothing to turn to; ``distinct``: nothing to change.

    Usage limits are the caller's to check. Raises ``ModelProfileError`` for an unresolvable leg."""
    legs = sorted(legs, key=lambda item: int(item.get("index", 0)))  # the same order for every reader
    own = {leg["id"]: resolve_profile_values(leg["harness"], config_for(leg["harness"]),
                                             str(leg["profile"]))["model"] for leg in legs}
    effective = dict(own)
    plan = {leg["id"]: {"status": "distinct", "own": own[leg["id"]], "candidate": None} for leg in legs}
    if len(legs) == 2 and legs[0]["harness"] == legs[1]["harness"] and own[legs[0]["id"]] == own[legs[1]["id"]]:
        order = {name: index for index, name in enumerate((TOP_PROFILE, "deep", "balanced-deep", "balanced", "light"))}
        leg = max(legs, key=lambda item: (order.get(str(item["profile"]), -1), int(item.get("index", 0))))
        other = legs[1] if leg is legs[0] else legs[0]
        candidate = pair_model_rotation(leg["harness"], config_for(leg["harness"]), str(leg["profile"]),
                                        own[other["id"]], avoid_models=leg.get("producers") or (),
                                        one_step=True)
        plan[leg["id"]] = {"status": "pair" if candidate else "unavailable", "own": own[leg["id"]],
                           "candidate": candidate}
        if candidate:
            effective[leg["id"]] = candidate["model"]
    for leg in legs:
        producers = leg.get("producers") or ()
        if plan[leg["id"]]["status"] != "distinct" or not same_model(own[leg["id"]], producers):
            continue
        if leg["profile"] == TOP_PROFILE:
            plan[leg["id"]]["status"] = "same-model-selected"
            continue
        others = [effective[item["id"]] for item in legs if item is not leg]
        candidate = pair_model_rotation(leg["harness"], config_for(leg["harness"]), str(leg["profile"]),
                                        own[leg["id"]], avoid_models=[*producers, *others], one_step=True)
        plan[leg["id"]] = {"status": "producer" if candidate else "same-model", "own": own[leg["id"]],
                           "candidate": candidate}
        if candidate:
            effective[leg["id"]] = candidate["model"]
    return plan


def review_same_model_record(pair, model) -> dict | None:
    """The receipt's say on a review leg's independence, decided from what will actually run.

    ``pair`` is the launcher's context (``producer_models``, ``status``, ``searched``,
    ``selected``, ``sealed_profile``); ``model`` is the model the launch resolved. When that model is
    one of the producer models, whichever path led there, the record is ``same-model-selected``
    (the person chose that tier or model), ``same-model`` (the launcher looked and no other model
    was usable) or ``same-model-unchecked`` (it ran so without that search, e.g. a capacity retry or
    an unverifiable pair). When it differs, no same-model record stands. None for anything else."""
    if not isinstance(pair, Mapping):
        return None
    producers = [str(item) for item in pair.get("producer_models") or () if item]
    if not producers or not model:
        return None
    source = f"{pair.get('sealed_profile') or '-'}/{'|'.join(producers)}"
    if same_model(model, producers):
        status = ("same-model-selected" if pair.get("selected")
                  else "same-model" if pair.get("searched") else "same-model-unchecked")
        return {"model_diversity": status, "model_diversity_from": source}
    if str(pair.get("status") or "").startswith("same-model"):
        return {"model_diversity": "distinct", "model_diversity_from": source}
    return None


def review_producer_nodes(route, node) -> list[str]:
    """The route nodes whose work this review leg judges: its producing predecessors, or, for the
    middle cell (`solo` at `standard` and up), the `one-shot` owner that waits on it and made the
    work itself. Empty for anything else (a review started on its own: `_unit_review_maker`)."""
    if not isinstance(route, dict) or not isinstance(node, dict) or node.get("kind") != "review-worker":
        return []
    nodes = {str(item.get("id")): item for item in route.get("nodes") or ()
             if isinstance(item, dict) and item.get("id")}
    producers = [str(item) for item in node.get("depends_on") or ()
                 if str(item) in nodes and nodes[str(item)].get("kind") != "review-worker"]
    if producers:
        return producers
    return [node_id for node_id, item in nodes.items()
            if item.get("worker_type") == "owner" and node.get("id") in (item.get("depends_on") or ())]


def _unit_review_maker(route, jobs) -> list[str]:
    """The model of the owner that last worked where a review started on its own looks: its worktree or,
    from the repository's own folder, the one worktree with an owner whose path its sealed task holds."""
    from dispatch_contract import parse_registry_metadata, terminal_attempt_never_started
    from dispatch_registry_cache import registry_file_lines
    cwd, text = str(route.get("cwd") or ""), str((route.get("work_request") or {}).get("text") or "")
    worktree = lambda path: Path(path, ".git").is_file()  # the repository's own folder holds a directory
    own, models = worktree(cwd), {}
    for line in registry_file_lines(jobs):
        fields = line.split("\t")
        if len(fields) != 6 or (fields[3] != cwd if own else fields[3] == cwd or fields[3] not in text):
            continue
        meta = parse_registry_metadata(fields[5])
        if (meta.get("worker_type") == "owner" and meta.get("model")
                and not terminal_attempt_never_started(fields[1], meta)):
            models[fields[3]] = meta["model"]
    # A path in the text ends there or goes on inside that folder; `<path>-2` is another folder.
    found = [model for path, model in models.items() if own or (worktree(path) and re.search(
        r"(?<![\w.~-])" + re.escape(path) + r"(?![\w-]|\.\w)", text, re.ASCII))]
    return found if len(found) == 1 else []


def review_producer_models(route, node, jobs) -> list[str]:
    """The model each producer of this review leg last ran (its latest registry row with a `model`),
    in producer order without repeats; empty when nothing is known. Never raises: an unreadable
    registry only leaves the comparison out."""
    producers = review_producer_nodes(route, node)
    if not jobs:
        return []
    try:
        if not producers:
            return _unit_review_maker(route, jobs) if _started_alone(route, node) else []
        import worker_bootstrap as WB
        rows = WB._lineage_rows(route, jobs)
    except Exception:  # noqa: BLE001 -- an observation never stops the launch
        return []
    models: list[str] = []
    for producer in producers:
        seen = [meta.get("model") for _status, meta in rows.get(producer, ()) if meta.get("model")]
        if seen and seen[-1] not in models:
            models.append(str(seen[-1]))
    return models


def review_model_choice(order, sealed_profile, producer_models, *, config_for, movable=None,
                        rotation_limited=None) -> dict | None:
    """Keep the usage-first harness order for a review leg and change only the model when it would
    judge with the producer's own model (CONVENTIONS §1.1, independent review).

    ``order`` is the harness order usage, the gate, the band and any pin already decided, head
    first. The head keeps its place when its model at ``sealed_profile`` differs from every
    producer model (``distinct``); otherwise the same harness runs the next declared profile whose
    model differs (``pair_model_rotation``, ``rotated``); without one, the next harness ``movable``
    admits that has such a model (``moved``, or ``rotated`` there); without any, the head runs the
    same model and the caller records it (``same-model``) -- never a refusal. ``config_for(harness)``
    returns that harness's config; ``rotation_limited(harness, candidate)`` says a rotated model is
    out of usage. None when there is nothing to compare (no producer model, a person-selected `top`)."""
    avoid = [str(model) for model in producer_models or () if model]
    if not avoid or not order or not sealed_profile or sealed_profile == TOP_PROFILE:
        return None
    head_model = None
    for index, harness in enumerate(order):
        if index and movable is not None and not movable(harness):
            continue
        try:
            config = config_for(harness)
            own = resolve_profile_values(harness, config, str(sealed_profile))["model"]
        except (ModelProfileError, ValueError, OSError):
            if not index:
                return None  # the head's model is unknown: nothing to compare, the order stands
            continue
        if not index:
            head_model = own
        base = {"harness": harness, "sealed_profile": str(sealed_profile), "producer_models": avoid}
        if not same_model(own, avoid):
            return {**base, "status": "distinct" if not index else "moved", "profile": None, "model": own}
        try:
            rotated = pair_model_rotation(harness, config, str(sealed_profile), own, avoid_models=avoid,
                                          one_step=True)
        except (ModelProfileError, ValueError):
            rotated = None
        if rotated and not (rotation_limited and rotation_limited(harness, rotated)):
            return {**base, "status": "rotated", "profile": rotated["profile"], "model": rotated["model"]}
    return {"harness": order[0], "sealed_profile": str(sealed_profile), "producer_models": avoid,
            "status": "same-model", "profile": None, "model": head_model}


# A producing stage that keeps failing the same way moves one profile up per repeat, in the same
# order `pair_model_rotation` walks down, and past `deep` the owner takes the stage over.
ESCALATION_ORDER = ("light", "balanced", "balanced-deep", "deep")


def repeat_escalation(route, node_id, jobs) -> dict | None:
    """What the next start of a producing stage changes after the same failure settled twice.

    Re-derived from the registry by every reader (launcher, route guard, selection receipt), so a
    caller's claim is never the evidence. ``{"kind": "profile", "from", "to"}`` runs it one profile
    up per repeat; ``{"kind": "place"}`` puts an environment or host-limit repeat on a harness without
    an OS sandbox first; ``{"kind": "owner-inline"}`` hands the stage to the owner through the
    existing inline hop for a scope or input repeat, and when no profile or place is left. Every result also carries ``streak``,
    ``class`` and ``attempts``. None for a first failure, a judging stage or an unknown profile:
    nothing changes and nothing is refused."""
    import review_round_cap as ROUND
    import worker_bootstrap as WB
    node = next((n for n in (route or {}).get("nodes") or ()
                 if isinstance(n, dict) and n.get("id") == node_id), None)
    # A parallel or replica leg keeps the profile its batch reservation sealed; a frame leg keeps
    # its own frame rule.
    if (node is None or WB.judges_leg(node) or ROUND.is_round_capped_node(node) or not jobs
            or node.get("parallel_group") or node.get("replica_group")
            or node.get("worker_type") == "frame" or str(node.get("unit") or "").startswith("plan/frame")):
        return None
    repeat = WB.repeat_failure(route, node_id, jobs)
    if not repeat or repeat["streak"] < 2:
        return None
    sealed = node.get("model_profile")
    # `launch_profile` is what a worker launch of this stage runs at; it differs from the seal
    # only by climbing the ladder, so a surface that cannot hand the stage to the owner (a
    # sub-session, a pinned chain) still runs at the top of the ladder.
    facts = {"from": sealed, "launch_profile": sealed,
             **{key: repeat[key] for key in ("streak", "class", "attempts")}}
    if repeat["class"] in WB.PLACE_CLASSES:
        return {**facts, "kind": "place" if repeat["streak"] == 2 else "owner-inline"}
    if repeat["class"] in WB.OWNER_CLASSES:
        return {**facts, "kind": "owner-inline"}
    if sealed not in ESCALATION_ORDER:
        return None
    index = ESCALATION_ORDER.index(sealed) + repeat["streak"] - 1
    if index < len(ESCALATION_ORDER):
        return {**facts, "kind": "profile", "to": ESCALATION_ORDER[index],
                "launch_profile": ESCALATION_ORDER[index]}
    return {**facts, "kind": "owner-inline", "launch_profile": ESCALATION_ORDER[-1]}


def escalated_profile_verified(route, node_id, jobs, *, sealed, profile) -> bool:
    """Whether ``profile`` is the one a verified repeat escalation runs this node at instead of ``sealed``."""
    try:
        escalation = repeat_escalation(route, node_id, jobs)
    except Exception:  # an unreadable record grants no escalation; the sealed profile stays the check
        return False
    return bool(escalation and escalation["from"] == sealed and sealed != profile
                and escalation["launch_profile"] == profile)


def resolve_profile(adapter: str, config_path: str | Path, profile: str) -> dict[str, str]:
    return resolve_profile_values(adapter, load_config(config_path), profile)


def declares_runtime_profile(adapter: str, profile: str) -> bool:
    """Whether the harness's selected runtime model config declares `profile`.

    The one answer the automatic `top` frame-leg assignment (dispatch-owner) and
    the replacement pre-check (dispatch_replacement) both ask; a config that
    cannot be read is not a place such a leg could run."""
    try:
        resolve_runtime_profile(adapter, profile)
    except ModelProfileError:
        return False
    return True


@functools.lru_cache(maxsize=1)
def _dispatch_defaults():
    spec = importlib.util.spec_from_file_location("model_profile_dispatch_defaults", Path(__file__).with_name("dispatch-defaults.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _connected_alone(adapter: str) -> bool:
    """Whether the dispatch policy leaves no harness but `adapter` connected; one that cannot be read does not say so."""
    try:
        return tuple(_dispatch_defaults().current_enabled_harnesses()) == (adapter,)
    except Exception:  # noqa: BLE001 - unread, the off tier stays off
        return False


def resolve_runtime_profile(
    adapter: str,
    profile: str,
    *,
    runtime: str | Path | None = None,
    environ: dict[str, str] | None = None,
    source_root: str | Path | None = None,
) -> tuple[dict[str, str], object]:
    """Resolve a profile from the complete user file or complete shipped fallback.

    An `off` tier sends its work to another harness. Where none is connected it has nowhere to go, so it runs on the
    balanced-deep tier and says so (`collapsed-<profile>-to-balanced-deep`)."""
    try:
        from model_config import ModelConfigError, resolve_config
    except ImportError:  # package import in focused unit tests
        from utilities.model_config import ModelConfigError, resolve_config

    try:
        values, receipt = resolve_config(
            adapter, runtime=runtime, environ=environ, source_root=source_root
        )
    except ModelConfigError as exc:
        raise ModelProfileError(f"runtime model config unavailable: {exc}") from exc
    try:
        return resolve_profile_values(adapter, values, profile), receipt
    except ProfileNotSet:
        if profile not in (TOP_PROFILE, "deep") or not _connected_alone(adapter):
            raise
        try:
            lowered = resolve_profile_values(adapter, values, "balanced-deep")
        except ProfileNotSet as exc:
            raise ProfileNotSet(adapter, profile) from exc
        return {**lowered, "profile": profile, "granularity": f"collapsed-{profile}-to-balanced-deep"}, receipt


def validate_registered_profile(
    profile: str | None,
    *,
    registered_worker: bool,
    dispatch_depth: int,
    worker_type: str | None,
) -> None:
    if profile is None:
        return
    if profile not in KNOWN_PROFILES:
        raise ModelProfileError(f"unknown model profile: {profile!r}")
    if profile == TOP_PROFILE and not (
        registered_worker and (
            (dispatch_depth == 1 and worker_type in TOP_WORKER_TYPES)
            # A depth-2 stage or review worker: `require_top_route` then checks the route sealed it
            # for this node, by the person's name, at strong or higher.
            or (dispatch_depth == 2 and worker_type in TOP_STAGE_WORKER_TYPES))
    ):
        raise ModelProfileError(
            "the top exception profile is limited to a registered dispatch-depth-1 "
            "owner, or a route-sealed stage or review worker at strong and above", "profile-top-depth-forbidden")
    if (
        profile == "mini"
        and registered_worker
        and dispatch_depth in {1, 2}
        and worker_type in SUBSTANTIVE_WORKER_TYPES
    ):
        raise ModelProfileError(
            "mini is reserved for lifecycle or explicitly micro-semantic helpers"
        )


def require_top_route(route_file, *, profile: str, node: str | None = None,
                      worker_type: str | None = None) -> None:
    """The exception profile is a route's decision: a wrapper resolving `top`
    must hold the route that sealed it. Refuses typed when there is no route or
    the route sealed something else (top review B1: without this,
    `--model-profile top` on a route-less depth-1 owner resolved the top model
    with no demand recorded anywhere).

    Which seal is checked depends on WHO is launching, and that is the whole
    point of the `node` parameter:

    - `node is None` -- the caller is the route's owner, so the owner's seal
      (`owner_model_profile`) is the one that authorizes it. Exactly today's
      behavior, unchanged.
    - `node` given -- the caller is a specific node of the route, so THAT
      node's own `model_profile` is checked instead. A frame anchor leg reaches
      `top` while its owner sits at `deep` (see `frame_profile_for_owner`), so
      checking the owner's seal for it would refuse a correctly compiled route.

    Deliberately ONE function rather than two: the two cases differ only in
    which field holds the seal, and a second function is how the two drift
    until one of them forgets to check something."""

    if profile != TOP_PROFILE:
        return
    if not route_file:
        raise ModelProfileError(
            "the top exception profile requires the route that sealed it", "profile-top-route-required")
    try:
        route = json.loads(Path(route_file).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ModelProfileError(f"top route unreadable: {exc}", "profile-top-route-required") from exc
    if not isinstance(route, dict):
        raise ModelProfileError(
            "the route did not seal the top exception profile for its owner", "profile-top-route-mismatch")
    if worker_type in TOP_STAGE_WORKER_TYPES:
        # A stage or review worker holds `top` only for the node the route sealed it on, which the
        # person named in `explicit_profiles`, on a route of strong or higher intensity. A route
        # that sealed `top` for its owner, a frame leg or another node authorizes none of this.
        entry = next((n for n in route.get("nodes", [])
                      if isinstance(n, dict) and n.get("id") == node), None) if node else None
        if (entry is None or entry.get("model_profile") != TOP_PROFILE
                or not top_stage_node(entry)
                or (route.get("explicit_profiles") or {}).get(node) != TOP_PROFILE
                or not top_stage_intensity(route.get("effective_intensity"))):
            raise ModelProfileError(
                "the route did not seal the top exception profile for this stage or review node "
                "(top needs a person-named node at strong or higher)", "profile-top-route-mismatch")
        return
    if node is None:
        sealed = route.get("owner_model_profile")
    else:
        entry = next((n for n in route.get("nodes", [])
                      if isinstance(n, dict) and n.get("id") == node), None)
        if entry is None:
            # Loud and distinct: a launch naming a node the route does not
            # declare is a wiring bug, not a policy refusal, and reporting it
            # as a profile mismatch would send the reader to the wrong file.
            raise ModelProfileError(
                f"the route declares no node {node!r} to seal a profile for",
                "profile-top-route-node-unknown")
        sealed = entry.get("model_profile")
    if sealed != TOP_PROFILE:
        raise ModelProfileError(
            "the route did not seal the top exception profile for its owner", "profile-top-route-mismatch")


# Route-sealed selection pins (`capability-route.py compose --pin`).  The route
# carries one pin per target; every wrapper reads it from the route file the
# launch is bound to, so a resume, a capacity replacement or a stage fallback
# lands on the same choice without any launch-time flag.
# The pin targets and the harness a pin seals are route authority judgments;
# the names stay here for importers.
from route_authority import (  # noqa: E402,F401
    PIN_TARGETS, pin_target, pinned_launch_harness, route_in_force, sealed_pin_harness, selection_pin,
)


def top_model_pin(pin: dict | None, *, source_root=None, config=None) -> bool:
    """Whether a concrete pin names the harness's configured top or a reserved model."""
    if not pin or not pin.get("model"):
        return False
    from model_config import ModelConfigError, main_session_only_models, resolve_config, restricted_model

    harness, model = pin["harness"], pin["model"]
    try:
        if config is None:
            config, _ = resolve_config(harness, source_root=source_root)
        restricted = main_session_only_models(config)
        bare_opencode_id = harness == "opencode" and "/" not in model
        if bare_opencode_id:
            restricted = tuple(name.rsplit("/", 1)[-1] for name in restricted)
        if restricted_model(model, restricted):
            return True
        top = resolve_declared_top(harness, config)["model"]
        return model.casefold() == (top.rsplit("/", 1)[-1] if bare_opencode_id else top).casefold()
    except (ModelConfigError, ModelProfileError):
        return False


def route_selection_pin(route_file, *, worker_type: str | None, adapter: str) -> dict[str, object]:
    """The sealed pin that applies to this launch.

    Returns `{"status": "none"}` (no route or no pin for this target),
    `{"status": "harness-mismatch", "pinned_harness"}` (the launch runs on a
    different tool than the pin names, for example after a fallback hop),
    `{"status": "harness-only"}` (a tool pin without a model) or
    `{"status": "applied", "model", "effort"}` where `effort` may be None (the
    profile's own budget then applies).  An unreadable route is an error, not
    "no pin": silently ignoring a pin is exactly what pinning exists to prevent.
    """

    if not route_file:
        return {"status": "none"}
    try:
        route = json.loads(Path(route_file).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ModelProfileError(
            f"selection pin route unreadable: {exc}", "selection-pin-route-unreadable") from exc
    route = route_in_force(route)  # a pin the route's parent changed later is the pin in force
    pin = selection_pin(route, worker_type=worker_type)
    if not isinstance(pin, dict):
        return {"status": "none"}
    if (route.get("capability") == "unit"
            and re.fullmatch(r"(?:frame|review)-reply-[0-9a-f]{16}", route.get("slug") or "")):
        from unit_ephemeral import is_scratch_root

        # These advisory routes copy the original author's model into a pin.
        if is_scratch_root(route.get("artifact_root")) and top_model_pin(pin):
            raise ModelProfileError("model selected by pin is interactive dispatch-depth-0 main-session only",
                                    "headless-main-session-only-model")
    if pin.get("harness") != adapter:
        if pin_target(worker_type) != "frame" and top_model_pin(pin):
            raise ModelProfileError(f"pinned model {pin['model']} requires {pin['harness']}",
                                    "model-pin-harness-unavailable")
        return {"status": "harness-mismatch", "pinned_harness": pin.get("harness")}
    model = pin.get("model")
    if not model:
        return {"status": "harness-only"}
    return {"status": "applied", "model": model, "effort": pin.get("effort") or None}


# The frame bootstrap tier ladder -- ONE function, ONE home.
# Both legs make the route's irreversible framing judgment and use `top`.
#
# Do not restate this table anywhere else -- not in `topologies.json`, not in
# `dispatch-defaults.yaml`. `capability-route.py` stamps every frame node's
# `model_profile` from this function at compile time, which is what makes any
# static value in the recipe a placeholder rather than a second home.
# A framed route narrowed by an explicit simple `quick`/`direct` request runs its single leg at
# `deep`; the default pair and all standard+ pairs use `top` for both legs.
FRAME_SINGLE_LEG_PROFILE = "deep"
FRAME_PROFILE_LADDER = {
    "top": {"anchor": "top", "others": "top"},
    "deep": {"anchor": "top", "others": "top"},
    "balanced-deep": {"anchor": "top", "others": "top"},
    "balanced": {"anchor": "top", "others": "top"},
    "light": {"anchor": "top", "others": "top"},
}
# `top` is not portable, so a frame anchor that lands on it cannot be sealed
# through the legacy "explicit portable profile, no demand" path -- the
# resolver requires a full demand for it. The demand below is a property of the
# frame SHAPE, not of any one task: a framing step is difficult-uncertain by
# construction (it exists precisely because the right direction is not yet
# known) and short-local in execution (its output is one direction brief).
# The compiler uses the owner's own demand when the caller supplied one, and
# falls back to this shape demand otherwise; the reasons say plainly that this
# is the shape speaking, so nothing here reads as task-specific evidence that
# was never gathered.
FRAME_ANCHOR_SHAPE_DEMAND = {
    "schema_version": DEMAND_SCHEMA_VERSION,
    "judgment_requirement": "difficult-uncertain",
    "execution_scope": "short-local",
    "judgment_reason": (
        "framing is the route's one irreversible judgment: every later node "
        "inherits the direction this leg picks, and no later stage is scoped "
        "to re-open it"
    ),
    "execution_reason": (
        "each perspective writes one direction brief, with no multi-step "
        "execution of its own"
    ),
    "evidence_refs": ["roles/units/plan/frame.md"],
}


# The ONE prior frame policy (v2.167.1-v2.169.0), kept only so a verifier can still accept a sealed
# route whose frame nodes were declared under it. It is never a compile default and not a release
# selector: `frame_profile_for_owner(..., prior=True)` is read by the route verifier alone. Any later
# policy generation needs its own evidence and its own entry; this is not an open-ended registry.
PRIOR_FRAME_PROFILE_LADDER = {
    "top": {"anchor": "top", "others": "deep"},
    "deep": {"anchor": "top", "others": "deep"},
    "balanced-deep": {"anchor": "deep", "others": "deep"},
    "balanced": {"anchor": "balanced-deep", "others": "balanced-deep"},
    "light": {"anchor": "balanced", "others": "balanced"},
}
# Same shape demand as `FRAME_ANCHOR_SHAPE_DEMAND`; only the execution rationale was worded differently.
PRIOR_FRAME_ANCHOR_SHAPE_DEMAND = {
    "schema_version": DEMAND_SCHEMA_VERSION,
    "judgment_requirement": "difficult-uncertain",
    "execution_scope": "short-local",
    "judgment_reason": (
        "framing is the route's one irreversible judgment: every later node "
        "inherits the direction this leg picks, and no later stage is scoped "
        "to re-open it"
    ),
    "execution_reason": (
        "one direction brief, written once, with no multi-step execution of "
        "its own"
    ),
    "evidence_refs": ["roles/units/plan/frame.md"],
}


def frame_profile_for_owner(owner_profile: str, *, prior: bool = False) -> dict:
    """Map an owner's resolved profile to its frame pair's two profiles.

    Returns `{"anchor": <profile>, "others": <profile>}`. Unknown or absent
    owner profiles fall back to the `light` rung rather than raising: this runs
    inside route compilation for every recipe, and a route that framed nothing
    is worse than a route framed conservatively. `prior` selects the one prior
    policy, for verification of an already sealed route only."""

    ladder = PRIOR_FRAME_PROFILE_LADDER if prior else FRAME_PROFILE_LADDER
    return dict(ladder.get(owner_profile or "light", ladder["light"]))


def frame_anchor_shape_demand(*, prior: bool = False) -> dict:
    """A private copy of the frame shape demand (current, or the one prior policy's)."""

    return json.loads(json.dumps(
        PRIOR_FRAME_ANCHOR_SHAPE_DEMAND if prior else FRAME_ANCHOR_SHAPE_DEMAND))


def _lower_launch_verified(args, route, node_id, selection, profile):
    """True only for the frame rule's one lower launch.

    The node stays sealed at its own profile; a launch at another one is accepted here only when the
    attempt is the exact replacement a verified `profile_transition` claim names for this route and
    node (`dispatch_replacement.read_profile_transition`). Everything else, including a claim that
    fails its proof, keeps the sealed-profile check.
    """
    sealed = selection.get("resolved_profile") if isinstance(selection, Mapping) else None
    pair = getattr(args, "pair_model_context", None)
    if (isinstance(pair, Mapping) and pair.get("status") == "rotated"
            and pair.get("sealed_profile") == sealed and pair.get("profile") == profile):
        return True
    if (node_id and sealed is not None and sealed != profile and getattr(args, "jobs", None)
            and escalated_profile_verified(route, node_id, args.jobs, sealed=sealed, profile=profile)):
        args.profile_escalated_from = sealed
        return True
    if (not node_id or sealed is None or sealed == profile
            or not getattr(args, "automatic_retry_of", None) or not getattr(args, "attempt_id", None)
            or not getattr(args, "jobs", None)):
        return False
    import dispatch_contract as DC
    import dispatch_replacement as R
    try:
        transition = R.read_profile_transition(
            args.jobs, route=route, node=node_id, attempt_id=args.attempt_id)
    except (DC.DispatchContractError, OSError) as exc:
        raise ModelProfileError("profile transition unproven", "profile-selection-mismatch") from exc
    return bool(transition and transition["from"] == sealed and transition["to"] == profile)


def selection_receipt(args):
    """Bounded diagnostic projection of the route already checked by the wrapper."""
    binding = getattr(args, "owner_route_binding", None)
    path = getattr(args, "route_file", None) or getattr(binding, "route_file", None)
    if not path:
        return {}
    route = json.loads(Path(path).read_text(encoding="utf-8"))
    node_id = getattr(args, "route_node", None)
    if node_id:
        node = next((n for n in route.get("nodes", []) if n.get("id") == node_id), None)
        if node is None:
            raise ModelProfileError("profile route node missing", "profile-selection-mismatch")
        selection, demand = node.get("profile_selection"), node.get("profile_demand")
    else:
        selection, demand = route.get("owner_profile_selection"), route.get("owner_profile_demand")
    version = route.get("profile_selection_contract_version")
    pair = getattr(args, "pair_model_context", None)
    record = review_same_model_record(pair, (getattr(args, "resolved_model_settings", None) or {}).get("model"))
    hint_note = ({"model_hint": "differs"}
                 if isinstance(pair, Mapping) and pair.get("hint_differs") is True else {})
    if version is None:
        return {"profile_selection_source": "legacy", "profile_resolver_version": "-",
                "profile_demand_digest": "-", "profile_judgment_floor": "unknown",
                **(record or {}), **hint_note}
    if type(version) is not int or version not in (1, *SHARED_ONE_SHOT_CONTRACTS):
        raise ModelProfileError("unsupported profile selection contract", "profile-selection-version-unsupported")
    profile = args.resolved_model_settings["profile"]
    if _lower_launch_verified(args, route, node_id, selection, profile):
        profile = selection["resolved_profile"]  # the sealed selection is still checked as sealed
    validate_profile_selection(
        selection, demand, profile=profile, existing_versioned_stage=True,
        code_one_shot_default=version in SHARED_ONE_SHOT_CONTRACTS and node_id in (None, "one-shot"),
    )
    receipt = {"profile_selection_source": selection["source"],
               "profile_resolver_version": selection["resolver_version"],
               "profile_demand_digest": selection["demand_digest"] or "-",
               "profile_selection_digest": _digest(selection),
               "profile_judgment_floor": selection["judgment_floor"]}
    if getattr(args, "profile_escalated_from", None):
        receipt["profile_escalated_from"] = args.profile_escalated_from
    if isinstance(pair, Mapping) and pair.get("status") not in {None, "none"}:
        receipt["model_diversity"] = str(pair.get("status"))
        receipt["model_diversity_from"] = (
            f"{pair.get('sealed_profile', '-')}/{pair.get('sibling_model', '-')}")
        if pair.get("status") == "rotated":
            receipt["model_source"] = "profile+diversity"
    # A review leg's same-model record is set here, from the model that will run (one place).
    receipt.update(record or {})
    receipt.update(hint_note)
    return receipt
