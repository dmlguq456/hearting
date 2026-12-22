#!/usr/bin/env python3
"""Strict standard-library loader/validator/query CLI for dispatch defaults.

Parses a deliberately narrow YAML subset (scalars, inline lists, nested
mappings, comments) — no PyYAML/yq dependency. Validates against the
canonical topology node ids in capabilities/topologies.json and exposes
affinity/owner/allocation/quality-band queries.  Schemas v1/v2 remain readable;
schema v3 adds user-local enabled harnesses and per-profile quality bands;
schema v4 adds confirmation/steward policy and optional `worker_account` auth-source paths.
Every schema also accepts the `user_rules` switch for carrying Claude user rules
into OpenCode; its problems are warnings, never errors.
"""
import copy
import json
import math
import os
import sys

LEGACY_NORMAL_HARNESSES = {"claude", "codex"}
DISPATCHABLE_HARNESSES = {"claude", "codex", "opencode"}


def _member(value, choices):
    """Set membership for a hand-written cell; an unhashable value is not a member.

    `{}` and `[]` parse as a mapping/list where a scalar belongs. Reading them
    as "not this version/affinity" reaches the same invalid-value path as any
    other wrong value, instead of raising TypeError from the set lookup. Every
    hashable value keeps exactly its previous result.
    """
    try:
        return value in choices
    except TypeError:
        return False


KNOWN_HARNESSES = DISPATCHABLE_HARNESSES
AFFINITY_VALUES = {"claude", "codex", "opencode", "diverse"}
MODEL_PROFILES = ("deep", "balanced-deep", "balanced", "light", "mini")
# The `top` exception profile never has its own policy section: a route that
# seals it borrows the quality-peer bands of `deep` (claude/codex only). A
# `profiles.top` mapping in the user file stays an unknown-profile error.
EXCEPTION_PROFILE_POLICY = {"top": "deep"}
QUALITY_BANDS = ("primary", "relief", "last_resort")
HARNESS_ORDER = ("claude", "codex", "opencode")
ALLOCATION_STRATEGIES = {"least-recent-attempts", "capacity-aware", "balanced"}
DEFAULT_USAGE_GATE_USED_PERCENT = 90
TOP_LEVEL_KEYS = {
    "schema_version", "depth1_owner", "opencode", "allocation", "capabilities",
    "harnesses", "profiles", "headless", "confirmation", "steward", "runtime",
    "worker_account", "user_rules",
}
# Whether activation carries the user's unscoped Claude user rules
# ($CLAUDE_CONFIG_DIR/rules) into OpenCode's global AGENTS.md. One value table
# serves the reader and the validator (user_rules_opencode): absent or an on
# value carries, an off value stops, anything else stops with a warning. No
# value of this switch is a validation error, so it cannot stop routing or
# worker-home creation; a syntax error on its line breaks the file like on any
# other line, and the line scan still honors an off value then.
USER_RULES_KEYS = {"opencode"}
USER_RULES_ON = ("carry", "on", "true", "yes")
USER_RULES_OFF = ("off", "false", "no")
USER_RULES_DOTTED = "user_rules.opencode"
DEFAULT_USER_RULES_OPENCODE = "carry"
# PRD §13.53.2: the operator kill switch for the SD-120/121 terminal fast
# path. `auto` lets the sealed runtime-capability census decide (the default,
# and the only value that can ever open the gate); `off` keeps every route on
# the legacy owner-driven close/finalize path regardless of what the runtime
# publishes. This is deliberately *not* an on/true value: nothing an operator
# writes here can force activation on a runtime that lacks the contract.
# This module *validates* the key but deliberately does not read it: the one
# reader is `dispatch_runtime_support.query_support_mode`. A second reader here
# under the idiomatic `query_*` name is how a later caller silently gets the
# opposite failure direction -- that reader fails closed on an unrecognised
# value, and a `query_*` twin that fell back to `auto` would fail open.
RUNTIME_KEYS = {"terminal_commit"}
TERMINAL_COMMIT_SUPPORT_MODES = ("auto", "off")
DEFAULT_TERMINAL_COMMIT_SUPPORT = "auto"
# core/OPERATIONS.md §5.10 "Registered headless permission posture": the
# Claude wrapper pins the starting permission mode of every registered
# `claude -p` turn. `bypass` appends `--permission-mode bypassPermissions`;
# `allowlist` keeps the runtime's starting mode and pre-approves only the
# harness utilities. The shipped default is `bypass`; omitting the section
# selects it.
HEADLESS_KEYS = {"claude_permission_mode", "no_progress_minutes"}
HEADLESS_PERMISSION_MODES = ("bypass", "allowlist")
DEFAULT_HEADLESS_PERMISSION_MODE = "bypass"
DEFAULT_NO_PROGRESS_MINUTES = 30.0
MAX_NO_PROGRESS_MINUTES = 1440.0
CONFIRMATION_MODES = ("hybrid", "both", "post-frame-only")
DEFAULT_CONFIRMATION_MODE = "hybrid"
# SD-136: how a `direct`/`solo`(quick) route is confirmed before material work.
# `notice` replaces the blocking five-field card with one `[경로]` line (the
# route is atomic or one bounded owner and reversible); `card` keeps the
# blocking §0.4 card. Destructive or external-facing work keeps the card under
# either value -- the route seals the value, WORKFLOW §0.4 owns the rule.
SMALL_WORK_CONFIRMATION_MODES = ("notice", "card")
DEFAULT_SMALL_WORK_CONFIRMATION = "notice"
STEWARD_CHILD_PERMISSION_MODES = ("bypass", "inherit")
DEFAULT_STEWARD_CHILD_PERMISSION_MODE = "bypass"
STEWARD_KEYS = {"child_permission_mode", "check_interval_seconds", "max_supervisors_per_repo"}
DEFAULT_STEWARD_CHECK_INTERVAL_SECONDS = 7200
STEWARD_CHECK_INTERVAL_RANGE = (600, 86400)  # inclusive seconds
DEFAULT_STEWARD_MAX_SUPERVISORS_PER_REPO = 2
STEWARD_MAX_SUPERVISORS_RANGE = (1, 8)  # inclusive


class DefaultsConfigError(Exception):
    pass


sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from dispatch_allocation import inert_allocation_keys  # noqa: E402


def _int_in_range(value, bounds):
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and bounds[0] <= value <= bounds[1]
    )


def _valid_weight(value):
    return not isinstance(value, bool) and isinstance(value, (int, float)) and 0.0 < value <= 1.0


def _one_of(value, options):
    """`value in options` for one parsed cell. A mapping (`key: {}`) or a list
    is never one of the scalar options, and testing it against a set would
    raise TypeError before the validator names the cell."""
    return not isinstance(value, (dict, list)) and value in options


def _repo_root():
    # realpath, not abspath: the helper is projected into
    # adapters/<harness>/utilities/ as a symlink, and the shipped config and
    # topology registry live only at the real repo root.
    return os.path.dirname(os.path.dirname(os.path.realpath(__file__)))


# The launcher names the person's own files here (a JSON list, in reading order) so a
# worker can read them live. It is deliberately not DISPATCH_DEFAULTS_CONFIG: that names
# the file in use for reads and saves alike, and no save path is ever taken from this one.
USER_CONFIG_SOURCES_ENV = "HEARTING_USER_DISPATCH_DEFAULTS"


def _worker_paths(path, environment):
    """``(save, person's files)`` for the policy file this environment resolves as ``path``.

    Outside a worker a save goes to ``path``. In a dispatched worker a ``path`` that is
    one of the person's files is only read: the save goes to a private file in the worker
    home. A process that pointed its config elsewhere (its own HOME, XDG or override)
    keeps that place for both; with no file named, any ``path`` counts as the person's.
    """
    try:
        named = json.loads(environment.get(USER_CONFIG_SOURCES_ENV) or "[]")
    except ValueError:
        named = []
    worker_home = environment.get("HEARTING_WORKER_HOME")
    if not worker_home:
        return path, named or [path]
    # The layout an OpenCode worker's private XDG_CONFIG_HOME already has.
    private = os.path.join(worker_home, "runtime", "config", "hearting", "dispatch-defaults.yaml")
    guarded = {os.path.realpath(item) for item in [private, *(named or [path])]}
    if os.path.realpath(path) in guarded:
        return private, named or [path]
    return path, [path]


def save_path(path, environ=None):
    """Where a save to ``path`` lands: ``path``, or a worker's private copy of it."""
    return _worker_paths(os.fspath(path), os.environ if environ is None else environ)[0]


def default_config_path(environ=None):
    """Resolve the user config from the supplied environment when provided."""
    environment = os.environ if environ is None else environ
    override = environment.get("DISPATCH_DEFAULTS_CONFIG")
    if override:
        return override
    config_home = environment.get("XDG_CONFIG_HOME")
    if not config_home:
        home = environment.get("HOME")
        if home:
            config_home = os.path.join(home, ".config")
        elif environ is None:
            config_home = os.path.join(os.path.expanduser("~"), ".config")
    if config_home:
        save, person = _worker_paths(
            os.path.join(config_home, "hearting", "dispatch-defaults.yaml"), environment)
        # A worker reads back what it saved itself; everyone else reads the person's file.
        for path in ([save, *person] if environment.get("HEARTING_WORKER_HOME") else person):
            if os.path.isfile(path):
                return path
    return os.path.join(_repo_root(), "profiles", "dispatch-defaults.yaml")


def default_topology_path():
    return os.path.join(_repo_root(), "capabilities", "topologies.json")


def field_vocabulary(topology_path=None):
    """Field names the registry declares (`fields`); empty when unreadable."""
    try:
        with open(topology_path or default_topology_path(), encoding="utf-8") as f:
            names = json.load(f).get("fields")
    except (OSError, ValueError):
        return ()
    return tuple(n for n in names if isinstance(n, str)) if isinstance(names, list) else ()


def kind_vocabulary(topology_path=None):
    """Kind names the registry's `kind_harness_lean` declares; empty when unreadable."""
    try:
        with open(topology_path or default_topology_path(), encoding="utf-8") as f:
            kinds = (json.load(f).get("kind_harness_lean") or {}).get("kinds")
    except (OSError, ValueError, AttributeError):
        return ()
    return tuple(kinds) if isinstance(kinds, dict) else ()


SHIPPED_CONFIG_PATH = os.path.join(_repo_root(), "profiles", "dispatch-defaults.yaml")


def shipped_capability_baseline():
    """Return the shipped profiles/dispatch-defaults.yaml `capabilities` mapping.

    `{}` when the shipped file is absent. A malformed shipped file raises
    DefaultsConfigError from the parser; the caller wraps it as a named,
    fail-loud "corrupt shipped baseline" condition rather than silently
    reproducing the defect this repairs.
    """
    if not os.path.isfile(SHIPPED_CONFIG_PATH):
        return {}
    with open(SHIPPED_CONFIG_PATH, encoding="utf-8") as f:
        text = f.read()
    shipped = parse_yaml_subset(text)
    caps = shipped.get("capabilities")
    return caps if isinstance(caps, dict) else {}


def merge_capability_baseline(config, capmap, baseline=None):
    """Merge shipped capability affinity cells beneath the user's config.

    A user cell always wins; an absent user cell inherits the baseline value.
    A baseline cell is dropped, never an error, when its capability or stage is
    unknown to `capmap`, its value is outside AFFINITY_VALUES, or its value
    names a concrete harness the user has disabled. Iterates sorted keys so
    the merged object is deterministic — `canonical()` in capability-route.py
    sorts keys too, so `_seal_dispatch_defaults`'s digest over this merged
    object is deterministic for free.
    """
    baseline = shipped_capability_baseline() if baseline is None else baseline
    enabled = set(query_owners(config))
    merged_caps = {
        cap: dict(stagemap) if isinstance(stagemap, dict) else {}
        for cap, stagemap in (config.get("capabilities") or {}).items()
    }
    for cap_name in sorted(baseline):
        if cap_name not in capmap:
            continue
        stagemap = baseline.get(cap_name)
        if not isinstance(stagemap, dict):
            continue
        for stage_name in sorted(stagemap):
            if stage_name not in capmap[cap_name]:
                continue
            value = stagemap[stage_name]
            if not _member(value, AFFINITY_VALUES):
                continue
            if value != "diverse" and value not in enabled:
                continue
            merged_caps.setdefault(cap_name, {})
            merged_caps[cap_name].setdefault(stage_name, value)
    merged = dict(config)
    merged["capabilities"] = merged_caps
    return merged


def _strip_comment(line):
    in_quote = None
    out = []
    for ch in line:
        if in_quote:
            out.append(ch)
            if ch == in_quote:
                in_quote = None
            continue
        if ch in "'\"":
            in_quote = ch
            out.append(ch)
            continue
        if ch == "#":
            break
        out.append(ch)
    return "".join(out)


def _scalar(value):
    if value in ("true", "True"):
        return True
    if value in ("false", "False"):
        return False
    if value and (value[0] == value[-1] == '"' or value[0] == value[-1] == "'") and len(value) >= 2:
        return value[1:-1]
    try:
        return int(value)
    except ValueError:
        try:
            return float(value)
        except ValueError:
            return value


def parse_yaml_subset(text):
    """Parse the narrow schema: comments, blank lines, 2-space indent,
    'key: value', 'key: [a, b]', 'key: {}' (an empty mapping), and 'key:'
    mapping starts only."""
    entries = []
    for lineno, raw in enumerate(text.splitlines(), start=1):
        stripped = _strip_comment(raw).rstrip()
        if not stripped.strip():
            continue
        if "\t" in stripped[:len(stripped) - len(stripped.lstrip(" \t"))]:
            # YAML forbids tab indentation; counting it as zero spaces would
            # silently lift a nested key to the top level.
            raise DefaultsConfigError(f"line {lineno}: tab indentation is not supported: {raw!r}")
        indent = len(stripped) - len(stripped.lstrip(" "))
        if indent % 2 != 0:
            raise DefaultsConfigError(f"line {lineno}: odd indentation is not supported: {raw!r}")
        entries.append((lineno, indent, stripped.strip()))

    root = {}
    stack = [(-1, root)]
    for lineno, indent, content in entries:
        while stack and indent <= stack[-1][0]:
            stack.pop()
        if not stack:
            raise DefaultsConfigError(f"line {lineno}: indentation does not match any open mapping")
        parent = stack[-1][1]
        if parent is None:
            raise DefaultsConfigError(
                f"line {lineno}: {content!r} is indented under an empty `{{}}` mapping; "
                "write the parent as 'key:' with its entries below, or put this line at the parent's depth")
        if not isinstance(parent, dict):
            raise DefaultsConfigError(f"line {lineno}: list items are not supported in this schema")
        if ":" not in content:
            raise DefaultsConfigError(f"line {lineno}: expected 'key: value': {content!r}")
        key, _, value = content.partition(":")
        key = key.strip()
        value = value.strip()
        if not key:
            raise DefaultsConfigError(f"line {lineno}: empty key: {content!r}")
        if key in parent:
            raise DefaultsConfigError(f"line {lineno}: duplicate key {key!r}")
        if value == "":
            child = {}
            parent[key] = child
            stack.append((indent, child))
        elif value.startswith("{") and value.endswith("}") and not value[1:-1].strip():
            # `key: {}` is how a person writes "nothing here" (for example
            # clearing allocation.depth_affinity); reading it as the string
            # "{}" made the whole file invalid. Only the empty form is read:
            # inline `{a: 1}` mappings stay a scalar the validator names.
            parent[key] = {}
            # Nothing may nest under it: a deeper next line is refused above
            # instead of landing in the enclosing mapping.
            stack.append((indent, None))
        elif value.startswith("[") and value.endswith("]"):
            items = [v.strip() for v in value[1:-1].split(",") if v.strip()]
            parent[key] = [_scalar(v) for v in items]
        else:
            parent[key] = _scalar(value)
    return root


def load_topology_capabilities(topology_path):
    with open(topology_path, encoding="utf-8") as f:
        data = json.load(f)
    capmap = {}
    for recipe in data.get("recipes", []):
        cap = recipe.get("capability")
        nodes = [n["id"] for n in recipe.get("standard_plus", {}).get("nodes", [])]
        capmap.setdefault(cap, set()).update(nodes)
    return capmap


def validate(config, capmap, topology_path=None):
    """Return a list of error strings; empty list means valid.

    `topology_path` is the registry the field names come from (default: the installed one)."""
    return _validate(config, capmap, topology_path)[0]


def _validate(config, capmap, topology_path=None):
    """`(errors, cells)`: `validate`'s error strings, and for each error index
    that is about optional allocation cells, the paths (key tuples) of exactly
    those cells. An error with no entry in `cells` names no droppable cell."""
    errors, cells = [], {}

    def optional(message, *paths):
        cells[len(errors)] = paths
        errors.append(message)

    if not isinstance(config, dict):
        return ["config root must be a mapping"], cells

    unknown_top = sorted(set(config) - TOP_LEVEL_KEYS - {USER_RULES_DOTTED})
    for key in unknown_top:
        errors.append(f"unknown top-level key: {key!r}")

    version = config.get("schema_version")
    if "schema_version" not in config:
        errors.append("missing required key: schema_version")
    elif not isinstance(version, int):
        errors.append(f"schema_version must be an integer, got {version!r}")
    elif version not in {1, 2, 3, 4}:
        errors.append(f"unsupported schema_version: {version!r}")

    enabled = []
    if _one_of(version, {1, 2}):
        owner = config.get("depth1_owner")
        if not isinstance(owner, list) or not owner:
            errors.append("depth1_owner must be a non-empty list of concrete harnesses")
        else:
            seen = set()
            allowed_owners = (
                DISPATCHABLE_HARNESSES if version == 2 else LEGACY_NORMAL_HARNESSES
            )
            for h in owner:
                if not isinstance(h, str) or h not in allowed_owners:
                    errors.append(f"depth1_owner contains an unknown/non-concrete harness: {h!r}")
                elif h in seen:
                    errors.append(f"depth1_owner has a duplicate harness: {h!r}")
                seen.add(h)
            enabled = list(owner)

        opencode = config.get("opencode")
        if not isinstance(opencode, dict):
            errors.append("opencode must be a mapping")
        else:
            unknown_oc = sorted(set(opencode) - {"relief_only"})
            for key in unknown_oc:
                errors.append(f"unknown opencode key: {key!r}")
            expected_relief = version != 2
            if opencode.get("relief_only") is not expected_relief:
                errors.append(
                    "opencode.relief_only must be exactly "
                    f"{str(expected_relief).lower()} for schema v{version}"
                )
        if "harnesses" in config or "profiles" in config:
            errors.append("harnesses/profiles require schema_version 3 or 4")
    elif _one_of(version, {3, 4}):
        if "depth1_owner" in config or "opencode" in config:
            errors.append("schema v3+ replaces depth1_owner/opencode with harnesses/profiles")
        harnesses = config.get("harnesses")
        if not isinstance(harnesses, dict):
            errors.append("harnesses must be a mapping for schema v3")
        else:
            for key in sorted(set(harnesses) - {"enabled"}):
                errors.append(f"unknown harnesses key: {key!r}")
            enabled = harnesses.get("enabled")
            if not isinstance(enabled, list) or not enabled:
                errors.append("harnesses.enabled must be a non-empty list")
                enabled = []
            else:
                seen = set()
                for h in enabled:
                    if h not in DISPATCHABLE_HARNESSES:
                        errors.append(f"harnesses.enabled contains unknown harness: {h!r}")
                    elif h in seen:
                        errors.append(f"harnesses.enabled has a duplicate harness: {h!r}")
                    seen.add(h)
        profiles = config.get("profiles")
        if not isinstance(profiles, dict):
            errors.append("profiles must be a mapping for schema v3")
        else:
            for name in sorted(set(profiles) - set(MODEL_PROFILES)):
                errors.append(f"unknown model profile: {name!r}")
            # `balanced` is the SD-88 extension. Old v3/v4 user files are
            # complete policies without it and inherit their light policy at
            # read time; all pre-extension profiles remain required.
            for name in MODEL_PROFILES:
                if name == "balanced" and name not in profiles:
                    continue
                policy = profiles.get(name)
                if not isinstance(policy, dict):
                    errors.append(f"profiles.{name} must be a mapping")
                    continue
                allowed = set(QUALITY_BANDS) | {"promote_relief_below"}
                for key in sorted(set(policy) - allowed):
                    errors.append(f"unknown profiles.{name} key: {key!r}")
                for band in QUALITY_BANDS:
                    values = policy.get(band)
                    if not isinstance(values, list):
                        errors.append(f"profiles.{name}.{band} must be a list")
                        continue
                    for h in values:
                        if h not in DISPATCHABLE_HARNESSES:
                            errors.append(f"profiles.{name}.{band} contains unknown harness: {h!r}")
                threshold = policy.get("promote_relief_below")
                if not isinstance(threshold, int) or not 0 <= threshold <= 100:
                    errors.append(
                        f"profiles.{name}.promote_relief_below must be an integer from 0 to 100"
                    )
            # Band placement (a band naming a disabled harness, one harness in
            # several bands, OpenCode in a deep primary band, an empty or
            # disjoint quality-peer pair, an unused enabled harness) is a
            # recommendation, not a structural error: `policy_warnings` reports
            # it and `normalize_policy` reads the file as the user wrote it.

    if "worker_account" in config:
        accounts = config.get("worker_account")
        if version != 4:
            errors.append("worker_account requires schema_version 4")
        if not isinstance(accounts, dict):
            errors.append("worker_account must be a mapping")
        else:
            for harness in sorted(set(accounts) - DISPATCHABLE_HARNESSES):
                errors.append(f"worker_account names an unknown harness: {harness!r}")
            for harness, path in accounts.items():
                if harness in DISPATCHABLE_HARNESSES and (
                    not isinstance(path, str) or not path.strip() or "\0" in path
                ):
                    errors.append(
                        f"worker_account.{harness} must be a non-empty path string"
                    )

    allocation = config.get("allocation")
    if _one_of(version, {2, 3, 4}):
        if not isinstance(allocation, dict):
            errors.append(f"allocation must be a mapping for schema v{version}")
        else:
            unknown_allocation = sorted(set(allocation) - {
                "strategy", "window", "usage_gate_used_percent", "depth_affinity",
                "depth_affinity_weight", "usage_headroom_exponent", "harness_weights", "owner_order",
            })
            for key in unknown_allocation:
                errors.append(f"unknown allocation key: {key!r}")
            strategy = allocation.get("strategy")
            if not _one_of(strategy, ALLOCATION_STRATEGIES):
                errors.append(f"allocation.strategy must be one of {sorted(ALLOCATION_STRATEGIES)}")
            if version == 2 and strategy != "least-recent-attempts":
                errors.append("schema v2 allocation.strategy must be least-recent-attempts")
            window = allocation.get("window")
            if not isinstance(window, int) or not 3 <= window <= 300:
                errors.append("allocation.window must be an integer from 3 to 300")
            # The six optional cells below each name the exact cell they reject
            # (`optional`), so a reader can drop that cell alone (`_drop_optional_cells`).
            gate = allocation.get("usage_gate_used_percent", DEFAULT_USAGE_GATE_USED_PERCENT)
            if isinstance(gate, bool) or not isinstance(gate, int) or not 0 <= gate <= 100:
                optional("allocation.usage_gate_used_percent must be an integer from 0 to 100",
                         ("allocation", "usage_gate_used_percent"))
            depth_affinity = allocation.get("depth_affinity", {})
            # A kind name (`kind_harness_lean`) overrides that kind's lean: a harness, or `none`.
            kinds = set(kind_vocabulary(topology_path)) if isinstance(depth_affinity, dict) else set()
            if not isinstance(depth_affinity, dict):
                optional("allocation.depth_affinity keys must be a subset of owner and worker",
                         ("allocation", "depth_affinity"))
            elif not set(depth_affinity) <= {"owner", "worker"} | kinds:
                optional("allocation.depth_affinity keys must be owner, worker or a kind of work",
                         *[("allocation", "depth_affinity", key) for key in depth_affinity
                           if key not in {"owner", "worker"} | kinds])
            elif any(not _one_of(value, DISPATCHABLE_HARNESSES | ({"none"} if key in kinds else set()))
                     for key, value in depth_affinity.items()):
                optional("allocation.depth_affinity values must name known harnesses",
                         *[("allocation", "depth_affinity", key) for key, value in depth_affinity.items()
                           if not _one_of(value, DISPATCHABLE_HARNESSES | ({"none"} if key in kinds else set()))])
            if "owner_order" in allocation and not valid_owner_order(allocation["owner_order"]):
                optional("allocation.owner_order must be a list of distinct known harnesses",
                         ("allocation", "owner_order"))
            if version == 2 and "owner_order" in allocation:
                errors.append("allocation.owner_order requires schema_version 3 or 4")
            weight = allocation.get("depth_affinity_weight", 0.5)
            if isinstance(weight, bool) or not isinstance(weight, (int, float)) or not 0.0 <= weight <= 1.0:
                optional("allocation.depth_affinity_weight must be a number from 0.0 to 1.0",
                         ("allocation", "depth_affinity_weight"))
            exponent = allocation.get("usage_headroom_exponent", 1)
            if isinstance(exponent, bool) or not isinstance(exponent, int) or not 1 <= exponent <= 4:
                optional("allocation.usage_headroom_exponent must be an integer from 1 to 4",
                         ("allocation", "usage_headroom_exponent"))
            if "harness_weights" in allocation:
                weights = allocation["harness_weights"]
                if not isinstance(weights, dict):
                    optional(
                        "allocation.harness_weights must be a block mapping of harness -> weight "
                        "(inline {a: 1} mappings are not supported by this parser)",
                        ("allocation", "harness_weights"),
                    )
                else:
                    fields = field_vocabulary(topology_path)
                    for name, value in weights.items():
                        path = ("allocation", "harness_weights", name)
                        if name in fields:
                            # A field name overrides that field's row of the registry's
                            # default table: a number sets all three cells, a block sets cells.
                            where = f"allocation.harness_weights.{name}"
                            row = value if isinstance(value, dict) else {None: value}
                            for cell, cell_value in row.items():
                                if cell is not None and cell not in DISPATCHABLE_HARNESSES:
                                    optional(f"{where} names an unknown harness: {cell!r}", (*path, cell))
                                elif not _valid_weight(cell_value):
                                    optional(
                                        f"{where if cell is None else where + '.' + cell} "
                                        "must be a number above 0 and at most 1",
                                        path if cell is None else (*path, cell),
                                    )
                        elif name not in DISPATCHABLE_HARNESSES:
                            optional(f"allocation.harness_weights names an unknown harness or field: {name!r}",
                                     path)
                        elif not _valid_weight(value):
                            optional(
                                f"allocation.harness_weights.{name} must be a number above 0 and at most 1",
                                path,
                            )
    elif allocation is not None:
        errors.append("allocation requires schema_version 2, 3, or 4")

    confirmation = config.get("confirmation")
    steward = config.get("steward")
    runtime = config.get("runtime")
    # `user_rules` is valid in every schema and only ever warns (policy_warnings).
    if version == 4:
        if confirmation is not None:
            if not isinstance(confirmation, dict):
                errors.append("confirmation must be a mapping")
            else:
                for key in sorted(set(confirmation) - {"mode", "small_work"}):
                    errors.append(f"unknown confirmation key: {key!r}")
                mode = confirmation.get("mode", DEFAULT_CONFIRMATION_MODE)
                if mode not in CONFIRMATION_MODES:
                    errors.append(
                        f"confirmation.mode must be one of {sorted(CONFIRMATION_MODES)}"
                    )
                small = confirmation.get("small_work", DEFAULT_SMALL_WORK_CONFIRMATION)
                if small not in SMALL_WORK_CONFIRMATION_MODES:
                    errors.append(
                        "confirmation.small_work must be one of "
                        f"{sorted(SMALL_WORK_CONFIRMATION_MODES)}"
                    )
        if steward is not None:
            if not isinstance(steward, dict):
                errors.append("steward must be a mapping")
            else:
                for key in sorted(set(steward) - STEWARD_KEYS):
                    errors.append(f"unknown steward key: {key!r}")
                mode = steward.get("child_permission_mode", DEFAULT_STEWARD_CHILD_PERMISSION_MODE)
                if mode not in STEWARD_CHILD_PERMISSION_MODES:
                    errors.append(
                        "steward.child_permission_mode must be one of "
                        f"{sorted(STEWARD_CHILD_PERMISSION_MODES)}"
                    )
                for key, bounds in (
                    ("check_interval_seconds", STEWARD_CHECK_INTERVAL_RANGE),
                    ("max_supervisors_per_repo", STEWARD_MAX_SUPERVISORS_RANGE),
                ):
                    if key in steward and not _int_in_range(steward[key], bounds):
                        errors.append(
                            f"steward.{key} must be an integer from {bounds[0]} to {bounds[1]}"
                        )
        if runtime is not None:
            if not isinstance(runtime, dict):
                errors.append("runtime must be a mapping")
            else:
                for key in sorted(set(runtime) - RUNTIME_KEYS):
                    errors.append(f"unknown runtime key: {key!r}")
                mode = runtime.get("terminal_commit", DEFAULT_TERMINAL_COMMIT_SUPPORT)
                # `False` is accepted because YAML 1.1 resolves a bare `off`
                # to boolean false; the reader treats both as disabled.
                if mode not in TERMINAL_COMMIT_SUPPORT_MODES and mode is not False:
                    errors.append(
                        "runtime.terminal_commit must be one of "
                        f"{sorted(TERMINAL_COMMIT_SUPPORT_MODES)}"
                    )
    else:
        if confirmation is not None:
            errors.append("confirmation requires schema_version 4")
        if steward is not None:
            errors.append("steward requires schema_version 4")
        if runtime is not None:
            errors.append("runtime requires schema_version 4")

    headless = config.get("headless")
    if headless is not None:
        if not isinstance(headless, dict):
            errors.append("headless must be a mapping")
        else:
            for key in sorted(set(headless) - HEADLESS_KEYS):
                errors.append(f"unknown headless key: {key!r}")
            mode = headless.get("claude_permission_mode", DEFAULT_HEADLESS_PERMISSION_MODE)
            if mode not in HEADLESS_PERMISSION_MODES:
                errors.append(
                    "headless.claude_permission_mode must be one of "
                    f"{list(HEADLESS_PERMISSION_MODES)}, got {mode!r}"
                )

    caps = config.get("capabilities", {})
    if not isinstance(caps, dict):
        errors.append("capabilities must be a mapping")
    else:
        for cap_name, stagemap in caps.items():
            if cap_name not in capmap:
                errors.append(f"unknown capability: {cap_name!r}")
                continue
            if not isinstance(stagemap, dict):
                errors.append(f"capabilities.{cap_name} must be a mapping of stage -> affinity")
                continue
            for stage_name, value in stagemap.items():
                if stage_name not in capmap[cap_name]:
                    errors.append(
                        f"unknown stage {stage_name!r} for capability {cap_name!r} "
                        f"(canonical node ids: {sorted(capmap[cap_name])})"
                    )
                    continue
                if not _one_of(value, AFFINITY_VALUES):
                    errors.append(
                        f"invalid affinity value for {cap_name}.{stage_name}: {value!r} "
                        f"(allowed: {sorted(AFFINITY_VALUES)}; model/effort values are never allowed here)"
                    )
    return errors, cells


def _enabled_harnesses(config):
    """Enabled harness names for any schema version (empty when unreadable)."""
    enabled = query_owners(config)
    return list(enabled) if isinstance(enabled, list) else []


def _band_lists(policy):
    return {
        band: list(policy.get(band))
        for band in QUALITY_BANDS
        if isinstance(policy.get(band), list)
    }


def policy_warnings(config):
    """Recommendation findings for a structurally valid config.

    None of these reject the file: `normalize_policy` reads the file the way
    the warnings describe and the caller prints each line as `warning=<text>`.
    W1 band names a disabled harness (ignored) · W2 one harness in several
    bands (first band wins) · W3 OpenCode in a deep/balanced-deep primary band
    · W4 deep/balanced-deep primary empty or disjoint (no quality-peer family)
    · W5 a profile holds no enabled harness (all enabled harnesses become its
    last resort) · W6 affinity, depth_affinity or harness_weights name a
    disabled harness (that cell is ignored). A harness absent from a profile is
    a normal "this profile does not use it", never a finding. W3/W4 only apply
    while claude or codex is enabled: an OpenCode-only user has no
    recommendation left to break.
    """
    warnings = list(user_rules_opencode(config)[1])
    headless = config.get("headless")
    if isinstance(headless, dict) and "no_progress_minutes" in headless:
        _minutes, warning = normalize_no_progress_minutes(headless["no_progress_minutes"])
        if warning:
            warnings.append(warning)
    version = config.get("schema_version")
    enabled = _enabled_harnesses(config)
    profiles = config.get("profiles")
    if _member(version, {3, 4}) and isinstance(profiles, dict):
        for name in MODEL_PROFILES:
            policy = profiles.get(name)
            if not isinstance(policy, dict):
                continue
            seen = {}
            for band, values in _band_lists(policy).items():
                for h in values:
                    if h not in enabled:
                        warnings.append(
                            f"profiles.{name}.{band} names disabled harness {h!r}: ignored"
                        )
                    elif h in seen:
                        warnings.append(
                            f"profiles.{name} repeats {h!r} in {seen[h]} and {band}: "
                            f"keeping {seen[h]}"
                        )
                    else:
                        seen[h] = band
            if enabled and not seen:
                warnings.append(
                    f"profiles.{name} holds no enabled harness: "
                    "every enabled harness becomes its last_resort"
                )
        if {"claude", "codex"} & set(enabled):
            for deep_band in ("deep", "balanced-deep"):
                primary = (profiles.get(deep_band) or {}).get("primary")
                if isinstance(primary, list) and "opencode" in primary:
                    warnings.append(
                        f"profiles.{deep_band}.primary includes opencode "
                        "(quality-peer bands are recommended to be claude/codex)"
                    )
            deep_primary = (profiles.get("deep") or {}).get("primary")
            balanced_primary = (profiles.get("balanced-deep") or {}).get("primary")
            if isinstance(deep_primary, list) and isinstance(balanced_primary, list):
                if not deep_primary or not balanced_primary:
                    warnings.append(
                        "profiles.deep.primary / profiles.balanced-deep.primary is empty: "
                        "no quality-peer family (a parallel peer gate is recorded as "
                        "sole-gate-non-peer-harness instead of refused)"
                    )
                elif not (set(deep_primary) & set(balanced_primary)):
                    warnings.append(
                        "profiles.deep.primary and profiles.balanced-deep.primary share no "
                        "harness: no quality-peer family (a parallel peer gate is recorded as "
                        "sole-gate-non-peer-harness instead of refused)"
                    )
        capabilities = config.get("capabilities")
        if isinstance(capabilities, dict):
            for cap_name, stagemap in capabilities.items():
                if not isinstance(stagemap, dict):
                    continue
                for stage_name, value in stagemap.items():
                    if value in DISPATCHABLE_HARNESSES and value not in enabled:
                        warnings.append(
                            f"affinity {cap_name}.{stage_name} targets disabled harness "
                            f"{value!r}: ignored"
                        )
    allocation = config.get("allocation")
    if isinstance(allocation, dict):
        for name in allocation.get("owner_order", []):
            if name not in enabled:
                warnings.append(f"allocation.owner_order names disabled harness {name!r}: ignored")
        depth_affinity = allocation.get("depth_affinity")
        if isinstance(depth_affinity, dict):
            for key, value in depth_affinity.items():
                if value in DISPATCHABLE_HARNESSES and value not in enabled:
                    warnings.append(
                        f"allocation.depth_affinity.{key} names disabled harness {value!r}: ignored"
                    )
        weights = allocation.get("harness_weights")
        if isinstance(weights, dict):
            for name in weights:
                if name in DISPATCHABLE_HARNESSES and name not in enabled:
                    warnings.append(
                        f"allocation.harness_weights.{name} names a disabled harness: ignored"
                    )
    return warnings


def normalize_policy(config):
    """Return the policy the readers should use: recommendation findings applied.

    Pure function over a structurally valid config (see `policy_warnings` for
    W1/W2/W5/W6). W3/W4 change nothing here. The input is not mutated.
    """
    result = copy.deepcopy(config)
    headless = result.get("headless")
    if isinstance(headless, dict) and "no_progress_minutes" in headless:
        headless["no_progress_minutes"] = normalize_no_progress_minutes(
            headless["no_progress_minutes"]
        )[0]
    version = result.get("schema_version")
    enabled = _enabled_harnesses(result)
    profiles = result.get("profiles")
    if _member(version, {3, 4}) and isinstance(profiles, dict):
        for name in MODEL_PROFILES:
            policy = profiles.get(name)
            if not isinstance(policy, dict):
                continue
            placed = set()
            for band in QUALITY_BANDS:
                values = policy.get(band)
                if not isinstance(values, list):
                    continue
                kept = []
                for h in values:
                    if h in enabled and h not in placed:
                        kept.append(h)
                        placed.add(h)
                policy[band] = kept
            if enabled and not placed:
                policy["last_resort"] = list(enabled)
        capabilities = result.get("capabilities")
        if isinstance(capabilities, dict):
            for stagemap in capabilities.values():
                if not isinstance(stagemap, dict):
                    continue
                for stage_name in [
                    key for key, value in stagemap.items()
                    if value in DISPATCHABLE_HARNESSES and value not in enabled
                ]:
                    del stagemap[stage_name]
    allocation = result.get("allocation")
    if isinstance(allocation, dict):
        if "owner_order" in allocation:
            allocation["owner_order"] = [h for h in allocation["owner_order"] if h in enabled]
        depth_affinity = allocation.get("depth_affinity")
        if isinstance(depth_affinity, dict):
            for key in [k for k, v in depth_affinity.items() if v not in enabled and v != "none"]:
                del depth_affinity[key]
        weights = allocation.get("harness_weights")
        if isinstance(weights, dict):
            # A field-name entry (a per-field override) is not a harness: only
            # harness names the user disabled are dropped here.
            for name in [n for n in weights
                         if n in DISPATCHABLE_HARNESSES and n not in enabled]:
                del weights[name]
            if not weights:
                del allocation["harness_weights"]
    return result


def _drop_optional_cells(config, capmap, topology_path):
    """Return `(config, ignored)` for a parsed file, or raise `DefaultsConfigError`.

    `config` is the caller's just-parsed, unshared object: cells are removed from
    it in place, so no nested value is copied (a deep wrong cell must not fail
    the read). A caller that reuses the original must pass its own copy.

    When every error names optional allocation cells (`_validate`'s `cells`),
    exactly those cells are removed: each reads as its default and a sibling
    entry of the same mapping stays. `ignored` has one `<cell> ignored: <error>`
    line per removed cell. Any other error (schema version, a required key, any
    other cell) fails the file with every error found, as before. Removing a
    cell can uncover an error the first pass did not reach (a `depth_affinity`
    value behind a wrong key), so the check repeats until nothing is left."""
    ignored = []
    errors, cells = _validate(config, capmap, topology_path)
    while errors:
        if any(not cells.get(index) for index in range(len(errors))):
            raise DefaultsConfigError("; ".join(errors))
        removed = False
        for index, message in enumerate(errors):
            for path in cells[index]:
                parent = config
                for key in path[:-1]:
                    parent = parent[key]
                if parent.pop(path[-1], _ABSENT) is not _ABSENT:
                    removed = True
                    ignored.append(f"{'.'.join(path)} ignored: {message}")
        if not removed:
            raise DefaultsConfigError("; ".join(errors))
        errors, cells = _validate(config, capmap, topology_path)
    return config, ignored


def load_with_ignored(config_path, topology_path):
    """`load_validated` with the dropped optional cells apart: `(config, ignored, warnings)`.

    For readers that show `ignored` where they already show this file's state
    (the owner receipt, Fleet MODELS, the `allocation` query) without adding
    every recommendation finding there."""
    with open(config_path, encoding="utf-8") as f:
        text = f.read()
    config = parse_yaml_subset(text)
    capmap = load_topology_capabilities(topology_path)
    config, ignored = _drop_optional_cells(config, capmap, topology_path)
    warnings = policy_warnings(config)
    config = normalize_policy(config)
    # Merging before validation would turn a valid user file into a loud
    # failure for every user the moment the shipped baseline goes stale, so
    # this runs strictly after validation of the raw user config above. The
    # shipped file merging into itself would be a no-op anyway, but the path
    # comparison also avoids a redundant re-parse.
    if os.path.realpath(config_path) == os.path.realpath(SHIPPED_CONFIG_PATH):
        return config, ignored, warnings
    try:
        baseline = shipped_capability_baseline()
    except (DefaultsConfigError, OSError, json.JSONDecodeError) as exc:
        raise DefaultsConfigError(
            f"corrupt shipped dispatch-defaults baseline: {exc}"
        ) from exc
    return merge_capability_baseline(config, capmap, baseline=baseline), ignored, warnings


def load_validated(config_path, topology_path):
    """Load, validate structure, normalize, and return `(config, warnings)`.

    Structural errors raise `DefaultsConfigError` naming every error; a wrong
    optional allocation cell alone is dropped instead and named first among the
    warnings (`_drop_optional_cells`). Recommendation findings come back as
    warning strings too, and the returned config is already normalized.
    """
    config, ignored, warnings = load_with_ignored(config_path, topology_path)
    return config, ignored + warnings


def load_and_validate(config_path, topology_path):
    return load_validated(config_path, topology_path)[0]


def query_affinity(config, capability, stage):
    if not capability or not stage:
        return "neutral"
    caps = config.get("capabilities", {})
    stagemap = caps.get(capability)
    if not isinstance(stagemap, dict):
        return "neutral"
    value = stagemap.get(stage)
    if value not in AFFINITY_VALUES:
        return "neutral"
    return value


def query_stage_affinity(config, capability, stage):
    """SD-68 record-seal vocabulary: like query_affinity but a missing/unknown
    cell maps to 'unspecified' (the record-seal word), never 'neutral' (the
    selector word). Vocabulary ownership stays in this loader module."""
    value = query_affinity(config, capability, stage)
    return value if value in AFFINITY_VALUES else "unspecified"


def query_owners(config):
    if _member(config.get("schema_version"), {3, 4}):
        return list((config.get("harnesses") or {}).get("enabled", []))
    return config.get("depth1_owner", [])


def current_enabled_harnesses(config=None):
    """Current automatic selection ceiling, separate from prior exact admission.

    Call only for new choices/launches, never for historical evidence readers.
    Legacy schemas have no disabled-harness declaration: their owner ordering
    and fallback meanings remain with the existing selectors.
    """
    if config is None:
        try:
            config = load_and_validate(default_config_path(), default_topology_path())
        except (OSError, ValueError) as exc:
            raise DefaultsConfigError(f"defaults-invalid:{exc}") from exc
    if _member(config.get("schema_version"), {3, 4}):
        return tuple(query_owners(config))
    return tuple(sorted(DISPATCHABLE_HARNESSES))


def restrict_harness_policy(policy, harnesses):
    """Intersect existing bands without normalizing or filling an empty band."""
    allowed = set(harnesses)
    return {**policy, **{band: [h for h in policy.get(band, []) if h in allowed]
                         for band in QUALITY_BANDS}}


def query_worker_account(config, harness):
    """Return the optional authentication-source path for one harness."""
    if harness not in DISPATCHABLE_HARNESSES or config.get("schema_version") != 4:
        return None
    accounts = config.get("worker_account")
    if not isinstance(accounts, dict):
        return None
    path = accounts.get(harness)
    return path if isinstance(path, str) and path.strip() else None


def query_profile_policy(config, profile):
    """Return ordered quality bands and the relief-promotion threshold.

    Legacy schemas have one symmetric primary band.  This preserves their exact
    selector behavior while letting v3 keep OpenCode outside the quality-peer set.
    """
    profile = EXCEPTION_PROFILE_POLICY.get(profile, profile)
    if profile not in MODEL_PROFILES:
        raise DefaultsConfigError(f"unknown model profile: {profile!r}")
    if not _member(config.get("schema_version"), {3, 4}):
        return {
            "primary": list(query_owners(config)),
            "relief": [],
            "last_resort": [],
            "promote_relief_below": 0,
        }
    policy = config["profiles"].get(profile)
    if profile == "balanced" and profile not in config["profiles"]:
        light = config["profiles"].get("light")
        if not isinstance(light, dict):
            raise DefaultsConfigError("profiles.light is required to derive balanced")
        policy = dict(light)
    if not isinstance(policy, dict):
        raise DefaultsConfigError(f"profiles.{profile} must be a mapping")
    result = {
        band: list(policy[band]) for band in QUALITY_BANDS
    }
    result["promote_relief_below"] = policy["promote_relief_below"]
    return result


def valid_owner_order(value):
    return (isinstance(value, list)
            and all(isinstance(h, str) and h in DISPATCHABLE_HARNESSES for h in value)
            and len(set(value)) == len(value))


def flat_harness_weights(weights):
    """The harness-name entries of `allocation.harness_weights` (field-name
    entries are per-field overrides, read by `query_field_weights`)."""
    if not isinstance(weights, dict):
        return {}
    return {name: value for name, value in weights.items() if name in DISPATCHABLE_HARNESSES}


def field_weight_row(config, field, table):
    """The applied row for `field` before the neutral check, with the harnesses the
    user's override named: `(row, overridden)`, or `(None, ())` for no field or a
    strategy other than `balanced` (only that strategy reads field rows, like
    `harness_weights`). `query_field_weights` and Fleet's display both read here.
    """
    if not isinstance(field, str):
        return None, ()
    if (config.get("allocation") or {}).get("strategy") != "balanced":
        return None, ()
    row = {name: 1.0 for name in HARNESS_ORDER}
    default = ((table or {}).get("weights") or {}).get(field)
    if isinstance(default, dict):
        row.update({name: float(default[name]) for name in HARNESS_ORDER if name in default})
    allocation = config.get("allocation")
    override = (allocation.get("harness_weights") or {}).get(field) if isinstance(allocation, dict) \
        and isinstance(allocation.get("harness_weights"), dict) else None
    overridden = ()
    if isinstance(override, dict):
        overridden = tuple(name for name in HARNESS_ORDER if name in override)
        row.update({name: float(override[name]) for name in overridden})
    elif override is not None and not isinstance(override, bool):
        overridden = HARNESS_ORDER
        row = {name: float(override) for name in HARNESS_ORDER}
    return row, overridden


def field_weights_off(config, row):
    """True when every enabled harness has the same cell: the same factor on every
    cell cancels in the share, so such a row cannot change a choice."""
    enabled = [name for name in HARNESS_ORDER if name in query_owners(config)] or list(HARNESS_ORDER)
    return len({row[name] for name in enabled}) == 1


def query_field_weights(config, field, table):
    """The applied row for `field`: the registry's default row with the user's
    per-field override on top, as `{harness: weight}` in a fixed harness order.

    `table` is the registry's `field_harness_weights`. A number override sets
    all three cells; a block sets the cells it names. Returns None for no
    field or a row whose cells are all equal (across the enabled harnesses),
    because the same factor on every cell cancels in the share and cannot change
    the choice: a neutral route seals no key at all, so a number override only
    ever switches its field's row off. Only
    the `balanced` strategy reads field rows (like `harness_weights`), so any
    other strategy, or a config with no allocation block, gets None too.
    """
    row, _overridden = field_weight_row(config, field, table)
    if row is None or field_weights_off(config, row):
        return None
    return row


def query_kind_lean(config, kinds, table, cells=("owner", "worker")):
    """`(kind_lean, weight)` for a route of `kinds` (the registry's `kind_harness_lean`
    kinds it is, in table order), or `(None, None)`.

    `kind_lean` names the kinds and the preferred cell each leans: `owner` and `worker`, or
    only `owner` for a kind that is the owner of a team route; a later kind wins a cell. The
    user's `depth_affinity.<kind>` replaces a kind's harness (`none` drops it), and a
    disabled harness is not written, nor a cell the user's `depth_affinity` already fills (it
    is never read). `weight` is the table's strength, sealed as `depth_affinity_weight` only
    when a cell is written and the user did not write that key. Only strategies that
    read the depth preference (`capacity-aware`, `balanced`) get one. `cells` limits the
    cells a route may lean (a route whose frame legs read the owner cell passes `worker`).
    """
    allocation = config.get("allocation")
    rows = (table or {}).get("kinds") if isinstance(table, dict) else None
    if (not kinds or not isinstance(rows, dict) or not isinstance(allocation, dict)
            or allocation.get("strategy") not in ("capacity-aware", "balanced")):
        return None, None
    overrides = allocation.get("depth_affinity") if isinstance(allocation.get("depth_affinity"), dict) else {}
    enabled, lean, named = query_owners(config), {}, []
    cells = [cell for cell in cells if not overrides.get(cell)]   # a cell the user wrote is the user's
    for kind in kinds:
        row = rows.get(kind) or {}
        harness = overrides.get(kind, row.get("lean"))
        leaned = [cell for cell in (("owner",) if row.get("owner_of") else ("owner", "worker")) if cell in cells]
        if harness in enabled and leaned:
            lean.update(dict.fromkeys(leaned, harness))
            named.append(kind)
    if not lean:
        return None, None
    return {"kind": "+".join(named), **lean}, None if "depth_affinity_weight" in allocation else table.get("weight")


def query_allocation(config):
    neutral = {"depth_affinity": {}, "depth_affinity_weight": 0.5, "usage_headroom_exponent": 1}
    allocation = config.get("allocation")
    if _member(config.get("schema_version"), {2, 3, 4}) and isinstance(allocation, dict):
        result = {
            "strategy": allocation["strategy"],
            "window": allocation["window"],
            "usage_gate_used_percent": allocation.get("usage_gate_used_percent", DEFAULT_USAGE_GATE_USED_PERCENT),
            "harness_order": list(query_owners(config)),
        }
        result.update({key: allocation.get(key, value) for key, value in neutral.items()})
        # Kind-name entries are read by `query_kind_lean`; the sealed preference keeps the two cells.
        if isinstance(result["depth_affinity"], dict):
            result["depth_affinity"] = {k: v for k, v in result["depth_affinity"].items() if k in ("owner", "worker")}
        # Optional and absent by default, so a config without weights seals
        # the same allocation bytes as before this key existed.
        flat = flat_harness_weights(allocation.get("harness_weights"))
        if flat:
            result["harness_weights"] = flat
        # Checked here too: the settings editor reads the previous values of a
        # file that has not been validated (`owner_order: 123` was a TypeError).
        if valid_owner_order(allocation.get("owner_order")):
            result["owner_order"] = list(allocation["owner_order"])
        return result
    result = {
        "strategy": "config-order",
        "window": 0,
        "usage_gate_used_percent": DEFAULT_USAGE_GATE_USED_PERCENT,
        "harness_order": list(query_owners(config)),
    }
    result.update(neutral)
    return result


def query_headless_policy(config):
    """Return the registered-headless permission posture the config selects.

    `source` says whether the value came from the file (`config`) or from the
    shipped default because the section/key is absent (`shipped-default`), so a
    wrapper receipt can name where the applied posture came from.
    """
    headless = config.get("headless")
    if isinstance(headless, dict) and "claude_permission_mode" in headless:
        return {
            "claude_permission_mode": headless["claude_permission_mode"],
            "source": "config",
        }
    return {
        "claude_permission_mode": DEFAULT_HEADLESS_PERMISSION_MODE,
        "source": "shipped-default",
    }


def normalize_no_progress_minutes(raw):
    """Normalize the optional launcher activity window and explain corrections."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw):
        return DEFAULT_NO_PROGRESS_MINUTES, (
            f"headless.no_progress_minutes is invalid ({raw!r}); using "
            f"{DEFAULT_NO_PROGRESS_MINUTES:g}"
        )
    value = float(raw)
    bounded = min(MAX_NO_PROGRESS_MINUTES, max(0.0, value))
    if bounded != value:
        return bounded, (
            f"headless.no_progress_minutes {value:g} is outside 0–"
            f"{MAX_NO_PROGRESS_MINUTES:g}; clamped to {bounded:g}"
        )
    return bounded, None


def query_no_progress_minutes(config):
    """Return the optional launcher activity window in minutes."""
    headless = config.get("headless")
    raw = headless.get("no_progress_minutes", DEFAULT_NO_PROGRESS_MINUTES) if isinstance(headless, dict) else DEFAULT_NO_PROGRESS_MINUTES
    return normalize_no_progress_minutes(raw)[0]


def query_opencode_policy(config):
    if _member(config.get("schema_version"), {3, 4}):
        policies = [query_profile_policy(config, profile) for profile in MODEL_PROFILES]
        if all("opencode" not in policy["primary"] for policy in policies):
            return "quality-banded"
        return "normal"
    opencode = config.get("opencode", {})
    if isinstance(opencode, dict) and opencode.get("relief_only") is True:
        return "relief-only"
    if isinstance(opencode, dict) and opencode.get("relief_only") is False:
        return "normal"
    return "unknown"


def query_confirmation_mode(config):
    """SD-123: post-frame direction-gate confirmation mode.

    Returns the default (`hybrid`) whenever the `confirmation` block or its
    `mode` key is absent — including for a schema_version < 4 document,
    where the block is not legal at all — so every caller gets a value
    without special-casing older configs.
    """
    confirmation = config.get("confirmation")
    if isinstance(confirmation, dict):
        mode = confirmation.get("mode")
        if mode in CONFIRMATION_MODES:
            return mode
    return DEFAULT_CONFIRMATION_MODE


def query_small_work_confirmation(config):
    """SD-136: `direct`/`solo` confirmation surface. Returns the default
    (`notice`) whenever the `confirmation` block or its `small_work` key is
    absent, including for schema_version < 4."""
    confirmation = config.get("confirmation")
    if isinstance(confirmation, dict):
        mode = confirmation.get("small_work")
        if mode in SMALL_WORK_CONFIRMATION_MODES:
            return mode
    return DEFAULT_SMALL_WORK_CONFIRMATION


def query_steward_policy(config):
    """Steward settings with every absent or invalid key at its shipped
    default (schema_version < 4 included):
    `{"child_permission_mode", "check_interval_seconds",
    "max_supervisors_per_repo"}`."""
    steward = config.get("steward")
    if not isinstance(steward, dict):
        steward = {}
    mode = steward.get("child_permission_mode")
    if mode not in STEWARD_CHILD_PERMISSION_MODES:
        mode = DEFAULT_STEWARD_CHILD_PERMISSION_MODE
    interval = steward.get("check_interval_seconds")
    if not _int_in_range(interval, STEWARD_CHECK_INTERVAL_RANGE):
        interval = DEFAULT_STEWARD_CHECK_INTERVAL_SECONDS
    limit = steward.get("max_supervisors_per_repo")
    if not _int_in_range(limit, STEWARD_MAX_SUPERVISORS_RANGE):
        limit = DEFAULT_STEWARD_MAX_SUPERVISORS_PER_REPO
    return {
        "child_permission_mode": mode,
        "check_interval_seconds": interval,
        "max_supervisors_per_repo": limit,
    }


def load_steward_policy(config_path=None, topology_path=None):
    """The one reader the role grant and the check schedule share. Returns
    `(policy, warnings)`; an unreadable or invalid file yields the shipped
    defaults plus one `steward-settings-unreadable: <reason>` warning."""
    try:
        config = load_and_validate(
            config_path or default_config_path(),
            topology_path or default_topology_path(),
        )
    except (DefaultsConfigError, OSError, json.JSONDecodeError) as exc:
        return query_steward_policy({}), [f"steward-settings-unreadable: {exc}"]
    return query_steward_policy(config), []


_ABSENT = object()


def _user_rules_mode(value, where):
    if value is True:
        return "carry", []
    if value is False:
        return "off", []
    if isinstance(value, str):
        word = value.strip().lower()
        if word in USER_RULES_ON:
            return "carry", []
        if word in USER_RULES_OFF:
            return "off", []
    return "off", [f"{where}: {value!r} is not an on value (carry, on, true, yes) or an "
                   "off value (off, false, no); reading it as off"]


def user_rules_opencode(config):
    """`(mode, warnings)` for the OpenCode user-rules switch. Total; never raises.

    The expected form is `user_rules:` with `opencode: <value>` nested under it.
    A one-line `user_rules: <value>` or a dotted `user_rules.opencode: <value>`
    key is read through the same table with a warning, so a reasonable attempt
    gets what it meant and an unreadable one never leaves the rules flowing.
    """
    if not isinstance(config, dict):
        return DEFAULT_USER_RULES_OPENCODE, []
    section = config.get("user_rules", _ABSENT)
    dotted = config.get(USER_RULES_DOTTED, _ABSENT)
    warnings = []
    value, where = _ABSENT, "user_rules.opencode"
    if isinstance(section, dict):
        for key in sorted(set(section) - USER_RULES_KEYS):
            warnings.append(f"user_rules: unknown key {key!r} ignored")
        value = section.get("opencode", _ABSENT)
    elif section is not _ABSENT:
        value, where = section, "user_rules"
        warnings.append("user_rules: expected `opencode: <value>` on its own line under "
                        "`user_rules:`; reading the one-line value")
    if dotted is not _ABSENT:
        warnings.append("user_rules.opencode: put `opencode: <value>` on its own line under "
                        "`user_rules:`; reading the dotted key")
        if value is _ABSENT:
            value, where = dotted, USER_RULES_DOTTED
        elif _user_rules_mode(value, where)[0] != _user_rules_mode(dotted, USER_RULES_DOTTED)[0]:
            warnings.append(f"user_rules.opencode: the dotted key ({dotted!r}) and the "
                            f"`user_rules:` section ({value!r}) disagree; using the section")
    if value is _ABSENT:
        return DEFAULT_USER_RULES_OPENCODE, warnings
    mode, problems = _user_rules_mode(value, where)
    return mode, warnings + problems


def query_user_rules_opencode(config):
    """`carry` or `off`; see user_rules_opencode for the value table."""
    return user_rules_opencode(config)[0]


def _scan_user_rules(text):
    """Only the switch's own lines, for a file the full parser rejects.

    Under `user_rules:` only a direct child (the depth of the first line under
    it) is the switch; an `opencode:` nested deeper belongs to another key.
    """
    found, section, child = {}, None, None
    for raw in text.splitlines():
        line = _strip_comment(raw).rstrip()
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" \t"))  # a tab counts as indentation here
        key, colon, value = line.strip().partition(":")
        key, value = key.strip(), value.strip()
        if not colon:
            continue
        if indent == 0:
            section, child = None, None
            if key == "user_rules":
                if value:
                    found["user_rules"] = _scalar(value)
                else:
                    section = found["user_rules"] = {}
            elif key == USER_RULES_DOTTED:
                found[key] = _scalar(value)
        elif section is not None:
            child = indent if child is None else child
            if indent == child and key == "opencode":
                section["opencode"] = _scalar(value) if value else {}
    return found


def user_config_sources(environ=None):
    """The person's own files in reading order: the override, then the XDG path even if absent.

    In a worker they are the files its launcher named: to read or show, never to save.
    """
    environment = os.environ if environ is None else environ
    config_home = environment.get("XDG_CONFIG_HOME") or os.path.join(
        environment.get("HOME") or os.path.expanduser("~"), ".config")
    person = _worker_paths(
        os.path.join(config_home, "hearting", "dispatch-defaults.yaml"), environment)[1]
    override = environment.get("DISPATCH_DEFAULTS_CONFIG")
    return [override, *(path for path in person if path != override)] if override else person


def user_config_path(environ=None):
    """The user-owned file a person edits: the override, else the XDG path even if absent."""
    return user_config_sources(environ)[0]


def load_user_rules_opencode(config_path=None):
    """Read only this switch; a problem elsewhere in the file does not flip it.

    A file the full parser rejects is scanned line by line for the switch, so
    an off value stays off. An unreadable file keeps the shipped default.
    """
    try:
        with open(config_path or default_config_path(), encoding="utf-8") as handle:
            text = handle.read()
    except (OSError, UnicodeError):
        return DEFAULT_USER_RULES_OPENCODE
    try:
        config = parse_yaml_subset(text)
    except DefaultsConfigError:
        config = _scan_user_rules(text)
    return query_user_rules_opencode(config)


def query_steward_child_permission_mode(config):
    """SD-122 (9): default child-session permission mode for `peer-steward.py
    start`. Returns `bypass` whenever the `steward` block or its
    `child_permission_mode` key is absent, including for schema_version < 4.
    """
    return query_steward_policy(config)["child_permission_mode"]


def shipped_allocation_strategy():
    """Strategy the shipped profiles/dispatch-defaults.yaml declares, or None."""
    try:
        with open(SHIPPED_CONFIG_PATH, encoding="utf-8") as f:
            shipped = parse_yaml_subset(f.read())
    except (OSError, DefaultsConfigError):
        return None
    allocation = shipped.get("allocation")
    return allocation.get("strategy") if isinstance(allocation, dict) else None


def allocation_warnings(config, config_path=None):
    """Non-fatal drift findings for an already-valid allocation block.

    Two shapes are reported, both of which validated silently before
    2026-08-29:
    - the user-owned file runs a strategy other than the shipped default, so a
      decision recorded in the template never reached this host (DP-23 keeps
      the file untouched by design — the report is the substitute);
    - an optional key is present but the configured strategy never reads it
      (or only honors a degraded form of it), so the key is inert.
    """
    allocation = config.get("allocation")
    if not isinstance(allocation, dict):
        return []
    warnings = []
    strategy = allocation.get("strategy")
    shipped = shipped_allocation_strategy()
    is_shipped_file = (
        config_path is not None
        and os.path.realpath(config_path) == os.path.realpath(SHIPPED_CONFIG_PATH)
    )
    if shipped and strategy and strategy != shipped and not is_shipped_file:
        warnings.append(
            f"allocation.strategy={strategy} differs from shipped default {shipped}"
            " (user-owned file is never overwritten; edit it to adopt the decision)"
        )
    for key, why in inert_allocation_keys(allocation).items():
        warnings.append(f"allocation.{key} is inert: {why}")
    return warnings


PREVIEW_OWNER_PROFILE = "deep"
PREVIEW_WIDE_PROFILE = "balanced"
PREVIEW_LIGHT_PROFILE = "light"


def allocation_preview(config, *, t=None, now=None, scenes=None) -> list[str]:
    """Made-up scenes run through today's selector, as `preview.<scene>=` lines.

    Each scene gives the shared selector (`harness-capacity.choose`, through the same
    `work_intent` code the `[경로]` card uses) invented gauges and recent attempts under
    this config's own allocation and profile bands, and prints whom it picks with the
    card's line. Nothing is read from the live gauges or registry and nothing is written:
    the preview and a real allocation run the same code on different facts. A `scenes` list
    receives each scene's facts and pick, for `allocation_policy_lines` to run again."""
    import importlib.util
    import time as _time
    import work_intent
    from dispatch_allocation import automatic_line, usage_words, with_light_history

    t = t or work_intent.ui_translator()
    now = _time.time() if now is None else now
    allocation = with_light_history(query_allocation(config))
    if allocation["strategy"] not in ("balanced", "capacity-aware"):
        return [f"preview={t('allocation.preview.unsupported', strategy=allocation['strategy'])}"]
    spec = importlib.util.spec_from_file_location(
        "dispatch_defaults_preview_capacity", os.path.join(os.path.dirname(os.path.realpath(__file__)),
                                                           "harness-capacity.py"))
    capacity = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(capacity)
    enabled = tuple(current_enabled_harnesses(config))
    owner_policy = restrict_harness_policy(query_profile_policy(config, PREVIEW_OWNER_PROFILE), enabled)
    light_policy = restrict_harness_policy(query_profile_policy(config, PREVIEW_LIGHT_PROFILE), enabled)
    members = lambda policy: [h for band in QUALITY_BANDS for h in policy[band]]
    owners = members(owner_policy)
    lines = [f"preview={t('allocation.preview.head', owner_profile=PREVIEW_OWNER_PROFILE, owners=', '.join(owners) or '-', light_profile=PREVIEW_LIGHT_PROFILE, light=', '.join(members(light_policy)) or '-')}"]
    if not owners:
        return lines
    route = {"route_id": "rt-allocation-preview", "capability": "preview", "dispatch_allocation": allocation,
             "owner_harness_policy": owner_policy, "owner_model_profile": PREVIEW_OWNER_PROFILE,
             "work_request": {"owner_harness": None}, "nodes": []}
    gate = 100 - float(allocation["usage_gate_used_percent"])
    hour = 3600.0
    week = 7 * 24 * hour

    def scored(used_reset):
        """`{harness: score}` for `{harness: (left %, hours to reset or None)}` on a week window."""
        out = {}
        for name, (left, hours) in used_reset.items():
            out[name] = (float(left) if hours is None else
                         capacity.windows_score([(100.0 - left, now + hours * hour, week)], now))
        return out

    def later(policy):
        """Candidates in a band after the first band that has any: ranked after the others."""
        first = next((band for band in QUALITY_BANDS if policy[band]), None)
        return {h for band in QUALITY_BANDS if band != first for h in policy[band]} if first else set()

    def scene(key, label, scores, counts, *, policy=owner_policy, profile=PREVIEW_OWNER_PROFILE, depth=1,
              target="owner", resets=None, tier=PREVIEW_OWNER_PROFILE):
        names = members(policy)
        given_scores, given_counts = scores, counts
        scores = {name: scores.get(name) for name in names}
        choice = work_intent.automatic_choice(
            {**route, "dispatch_allocation": allocation}, policy, depth, scores, enabled=enabled,
            profile=profile, owner_like=depth == 1, counts={name: counts.get(name, 0) for name in names})
        behind = later(policy)
        facts = [t("allocation.preview.usage", usage=usage_words(
                     names, {name: capacity.raw_headroom(scores, name) for name in names}, t)),
                 t("allocation.preview.recent", counts=" · ".join(
                     f"{name} {counts.get(name, 0)}" + (t("allocation.preview.later") if name in behind else "")
                     for name in names))]
        if resets:
            facts.append(t("allocation.preview.resets", resets=" · ".join(
                f"{name} " + (t("allocation.preview.hours", hours=f"{hours:g}") if hours is not None
                              else t("allocation.usage_unknown")) for name, hours in resets.items())))
        if not choice or not choice[0].name:
            return None
        line = automatic_line(target, choice[0].name, choice[0].reason, t)
        title = t("allocation.preview.tier", scene=label, tier=tier) if target == "owner" else label
        lines.append(f"preview.{key}=" + t("allocation.preview.line", scene=title, facts=" · ".join(facts), line=line))
        if scenes is not None:
            # Kept for every enabled harness, not only today's members: the policy compare re-runs
            # the scene under a table whose tier bands may name a harness today's bands do not.
            scenes.append({"key": key, "label": title, "name": label, "policy": policy, "profile": profile, "depth": depth,
                           "scores": {name: given_scores.get(name) for name in enabled},
                           "counts": {name: given_counts.get(name, 0) for name in enabled},
                           "pick": choice[0].name, "reason": choice[0].reason})
        return choice[0].name

    if len(owners) == 1:
        scene("same", t("allocation.preview.same"), {owners[0]: 60.0}, {owners[0]: 5})
        return lines
    a, b = owners[:2]
    even = {a: 5, b: 5}
    winner = scene("same", t("allocation.preview.same"), {a: 60.0, b: 60.0}, even)
    loser = b if winner == a else a
    scene("near_limit", t("allocation.preview.near_limit", harness=winner),
          {winner: max(gate - 3, 1.0), loser: gate + 10}, even)
    low = {winner: max(gate - 8, 1.0), loser: max(gate - 3, 2.0)}
    scene("all_near_limit", t("allocation.preview.all_near_limit"), low, even)
    wide_policy = restrict_harness_policy(query_profile_policy(config, PREVIEW_WIDE_PROFILE), enabled)
    if set(members(wide_policy)) - set(owners):
        # The tier most code work runs its owner in may have a later candidate the deep tier has not:
        # the same scarce gauges can pick it there, and the card shows that tier's answer.
        scene("all_near_limit_" + PREVIEW_WIDE_PROFILE, t("allocation.preview.all_near_limit"), low, even,
              policy=wide_policy, profile=PREVIEW_WIDE_PROFILE, tier=PREVIEW_WIDE_PROFILE)
    # The deep tier with its first-choice harnesses low on usage, every enabled harness scored:
    # a policy that puts another harness in this tier's relief band (promoted when the firsts run
    # low) changes the pick here, so the compare can name the sentence behind it.
    low_wide = {**low, **{name: 60.0 for name in enabled if name not in low}}
    scene("primary_low", t("allocation.preview.primary_low"), low_wide, even)
    soon = {loser: (45.0, 2.0), winner: (45.0, 96.0)}
    scene("reset_soon", t("allocation.preview.reset_soon", harness=loser), scored(soon), even,
          resets={loser: 2.0, winner: 96.0})
    unknown = {loser: (45.0, 2.0), winner: (45.0, None)}
    scene("reset_unknown", t("allocation.preview.reset_unknown", harness=winner), scored(unknown), even,
          resets={loser: 2.0, winner: None})
    light = members(light_policy)
    if light:
        light_scores = {name: 60.0 for name in light}
        light_counts = {name: (3 if name == winner else 1 if name == loser else 0) for name in light}
        scene("light", t("allocation.preview.light"), light_scores, light_counts, policy=light_policy,
              profile=PREVIEW_LIGHT_PROFILE, depth=2, target="worker")
    named_scores = {winner: 80.0, loser: 40.0}
    named = work_intent.harness_choice_lines(
        {**route, "work_request": {"owner_harness": loser}}, t=t, scores=named_scores, enabled=enabled,
        counts=even)
    facts = " · ".join([t("allocation.preview.usage", usage=usage_words([loser, winner], named_scores, t)),
                        t("allocation.preview.recent", counts=f"{loser} 5 · {winner} 5")])
    named_name = t("allocation.preview.named", harness=loser)
    named_title = t("allocation.preview.tier", scene=named_name, tier=PREVIEW_OWNER_PROFILE)
    for line in named[:1] or [t("allocation.preview.no_line")]:
        lines.append("preview.named=" + t("allocation.preview.line", scene=named_title, facts=facts, line=line))
    if scenes is not None:
        # A named harness is used as named (`work_request.owner_harness`): no automatic input decides it.
        scenes.append({"key": "named", "label": named_title, "name": named_name, "pinned": loser, "pick": loser,
                       "reason": {"codes": ["named"]}})
    return lines


def allocation_policy_lines(config, config_path, scenes, *, t=None, environ=None, now=None) -> list[str]:
    """The person's allocation policy text as read (`policy=`, `policy.<n>=`), and each preview scene
    picked again by the same selector with the read table's inputs laid on today's (`compare=`,
    `compare.<scene>=`). Nothing when the file has no policy start marker; one `policy=` line naming
    why when a start marker is there but its section cannot be read. The real allocation never
    reads the table (`utilities/allocation_policy.py`)."""
    import allocation_policy as policy_text
    section = policy_text.read_section(config_path)
    if section["found"] is None and section["reason"] is None:
        return []
    import work_intent
    from dispatch_allocation import with_light_history

    t = t or work_intent.ui_translator()
    if section["reason"] is not None:
        return [f"policy={t('allocation.policy.unreadable', reason=t('allocation.policy.unreadable.' + section['reason']))}"]
    found = section["found"]
    if not found:
        return []
    state = policy_text.current(found, full=section["full"], environ=environ, now=now)
    allocation = with_light_history(query_allocation(config))
    enabled = tuple(current_enabled_harnesses(config))
    route = {"route_id": "rt-allocation-preview", "capability": "preview",
             "owner_harness_policy": None, "owner_model_profile": PREVIEW_OWNER_PROFILE,
             "work_request": {"owner_harness": None}, "nodes": []}

    def pick(scene, applied):
        if scene.get("pinned"):
            return scene["pinned"] if scene["pinned"] in enabled else None
        policy = scene["policy"]
        override = (applied.get("profile_bands") or {}).get(scene["profile"])
        if override:
            policy = policy_text.apply_profile_override(policy, override)
        choice = work_intent.automatic_choice(
            {**route, "dispatch_allocation": {k: v for k, v in applied.items() if k != "profile_bands"}},
            policy, scene["depth"], scene["scores"],
            enabled=enabled, profile=scene["profile"], owner_like=scene["depth"] == 1, counts=scene["counts"])
        return choice[0].name if choice and choice[0].name else None

    profiles = {}
    for name in MODEL_PROFILES:
        try:
            profiles[name] = restrict_harness_policy(query_profile_policy(config, name), enabled)
        except Exception:  # noqa: BLE001 -- a tier without today's bands reads as a change below
            pass
    return policy_text.lines(found, state, allocation, enabled, scenes, pick, t,
                             truncated=section["truncated"], profiles=profiles)


def _arg(args, flag, default=None):
    if flag in args:
        i = args.index(flag)
        if i + 1 >= len(args):
            raise DefaultsConfigError(f"{flag} requires a value")
        return args[i + 1]
    return default


def main(argv):
    if not argv:
        print("usage: dispatch-defaults.py <validate|affinity|owners|policy|allocation|opencode-policy|confirmation-mode|steward> [options]", file=sys.stderr)
        return 64

    op = argv[0]
    rest = argv[1:]
    config_path = _arg(rest, "--config", default_config_path())
    topology_path = _arg(rest, "--topology", default_topology_path())

    try:
        config, ignored, policy_findings = load_with_ignored(config_path, topology_path)
    except (DefaultsConfigError, OSError, json.JSONDecodeError) as exc:
        print(f"dispatch-defaults: invalid config {config_path}: {exc}", file=sys.stderr)
        return 65

    if op == "validate":
        print(f"dispatch-defaults: {config_path} is valid")
        # Warnings never change the exit code: a valid file stays valid. They
        # exist because "valid" alone hid two weeks of a balanced-first decision
        # that never reached the user-owned file (2026-08-13 -> 2026-08-29).
        for warning in [*ignored, *policy_findings, *allocation_warnings(config, config_path)]:
            print(f"warning={warning}")
        return 0
    if op == "affinity":
        capability = _arg(rest, "--capability", "")
        stage = _arg(rest, "--stage", "")
        print(query_affinity(config, capability, stage))
        return 0
    if op == "owners":
        print(",".join(query_owners(config)))
        return 0
    if op == "policy-receipt":
        profile = _arg(rest, "--profile", "light")
        policy = query_profile_policy(config, profile)
        source = ("legacy-schema" if config.get("schema_version", 1) < 3 else
                  "derived-from-user-light" if profile == "balanced" and profile not in config["profiles"]
                  else "explicit")
        print(json.dumps({"config_path": config_path, "profile": profile,
                          "source": source, "policy": policy}, sort_keys=True))
        return 0
    if op == "policy":
        policy = query_profile_policy(config, _arg(rest, "--profile", "light"))
        print(json.dumps(policy, sort_keys=True))
        return 0
    if op == "allocation":
        # The shell selector reads these values; a dropped cell is named on its stderr.
        for warning in ignored:
            print(f"dispatch-defaults: warning={warning}", file=sys.stderr)
        allocation = query_allocation(config)
        print(f"strategy={allocation['strategy']}")
        print(f"window={allocation['window']}")
        print(f"usage_gate_used_percent={allocation['usage_gate_used_percent']}")
        print("depth_affinity=" + ",".join(f"{key}:{allocation['depth_affinity'][key]}" for key in sorted(allocation["depth_affinity"])))
        print(f"depth_affinity_weight={allocation['depth_affinity_weight']}")
        print(f"usage_headroom_exponent={allocation['usage_headroom_exponent']}")
        print("harness_order=" + ",".join(allocation["harness_order"]))
        if "owner_order" in allocation:
            print("owner_order=" + ",".join(allocation["owner_order"]))
        if allocation.get("harness_weights"):
            weights = allocation["harness_weights"]
            print("harness_weights=" + ",".join(f"{key}:{weights[key]}" for key in sorted(weights)))
        # Made-up scenes through the real selector: who would be picked and the card's line for it.
        scenes = []
        try:
            preview = allocation_preview(config, scenes=scenes)
        except Exception as exc:  # noqa: BLE001 -- the preview never fails the settings read
            preview, scenes = [f"preview=unavailable:{type(exc).__name__}"], []
        # The person's policy text, as read and beside each scene: shown only, never applied.
        try:
            preview += allocation_policy_lines(config, config_path, scenes)
        except Exception as exc:  # noqa: BLE001 -- the policy lines never fail the settings read
            preview.append(f"policy=unavailable:{type(exc).__name__}")
        for line in preview:
            print(line)
        return 0
    if op == "opencode-policy":
        print(query_opencode_policy(config))
        return 0
    if op == "confirmation-mode":
        print(query_confirmation_mode(config))
        return 0
    if op == "steward":
        policy = query_steward_policy(config)
        for key in ("child_permission_mode", "check_interval_seconds", "max_supervisors_per_repo"):
            print(f"{key}={policy[key]}")
        return 0

    print(f"dispatch-defaults: unknown operation {op!r}", file=sys.stderr)
    return 64


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
