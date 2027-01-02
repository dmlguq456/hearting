#!/usr/bin/env python3
"""Render the portable minimal worker bootstrap and deterministic type overlay."""

from __future__ import annotations

import functools
import hashlib
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import NamedTuple

from parent_next_directive import entrypoint
from route_form import (one_shot_owner, one_shot_review_node_ids, one_shot_review_nodes, one_shot_review_route,
                        one_shot_test_node)

WORKER_TYPES = ("owner", "stage", "review", "support", "frame")
UNIT_REF_RE = re.compile(r"^[a-z-]+/[a-z-]+$")
RESERVED_UNITS = ("_kernel/owner", "_kernel/resource")
ARTIFACT_PRODUCER_CYCLE_ENV = (
    "AGENT_ARTIFACT_CAMPAIGN_ID", "AGENT_ARTIFACT_CYCLE_ID", "AGENT_ARTIFACT_PRODUCER_ID",
    "AGENT_ARTIFACT_CYCLE_DIR", "AGENT_ARTIFACT_OUTPUT_DIR", "AGENT_RUNTIME_DIR",
)
_FRONTMATTER_RE = re.compile(r"\A---\n.*?\n---\n", re.DOTALL)
WORKER_KIND_TYPES = {
    "capability-owner": "owner",
    "pipeline-stage": "stage",
    "review-worker": "review",
    "map-worker": "support",
}
REVIEW_MARKERS = (
    "review",
    "reviewer",
    "verify",
    "verifier",
    "audit",
    "adversary",
    "perspective",
    "plan-check",
)
STAGE_NODE_CONTRACT = {
    "plan": "code-plan",
    "planning": "code-plan",
    "execute": "code-execute",
    "implementation": "code-execute",
    "test": "code-test",
    "verification": "code-test",
    "report": "code-report",
    "reporting": "code-report",
}

_REPO_ROOT = Path(__file__).resolve().parents[1]

# Reader-facing report gates whose format is specified outside their stage contract.
REPORT_CONTRACT_REFERENCES = {
    "lab-report": ("capabilities/autopilot-lab/references/eval-procedure.md",
                   "capabilities/autopilot-lab/references/data-contract.md"),
    "research-report": ("capabilities/autopilot-research/references/report-generation.md",),
    "draft-finalize": ("capabilities/autopilot-draft/references/pipeline-steps.md",),
    "audit-report": ("capabilities/audit/references/report-and-autofix.md",),
}

# Vocabulary a unit may declare under its optional `bootstrap:` frontmatter block.
BOOTSTRAP_MEMORY_TOPICS = {
    "report-format": "report 보고서 양식 format template layout style 문체 html 산출물 deliverable "
                     "figure 그림 시각화 table 표",
}
BOOTSTRAP_EXEMPLAR_KINDS = ("deliverable",)
BOOTSTRAP_STAGE_TYPES = ("stage", "review", "support")

# gate -> (HTML patterns, MD patterns) under <cycle>/artifacts, fixed depth, earlier wins.
DELIVERABLE_EXEMPLARS = {
    "lab-report": (
        ("report/index.html", "experiments/*/report/index.html", "experiments/*/report/report.html",
         "experiments/*/report.html", "experiments/*/html_report/index.html"),
        ("report/REPORT.md", "experiments/*/report/REPORT.md", "experiments/*/REPORT.md"),
    ),
    "code-report": ((), ("final_report.md", "plans/*/final_report.md", "plans/final_report.md")),
    "research-report": (("report/*.html", "research/*/report/*.html"),
                        ("report/*.md", "research/*/report/*.md")),
    "design-handoff": (("designs/05_handoff/*.html", "designs/*/05_handoff/*.html"),
                       ("designs/05_handoff/*.md", "designs/*/05_handoff/*.md")),
    "draft-finalize": (("documents/*/*.html",), ("documents/*/*.md",)),
    "audit-report": ((), ("reviews/audit-report.md",)),
}
_EXEMPLAR_MIN_BYTES = 1024
_MEMORY_BLOCK_MAX_BYTES = 6144


def profile_worker_type(root: Path, profile: str | None) -> str | None:
    """Read the single scalar needed from a profile without loading its full schema."""
    if not profile:
        return None
    path = root / "profiles" / f"{profile}.yaml"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    match = re.search(r"^worker_type:\s*([a-z-]+)\s*$", text, re.MULTILINE)
    return match.group(1) if match and match.group(1) in WORKER_TYPES else None


def resolve_worker_type(
    *,
    explicit: str | None,
    dispatch_depth: int,
    worker_role: str | None = None,
    route_node: str | None = None,
    profile_type: str | None = None,
) -> str:
    """Resolve one bootstrap type.

    Canonical route writers pass ``explicit`` from the topology node kind.
    ``worker_role`` remains a final legacy-reader fallback only; it is not a
    portable session-bootstrap field.
    """
    for candidate in (explicit, profile_type):
        if candidate:
            if candidate not in WORKER_TYPES:
                raise ValueError(f"invalid worker type: {candidate}")
            return candidate
    if dispatch_depth == 1:
        return "owner"
    signal = (route_node or "").lower()
    if any(marker in signal for marker in REVIEW_MARKERS):
        return "review"
    if signal:
        return "stage"
    # Compatibility for pre-worker_type commands and registry fixtures. New
    # writers must not use this branch.
    legacy_signal = (worker_role or "").lower()
    if any(marker in legacy_signal for marker in REVIEW_MARKERS):
        return "review"
    if legacy_signal:
        return "stage"
    return "support"


def worker_type_for_kind(kind: str) -> str:
    """Map portable topology kind to the one worker bootstrap overlay."""
    try:
        return WORKER_KIND_TYPES[kind]
    except KeyError as exc:
        raise ValueError(f"unsupported headless worker kind: {kind}") from exc


def unit_persona_path(root: Path, unit: str | None) -> Path | None:
    """Resolve a route node's unit ref to its catalog persona file.

    Reserved kernel refs (`_kernel/owner`, `_kernel/resource`) carry no catalog
    persona — the owner overlay / detached lifecycle is the contract — and an
    absent unit means a pre-unit route node. Both return None. A malformed or
    dangling catalog ref fails loud: silently dropping an assigned persona
    would dispatch a bare kernel worker.
    """
    if not unit or unit in RESERVED_UNITS:
        return None
    if not UNIT_REF_RE.match(unit):
        raise ValueError(f"invalid unit ref: {unit!r}")
    path = root / "roles" / "units" / f"{unit}.md"
    if not path.is_file():
        raise ValueError(f"unknown unit: {unit} (no roles/units/{unit}.md)")
    return path


def unit_persona_body(root: Path, unit: str | None, field: str | None = None) -> str | None:
    """Return the unit BODY as plain markdown (frontmatter stripped), or None.

    ``unit_field_reference`` fits it to the route's field: the field's fundamentals, and only that
    field's ``### 참고 — <field>`` sections. An unknown field returns the body as written."""
    path = unit_persona_path(root, unit)
    if path is None:
        return None
    text = path.read_text(encoding="utf-8")
    return unit_field_reference(root, _FRONTMATTER_RE.sub("", text, count=1).strip(), field)


_FIELD_NAME = r"[a-z][a-z0-9_-]{0,31}"
# One section may name several fields (``### 참고 — code, lab``): it is carried for each, written once.
_FIELD_SECTION_RE = re.compile(rf"^### 참고 — ({_FIELD_NAME}(?:, {_FIELD_NAME})*)[ \t]*$")
_REFERENCE_LAYER = "## 참고"


def field_fundamentals(root: Path, field: str | None) -> list[str]:
    """The lines of ``roles/fields/<field>.md``'s ``## Fundamentals`` list, each without its gloss
    and source numbers; ``[]`` for no field, ``other``, a missing page or any read failure.

    An item is ``- head sentence — gloss [source]``; an indented line after it continues it, so
    a wrapped item is joined before it is cut."""
    if not isinstance(field, str) or not _FIELD_LABEL_RE.match(field):
        return []
    try:
        text = (Path(root) / "roles" / "fields" / f"{field}.md").read_text(encoding="utf-8")
    except (OSError, ValueError):
        return []
    items, inside = [], False
    for line in text.splitlines():
        if line.startswith("## "):
            inside = line.startswith("## Fundamentals")
        elif inside and line.startswith("- "):
            items.append(line[2:].strip())
        elif inside and items and line[:1] in (" ", "\t") and line.strip():
            items[-1] += " " + line.strip()
    lines = []
    for item in items:
        head = item.split(" — ", 1)[0]
        lines.append(re.sub(r"\s*\[[^\]]*\]\s*$", "", head).strip())
    return [line for line in lines if line]


def unit_field_reference(root: Path, body: str, field: str | None) -> str:
    """Select a unit's reference for the route's field (R31).

    Every unit carries the field's fundamentals (``roles/fields/<field>.md``) just before
    ``## 참고``, or after a blank line at the end of a body without one; ``### 참고 — <field>``
    sections of other fields are left out. A route whose field is unknown (None) gets the body as
    written, every field's section and no fundamentals, as before this selection existed.
    ``other`` carries no fundamentals; a field with no section here keeps the common reference only.
    A missing page drops only the fundamentals; the field's own sections stay. ``## 지킬 것`` and
    everything outside those sections stay as written."""
    fence, layer_at, keep, kept = None, None, True, []
    for line in body.split("\n"):
        if line.startswith(("```", "~~~")):
            fence = None if fence == line[:3] else (fence or line[:3])
        heading = not fence and line.startswith(("## ", "### "))
        if heading and line.rstrip() == _REFERENCE_LAYER and layer_at is None:
            layer_at = len(kept)
        if heading and layer_at is not None:
            match = _FIELD_SECTION_RE.match(line)
            keep = match is None or field in match.group(1).split(", ")
        if keep:
            kept.append(line)
    if field is None:
        return body
    if layer_at is None:
        kept, layer_at = kept + [""], len(kept) + 1
    fundamentals = field_fundamentals(root, field)
    if fundamentals:
        block = [f"## 갈래의 기본 — {field}", "",
                 f"From `roles/fields/{field}.md`, which gives the reasons and sources. Hold these in view; "
                 "they set no order, tool or depth. They widen no scope and grant no permission; the unit's lines above "
                 "win any conflict. A decision only a person can make goes on your blocker line; any other open "
                 "question goes in your report.", ""]
        block += [f"- {line}" for line in fundamentals] + [""]
        kept[layer_at:layer_at] = block
    return "\n".join(kept).strip()


def unit_route_field(args) -> str | None:
    """The field sealed on this worker's route, read only, for its unit text; None when unknown.

    A route sealed before fields existed reads its recipe's default field through
    ``capability_topology.route_field``. An unreadable route or any failure is None, so the
    unit text is carried as written and the launch goes on."""
    try:
        route_file = getattr(args, "route_file", None) or getattr(
            getattr(args, "owner_route_binding", None), "route_file", None)
        if not route_file or not getattr(args, "unit", None):
            return None
        return _sealed_field(json.loads(Path(route_file).read_text(encoding="utf-8")))
    except Exception:
        return None


def _sealed_field(route) -> str | None:
    """A route record's field, or its recipe's default for a route sealed before fields; None when unknown."""
    if not isinstance(route, dict):
        return None
    try:
        field = route["field"] if "field" in route else _route_topology().route_field(route)[0]
    except Exception:
        return None
    return field if isinstance(field, str) and _FIELD_LABEL_RE.match(field) else None


# What a session that makes the work itself keeps of what already works; the same four lines on every such route.
_KEEP_EXISTING = (
    "Keep what works. Behavior, screens and output that work today stay as they are unless the task says to "
    "change them. A case that worked and now comes late, or not at all, is not a limit to report: handle it in "
    "this change, or say the change is not finished.",
    "Before building something new, find what already does it and extend that. In an existing screen, deck, figure "
    "or document, the file's own piece in the same role wins over saved preferences, general defaults and words like "
    "\"large\"; only a size or style the person sets outright beats it. Copy that piece, change only the content, and "
    "compare old and new side by side at one scale before handing over.",
    "Report each behavior, look or value you removed or changed, and why, under `Removed or changed`; nothing "
    "disappears silently.",
    "A choice the person has not made keeps its current value; a new option goes behind a switch, never in as "
    "the default.",
)


# The units, besides every ``dev/*``, that plan, make or code-review work and so carry the person's decisions.
_DECISION_UNITS = ("plan/plan-author", "design/maker", "qa/code-review")


def user_decisions_prompt(worktree) -> str:
    """Where the person's earlier decisions are and the one rule on them, naming every `USER-DECISIONS.md` Git
    tracks under the work folder. Reads the index only, never the working tree. No file, no Git or any failure
    is ``""``: the first instruction stays as it was and the launch goes on."""
    if not worktree:
        return ""
    try:
        import artifact_context
        done = subprocess.run(["git", "-C", str(worktree), "ls-files", "-z", "--", ":(glob)**/USER-DECISIONS.md"],
                              capture_output=True, env=artifact_context._readonly_git_env(), timeout=3, check=False)
        if done.returncode != 0:
            return ""
        names = dict.fromkeys(name for name in done.stdout.split(b"\0") if name)   # a conflicted file is listed per stage
        paths = [f"`{Path(worktree) / name.decode('utf-8')}`" for name in names]
    except Exception:
        return ""
    if not paths:
        return ""
    return (f"The user's earlier decisions are recorded in {', '.join(paths)}. Read the lines that cover what you "
            "touch. Where the task text you were given (work request, released task context, corrections or "
            "Assignment) differs from a decision there, keep the decision and name the mismatch in your report; "
            "where that text quotes the user's own newer words, follow those words. The same holds for the expected "
            "values of tests that guard a decision.\n\n")


def deck_prompt(args, task, *, already="") -> str:
    """`deck_values.prompt` on the task, the route's request and a later turn's, for an owner that makes the work and the design maker."""
    unit = getattr(args, "unit", None) == "design/maker"
    route_file = getattr(args, "route_file", None) or getattr(getattr(args, "owner_route_binding", None), "route_file", None)
    try:
        import deck_values
        route = json.loads(Path(route_file).read_text(encoding="utf-8"))
        if not unit and not (getattr(args, "worker_type", None) == "owner" and one_shot_owner(route)):
            return ""
        text = "\n".join([task, (route.get("work_request") or {}).get("text") or "", getattr(args, "continuation_text", None) or "",
                          owner_correction_prompt(args) if unit else ""])
        return deck_values.prompt(text, getattr(args, "worktree", None) or route["cwd"], deck_values.record_of(route),
                                  already=already, save=not getattr(args, "dry_run", False))
    except Exception:  # noqa: BLE001 -- the launch goes on without them
        return ""


def worker_decisions_prompt(args, task="") -> str:
    """`user_decisions_prompt` for a stage or unit worker that plans, makes or code-reviews, with the design maker's `deck_prompt`;
    ``""`` for any other. An owner that makes the work gets both through `maker_owner_prompt`."""
    unit = getattr(args, "unit", None) or ""
    if getattr(args, "worker_type", None) == "owner" or not (unit in _DECISION_UNITS or unit.startswith("dev/")):
        return ""
    return user_decisions_prompt(getattr(args, "worktree", None)) + (deck_prompt(args, task) if unit == "design/maker" else "")


def maker_owner_prompt(route, worktree=None, decks="") -> str:
    """For an owner that makes the route's work itself (it has no unit text): keep what exists, then the
    fundamentals of the route's field, the lines a unit gets, then the person's recorded decisions
    (`user_decisions_prompt`) and `decks`. ``""`` for a team route's owner, whose stages carry them. Text only."""
    if not one_shot_owner(route):
        return ""
    decisions = user_decisions_prompt(worktree)
    over = " and ".join(["the user's earlier decisions"] * bool(decisions) + ["the deck's own values"] * bool(decks))
    over = over and f", except over {over}, in the paragraph below this list"
    lines = ["Hold these in view while you make the work. They set no order, tool or depth, widen no scope and "
             f"grant no permission; the Assignment wins any conflict{over}. A decision only a person can make goes on "
             "your blocker line.", *(f"- {line}" for line in _KEEP_EXISTING)]
    field = _sealed_field(route)
    fundamentals = field_fundamentals(_REPO_ROOT, field)
    if fundamentals:
        lines += [f"Fundamentals of this route's field, {field} (reasons and sources: `roles/fields/{field}.md`):",
                  *(f"- {line}" for line in fundamentals)]
    return "\n".join(lines) + "\n\n" + decisions + decks


@functools.lru_cache(maxsize=1)
def _route_topology():
    """``tools/capability_topology.py``, loaded once by path (an old route's recipe field)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "worker_field_topology", _REPO_ROOT / "tools" / "capability_topology.py")
    topology = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(topology)
    return topology


_STANCE_LINE_RE = re.compile(r"^stance:[ \t]*(.*?)[ \t]*(?:#.*)?$", re.MULTILINE)


def unit_stance_text(root: Path, unit: str | None) -> str | None:
    """Return the review-stance text a unit's ``stance:`` ref names, or None.

    The ref resolves under ``roles/units/`` (catalog root first, then the unit's own
    folder). ``none``, an absent or unresolvable ref, or a file outside the catalog
    yields None so the persona body alone is rendered. The leading ``# `` title and
    ``>`` quote header are dropped; only the operational text remains.
    """
    try:
        path = unit_persona_path(root, unit)
        if path is None:
            return None
        front = _FRONTMATTER_RE.match(path.read_text(encoding="utf-8"))
        found = _STANCE_LINE_RE.search(front.group(0)) if front else None
        ref = found.group(1).strip("\"' ") if found else ""
        if not ref or ref == "none":
            return None
        units_dir = (root / "roles" / "units").resolve()
        for base in (units_dir, path.parent):
            target = (base / ref).resolve()
            if target.is_relative_to(units_dir) and target.is_file():
                lines = target.read_text(encoding="utf-8").strip().splitlines()
                while lines and (not lines[0].strip() or lines[0].startswith(("#", ">"))):
                    lines.pop(0)
                return "\n".join(lines).strip() or None
    except (OSError, ValueError):
        pass
    return None


_BOOTSTRAP_BLOCK_RE = re.compile(r"^bootstrap:[ \t]*(?:#.*)?\n((?:[ \t]+\S.*\n?)+)", re.MULTILINE)


def _declaration_value(raw: str):
    raw = re.sub(r"\s+#.*$", "", raw.strip()).strip()
    if raw.startswith("[") and raw.endswith("]"):
        return tuple(v.strip().strip("\"'") for v in raw[1:-1].split(",") if v.strip())
    return raw.strip("\"'")


@functools.lru_cache(maxsize=64)
def _parse_bootstrap_declaration(path: str, mtime_ns: int) -> dict:
    text = Path(path).read_text(encoding="utf-8")
    front = _FRONTMATTER_RE.match(text)
    block = _BOOTSTRAP_BLOCK_RE.search(front.group(0)) if front else None
    if not block:
        return {}
    found: dict = {}
    for line in block.group(1).splitlines():
        key, sep, value = line.strip().partition(":")
        if not sep or key.startswith("#"):
            continue
        parsed = _declaration_value(value)
        if key in ("memory", "gates"):
            parsed = parsed if isinstance(parsed, tuple) else ((parsed,) if parsed else ())
        elif key == "exemplar":
            parsed = parsed if isinstance(parsed, str) else ""
        else:
            continue
        if parsed:
            found[key] = parsed
    return found


def unit_bootstrap_declaration(root: Path, unit: str | None) -> dict:
    """Read a unit's optional flat ``bootstrap:`` frontmatter block; any failure is ``{}``.

    Only stdlib regex is used (no YAML on the dispatch hot path). Keys:
    ``memory`` (tuple), ``exemplar`` (str), ``gates`` (tuple); absent keys are omitted.
    """
    try:
        path = unit_persona_path(root, unit)
        if path is None:
            return {}
        return dict(_parse_bootstrap_declaration(str(path), path.stat().st_mtime_ns))
    except Exception:
        return {}


def artifact_cycle_environment(environ) -> dict[str, str]:
    """Carry the issued producer context; fill its deterministic output path."""
    values = {key: environ.get(key, "") for key in ARTIFACT_PRODUCER_CYCLE_ENV}
    if values["AGENT_ARTIFACT_CYCLE_DIR"] and not values["AGENT_ARTIFACT_OUTPUT_DIR"]:
        values["AGENT_ARTIFACT_OUTPUT_DIR"] = str(Path(values["AGENT_ARTIFACT_CYCLE_DIR"]) / "artifacts")
    return values


def _non_git_runtime_candidate(root: Path, values, source_root) -> str:
    """Choose the stable external runtime for a validated non-Git source."""
    import hashlib

    try:
        from dispatch_contract import stable_state_root

        state_root = stable_state_root(values)
        state_root_real = state_root.resolve(strict=False)
        runtimes_root = state_root / "project-runtimes"
        runtimes_root_real = runtimes_root.resolve(strict=False)
        digest = hashlib.sha256(str(root).encode("utf-8")).hexdigest()
        candidate = (runtimes_root / digest).resolve(strict=False)

        # A state override may itself contain legacy internal symlinks, but the
        # generated components must remain proper descendants of their namespace.
        if (not runtimes_root_real.is_relative_to(state_root_real)
                or runtimes_root_real == state_root_real
                or not candidate.is_relative_to(runtimes_root_real)
                or candidate == runtimes_root_real):
            return ""

        source = Path(source_root).expanduser().resolve(strict=False) if source_root else root.parent
        configured_home = Path(values.get("HOME") or Path.home()).expanduser().resolve(strict=False)
        home_source = source == configured_home and source != Path("/")
        managed_home_state = state_root_real.is_relative_to(configured_home)

        def overlaps(left: Path, right: Path) -> bool:
            return (left == right or left.is_relative_to(right) or right.is_relative_to(left))

        source_overlap = overlaps(candidate, source)
        home_default_exception = (home_source and managed_home_state
                                  and candidate.is_relative_to(runtimes_root_real)
                                  and candidate != runtimes_root_real)
        if ((source_overlap and not home_default_exception)
                or overlaps(candidate, root)):
            return ""
        if "releases" in candidate.parts or ".harness" in candidate.parts:
            return ""
        return str(candidate)
    except (OSError, RuntimeError, TypeError, ValueError):
        return ""


def runtime_dir_candidate(artifact_root, environ=None, *, repository_kind=None, source_root=None) -> str:
    """Purely resolve an optional runtime path; never create it here.

    The keyword context is optional so existing producer and helper callers
    retain the historical Git/unknown behavior.
    """
    import os
    values = os.environ if environ is None else environ
    try:
        root = Path(artifact_root).expanduser().resolve(strict=False)
        raw = values.get("AGENT_RUNTIME_DIR", "")
        legacy_default = (root.parent / ".agent_runtime").resolve(strict=False)
        generated_default = (_non_git_runtime_candidate(root, values, source_root)
                             if repository_kind == "non-git" else "")
        if raw:
            supplied = Path(raw).expanduser()
            if not supplied.is_absolute():
                return ""
            candidate = supplied.resolve(strict=False)
            # Nested dispatch inherits this generated default as an override.
            # Preserve exactly that path while keeping user overrides fenced.
            if candidate == legacy_default or (generated_default and candidate == Path(generated_default)):
                return str(candidate)
            home = Path.home().resolve(strict=False)
            project = root.parent
            source = Path(source_root).expanduser().resolve(strict=False) if source_root else project
            supplied_home = values.get("HOME")
            home_roots = {home}
            if supplied_home:
                configured_home = Path(supplied_home).expanduser()
                if configured_home.is_absolute():
                    home_roots.add(configured_home.resolve(strict=False))
            if (candidate == Path("/") or candidate == home or candidate == project
                    or candidate.is_relative_to(root) or candidate.is_relative_to(project)
                    or any(candidate == boundary or candidate.is_relative_to(boundary)
                           or boundary.is_relative_to(candidate)
                           for boundary in home_roots)
                    or candidate == source or candidate.is_relative_to(source)
                    or source.is_relative_to(candidate)):
                return ""
            if "releases" in candidate.parts or ".harness" in candidate.parts:
                return ""
            return str(candidate)
        if repository_kind == "non-git":
            return generated_default
        return str(root.parent / ".agent_runtime")
    except (OSError, RuntimeError, TypeError, ValueError):
        return ""


RAW_DATA_ROOT_KEY = "raw_data_root"
RAW_DATA_DIRS_MADE: set[str] = set()  # project folders this launch process made; its attempt row says so


def raw_data_root_setting(environ=None) -> str:
    """The `raw_data_root:` line of the user's compute-hosts.yaml, or "".

    The data folder is one user value, written once beside the compute-host
    paths it shares (`COMPUTE_HOSTS_CONFIG` or the XDG path compute-hosts.py
    reads). Only this top-level line is read; the inventory's own state
    (template, invalid hosts) never matters here and nothing ever raises.
    """
    values = os.environ if environ is None else environ
    try:
        override = values.get("COMPUTE_HOSTS_CONFIG", "")
        if override:
            path = Path(override).expanduser()
        else:
            config_home = values.get("XDG_CONFIG_HOME", "")
            if not config_home or not Path(config_home).is_absolute():
                config_home = str(Path(values.get("HOME") or Path.home()) / ".config")
            path = Path(config_home) / "hearting" / "compute-hosts.yaml"
        if path.is_symlink() or not path.is_file():
            return ""
        text = path.read_text(encoding="utf-8")
    except (OSError, RuntimeError, UnicodeError, ValueError):
        return ""
    for line in text.splitlines():
        key, colon, value = line.partition(":")
        if colon and key == RAW_DATA_ROOT_KEY:
            value = value.split(" #", 1)[0].strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            return value
    return ""


def raw_data_project_dirs(artifact_root, setting: str) -> list[Path]:
    """Where this repository's raw data may lie, links resolved: the first is its place, whether it is there or not.

    That is `<project>/assets/raw/<repository>` for a repository at `<project>/code/<repository>` beside a folder
    `<project>/assets`; what was written before may still be in `<raw_data_root>/<repository>`, the one place of
    every other repository. The part below the root is the same, so a record stays true when the folder moves."""
    repository = Path(os.path.realpath(Path(artifact_root).expanduser())).parent
    places = [Path(os.path.realpath(setting)) / repository.name]
    assets = repository.parent.parent / "assets"
    if repository.parent.name == "code" and os.path.isdir(assets):
        places.insert(0, Path(os.path.realpath(assets / "raw")) / repository.name)
    return places


def cycle_raw_data_dir(raw_data_dir, artifact_root, cycle_dir) -> str:
    """Where one cycle's raw data belongs: the cycle's own path below the artifact root, below `raw_data_dir`.

    An execution cycle (`.../_internal/executions/<cycle>`) follows the same rule. Nothing is looked
    up or created below `raw_data_dir`; "" without one, or for a folder outside the artifact root."""
    try:
        inner = Path(os.path.realpath(cycle_dir)).relative_to(os.path.realpath(artifact_root))
    except (OSError, TypeError, ValueError):
        return ""
    return str(Path(raw_data_dir) / inner) if raw_data_dir and inner.parts else ""


def raw_data_dir_resolution(artifact_root, runtime_dir, environ=None, *, source_root=None) -> tuple[str, str]:
    """`(path, reason)`: the first of `raw_data_project_dirs` when usable, else `runtime_dir` unchanged.

    The project is the directory that holds the resolved artifact root, the
    same directory that names the runtime home, so linked names of one project
    share one folder. A missing, invisible, unwritable or overlapping location
    falls back without a question or a gate; the reason says which one, so the
    launcher can show it. Reasons: `configured` (the folder is used),
    `not-configured`, `setting-invalid`, `root-unusable`,
    `project-folder-unusable`, `overlap`, `error`. Never creates anything.
    """
    fallback = runtime_dir or ""
    setting = raw_data_root_setting(environ)
    if not setting:
        return fallback, "not-configured"
    try:
        if not Path(setting).is_absolute():
            return fallback, "setting-invalid"
        candidate, *others = raw_data_project_dirs(artifact_root, setting)
        root = candidate.parent
        # A launch makes `assets/raw`; the user's own root has to be there.
        there = root.parent if others and not os.path.lexists(root) else root
        if not there.is_dir() or not os.access(there, os.W_OK | os.X_OK):
            return fallback, "root-unusable"
        project = Path(os.path.realpath(Path(artifact_root).expanduser())).parent
        if project.name in ("", ".", ".."):
            return fallback, "project-folder-unusable"
        if candidate.is_symlink() or (candidate.exists() and (
                not candidate.is_dir() or not os.access(candidate, os.W_OK | os.X_OK))):
            return fallback, "project-folder-unusable"
        values = os.environ if environ is None else environ
        homes = {Path(os.path.realpath(Path.home()))}
        if values.get("HOME"):
            homes.add(Path(os.path.realpath(values["HOME"])))
        source = Path(os.path.realpath(source_root)) if source_root else project

        def overlaps(left: Path, right: Path) -> bool:
            return left == right or left.is_relative_to(right) or right.is_relative_to(left)

        # Never home, a folder holding it or a hidden path below it (`.config`, `.local`, ...), project or source.
        if (candidate == Path("/") or root in homes or any(
                home.is_relative_to(candidate) or candidate.is_relative_to(home)
                and any(part.startswith(".") for part in candidate.relative_to(home).parts) for home in homes)
                or overlaps(candidate, project) or overlaps(candidate, source)
                or "releases" in candidate.parts or ".harness" in candidate.parts):
            return fallback, "overlap"
        return str(candidate), "configured"
    except (OSError, RuntimeError, TypeError, ValueError):
        return fallback, "error"


def raw_data_dir_candidate(artifact_root, runtime_dir, environ=None, *, source_root=None) -> str:
    """The path of `raw_data_dir_resolution`: the project folder, else `runtime_dir` unchanged."""
    return raw_data_dir_resolution(artifact_root, runtime_dir, environ, source_root=source_root)[0]


def prepare_raw_data_dir(candidate: str, runtime_dir: str) -> str:
    """Create only the project folder below an existing raw root; else `runtime_dir`."""
    if not candidate or candidate == runtime_dir:
        return runtime_dir or ""
    try:
        path = Path(candidate)
        existed = path.is_dir()
        path.mkdir(exist_ok=True)  # the root itself is never created here
        if not existed and not set(candidate) & set(",\t\r\n"):  # a registry row cannot hold these
            RAW_DATA_DIRS_MADE.add(str(path))
        if path.is_symlink() or not path.is_dir():
            return runtime_dir or ""
        return str(path)
    except (OSError, RuntimeError, TypeError, ValueError):
        return runtime_dir or ""


def prepare_runtime_dir(candidate: str) -> str:
    """Create only the optional runtime root and its private ignore marker."""
    if not candidate:
        return ""
    try:
        path = Path(candidate).resolve(strict=False)
        if not path.is_absolute() or path == Path("/") or path == Path.home().resolve(strict=False):
            return ""
        path.mkdir(parents=True, exist_ok=True)
        if not path.is_dir():
            return ""
        marker = path / ".gitignore"
        if not marker.exists() and not marker.is_symlink():
            _publish_runtime_marker(marker)
        if _read_runtime_marker(marker) != _RUNTIME_MARKER:
            return ""
        return str(path)
    except (OSError, RuntimeError, TypeError, ValueError):
        return ""


_RUNTIME_MARKER = b"*\n"
# Without hard links the marker is visible empty between its exclusive create
# and its fill; a reader re-reads such a prefix for at most this long.
_RUNTIME_MARKER_SETTLE_SECONDS = 0.5


def _publish_runtime_marker(marker: Path) -> None:
    """Publish the marker, never over an existing file.

    `write_bytes` creates the file before it fills it. A second launcher
    preparing the same root at that moment read an empty marker, took it for
    a foreign one and launched without its runtime root. A hard link makes
    the whole file appear at once.
    """
    temporary = marker.with_name(f".gitignore.{os.getpid()}.{os.urandom(6).hex()}.tmp")
    temporary.write_bytes(_RUNTIME_MARKER)
    try:
        os.link(temporary, marker)
    except FileExistsError:
        pass  # Another launcher published it first; the caller reads it back.
    except OSError:
        # Without hard links (EXDEV, EPERM, ENOTSUP...) an exclusive create is
        # the only portable step that never replaces a marker another
        # launcher published after the last look (a rename did, and took that
        # root as its own). It is filled right after; `_read_runtime_marker`
        # waits out the instant it is still empty.
        try:
            descriptor = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
        except FileExistsError:
            pass
        else:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(_RUNTIME_MARKER)
    finally:
        temporary.unlink(missing_ok=True)


def _read_runtime_marker(marker: Path) -> bytes | None:
    """Read the marker; a prefix of `*\\n` is re-read briefly, never rewritten.

    A launcher still filling the marker shows it empty (or `*`) for an
    instant; that is not a foreign marker. One left that way past the bound
    (its writer died between create and fill) is returned as is, so the root
    is refused and the marker stays for whoever made it.
    """
    deadline = time.monotonic() + _RUNTIME_MARKER_SETTLE_SECONDS
    while True:
        if marker.is_symlink() or not marker.is_file():
            return None
        content = marker.read_bytes()
        if (content == _RUNTIME_MARKER or not _RUNTIME_MARKER.startswith(content)
                or time.monotonic() >= deadline):
            return content
        time.sleep(0.005)


def artifact_context_prompt(environ) -> str:
    values = artifact_cycle_environment(environ)
    output = values["AGENT_ARTIFACT_OUTPUT_DIR"]
    if not output:
        return ""
    runtime = values.get("AGENT_RUNTIME_DIR", "")
    raw = environ.get("AGENT_RAW_DATA_DIR", "")
    separate = raw not in ("", runtime)
    # Whole paths, ready to copy: below the raw data root the cycle's folder is the one its first close
    # reads (§47 D-138); without a root it is the same path below the runtime dir, so no two cycles share one.
    folder = cycle_raw_data_dir(raw or runtime, environ.get("AGENT_ARTIFACT_ROOT", ""),
                                values["AGENT_ARTIFACT_CYCLE_DIR"] or Path(output).parent)
    # What this stage throws away stays off the shared runtime dir; the shell must stand outside it to remove it.
    keep = "external checkouts kept for later work"
    scratch = ("a repository copy or test folder only this stage uses in `mktemp -d`, removed by the same command, "
               "pass or fail (if several commands share it, enter it only as `(cd … && …)` and remove it in the "
               "last one)")
    if not runtime:
        runtime_line = ""
    elif not separate:
        # No separate raw place: say so, with the launcher's reason when it gave one.
        source = environ.get("AGENT_RAW_DATA_SOURCE", "")
        why = f"no raw_data_dir: {source}" if source else "no raw_data_dir"
        place = (f"{keep} under runtime_dir; {scratch}; raw results under {folder} (this cycle's folder); "
                 f"checkpoints under {runtime}/experiments/<slug>/runs/<run>/ckpt/ ({why}; the close lists no raw "
                 "files here, so write their paths in run.json)" if folder
                 else f"{keep}, checkpoints, raw results under runtime_dir ({why}); {scratch}")
        runtime_line = (f"- runtime_dir: {runtime}\n"
                        f"- Put environments, caches, {place}; keep reports and provenance in artifacts.\n")
    else:
        place = (f"raw results under {folder} (this cycle's folder in raw_data_dir); checkpoints under "
                 f"{raw}/experiments/<slug>/runs/<run>/ckpt/" if folder
                 else f"checkpoints and raw results under raw_data_dir ({raw})")
        runtime_line = (f"- runtime_dir: {runtime}\n"
                        f"- Put environments, caches, {keep} under runtime_dir; {scratch}; "
                        f"{place}; reports and summaries in artifacts.\n")
    return (f"- artifact_cycle_id: {values['AGENT_ARTIFACT_CYCLE_ID']}\n"
            f"- artifact_output_dir: {output}\n"
            f"{runtime_line}"
            "- Resolve relative artifact paths beneath artifact_output_dir; write links inside a document relative to that document.\n")


class NodeScope(NamedTuple):
    """A route node's declared scope, resolved to one absolute directory (or
    stated as unresolved, never guessed).

    A plain dataclass here breaks under `importlib.util.spec_from_file_location`
    + `exec_module` loading that never registers this module in `sys.modules`:
    `dataclass()` resolves string annotations via `sys.modules[cls.__module__]`
    and crashes with AttributeError when that lookup is None
    (tools/capability_topology.test.py loads this file that way). NamedTuple
    needs no such lookup and stays immutable and attribute-accessed the same way.
    """
    output_dir: str | None
    worktree_dir: str | None
    outputs: tuple[str, ...]
    write_scope: tuple[str, ...]
    source: str  # "env" | "producer-binding" | "unbound"


# What a code route seals for its one-shot owner: its source, the cycle's plans and,
# since the recipe also publishes its spec, the cycle's spec. Both sealed forms widen.
_ONE_SHOT_REPORTING_SCOPE = frozenset({"source-scoped", "plans/<cycle>/**"})
_ONE_SHOT_SEALED_SCOPE = _ONE_SHOT_REPORTING_SCOPE | {"spec/**"}


def _one_shot_reporting_scope(write_scope) -> bool:
    return _ONE_SHOT_REPORTING_SCOPE <= set(write_scope) <= _ONE_SHOT_SEALED_SCOPE


def resolve_node_scope(
    route, node_id: str | None, environ, *, parent_attempt_id: str | None = None,
    route_file: str | Path | None = None, source_worktree: str | Path | None = None,
    source_worktree_verified: bool = False,
) -> NodeScope:
    """One resolver for "what is this node's write scope, as an absolute path".

    Node ranges are declared cycle-relative (`capabilities/autopilot-spec.md`,
    `hooks/artifact-guard.sh`). A route-bound worker's own cycle environment
    names the open cycle directly; a worker launched without that environment
    (observed 2026-09-08: a depth-2 spec worker with only `artifact_root` in
    its prompt) falls back to the owning attempt's read-only producer binding.
    Neither source available means the caller must say so, not guess a
    root-relative path that the write oracle then refuses.
    """
    # Sealed routes go through the shared resolver. Keep the small legacy
    # projection below for pre-route callers and minimal import fixtures only.
    if route.get("route_id") and route.get("route_hash") and route.get("artifact_root"):
        import artifact_context
        context = artifact_context.resolve_context(
            environ=environ, route=route, node_id=node_id,
            parent_attempt_id=parent_attempt_id,
            route_file=route_file,
            explicit=({"source_worktree": source_worktree,
                       "source_worktree_verified": source_worktree_verified}
                      if source_worktree is not None else None),
        )
        node = context.node
        outputs = tuple((node or {}).get("outputs", []))
        write_scope = tuple((node or {}).get("write_scope", []))
        if (route.get("capability") == "autopilot-code"
                and one_shot_owner(route) and node_id == "one-shot"
                and (node or {}).get("kind") == "capability-owner"
                and (node or {}).get("unit") == "_kernel/owner"
                and _one_shot_reporting_scope(write_scope)):
            write_scope = ("source-scoped", "**")
        has_matching_env = bool(context.cycle_record and environ.get("AGENT_ARTIFACT_OUTPUT_DIR")) and all(
            not environ.get(key) or environ.get(key) == expected
            for key, expected in (
                ("AGENT_ARTIFACT_CYCLE_ID", context.cycle_record.get("cycle_id")),
                ("AGENT_ARTIFACT_CAMPAIGN_ID", context.cycle_record.get("campaign_id")),
                ("AGENT_ARTIFACT_PRODUCER_ID", context.cycle_record.get("producer_id")),
            )
        ) and not context.inherited_cycle_mismatch
        source = ("env" if has_matching_env else
                  "producer-binding" if context.output_dir else "unbound")
        return NodeScope(
            str(context.output_dir) if context.output_dir else None,
            str(context.source_worktree) if context.source_worktree else None,
            outputs, write_scope, source,
        )

    node = None
    if node_id:
        node = next((n for n in route.get("nodes", []) if n.get("id") == node_id), None)
    outputs = tuple((node or {}).get("outputs", []))
    write_scope = tuple((node or {}).get("write_scope", []))
    if (route.get("capability") == "autopilot-code"
            and one_shot_owner(route)
            and node_id == "one-shot" and (node or {}).get("kind") == "capability-owner"
            and (node or {}).get("unit") == "_kernel/owner"
            and _one_shot_reporting_scope(write_scope)):
        # The one-shot owns the approved deliverables in this cycle; plans is
        # its reporting default. Retain the sealed route's bytes and identity.
        write_scope = ("source-scoped", "**")
    env_output_dir = artifact_cycle_environment(environ)["AGENT_ARTIFACT_OUTPUT_DIR"]
    if env_output_dir:
        return NodeScope(env_output_dir, str(Path(route["cwd"]).resolve()) if route.get("cwd") else None,
                         outputs, write_scope, "env")
    artifact_root = route.get("artifact_root")
    route_id = route.get("route_id")
    if parent_attempt_id and artifact_root and route_id:
        import artifact_producer
        import dispatch_terminal_commit
        try:
            binding = dispatch_terminal_commit.load_producer_binding(
                artifact_root=Path(artifact_root), route_id=route_id,
                owner_attempt_id=parent_attempt_id,
            )
            record = binding.binding or {}
            campaign_id, cycle_id = record.get("campaign_id"), record.get("cycle_id")
            if campaign_id and cycle_id:
                cdir = artifact_producer.cycle_dir(Path(artifact_root), campaign_id, cycle_id)
                return NodeScope(str(cdir / "artifacts"),
                                 str(Path(route["cwd"]).resolve()) if route.get("cwd") else None,
                                 outputs, write_scope, "producer-binding")
        except (dispatch_terminal_commit.TerminalCommitError, artifact_producer.ProducerError):
            pass
    return NodeScope(None, str(Path(route["cwd"]).resolve()) if route.get("cwd") else None,
                     outputs, write_scope, "unbound")


def _resolved_paths(output_dir: str, paths) -> list[str]:
    import artifact_context
    return artifact_context.render_outputs(output_dir, paths)


def route_node_commit_expected(route, node_id: str | None, worker_type: str,
                              *, subsession_id: str | None = None,
                              stage_authority: int = 1) -> bool:
    """Read the sealed route's commit policy without inferring it from depth."""
    from route_authority import subsession_launch
    if worker_type != "stage" or subsession_launch(subsession_id, stage_authority) or not node_id:
        return False
    node = next((n for n in route.get("nodes", []) if n.get("id") == node_id), None)
    return bool(node and node.get("commit_expected") is True)


def stage_commit_enabled(args) -> bool:
    """Normalize the shared commit policy before adapters project permissions.

    Route-bound launches use the sealed node, never a trailing legacy value.
    Route-free fixtures retain their legacy input. Slices have no commit
    authority on either path; adapters do not interpret sealed node fields.
    """
    worker_type = getattr(args, "worker_type", None)
    subsession_id = getattr(args, "subsession_id", None)
    authority = getattr(args, "stage_authority", 1)
    from route_authority import subsession_launch
    if worker_type != "stage" or subsession_launch(subsession_id, authority):
        return False
    route_path = getattr(args, "route_file", None)
    node_id = getattr(args, "route_node", None)
    if route_path and node_id:
        try:
            route = json.loads(Path(route_path).read_text(encoding="utf-8"))
            return route_node_commit_expected(route, node_id, worker_type,
                subsession_id=subsession_id, stage_authority=authority)
        except (OSError, ValueError, TypeError, AttributeError):
            return False
    return bool(getattr(args, "commit_expected", False))


def _resolved_write_scopes(scope: NodeScope) -> tuple[list[str], list[str]]:
    """Resolve repository mutation vocabulary separately from artifact scopes."""
    import artifact_context
    artifact, source = [], []
    for value in scope.write_scope:
        path = Path(value)
        if path.is_absolute():
            (source if scope.worktree_dir and path.is_relative_to(scope.worktree_dir) else artifact).append(str(path))
        elif artifact_context.classify_scope(value) == "source" and value in (
                "source-scoped", "source/**", "source-alternative/**"):
            source.append(str(Path(scope.worktree_dir) / "**") if scope.worktree_dir else value)
        elif artifact_context.classify_scope(value) == "source":
            source.append(str(Path(scope.worktree_dir) / value) if scope.worktree_dir else value)
        elif artifact_context.classify_scope(value) == "target":
            artifact.append(value)
        elif scope.output_dir:
            artifact.append(str(Path(scope.output_dir) / value))
        else:
            artifact.append(value)
    return artifact, source


def input_sources_prompt(route, node_id) -> str:
    """The inputs compose filled from an earlier cycle (`input_sources`), as absolute paths to read."""
    node = next((n for n in route.get("nodes") or [] if n.get("id") == node_id), None) if node_id else None
    sources = (node or {}).get("input_sources")
    if not isinstance(sources, dict) or not sources or not route.get("artifact_root"):
        return ""
    rows = [f"{name}={Path(route['artifact_root']) / source['path']}" for name, source in sources.items()
            if isinstance(source, dict) and isinstance(source.get("path"), str)]
    return ("Inputs from an earlier cycle (read them; they are not this cycle's outputs): "
            + ", ".join(rows) + "\n") if rows else ""


def run_outputs_prompt(route, node_id) -> str:
    """Said after the scope to a stage that runs an experiment: the scope is about the stage's records, not about
    what the run writes (a smoke stopped before it ran, its raw folder being outside the scope)."""
    from execution_access import compute_execution_scope
    if not node_id or not compute_execution_scope(route, node=node_id, owner=False):
        return ""
    return ("This scope is for the stage's own records. What the run writes (raw results, checkpoints, logs) goes to the "
            "folder its spec or the request names for it, else to the raw results folder above. That folder lying outside "
            "this scope, or not being the one above, is no reason to stop.\n")


def node_scope_prompt(scope: "NodeScope", route=None, route_file=None) -> str:
    import artifact_context
    artifact_scope, source_scope = _resolved_write_scopes(scope)
    if scope.output_dir:
        outputs = _resolved_paths(scope.output_dir, scope.outputs)
    else:
        outputs = list(scope.outputs)
    lines = ["This node's declared scope:",
             f"outputs={json.dumps(outputs, ensure_ascii=False)}",
             f"artifact_write_scope={json.dumps(artifact_scope, ensure_ascii=False)}"]
    if "**" in scope.write_scope:
        lines.append("Cycle-wide artifact scope covers only the approved task's deliverables, not other work or cycles.")
    if source_scope:
        lines.append(f"worktree_source_scope={json.dumps(source_scope, ensure_ascii=False)}")
    route = route or {}
    if "render-output" in scope.write_scope:
        render_node = not route or any("render/" in output for output in scope.outputs)
        if render_node:
            lines.append(f"render_root={scope.worktree_dir or 'unresolved'}. Render into the project's own output folder "
                         "(out/ or build/ as the task names it) and reuse its cache; do not copy the folder. "
                         "Tracked source stays read-only; keep notes and stills in the cycle records.")
        elif route.get("capability") != "autopilot-research" or route.get("delivers") == "deliverable":
            lines.append(f"project_output_root={scope.worktree_dir or 'unresolved'}. When the request names a "
                         "project path for this result, or the project already keeps this kind of result in a folder, "
                         "write the result there as well unless that path is tracked source (tracked source stays "
                         "read-only; record it with \"applied\": false and a code task approved to replace it applies it), "
                         "and name it in `target.json` in your output folder ({\"path\": …, \"from\": <cycle copy>}); "
                         "otherwise keep it only in the cycle outputs. Keep records and drafts in the cycle.")
    if route.get("capability") == "autopilot-code" and any(
            artifact_context.classify_scope(value) == "source" for value in scope.write_scope):
        for item in route.get("applies") or []:
            if not isinstance(item, dict):
                continue
            path, copy, digest = item.get("path"), item.get("copy"), item.get("sha256")
            if copy is None:
                lines.append(f"Approved to replace `{path}`, but the previous cycle has no completed copy for it: report instead of guessing.")
            else:
                lines.append(f"Approved to replace `{path}` with the bytes of the cycle copy `{copy}` (sha256 `{digest}`): "
                             f"first run `hearting run deliverables apply-check --route {shlex.quote(str(route_file)) if route_file else '<route file>'}`; "
                             "if it reports a mismatch, do not replace — report instead of guessing. Make the replacement "
                             "in this work tree as a normal edit. If Git changes the stored bytes of this path "
                             "(text/eol normalization, clean filters), the results list will ask a person to confirm.")
    for item in route.get("chosen") or []:
        if not isinstance(item, dict):
            continue
        line = (f"The person chose this design: `{item.get('path')}` (sha256 `{item.get('sha256')}`). "
                "Build from it; do not decide the look again.")
        if item.get("match") == "changed-after-completion":
            finished = str(item.get("completed_sha256") or "unknown")[:12]
            current = str(item.get("sha256") or "unknown")[:12]
            line += (f" It now differs from the finished design result (finished `{finished}`, now `{current}`); "
                     "build from it as it is now and say so in your report — the results list keeps it waiting for confirmation.")
        elif item.get("match") == "unverified":
            line += " It could not be checked against the finished design result; the results list keeps it waiting for confirmation."
        lines.append(line)
    if "target-artifact" in scope.write_scope:
        lines.append(f"project_document_root={scope.worktree_dir or 'unresolved'}. "
                     "Keep the document at the user's stated project path from the first draft; "
                     "otherwise place it directly under this project root without another question. "
                     "Keep plans, reviews and pre-change copies in the cycle records, recording "
                     "the target path and content version. The target alias does not authorize unrelated source edits.")
    elif artifact_scope and scope.output_dir:
        if not source_scope:
            lines.append("Source is read-only; declared artifact outputs remain writable. Save them locally before any optional artifact sink.")
    if not scope.output_dir:
        lines.append("Cycle is unbound (no open cycle is bound); do not write durable artifacts under the artifact root.")
    if not scope.worktree_dir and ("source/**" in scope.write_scope or "source-alternative/**" in scope.write_scope
                                   or any(path.startswith("tests/") for path in scope.write_scope)):
        lines.append("The worktree source root is unresolved; do not guess its path.")
    return " ".join(lines) + "\n"


def reopened_output_prompt(args, route, scope: "NodeScope") -> str:
    """Name the revision path of a reopened node's single output (`dispatch_contract.reopened_output_path`)."""
    node = next((row for row in route.get("nodes", []) if row.get("id") == getattr(args, "route_node", None)), None)
    if node is None or not scope.output_dir:
        return ""
    import dispatch_contract
    path = dispatch_contract.reopened_output_path(route, node, getattr(args, "jobs_path", None), scope.output_dir)
    if not path:
        return ""
    return (f"This node is run again and its output {Path(scope.output_dir) / node['outputs'][0]} still holds the earlier, "
            f"historical result. Write this run's result to {path} instead, beside it, and pass that path to "
            "`complete --evidence`; do not overwrite the earlier file.\n")


HANDED_OVER_LINE = "handed-over: `<exact command>` (reason: <why it cannot run here>)"


def completion_scope_prompt() -> str:
    """Keep procedure defaults subordinate to the approved request and node scope.

    One completion rule for every worker: a producing stage runs the checks its own
    environment can run (a failed one is a FAIL), and a check that environment cannot
    run is handed over in its artifact instead of blocking it.
    """
    return (
        "Completion precedence:\n"
        "Complete feasible remaining duties in the recorded request within the "
        "approved endpoint and this node's assigned scope. Quick examples, concise "
        "reports, and role or intensity defaults do not replace requested "
        "investigation, deliverables, or verification. Stop at an approved report "
        "endpoint; a bounded stage completes only its assigned portion and leaves "
        "deferred stages to their owners. A stage that produces the work runs the "
        "checks its environment can run, and one that ran and failed is a FAIL, not a "
        "handed-over check. A check your environment cannot run (sandbox, "
        "network, host or hardware limits) goes in your artifact as the line "
        f"{HANDED_OVER_LINE}; it is not an unfinished duty of a stage that "
        "produces the work, and the verification stage or owner runs it. If assigned "
        "work remains unfinished or blocked, report it with the existing outcome "
        "semantics instead of presenting the whole request as complete.\n\n"
    )


def sealed_intent_prompt(args) -> str:
    """The route's start intent, for routes without a frame release: the owner, whose assignment is the
    request, gets its lines; every other worker gets the request itself (WORKFLOW §0.4)."""
    binding = getattr(args, "owner_route_binding", None)
    route_file = getattr(args, "route_file", None) or getattr(binding, "route_file", None)
    if not route_file:
        return ""
    try:
        route = json.loads(Path(route_file).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return ""
    if route.get("route_id") != (getattr(args, "route_id", None) or getattr(binding, "route_id", None)):
        return ""
    import work_intent
    if getattr(args, "worker_type", None) == "owner":
        return work_intent.prompt_block(route)
    return work_intent.request_block(route, getattr(args, "route_node", None))


def owner_correction_prompt(args, *, caller=None) -> str:
    """Render input for a child of the exact registered route owner."""
    from dispatch_completion_join import JoinContractError, exact_attempt_row
    from dispatch_owner_input import child_correction_text
    from dispatch_replacement import _directory, launch_input
    from owner_route_binding import CURRENT_ROUTE_STATUSES, NODE_BOUND_ROUTE_STATUS, current_owner_route

    jobs = getattr(args, "jobs_path", None) or getattr(args, "jobs", None)
    attempt = caller or getattr(args, "parent_attempt_id", None)
    if not jobs or not attempt:
        return ""
    jobs = Path(jobs)
    try:
        owner = exact_attempt_row(jobs, attempt)
        meta = owner.metadata
        if (owner.status not in {"open", "running"} or meta.get("launch_started") != "1"
                or (meta.get("worker_type"), meta.get("dispatch_depth")) != ("owner", "1")):
            return ""
        # A solo owner has no binding record: its row names the route (`current_owner_route`).
        binding, status = current_owner_route(jobs, owner_attempt_id=attempt)
        if not binding or status not in CURRENT_ROUTE_STATUSES | {NODE_BOUND_ROUTE_STATUS}:
            return ""
        if caller:
            from dispatch_contract import _parent_liveness_evidence
            if (Path(owner.raw.split("\t")[3]).resolve() != Path(args.worktree).resolve()
                    or not _parent_liveness_evidence(jobs, meta)[0]):
                return ""
        elif (binding.route_id, binding.route_hash) != (args.route_id, getattr(args, "route_hash", None)):
            return ""
    except (JoinContractError, OSError, ValueError):
        return ""
    refs = []
    if meta.get("replacement_input_digest"):
        try:
            refs = launch_input(jobs, attempt, meta).get("correction_refs", [])
        except (OSError, ValueError):
            refs = [[str(_directory(jobs) / "inputs" / f"{attempt}.json"), "", ""]]
    return child_correction_text(jobs, attempt, meta, refs)


def released_task_prompt(args) -> str:
    """Carry the same released task across owner/stage and runtime boundaries.

    This consumes the existing gate journal, not an owner's copied prompt or
    a directory picked by recency. Launch authority remains with the gate.
    Rendering the recorded answers also works when no plan/intent file was
    passed by the conductor. Explicit per-stage assignments remain separate.
    """
    if getattr(args, "worker_type", None) == "frame":
        return ""
    binding = getattr(args, "owner_route_binding", None)
    route_id = getattr(args, "route_id", None) or getattr(binding, "route_id", None)
    if not route_id:
        return ""
    corrections = owner_correction_prompt(args) if getattr(args, "worker_type", None) != "owner" else ""
    import frame_interview as interview
    import workflow_state as workflow

    jobs = getattr(args, "jobs", None)
    if jobs is not None and not Path(jobs).expanduser().exists():
        return sealed_intent_prompt(args) + corrections  # A preview may have no recorded release.
    ledger = workflow.WorkflowLedger(route_id, jobs=jobs)
    resolution = workflow.human_gate_resolution(ledger.journal(), "frame-review")
    if resolution["status"] != "proceed" or not resolution.get("interview"):
        # No release on this route (a leg, quick or staged route): the intent sealed at start.
        return sealed_intent_prompt(args) + corrections
    artifact = str(resolution.get("artifact") or "")
    try:
        source = Path(artifact)
        if not source.is_absolute():
            raise ValueError("recorded interview path is not absolute")
        value = json.loads(source.read_text(encoding="utf-8"))
        if value.get("route_id") != route_id:
            raise ValueError("recorded interview belongs to a different route")
        answers = interview.recorded_answer_context(resolution.get("answers"), resolution.get("actor_kind"))
        errors = interview.validate_answers(value, answers)
        if errors:
            raise ValueError("; ".join(errors[:3]))
        value = {**value, "self_path": artifact}
        intent = interview.render_intent(
            value, answers, now=str(resolution.get("resolved_at") or "")[:10],
        )
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        raise ValueError(
            f"Released task input unavailable for {route_id}: {exc}. "
            f"Restore the recorded interview at {artifact} and its recorded answers; "
            "do not infer a replacement task from Git history."
        ) from exc
    return (
        "Released task context (frame-review):\n"
        "The recorded scope and decisions below govern this work. Apply the "
        "assigned stage within that scope; role and intensity defaults neither "
        "expand nor shrink it. Quick examples and concise reporting are procedure "
        "defaults, not scope changes. Cite "
        "applicable decision ids in the output.\n\n"
        f"{intent}\n{corrections}"
    )


def runtime_progress_prompt(args=None, *, now=None) -> str:
    text = ("The runtime observes tool progress and publishes completion. "
            "No per-tool heartbeat command is required. Complete the assigned work "
            "and return its final artifact and verdict.")
    if args is not None and getattr(args, "worker_type", None) == "stage":
        try:
            seconds = float(args.foreground_timeout)
            if seconds > 0 and seconds < float("inf"):
                origin = now or datetime.now(timezone.utc)
                if origin.tzinfo is None:
                    origin = origin.replace(tzinfo=timezone.utc)
                deadline = origin.astimezone(timezone.utc) + timedelta(seconds=seconds)
                text += (f"\nThis attempt's execution budget is {seconds:g} seconds "
                         f"({seconds / 60:g} minutes); approximate deadline: "
                         f"{deadline.strftime('%Y-%m-%d %H:%M:%S UTC')}. "
                         "Long waits, including waiting with sleep, use this budget.")
        except (AttributeError, TypeError, ValueError, OverflowError):
            text += "\nThe attempt budget/deadline is unavailable in this prompt."
    return text + "\n\n"


def owner_gate_prompt(args) -> str:
    """Name the approval gate sealed on a node the owner executes itself, with the existing commands.

    Text only; the runtime enforces the gate whatever the owner does. Without it the owner reaches
    its own operation with no launch to be refused at, and the wait is a sentence it never read.
    """
    if getattr(args, "worker_type", None) != "owner":
        return ""
    route_file = getattr(args, "route_file", None) or getattr(getattr(args, "owner_route_binding", None), "route_file", None)
    if not route_file:
        return ""
    try:
        route = json.loads(Path(route_file).read_text(encoding="utf-8"))
        import dispatch_contract
        held = dispatch_contract.owner_operation_gates(route)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return ""
    lines = []
    for node, gate in held:
        jobs = getattr(args, "jobs", None)
        command = (f"python3 {shlex.quote(entrypoint(_REPO_ROOT, 'utilities/workflow-supervisor.py'))} gate --route {route_file} "
                   f"--gate {gate} --block --artifact <preview>" + (f" --jobs {jobs}" if jobs else ""))
        before = _owner_stage_predecessors(route, node)
        first = (f"first finish stage {', '.join(before)} (dispatch it, or run it yourself and publish its marker "
                 "as below) -- the gate is raised on a reviewed preview -- then " if before else "")
        lines.append(
            f"Human gate {gate} holds your own node {node.get('id')}: {first}write the preview, then run "
            f"`{command}` and end your turn; do not apply the edit before a person releases it. "
            "If the gate command is refused, do not apply either: finish with verdict BLOCKED and the reason.\n")
    return "".join(lines) + ("\n" if lines else "")


def _owner_stage_predecessors(route, node):
    """Declared stages before `node` that a worker, not the owner, executes (settlement needs their markers)."""
    import dispatch_contract
    nodes = {n.get("id"): n for n in route.get("nodes") or [] if isinstance(n, dict)}
    seen, pending, found = set(), list(node.get("depends_on") or []), []
    while pending:
        nid = pending.pop()
        if nid in seen or nid not in nodes:
            continue
        seen.add(nid)
        pending.extend(nodes[nid].get("depends_on") or [])
        if not dispatch_contract._owner_executed_node(nodes[nid]):
            found.append(nid)
    return sorted(found)


def owner_inline_marker_prompt(args) -> str:
    """Name the existing inline-stage completion command for a route owner. Text only; settlement still
    refuses a declared stage with no marker whatever the owner does."""
    if getattr(args, "worker_type", None) != "owner":
        return ""
    route_file = getattr(args, "route_file", None) or getattr(getattr(args, "owner_route_binding", None), "route_file", None)
    if not route_file:
        return ""
    try:
        route = json.loads(Path(route_file).read_text(encoding="utf-8"))
        import dispatch_contract
        stages = [n for n in route.get("nodes") or [] if isinstance(n, dict)
                  and isinstance(n.get("dispatch_depth"), int) and n["dispatch_depth"] >= 2
                  and not dispatch_contract._owner_executed_node(n)]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return ""
    if not stages or one_shot_review_route(route):
        return ""  # the middle cell's owner never closes its review inline: `one_shot_review_prompt`
    command = (f"python3 {shlex.quote(entrypoint(_REPO_ROOT, 'utilities/capability-route.py'))} complete --inline "
               f"--node <node> --reason \"<one line>\"")
    return (f"A declared stage ({', '.join(str(n['id']) for n in stages)}) you run yourself instead of dispatching "
            f"still publishes its completion marker: `{command}` (route and attempt axes are derived; pass --evidence with a cycle-local file when the stage produced one or the route has no bound cycle). Without it the route never settles.\n\n")


def _review_rounds(route) -> int:
    import review_round_cap
    return review_round_cap.max_review_rounds(route["effective_intensity"])


# CONVENTIONS §1.1 review convergence: a review's checks continue while its findings close;
# the returned notice names a stall (one last check) or the end of corrections.
_REVIEW_CONVERGENCE_RULE = (
    "{subject} keeps admitting closure checks of your corrected work while {its} checks show the blocking findings "
    "being closed; when a returned notice says {which} stalled, re-examine the cause, design or scope of those "
    "findings before {its} one last check, and when a notice says no further check is admitted{test}, correct no "
    "further, write the remaining findings in your report, and end with `verdict: FAIL`.")


def one_shot_review_prompt(route, route_file, jobs=None) -> str:
    """The middle cell's paragraph for its owner: make the work, then start the declared review (from `strong`,
    the review group) with this one command and wait for it. Text only; the runtime still decides every start
    and every verdict."""
    nodes = one_shot_review_nodes(route)
    if not nodes:
        return ""
    node = nodes[0]
    command = route_start_command(route_file, node.get("parallel_anchor") or node["id"], jobs=jobs)
    test = one_shot_test_node(route)
    if test is not None:
        nodes = [n for n in nodes if n["id"] != test["id"]]
        legs = ", ".join(f"{n['id']} ({n.get('unit')}, {n.get('perspective')})" for n in nodes)
        return (f"This route is one session that makes the work, {len(nodes)} independent reviews of it in one review "
                f"group ({legs}) that a single start command runs together, and then one independent test of it "
                f"({test['id']}, {test.get('unit')}) once every review passes. Make the work, run your own checks, and "
                f"commit it in this worktree. Once those checks pass, start the review group with exactly this "
                f"command: `{command}`. When the receipt shows the children started, end the turn with the standalone "
                "line `runtime_wait: registered-children`; the runtime waits for every review and brings the verdicts "
                "back to this same session. (A receipt that prints `parent_next=bounded-wait` instead names its own "
                "wait command: run that printed command once, then read each review's result.) If any verdict "
                "blocks, fix every blocking finding of every blocking report in this worktree in one pass, run the "
                "same checks, commit, and start the closure checks with the same command, then wait again. When "
                "every review passes, the `Next ready:` line gives the test's start command: run it and wait the same "
                "way. If the test fails, fix what it found in one pass, run the same checks, commit, and start the "
                "review group again with the same command: the changed work is reviewed first and tested again after "
                f"the reviews pass. The test gets {_review_rounds(route)} rounds in all. "
                + _REVIEW_CONVERGENCE_RULE.format(subject="Each review", its="its", which="a review",
                                                  test=" (or the test's last round still fails)")
                + " If nothing blocks, return your final handoff. You cannot review or test your "
                "own work or close any of these checks yourself: do not run `complete --inline` for them, and do not "
                "report PASS without every review and the test. Do not start the reviews before your work is "
                "committed.\n\n")
    if len(nodes) > 1:
        legs = ", ".join(f"{n['id']} ({n.get('unit')}, {n.get('perspective')})" for n in nodes)
        return (f"This route is one session that makes the work and {len(nodes)} independent reviews of it, one review "
                f"group ({legs}) that a single start command runs together. Make the work, run your own checks, and "
                f"commit it in this worktree. Once those checks pass, start the review group with exactly this "
                f"command: `{command}`. When the receipt shows the children started, end the turn with the standalone "
                "line `runtime_wait: registered-children`; the runtime waits for every review and brings the verdicts "
                "back to this same session. (A receipt that prints `parent_next=bounded-wait` instead names its own "
                "wait command: run that printed command once, then read each review's result.) If any verdict "
                "blocks, fix every blocking finding of every blocking report in this worktree in one pass, run the "
                "same checks, commit, and start the closure checks with the same command, then wait again. "
                + _REVIEW_CONVERGENCE_RULE.format(subject="Each review", its="its", which="a review", test="")
                + " If no review blocks, return your final handoff. You cannot review your own work or close any of these reviews "
                "yourself: do not run `complete --inline` for them, and do not report PASS without every review. "
                "Do not start the reviews before your work is committed.\n\n")
    return (f"This route is one session that makes the work and one independent review ({node['id']}, "
            f"{node.get('unit')}) of it. Make the work, run your own checks, and commit it in this worktree. "
            f"Once those checks pass, start the independent review with exactly this command: `{command}`. "
            "When the receipt shows the child started, end the turn with the standalone line "
            "`runtime_wait: registered-children`; the runtime waits for the review and brings its verdict back "
            "to this same session. (A receipt that prints `parent_next=bounded-wait` instead names its own wait "
            "command: run that printed command once, then read the review's result.) If the verdict blocks, fix every blocking finding in this worktree in one "
            "pass, run the same checks, commit, and start the closure check with the same command, then wait "
            "again. " + _REVIEW_CONVERGENCE_RULE.format(subject="The review", its="its", which="it", test="")
            + " If it does not block, return your final handoff. You cannot review your own work or close "
            "this review yourself: do not run `complete --inline` for it, and do not report PASS without the "
            "review. Do not start the review before your work is committed.\n\n")


def one_shot_review_pin_prompt(route) -> str:
    """For the same owner, when its review's tool is pinned: how the parent moves the pin. Owners told not to use
    that tool ended BLOCKED asking for a review to be opened elsewhere, not knowing the route could go on."""
    from route_authority import move_pin_command, sealed_pin_harness
    harness = sealed_pin_harness(route, worker_type="review")
    if not harness:
        return ""
    return (f"The review is pinned to {harness}. If you are told not to use {harness}, end `BLOCKED` with this on the "
            f"blocker line: the parent session moves the pin with `{move_pin_command(route, 'review')}` and corrects "
            "this same route, which then starts the review.\n\n")


def route_start_command(route_file, node_id: str, *, jobs=None, reviewed_evidence=None) -> str:
    """The exact command that starts `node_id` of a sealed route (text only; the start gate still decides)."""
    script = entrypoint(_REPO_ROOT, "utilities/stage-dispatch-fallback.py")
    return (f"python3 {shlex.quote(str(script))} --route {shlex.quote(str(route_file))} "
            f"--node {shlex.quote(str(node_id))} --start"
            + (f" --jobs {shlex.quote(str(jobs))}" if jobs else "")
            + (f" --reviewed-evidence {shlex.quote(str(reviewed_evidence))}" if reviewed_evidence else ""))


def incomplete_handoff_settled(route, node, metadata, jobs, parent_attempt_id):
    """True when an exact BLOCKED execute handoff is settled, quiescent and readable (advice only; wording is never read)."""
    from codex_dispatch_terminal import inspect_terminal_attempt, inspect_terminal_log
    from dispatch_attempt_policy import readable_result
    from dispatch_contract import attempt_process_quiescence, terminal_conflict_pending
    from route_authority import decide_continuation
    try:
        matching = [(s, m) for s, m in _lineage_rows(route, jobs).get(node["id"], ())
                    if m.get("attempt_id") == metadata.get("attempt_id")]
        if len(matching) != 1:
            return False
        status, exact = matching[0]
        terminal = inspect_terminal_attempt(exact.get("log_file"), worktree=route.get("cwd"),
            artifact_root_metadata=exact.get("artifact_root") or route.get("artifact_root"), artifact_binding=exact)
        blocker = str((inspect_terminal_log(exact.get("log_file")) or {}).get("blocker") or "")
        facts = {"identity": (exact.get("route_id") == route.get("route_id")
                              and exact.get("route_hash") == route.get("route_hash")
                              and exact.get("route_node") == node.get("id")
                              and bool(parent_attempt_id) and exact.get("parent_attempt_id") == parent_attempt_id),
                 "settled": status == "done" and not terminal_conflict_pending(exact),
                 "quiescent": attempt_process_quiescence(exact, terminal_receipt=True).state == "quiescent",
                 "readable": terminal.get("state") == "valid" and terminal.get("artifact_state") == "readable",
                 "unfinished": readable_result(exact) == "BLOCKED" and terminal.get("verdict") == "BLOCKED" and bool(blocker)}
        return decide_continuation(route, action="producing-continuation", node=node, facts=facts).allowed
    except (OSError, ValueError, KeyError, TypeError):
        return False


def correction_continuation_eligible(route, node, metadata, jobs, parent_attempt_id):
    """A passed producer reopens only for an exact downstream blocking judgment."""
    import review_round_cap as ROUND
    from codex_dispatch_terminal import inspect_terminal_attempt
    from dispatch_attempt_policy import committed_outcome, terminal_conflict_pending
    from dispatch_contract import attempt_process_quiescence, evidence_digest, observe_terminal_review_failure
    try:
        rows = _lineage_rows(route, jobs)
        found = [(s, m) for s, m in rows.get(node["id"], ()) if m.get("attempt_id") == metadata.get("attempt_id")]
        if len(found) != 1:
            return False
        status, exact = found[0]
        if (exact.get("route_id") != route.get("route_id") or exact.get("route_hash") != route.get("route_hash")
                or not parent_attempt_id or exact.get("parent_attempt_id") != parent_attempt_id
                or committed_outcome(status, exact) != "succeeded" or terminal_conflict_pending(exact)
                or attempt_process_quiescence(exact, terminal_receipt=True).state != "quiescent"):
            return False
        lines = Path(jobs).read_text(encoding="utf-8").splitlines()
        for judge in judging_stages(route, node["id"]):
            worker = judge.get("worker_type") or ("review" if judge.get("kind") == "review-worker" else "test")
            if judge.get("completion_gate") == "code-test":
                failures = sum(1 for status, item in rows.get(judge["id"], ())
                               if ROUND.classify_round_row(status, item, worker_type=worker) == "verdict"
                               and ROUND.last_verdict_blocking([(status, item)], worker))
                if route.get("effective_intensity") == "quick" or failures > 1:
                    continue  # The existing one-pipeline-retry ceiling is spent.
            judgment = ROUND.open_blocking_verdict(rows.get(judge["id"], ()), worker)
            if not judgment or judgment.get("route_id") != route.get("route_id") or judgment.get("route_hash") != route.get("route_hash"):
                continue
            if attempt_process_quiescence(judgment, terminal_receipt=True).state != "quiescent":
                continue
            outcome = attempt_outcome(route, judgment)
            artifact = Path(outcome["artifact"])
            if judge.get("kind") == "review-worker":
                observe_terminal_review_failure(route, judge, judgment["attempt_id"], artifact,
                                                evidence_digest(artifact), lines)
            else:
                terminal = inspect_terminal_attempt(judgment.get("log_file"), worktree=route.get("cwd"),
                    artifact_root_metadata=route.get("artifact_root"), artifact_binding=judgment)
                if terminal.get("state") != "valid" or terminal.get("verdict") != "FAIL" or terminal.get("artifact_state") != "readable":
                    continue
            return True
    except (OSError, ValueError, KeyError, TypeError):
        return False
    return False


def _admission_convergence(route, node, jobs):
    """The review convergence the shared admission computes for this node now (read-only preview).

    None when the admission does not apply convergence to this node (no content subject, a deterministic
    check or a pre-deploy ship review) or cannot be read: the notice then claims nothing about it.
    """
    try:
        from review_input import _dispatch_node_module
        return _dispatch_node_module().admit_round(route, node, jobs, record_auto_revisions=False).budget.review_convergence
    except Exception:  # advisory text only
        return None


def _plan_input_state(route, node, jobs, reviewed):
    """``(current plan path, problem, follows producer)`` for a review whose input the plan stage produces.

    The existing input resolver decides; when it cannot, the plan stage's canonical completion marker
    tells which piece is missing: ``marker-missing:<path>``, ``marker-unreadable:<path>`` or
    ``body-missing`` (the marker names a file that is gone). A review bound to an owner-supplied input
    (no producer in its binding) keeps that input.
    """
    import review_input
    import dispatch_contract as DC
    from_producer = bool(reviewed.get("producer"))
    try:
        current = review_input.resolve_input(route, node, jobs)
        return current["path"], "", from_producer or current["path"] == reviewed.get("path")
    except DC.DispatchContractError:
        pass
    roots = DC.dispatch_state_roots(Path(__file__).resolve().parents[1], Path(jobs))
    marker_path = next((root / "completion" / route["route_id"] / "plan.json" for root in roots
                        if (root / "completion" / route["route_id"] / "plan.json").is_file()),
                       DC.resolve_dispatch_state_root(Path(__file__).resolve().parents[1], Path(jobs))
                       / "completion" / route["route_id"] / "plan.json")
    try:
        marker = json.loads(marker_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return "", f"marker-missing:{marker_path}", True
    except (OSError, ValueError):
        return "", f"marker-unreadable:{marker_path}", True
    path = str(((marker.get("evidence") if isinstance(marker, dict) else None) or {}).get("path") or "")
    if path and not Path(path).is_file():
        return path, "body-missing", True
    return path, "unproven", True


def _plan_recovery_text(problem, current_plan, route_file, jobs, command):
    """A next step that can run for the missing piece of the plan a review reads (text only)."""
    if problem == "body-missing":
        return (f"The published plan `{current_plan}` is missing, so no closure check can start yet. Restore that "
                "file (or publish the corrected plan through the existing plan revision), then run the same start "
                f"for the closure check: {command}")
    if problem.startswith(("marker-missing:", "marker-unreadable:")):
        state, _, marker = problem.partition(":")
        plan_start = route_start_command(route_file, "plan", jobs=jobs)
        return (f"The plan stage's completion marker `{marker}` is {'missing' if state == 'marker-missing' else 'unreadable'}, "
                "so neither a closure check nor a plan revision can start from it. Restore that marker, or complete "
                f"the plan stage again with its start ({plan_start}); then run the same start for the closure check.")
    return ("The current plan could not be proven from the plan stage's completion, so no closure check can start "
            "yet. Report the open findings without assuming a current plan or PASS.")


def _answering_review_pass(route, node, jobs, failed_attempt, registry_lines):
    """Return the current registered closure PASS for this exact blocking review, if proven."""
    import review_input
    import review_round_cap as ROUND
    from dispatch_contract import completion_attempt_readiness, gate_currency, resolve_dispatch_state_root
    from review_source_subject import read_binding as read_subject

    try:
        node_id, route_id = node["id"], route["route_id"]
        path = resolve_dispatch_state_root(_REPO_ROOT, jobs) / "completion" / route_id / f"{node_id}.json"
        marker = json.loads(path.read_text(encoding="utf-8"))
        passed = marker["attempt_id"]
        if (marker.get("registered_worker") is not True or marker.get("review_independence") != "independent"
                or (marker.get("round_census") or {}).get("closure_class") != "closure-check"):
            return None

        history = review_input._dispatch_node_module().prior_round_attempts(jobs, route_id, node_id, route=route)
        verdicts = [(cols[1], meta) for cols, meta in history if ROUND.classify_round_row(
            cols[1], meta, worker_type="review") == "verdict"]
        if not verdicts or verdicts[-1][1].get("attempt_id") != passed:
            return None
        subject = read_subject(jobs, verdicts[-1][1])
        if (marker.get("source_subject") or {}).get("binding_digest") != subject["binding_digest"]:
            return None
        family = subject["family"]
        reviewed = (review_input.read_binding(jobs, verdicts[-1][1], require_exact=True)
                    if family.startswith("document:") else None)
        if reviewed and reviewed.get("producer"):
            current = review_input.resolve_input(route, node, jobs)
            if any(current[key] != reviewed[key] for key in ("path", "sha256")):
                return None

        # The closure must follow an open list for the same target. Corrections change the
        # digest. Switching the selected document breaks the relationship.
        for verdict in reversed(verdicts[:-1]):
            prior = ROUND.open_blocking_verdict([verdict], "review")
            if not prior or read_subject(jobs, prior)["family"] != family:
                return None
            if reviewed and review_input.read_binding(jobs, prior, require_exact=True)["path"] != reviewed["path"]:
                return None
            if prior["attempt_id"] == failed_attempt:
                if (gate_currency(route, node, path, marker, jobs=jobs, observe=True).state == "current"
                        and completion_attempt_readiness(route, node, marker, Path(jobs), observe=True,
                                                         registry_lines=registry_lines).state == "ready"):
                    return passed
                return None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass  # An unreadable closure leaves the original failure guidance in place.
    return None


def continuation_followup_fields(route, node, metadata, jobs, route_file):
    """Project one exact terminal result into advisory continuation facts."""
    import review_round_cap as ROUND
    from dispatch_attempt_policy import readable_result
    from dispatch_contract import evidence_digest, observe_terminal_review_failure
    try:
        attempt = metadata["attempt_id"]
        if (metadata.get("route_id") != route.get("route_id")
                or metadata.get("route_hash") != route.get("route_hash")
                or metadata.get("route_node") != node.get("id")):
            return {}
        rows = Path(jobs).read_text(encoding="utf-8").splitlines()
        outcome = attempt_outcome(route, metadata)
        if node.get("kind") == "review-worker" and metadata.get("note") == ROUND.REVIEW_BLOCKING_NOTE:
            artifact = Path(outcome["artifact"])
            observe_terminal_review_failure(route, node, attempt, artifact, evidence_digest(artifact), rows)
            passed = _answering_review_pass(route, node, jobs, attempt, rows)
            if passed:
                return {"kind": "answered", "attempt": attempt, "passed": passed}
            reviewed = None
            if metadata.get("review_input_digest"):
                from review_input import read_binding
                reviewed = read_binding(jobs, metadata)
            from review_source_subject import read_binding as read_subject
            subject = read_subject(jobs, metadata, required=False)
            if subject is None and reviewed is None:
                return {}
            from review_input import has_plan_producer
            explicit_input = reviewed["path"] if reviewed else None
            current_plan, plan_problem = "", ""
            if reviewed and has_plan_producer(route, node):
                current_plan, plan_problem, follows_producer = _plan_input_state(route, node, jobs, reviewed)
                if follows_producer:
                    # The plan stage decides the current input (a revision may have moved it): the same start
                    # resolves it. An explicit old path would review the old plan again.
                    explicit_input = None
            start_node = node.get("parallel_anchor") or node["id"]
            command = route_start_command(route_file, start_node, jobs=jobs, reviewed_evidence=explicit_input)
            if plan_problem:
                return {"kind": "review", "attempt": attempt, "artifact": str(artifact),
                        "plan_recovery": _plan_recovery_text(plan_problem, current_plan, route_file, jobs, command)}
            dialogue = {}
            if metadata.get("review_artifact_sha256"):
                from review_dialogue import eligible_node
                if eligible_node(route, node):
                    dialogue = {"dialogue": command + " --review-dialogue <brief.json>"}
            producers = [n for n in _route_nodes(route) if n.get("kind") == "pipeline-stage"
                         and node["id"] in {n2["id"] for n2 in judging_stages(route, n["id"])}]
            source_review = bool(subject and subject.get("family") == "source")
            # Review convergence (CONVENTIONS §1.1): what the lineage's findings did decides whether a
            # closure check of corrected work follows, the same judgment the start applies.
            import review_convergence
            convergence = _admission_convergence(route, node, jobs)
            stalled = review_convergence.owner_text(convergence)
            if node["id"] in one_shot_review_node_ids(route):
                # The middle cell: the owner made the work this review blocked, so the owner corrects it. Every
                # leg of a review group keeps its own lineage, so one leg's ended corrections end the correction.
                cap = ROUND.max_review_rounds(route["effective_intensity"])
                if convergence is not None and convergence.open_list:
                    spent = convergence.terminal
                else:
                    spent = sum(1 for st, m in _lineage_rows(route, jobs).get(node["id"], ())
                                if ROUND.classify_round_row(st, m, worker_type="review") == "verdict") >= cap
                return {"kind": "review", "attempt": attempt, "artifact": str(artifact), "target": "",
                        "source": True, "command": command, "producer_command": "", "owner_fixes": True,
                        "closure_spent": spent, "corrections": cap - 1,
                        **({"convergence": stalled} if stalled else {}),
                        **dialogue,
                        **({"group": True} if node.get("parallel_group") else {})}
            targets = [current_plan or reviewed["path"]] if reviewed else []
            if (reviewed and subject and any(item.get("path") == "checklist.md"
                    for item in subject.get("manifest", ()) if isinstance(item, dict))):
                targets.append(str(Path(reviewed["path"]).parent / "checklist.md"))
            return {"kind": "review", "attempt": attempt, "artifact": str(artifact),
                    "target": ", ".join(targets),
                    "source": source_review, "command": command, **dialogue,
                    **({"convergence": stalled} if stalled else {}),
                    **({"closure_spent": True} if convergence is not None and convergence.open_list
                       and convergence.terminal else {}),
                    "producer_command": route_start_command(route_file, producers[-1]["id"], jobs=jobs)
                        if source_review and producers else ""}
        cell_test = node["id"] in one_shot_review_node_ids(route)
        if node.get("completion_gate") == "code-test" and readable_result(metadata) == "FAIL" and (
                outcome.get("artifact") or cell_test):
            from codex_dispatch_terminal import inspect_terminal_attempt
            from dispatch_contract import attempt_process_quiescence, terminal_conflict_pending
            exact = [(s, m) for s, m in _lineage_rows(route, jobs).get(node["id"], ())
                     if m.get("attempt_id") == attempt]
            if len(exact) != 1 or exact[0][0] != "done" or terminal_conflict_pending(exact[0][1]):
                return {}
            if attempt_process_quiescence(exact[0][1], terminal_receipt=True).state != "quiescent":
                return {}
            if cell_test:
                # The middle cell's test (from `strong`): its settled FAIL row is the verdict, a readable report is
                # only named, and what follows is the one admission judgment its owner's end and refused start read.
                return one_shot_test_followup(route, route_file, jobs)
            terminal = inspect_terminal_attempt(metadata.get("log_file"), worktree=route.get("cwd"),
                artifact_root_metadata=route.get("artifact_root"), artifact_binding=metadata)
            if terminal.get("state") != "valid" or terminal.get("verdict") != "FAIL" or terminal.get("artifact_state") != "readable":
                return {}
            producers = [n for n in _route_nodes(route) if n.get("kind") == "pipeline-stage"
                         and node["id"] in {n2["id"] for n2 in judging_stages(route, n["id"])}]
            return {"kind": "review", "attempt": attempt, "artifact": outcome["artifact"],
                    "source": True, "target": "", "command": route_start_command(route_file, node["id"], jobs=jobs),
                    "producer_command": route_start_command(route_file, producers[-1]["id"], jobs=jobs) if producers else ""}
        if (node.get("kind") == "pipeline-stage" and node.get("completion_gate") == "code-execute"
                and readable_result(metadata) == "BLOCKED" and outcome.get("artifact")
                and incomplete_handoff_settled(route, node, metadata, jobs, metadata.get("parent_attempt_id"))):
            return blocked_handoff_followup(route, node, metadata, jobs, route_file)
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    return {}


def one_shot_test_next(route, jobs):
    """What follows the middle cell's test (from `strong`), read from what already decides it. The owner's end reads
    the exact current markers of its prerequisites: "passed" when none is missing, "standing" when the test's is there
    but another is not. Otherwise the test node's own admission and census: its state, and the open FAIL `failed`. An
    `exhausted` test whose open FAIL did not judge the source as it is now has no verdict on it ("verdictless-bound").
    The row the same start registered and never launched is left out, as that start leaves it out. The review legs'
    rounds and an unfinished batch are the review group start's to decide. None when this cannot be read."""
    import review_round_cap as ROUND
    from capability_route_close import owner_executed_terminal, owner_terminal_prerequisites
    from dispatch_contract import attempt_row_never_started
    from review_input import _dispatch_node_module
    test = one_shot_test_node(route)
    try:
        gaps = owner_terminal_prerequisites(route, next(n for n in route["nodes"] if owner_executed_terminal(n)),
                                            Path(jobs))
        if test["id"] not in gaps:
            return {"state": "standing" if gaps else "passed", "failed": None}
        node_module = _dispatch_node_module()
        rows = node_module.prior_round_attempts(jobs, route["route_id"], test["id"], route=route)
        own = [meta.get("attempt_id") for cols, meta in rows if cols[1] == "open" and attempt_row_never_started(cols)]
        admission = node_module.admit_round(route, test, jobs, exclude_attempt=own[0] if len(own) == 1 else None,
                                            record_auto_revisions=False)
    except Exception:  # advisory text only: an unreadable judgment claims nothing
        return None
    failed = ROUND.open_blocking_verdict([(cols[1], meta) for cols, meta in rows], "test")
    on_now = bool(failed) and failed.get("review_subject_digest") == admission.source_subject_digest
    state = admission.budget.state
    return {"state": "verdictless-bound" if state == "exhausted" and not on_now else state, "failed": failed}


def one_shot_test_followup(route, route_file, jobs) -> dict:
    """`one_shot_test_next` as continuation facts for the owner ("unread" when it is None). Empty when the test stands
    beside another missing prerequisite, or a start is admitted and no FAIL is open: the existing text says those."""
    import review_round_cap as ROUND
    judged = one_shot_test_next(route, jobs)
    if judged is not None and (judged["state"] == "standing" or judged["state"] == "admit" and not judged["failed"]):
        return {}
    failed, anchor = (judged or {}).get("failed") or {}, one_shot_review_nodes(route)[0]
    return {"kind": "review", "owner_fixes": True, "test": True, "source": True, "target": "", "producer_command": "",
            "state": judged["state"] if judged else "unread", "attempt": failed.get("attempt_id", ""),
            "artifact": attempt_outcome(route, failed).get("artifact", "") if failed else "",
            "command": route_start_command(route_file, anchor.get("parallel_anchor") or anchor["id"], jobs=jobs),
            "corrections": ROUND.max_review_rounds(route["effective_intensity"]) - 1}


def continuation_followup_text(fields):
    result = _continuation_followup_text(fields)
    payloads = fields if isinstance(fields, list) else [fields]
    if any(item.get("closure_spent") for item in payloads):
        return result
    commands = list(dict.fromkeys(item["dialogue"] for item in payloads if item.get("dialogue")))
    if not commands:
        return result
    return (result + "\nBefore editing, use the optional review dialogue only for a concrete "
            "counterexample, incompatible requirements, or the same failure condition repeated "
            "from the preceding independent review. Otherwise apply the correction directly. "
            "Group related blockers from one original review report in the JSON brief's issues list. Each "
            "item names attempt, finding (verbatim location and failure from the blocking section), "
            "basis (counterexample, incompatible-requirements, or repeated-condition), and evidence "
            "(the concrete disagreement or shared reproduction). For repeated-condition also give "
            "previous_finding (verbatim, with location). If you made the work, include maker with "
            "reproduction and correction_scope. Run " + " or ".join(commands)
            + ". Read the returned report and use the replies available for the ordinary correction.")


def _continuation_followup_text(fields):
    """Render only facts established by the common continuation projection."""
    def bounded(value, limit=512):
        value = str(value or "")
        return value if len(value) <= limit else "[path omitted; inspect the exact result]"
    def command(value):
        value = str(value or "")
        return value if len(value) <= 1200 else "[command omitted; inspect the exact result]"
    if isinstance(fields, list):
        if not fields:
            return ""
        if len(fields) == 1:
            return _continuation_followup_text(fields[0])
        answered = [item for item in fields if item.get("kind") == "answered"]
        if answered and len(answered) < len(fields):
            rest = [item for item in fields if item.get("kind") != "answered"]
            return "\n".join([_continuation_followup_text(rest), *map(_continuation_followup_text, answered)])
        if all(item.get("kind") == "review" and item.get("owner_fixes") for item in fields):
            # A review group of the owner's own work: several legs blocked. Name every report, give one command.
            check = "check" if any(item.get("test") for item in fields) else "review"
            attempts = ", ".join(dict.fromkeys(str(item["attempt"]) for item in fields))
            artifacts = ", ".join(dict.fromkeys(bounded(item.get("artifact")) for item in fields))
            commands = "; ".join(dict.fromkeys(command(item.get("command")) for item in fields if item.get("command")))
            stalled = " ".join(dict.fromkeys(item["convergence"] for item in fields if item.get("convergence")))
            if any(item.get("closure_spent") for item in fields):
                if stalled:
                    return (f"Review FAIL {attempts}: a {check} still blocks. {stalled} Do not correct further. "
                            f"Write the remaining findings from {artifacts} in your report and end with `verdict: FAIL`.")
                n = min(item.get("corrections", 1) for item in fields)
                allowed = "the correction allowed is" if n == 1 else f"the {n} corrections allowed are"
                return (f"Review FAIL {attempts}: a {check} still blocks, and {allowed} spent. "
                        f"Do not correct further. Write the remaining findings from {artifacts} in your report and "
                        "end with `verdict: FAIL`.")
            return (f"Review FAIL {attempts}: the independent {check}s of your work block. "
                    + (stalled + " " if stalled else "")
                    + f"Fix every blocking finding "
                    f"in {artifacts} in this worktree in one pass, run the same checks you ran before, commit, then "
                    f"start the closure checks with the same command: {commands}. "
                    "Do not review it yourself and do not close any of them inline.")
        if all(item.get("kind") == "review" for item in fields):
            artifacts = list(dict.fromkeys(bounded(item.get("artifact")) for item in fields))
            targets = list(dict.fromkeys(bounded(item.get("target")) for item in fields if item.get("target")))
            producers = list(dict.fromkeys(command(item.get("producer_command")) for item in fields if item.get("producer_command")))
            commands = list(dict.fromkeys(command(item.get("command")) for item in fields if item.get("command")))
            target = (", ".join(targets) if targets else "the source through the bounded producing stage"
                      if any(item.get("source") for item in fields) else "the reviewed inputs")
            ended = [item for item in fields if item.get("closure_spent")]
            if ended:
                # Only the legs whose lists ended stop; a leg still converging keeps its correction. The ended
                # list is disposed on the content it judged, so before the others change it.
                going = [item for item in fields if not item.get("closure_spent")]
                ended_attempts = ", ".join(dict.fromkeys(str(item.get("attempt") or "") for item in ended))
                ended_reports = ", ".join(dict.fromkeys(bounded(item.get("artifact")) for item in ended))
                ended_stalls = " ".join(dict.fromkeys(item["convergence"] for item in ended if item.get("convergence")))
                ended_commands = "; ".join(dict.fromkeys(command(item.get("command")) for item in ended if item.get("command")))
                text = (f"Review FAIL {ended_attempts}: " + (ended_stalls + " " if ended_stalls else "")
                        + "Do not correct " + ("this list" if len(ended) == 1 else "these lists") + " further. The "
                        "same start prints the existing next step for it (owner-closure with a disposition for each "
                        f"finding in {ended_reports} on the content it judged, or a report): {ended_commands}")
                if not going:
                    return text
                return (text + " Do that before correcting the findings of the other review, which still converges: "
                        + _continuation_followup_text(going if len(going) > 1 else going[0]))
            stalled = " ".join(dict.fromkeys(item["convergence"] for item in fields if item.get("convergence")))
            return ("Review FAIL: batch the findings in " + ", ".join(artifacts) + " into one correction of " + target + "."
                    + (" " + stalled if stalled else "")
                    + (" First use " + "; ".join(producers) + "." if producers else "")
                    + " Then run the same start for the closure check: " + "; ".join(commands))
        return "\n".join(dict.fromkeys(filter(None, (_continuation_followup_text(item) for item in fields))))
    if fields.get("kind") == "answered":
        return (f"Review FAIL {fields['attempt']} is answered: the later check {fields['passed']} of the same review "
                "passed. Its findings need no further correction and are no reason to end with `verdict: FAIL`.")
    if fields.get("kind") == "review" and fields.get("owner_fixes") and fields.get("test"):
        # One sentence for each state of `one_shot_test_next`; a start command only where admission admits one.
        state, report = fields.get("state"), bounded(fields.get("artifact")) if fields.get("artifact") else ""
        found, findings = (f" in {report}", f" from {report}") if report else ("", "")
        if state == "passed":
            return ("The independent test already passed your current work; nothing is left to start. Return your "
                    "final handoff.")
        if state == "exhausted":
            allowed = ("the one correction allowed is" if fields.get("corrections", 1) == 1
                       else f"the {fields['corrections']} corrections allowed are")
            return (f"Test FAIL {fields['attempt']}: the test still fails, and {allowed} spent. Do not correct "
                    f"further. Write the remaining findings{findings} in your report and "
                    "end with `verdict: FAIL`.")
        if state == "verdictless-bound":
            return ("The independent test can run no further round and has no verdict on your current work. Write in "
                    "your report that the test could not reach a verdict, and do not report PASS.")
        if state == "admit":
            return (f"Test FAIL {fields['attempt']}: the independent test of your work fails. Fix what it found{found} "
                    "in this worktree in one pass, run the same checks you ran before, commit, then start the reviews "
                    f"again with the same command: {command(fields['command'])}. The changed work is reviewed first "
                    "and tested again after the reviews pass. Do not test it yourself and do not close it inline.")
        if state == "unread":
            return "The independent test's state could not be read; do not report PASS."
        return ("The independent test is still running or its result has not settled; wait for that result. Do not "
                "report PASS without it.")
    if fields.get("kind") == "review" and fields.get("owner_fixes"):
        stalled = fields.get("convergence") or ""
        if fields.get("closure_spent"):
            # A leg of a review group may have its last round as the first judgment of changed work, not a closure check.
            blocks = "a review still blocks" if fields.get("group") else "the closure check still blocks"
            if stalled:
                return (f"Review FAIL {fields['attempt']}: {blocks}. {stalled} Do not correct further. Write the "
                        f"remaining findings from {bounded(fields['artifact'])} in your report and end with "
                        "`verdict: FAIL`.")
            allowed = ("the one correction allowed is" if fields.get("corrections", 1) == 1
                       else f"the {fields['corrections']} corrections allowed are")
            return (f"Review FAIL {fields['attempt']}: {blocks}, and {allowed} "
                    f"spent. Do not correct further. Write the remaining findings from "
                    f"{bounded(fields['artifact'])} in your report and end with `verdict: FAIL`.")
        return (f"Review FAIL {fields['attempt']}: the independent review of your work blocks. "
                + (stalled + " " if stalled else "")
                + f"Fix every blocking "
                f"finding in {bounded(fields['artifact'])} in this worktree in one pass, run the same checks you "
                f"ran before, commit, then start the closure check with the same command: {command(fields['command'])}. "
                "Do not review it yourself and do not close it inline.")
    if fields.get("kind") == "review" and fields.get("plan_recovery"):
        return (f"Review FAIL {fields['attempt']}: the findings in {bounded(fields['artifact'])} stay open. "
                + command(fields["plan_recovery"]))
    if fields.get("kind") == "review":
        target = bounded(fields.get("target")) or ("the source through the bounded producing stage" if fields.get("source") else "the reviewed inputs")
        producer = (" First use " + command(fields["producer_command"]) + ".") if fields.get("producer_command") else ""
        stalled = (" " + fields["convergence"]) if fields.get("convergence") else ""
        if fields.get("closure_spent"):
            return (f"Review FAIL {fields['attempt']}:{stalled} Do not correct this list further. The same start "
                    "prints the existing next step for it (owner-closure with a disposition for each finding in "
                    f"{bounded(fields['artifact'])}, or a report): {command(fields['command'])}")
        return (f"Review FAIL {fields['attempt']}: batch the findings in {bounded(fields['artifact'])} into one correction of {target}."
                f"{stalled}{producer} Then run the same start for the closure check: {command(fields['command'])}")
    if fields.get("kind") == "unfinished":
        return (f"Execute attempt {fields['attempt']} ended BLOCKED with an unfinished handoff. "
                f"Read the blocker and {bounded(fields['artifact'])}. If it needs the person, raise it to your parent. "
                f"Otherwise write the remaining items, plus any choice you made within the approved scope, to a file "
                f"and run: {command(fields['command'])}")
    return ""


def blocked_handoff_followup(route, node, metadata, jobs, route_file):
    """The next step for a BLOCKED execute handoff: the same start with the owner's remaining-work file."""
    try:
        artifact = attempt_outcome(route, metadata).get("artifact") or "its recorded result"
        return {"kind": "unfinished", "attempt": metadata["attempt_id"], "artifact": artifact,
                "command": route_start_command(route_file, node["id"], jobs=jobs) + " --prompt-file <file>"}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def continuation_followup_for_row(metadata, jobs, *, return_fields=False):
    """Resolve the sealed route of an exact registry row for advisory output."""
    try:
        from route_identity import route_hash
        route_file = Path(metadata["route_file"])
        route = json.loads(route_file.read_text(encoding="utf-8"))
        if route_hash(route) != route.get("route_hash"):
            return ""
        node = next(n for n in _route_nodes(route) if n.get("id") == metadata.get("route_node"))
        fields = continuation_followup_fields(route, node, metadata, jobs, route_file)
        return fields if return_fields else continuation_followup_text(fields)
    except (OSError, ValueError, KeyError, TypeError, StopIteration):
        return {} if return_fields else ""


def inline_complete_command(node_id: str, evidence: str | None = None, route_file=None,
                            attempt_id: str | None = None) -> str:
    """The exact command that publishes the completion marker of a stage the owner ran itself."""
    script = entrypoint(_REPO_ROOT, "utilities/capability-route.py")
    return (f"python3 {shlex.quote(str(script))} complete"
            + (f" --route {shlex.quote(str(route_file))}" if route_file else "")
            + f" --inline --node {shlex.quote(str(node_id))}"
            + (f" --evidence {shlex.quote(str(evidence))}" if evidence else "")
            + (f" --attempt-id {shlex.quote(attempt_id)}" if attempt_id else "") + ' --reason "<one line>"')


def owner_run_stage(node) -> bool:
    """A non-terminal stage the route owner runs itself and closes with `inline_complete_command` (text only)."""
    return (isinstance(node, dict) and node.get("kind") == "capability-owner" and node.get("unit") == "_kernel/owner"
            and node.get("dispatch_depth") == 1 and node.get("terminal") is not True)


def sealed_config_may_exist(route, route_file, output_dir) -> bool:
    """False only when no `<slug>/_internal/configs` (file, directory or link), where the existing `config-seal`
    writes its manifests, is one level below the cycle's `experiments` or the `experiments` it computes for a node of
    this route; a missing `experiments` and a file beside the slugs hold none, and any other error while listing or
    checking means it may."""
    try:
        import artifact_context, contextlib, dataclasses, stat  # noqa: E401
        context = artifact_context.resolve_context(environ={}, route=route, route_file=route_file)
        paths = [Path(output_dir) / "experiments"]
        for item in route["nodes"]:
            with contextlib.suppress(artifact_context.ArtifactContextError):
                paths.append(dataclasses.replace(context, node=item).resolve_output("config-seal", leaf="experiments").path)
        for path in paths:
            with contextlib.suppress(FileNotFoundError):  # no `experiments` here
                for slug in os.listdir(path):
                    with contextlib.suppress(FileNotFoundError):  # none in this slug
                        if not stat.S_ISDIR(os.stat(os.path.join(path, slug)).st_mode):
                            continue  # a file beside the slugs (`_RUNLOG.md`), not a slug
                        return os.lstat(os.path.join(path, slug, "_internal", "configs")) is not None  # link not followed
        return False
    except Exception:
        return True


def _sealed_manifest_candidates(route, route_file, output_dir):
    """The manifest files in the `<slug>/_internal/configs` spots `sealed_config_may_exist` looks at.

    Any listing failure beyond a missing spot yields no candidates, so the caller
    keeps its may-exist line instead of guessing from a partial list."""
    try:
        import artifact_context, contextlib, dataclasses  # noqa: E401
        context = artifact_context.resolve_context(environ={}, route=route, route_file=route_file)
        paths = [Path(output_dir) / "experiments"]
        for item in route["nodes"]:
            with contextlib.suppress(artifact_context.ArtifactContextError):
                paths.append(dataclasses.replace(context, node=item).resolve_output("config-seal", leaf="experiments").path)
        candidates = []
        seen = set()
        for path in paths:
            if str(path) in seen:
                continue
            seen.add(str(path))
            with contextlib.suppress(FileNotFoundError, NotADirectoryError):
                for slug in os.listdir(path):
                    configs = Path(path) / slug / "_internal" / "configs"
                    with contextlib.suppress(FileNotFoundError, NotADirectoryError):
                        for entry in sorted(os.listdir(configs)):
                            if entry.endswith(".manifest.json"):
                                candidates.append(configs / entry)
        return candidates
    except Exception:
        return []


def _matching_sealed_manifest(route, route_file, output_dir, attestation):
    """The one sealed manifest the runner's own comparison accepts for this attestation, or None.

    None covers zero matches and several alike: the guidance then keeps its
    may-exist line rather than guess between manifests."""
    candidates = _sealed_manifest_candidates(route, route_file, output_dir)
    if not candidates:
        return None
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location("worker_resource_runner", _REPO_ROOT / "utilities/resource-runner.py")
        runner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runner)
        check = runner.check_sealed_manifest_attestation
    except Exception:
        return None
    matches = []
    for candidate in candidates:
        try:
            manifest = json.loads(candidate.read_text(encoding="utf-8"))
            if not isinstance(manifest, dict) or not isinstance(manifest.get("run_id"), str):
                continue
            check(manifest, attestation)
        except Exception:
            continue
        matches.append((candidate, manifest))
    return matches[0] if len(matches) == 1 else None


def resource_start_command(route, route_file, node, output_dir) -> tuple[str, str]:
    """`(command, note)`: the exact `resource-runner.py start`, only `<approved command>` (and `<output folder>` for a
    node that declares a training output) left, when this route's cycle is bound, its declared smoke attestation
    passes the runner's `verify` with an execution environment, no sealed config may exist — or exactly one sealed
    manifest matches this attestation by the runner's own comparison — and the registry holds no run of this node as
    the runner matches it, or only failed ones (then the next `__a<N>` attempt); else `("", why)`. A GPU-free host
    node has no attestation or sealed config: its bound cycle and its earlier runs alone decide."""
    import importlib.util
    from gpu_execution_sandbox import host_payload_nodes
    if not output_dir or not route.get("cwd"):
        return "", "its resource-runner.py start needs this route's bound cycle (run registry and log path)"
    if node["id"] in host_payload_nodes(route):
        return _resource_start_line(route, route_file, node, output_dir, f"{route['route_id']}-{node['id']}", [])
    name = next((n for n in node.get("inputs") or () if isinstance(n, str)
                 and (n == "smoke-attestation" or Path(n).name == "smoke-attestation.json")), None)
    source, target = (node.get("input_sources") or {}).get(name), (node.get("part_io") or {}).get(name, name)
    attestation = (Path(route["artifact_root"]) / source["path"] if isinstance(source, dict) else Path(output_dir)
                   / target if name and any(target in (n.get("outputs") or ()) for n in route["nodes"]) else None)
    if attestation is None:
        return "", "it needs a smoke attestation this route does not produce — pass it as `--smoke-attestation <file>`"
    try:
        data = json.loads(attestation.read_text(encoding="utf-8"))
        spec = importlib.util.spec_from_file_location("worker_smoke_attestation", _REPO_ROOT / "tools/smoke-attestation.py")
        smoke = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(smoke)
        smoke.verify(data)
        if not smoke.RESOURCE_ENV.valid_execution_identity(data.get("execution_environment")):
            return "", f"it needs a new smoke — {attestation} records no execution environment"
    except Exception:
        return "", f"it needs a verified smoke attestation — {attestation}"
    matched = _matching_sealed_manifest(route, route_file, output_dir, data)
    if matched is None:
        if "config_sha256" in data:
            return "", ("a sealed config manifest may exist — if so, pass its run id as `--run-id` and add "
                        "`--config-manifest <that manifest>`")
        if sealed_config_may_exist(route, route_file, output_dir):
            return "", ("if a sealed config manifest exists, make the smoke again bound to that manifest, then start "
                        "with its run id as `--run-id` and `--config-manifest <that manifest>`")
        manifest_args, run_id = [], f"{route['route_id']}-{node['id']}"
    else:
        manifest_path, manifest = matched
        manifest_args, run_id = ["--config-manifest", str(manifest_path)], manifest["run_id"]
    return _resource_start_line(route, route_file, node, output_dir, run_id,
                                ["--smoke-attestation", str(attestation), *manifest_args])


def _resource_start_line(route, route_file, node, output_dir, run_id, proof) -> tuple[str, str]:
    """`resource_start_command` once `proof` (its attestation arguments) and `run_id` are known."""
    from resource_run_registry import route_registry_path
    registry = route_registry_path(output_dir)
    runner = ["python3", entrypoint(_REPO_ROOT, "utilities/resource-runner.py"), "--registry", str(registry)]
    try:
        runs = json.loads(registry.read_text(encoding="utf-8"))["runs"] if registry.exists() else {}
        mine = str(Path(route_file).resolve())
        held = {rid: row.get("status") or "state unknown" for rid, row in runs.items() if rid == run_id
                or (row.get("node") == node["id"] and (row.get("route_id") == route["route_id"]
                                                       or row.get("route") == mine))}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return "", f"{registry} cannot be read — read its runs of this node there before starting one"
    failed = ""
    if held:
        from route_authority import next_resource_attempt
        attempt = next_resource_attempt(runs, held, run_id)
        if attempt:
            run_id = attempt
            failed = (f"{', '.join(f'run {r}' for r in held)} ended failed and stays as the record; once the cause is "
                      "fixed, this starts the next attempt within the approved scope, with its own output location; ")
    if held and not failed:
        return "", (f"this route node already has {', '.join(f'run {r} ({s})' for r, s in held.items())} in "
                    f"{registry} — read it with `{shlex.join([*runner, 'status', '--run-id', next(iter(held))])}`; "
                    "start nothing new")
    argv = [*runner, "start", "--run-id", run_id, "--cwd", str(route["cwd"]), "--log",
            str(Path(output_dir) / "logs" / f"{run_id}.log"), "--route", str(route_file), "--node",
            str(node["id"]), *proof]
    from resource_progress import OUTPUT_FOLDER_PLACE, declares_training_output
    if declares_training_output(node):
        return (shlex.join([*argv, "--output-dir", OUTPUT_FOLDER_PLACE]) + " -- <approved command>",
                failed + "replace `<approved command>` with the approved payload command and `<output folder>` with "
                "the folder that will directly hold its `tensorboard/`, `logs/epochs.jsonl` or `progress.json`; leave "
                "`--output-dir` out when it writes none")
    return (shlex.join(argv) + " -- <approved command>",
            failed + "replace only `<approved command>` with the approved payload command")


def owner_prepares(node) -> str:
    """What an evaluation's owner has ready before its smoke: no stage of that graph writes it, and the smoke's
    worker only runs and checks. "" for any other stage (a setup smoke follows the scaffold that writes it)."""
    if node.get("completion_gate") != "hash-bound-smoke" or "eval-spec" not in (node.get("inputs") or ()):
        return ""
    return "the evaluation runner, its input list, the config snapshot and any record eval-spec.md asks of you"


def file_wait_step(route, route_file, node) -> str:
    """One line before the stage that needs files another run may still be making; "" for any other stage."""
    from resource_file_wait import offered
    if not offered(route, node):
        return ""
    command = shlex.join(["python3", entrypoint(_REPO_ROOT, "utilities/resource-runner.py"), "await-files",
                          "--route", str(route_file), "--node", str(node["id"])])
    hold = (f"do not start {node['id']} or any worker for it" if _dispatchable_stage(node)
            else "do not end the work or watch for it yourself")
    ready = owner_prepares(node)
    first = (f"its worker only runs and checks; {ready} are yours to write first, starting before any wait. If"
             if ready else "if")
    return (f"Before {node['id']}: {first} a file it needs (a checkpoint, its `.sha256`) is not out yet, {hold}. Run `{command} --producer <run id> <file>` once and end the turn "
            "with `runtime_wait: registered-children`; the runtime wakes you when they are out. Replace `<file>` with "
            "every file needed together and `<run id>` with the run that makes them; leave `--producer` out when "
            "you do not know it.")


def human_run_step(route, route_file, node, jobs=None, owner=False) -> str:
    """One line for a step the owner runs itself (a resource start, a stage it closes): its exact command when this
    route's own context fixes every argument, else what is missing; "" for any other node.
    A ship deploy with a parent deploy request beside `jobs` (the registry the caller resolved, else the one
    `complete` defaults to) points at that request's handback, which prints its completion.
    A stage completion read by whoever renders it, not only the owner (`owner=False`), in a session with no attempt
    of its own (the parent) adds the `--attempt-id` that `complete --inline` needs there. It adds no `--jobs`:
    `complete --inline` writes its marker where its environment points whatever `--jobs` says, but checks a deploy
    request beside `--jobs`."""
    try:
        node_id, resource = node["id"], node.get("kind") == "resource-runner"
        if not resource and not owner_run_stage(node):
            return ""
        if resource and str(route.get("reason") or "").startswith("owner-pin-handoff:"):
            from capability_route_continuation import _continuation_source_jobs
            from dispatch_resource_wait import HolderUnobserved, held_watches
            try:
                kept = held_watches(route, str(Path(jobs or _continuation_source_jobs(route)).resolve()), node_id)
            except (HolderUnobserved, OSError, ValueError):
                return f"{node_id} is waiting for its preserved run records to be readable"
            if kept:
                runs = ", ".join(row["run_id"] for _, row in kept)
                return (f"{node_id} already has preserved run(s) {runs}. Use the existing owner resource wait "
                        "and start the declared verification after the prerequisites and exit are proven.")
        import artifact_context  # this route's own bound cycle: another route's inherited cycle never fills a path
        output_dir = artifact_context.resolve_context(environ={}, route=route, route_file=route_file).output_dir
        if resource:
            command, note = resource_start_command(route, route_file, node, output_dir)
            return f"start {node_id} yourself: `{command}` ({note})" if command else f"{node_id} has no start command yet: {note}"
        if node.get("completion_gate") == "ship-deploy":
            import ship_parent_deploy
            from capability_route_compose import _compose_default_jobs
            request = ship_parent_deploy.paths(jobs or _compose_default_jobs(), route["route_id"])[0]
            if request.exists():
                return f"complete {node_id} with the command its parent deploy handback prints (beside {request})"
        if not output_dir:
            return f"{node_id} has no completion command yet: its evidence needs this route's bound cycle"
        evidence = node_first_evidence(route, node_id, output_dir)
        attempt = (None if owner or os.environ.get("AGENT_DISPATCH_ATTEMPT_ID")
                   else f"{route['route_id']}-{node_id}-inline")  # the owner's id form, on the route
        return (f"complete {node_id} yourself: `{inline_complete_command(node_id, evidence, route_file, attempt)}` "
                "(after you have done this stage's work" + (f" and written {evidence})" if evidence else ")"))
    except Exception:  # text only: an unreadable fact leaves the caller's own wording
        return ""


def node_first_evidence(route, node_id: str, output_dir) -> str | None:
    """Absolute path of the node's first declared file output, or None (semantic, glob, or unbound cycle)."""
    node = next((n for n in route.get("nodes") or [] if isinstance(n, dict) and n.get("id") == node_id), None)
    if not output_dir or not node:
        return None
    import artifact_context
    for name in node.get("outputs") or ():
        if isinstance(name, str) and "*" not in name and not artifact_context.is_semantic_output(name):
            return artifact_context.render_outputs(output_dir, [name])[0]
    return None


def _dispatchable_stage(node) -> bool:
    import dispatch_contract
    return (isinstance(node, dict) and isinstance(node.get("dispatch_depth"), int) and node["dispatch_depth"] >= 2
            and not dispatch_contract._owner_executed_node(node))


def _owner_spec_transaction(route, node) -> bool:
    """Find owner-run PRD nodes and code one-shots that may author a component PRD."""
    import dispatch_contract
    if not dispatch_contract._owner_executed_node(node):
        return False
    code_one_shot = route.get("capability") == "autopilot-code" and node["id"] == "one-shot"
    return any(isinstance(scope, str) and (
        (scope.startswith("spec/") and scope.endswith("/prd.md")) or
        (code_one_shot and scope in {"spec", "spec/**"})
    ) for scope in node.get("write_scope") or ())


def spec_transaction_command(route, route_file, node_id: str, worktree) -> str:
    """The exact `spec-transaction.py run` command for a sealed owner node; only `<apply command>` is left."""
    script = entrypoint(_REPO_ROOT, "utilities/spec-transaction.py")
    return (shlex.join(["python3", str(script), "run", "--artifact-root", str(route["artifact_root"]),
                        "--worktree", str(worktree), "--route", str(Path(route_file).absolute()), "--node", str(node_id)])
            + " -- <apply command>")


def _spec_transaction_prompt(route, route_file, node_id, worktree, *, after=False) -> str:
    command = spec_transaction_command(route, route_file, node_id, worktree)
    write_scope_note = (" Outside `artifact_write_scope`, this task authorizes writes to the lock, prior-version copies, "
                        "or shared spec only when this command makes them.")
    component = "for a component's PRD, add `--spec-root <component folder>` before the `--`."
    if route.get("capability") == "autopilot-code":
        return ("Skip the transaction for within-spec work or an explicit user deferral. For a spec-significant "
                f"change, run `{command}` before implementation. Replace `<apply command>` with the command "
                "that edits the affected PRD under $AGENT_SPEC_ROOT; " + component + write_scope_note)
    return (f"Run: `{command}`" + (" once every node it runs after is finished" if after else "") + ". "
            "Replace only `<apply command>` with the command that writes prd.md, pipeline_state.yaml "
            "and pipeline_summary.md under $AGENT_SPEC_ROOT (the transaction sets AGENT_SPEC_ROOT and "
            "AGENT_SPEC_NEXT_VERSION for it); " + component + write_scope_note)


def stage_spec_transaction_prompt(args, route) -> str:
    """The PRD transaction of a code stage sealed to author it (a team route's `execute`), printed where that
    stage judges spec significance. A sub-session holds no stage authority, so it is given none."""
    from route_authority import subsession_launch
    node = next((n for n in route.get("nodes") or [] if n.get("id") == getattr(args, "route_node", None)), None)
    worktree = getattr(args, "worktree", None) or route.get("cwd")
    if (getattr(args, "worker_type", None) != "stage" or route.get("capability") != "autopilot-code" or not node
            or not {"spec", "spec/**"} & set(node.get("write_scope") or ())
            or not route.get("artifact_root") or not worktree
            or subsession_launch(getattr(args, "subsession_id", None), getattr(args, "stage_authority", 1))):
        return ""
    return ("Updating the affected PRD is this stage's own step, not its owner's; do not repeat an update an earlier "
            "run of this stage already made. "
            + _spec_transaction_prompt(route, args.route_file, node["id"], worktree) + "\n")


def one_shot_start_prompt(route, output_dir, route_file) -> str:
    """For an owner that makes the work itself: it has nothing to start, and what the runtime-command limit does
    not cover. ``""`` for any other owner. A light owner that read only the limit looked for a start command in
    its route record, found none and ended BLOCKED without doing the work."""
    if not one_shot_owner(route):
        return ""
    place = (f"The artifact cycle is already open: artifacts go under `{str(output_dir).rstrip('/')}/` "
             "(artifact_output_dir above), and you begin no cycle. " if output_dir else "")
    waits = [step for node in route.get("nodes") or () if (step := file_wait_step(route, route_file, node))]
    return ("Your work on this route has already started and this session does it: there is no start command for it, "
            f"and a route record that lists no steps or commands is complete as it is. {place}Runtime commands are "
            "Hearting's own, for registering, recording and launching work; one your owner rules above spell out "
            "counts as printed. Reading, editing, drawing and checking your work are not runtime commands: run what "
            "the work needs.\n\n" + "".join(step + "\n\n" for step in waits))


def owner_route_steps_prompt(args, environ, task="") -> str:
    """The sealed route's facts an owner otherwise digs out of the contracts: the exact first command,
    each node's output location, the entry-gate state; then what an owner that makes the work itself keeps in
    view (``maker_owner_prompt``). Text only; the runtime enforces every gate."""
    if getattr(args, "worker_type", None) != "owner":
        return ""
    route_file = getattr(args, "route_file", None) or getattr(getattr(args, "owner_route_binding", None), "route_file", None)
    if not route_file:
        return ""
    try:
        route = json.loads(Path(route_file).read_text(encoding="utf-8"))
        maker = maker_owner_prompt(route, getattr(args, "worktree", None) or route.get("cwd"), deck_prompt(args, task))
        import dispatch_stage_advance
        from route_lineage import begins_own_cycle
        nodes = [n for n in route.get("nodes") or [] if isinstance(n, dict) and n.get("id")]
        stages = [n for n in nodes if _dispatchable_stage(n)]
        worktree = getattr(args, "worktree", None) or route.get("cwd")
        transactions = {n["id"] for n in nodes if route.get("artifact_root") and worktree
                        and _owner_spec_transaction(route, n)}
        environ = environ or {}
        output_dir = artifact_cycle_environment(environ)["AGENT_ARTIFACT_OUTPUT_DIR"]
        if not output_dir:
            try:
                output_dir = resolve_node_scope(route, None, environ, route_file=route_file).output_dir
            except Exception:  # an advisory line never blocks the prompt; unbound is stated, not guessed
                output_dir = None
        start = one_shot_start_prompt(route, output_dir, route_file)
        if not stages and not transactions:
            return start + maker
        if one_shot_review_route(route):
            review = one_shot_review_prompt(route, route_file) + one_shot_review_pin_prompt(route)
            if "one-shot" in transactions:
                return (start + _spec_transaction_prompt(route, route_file, "one-shot", worktree) + "\n\n"
                        + review + maker)
            return start + review + maker
        ready = [n["id"] for n in dispatch_stage_advance.runnable_successors(route, frozenset(), frozenset())]
    except (OSError, ValueError, KeyError, TypeError, AttributeError, ImportError):
        return ""
    gates = [g.get("gate") or g.get("id") if isinstance(g, dict) else g for g in route.get("human_gates") or []]
    bindings = [b for b in route.get("human_gate_bindings") or [] if isinstance(b, dict)]
    if not gates and not bindings:
        gate_line = ("Entry gate: none sealed on this route (no frame-review); no intent.md is expected "
                     "— the Assignment above is the task.")
    else:
        sealed = [f"{b.get('gate')}@{b.get('node')}({b.get('position') or 'entry'})" for b in bindings]
        gate_line = "Entry gates sealed: " + ", ".join(sealed or [str(g) for g in gates])
    by_id = {n["id"]: n for n in nodes}
    order, placed = [], set()
    pending = list(nodes)
    while pending:
        layer = [n for n in pending if {d for d in n.get("depends_on") or [] if d in by_id} <= placed] or pending[:1]
        order.extend(layer)
        placed.update(n["id"] for n in layer)
        pending = [n for n in pending if n not in layer]
    lines = [f"Route steps (sealed route {route.get('route_id')}, runtime-filled; use these exact values):", gate_line,
             "Route, registry, cycle (AGENT_ARTIFACT_*) and harness come from your environment; do not export "
             "them or add them to the printed commands."]
    first = ready[0] if len(ready) == 1 and ready[0] in {n["id"] for n in stages} else None
    inline_node = None
    if stages:
        if first:
            lines.append(f"Start now: `{route_start_command(route_file, first)}`")
        elif ready:
            lines.append("Ready now: " + ", ".join(ready))
        lines.append("Use each node's printed start command once every depends_on node is finished; "
                     "a start for a node already started or finished returns a typed existing state, so follow its "
                     "required_action. Keep stage-specific instructions in named task artifacts.")
        inline_node = first or stages[0]["id"]
        evidence = node_first_evidence(route, inline_node, output_dir)
        lines.append("Run a stage yourself only when the latest receipt authorizes inline execution: write its "
                     "outputs, then publish its marker with "
                     f"`{inline_complete_command(inline_node, evidence)}`. "
                     "Other stages have their own printed completion command below.")
    lines.append(f"Outputs under {str(output_dir).rstrip('/')}/:" if output_dir else
                 "Outputs (cycle unbound; names are relative to the cycle output directory the runtime binds):")
    waited = set()
    for number, node in enumerate(order, 1):
        wait_step = file_wait_step(route, route_file, node)
        if wait_step and node.get("parallel_group", node["id"]) not in waited:
            waited.add(node.get("parallel_group", node["id"]))
            lines.append(wait_step)
        after = [d for d in node.get("depends_on") or [] if d in by_id]
        tags = (" after " + ", ".join(after) if after else "")
        tags += f" (parallel group {node['parallel_group']})" if node.get("parallel_group") else ""
        tags += "" if _dispatchable_stage(node) else " [you run it yourself]"
        outs = ", ".join(str(o) for o in node.get("outputs") or ()) or "-"
        lines.append(f"{number}. {node['id']}{tags} → {outs}")
        step = human_run_step(route, route_file, node, getattr(args, "jobs_path", None), owner=True)
        if step:
            lines.append(f"   {step}")
        if node["id"] in transactions:
            lines.append("   " + _spec_transaction_prompt(route, route_file, node["id"], worktree, after=bool(after)))
        if _dispatchable_stage(node):
            if node["id"] != first:
                lines.append(f"   Start: `{route_start_command(route_file, node['id'])}`")
            if node["id"] != inline_node:
                evidence = node_first_evidence(route, node["id"], output_dir)
                lines.append(f"   If run inline: `{inline_complete_command(node['id'], evidence)}`")
            plan_input = next((name for name in node.get("inputs") or []
                               if isinstance(name, str) and Path(name).name == "plan.md"), None)
            # A correction of closed work has its own cycle: the plan, and the slices it declared, stay in the earlier one.
            if node.get("subdivision") and plan_input and output_dir and not begins_own_cycle(route):
                plan_path = _resolved_paths(output_dir, [plan_input])[0]
                command = shlex.join(["python3", entrypoint(_REPO_ROOT, "utilities/dispatch-batch.py"),
                                      "--parallel-group", node["id"], "--slices", plan_path, "--start"])
                lines.append(f"   If the plan declares slices, use: `{command}`; "
                             "single-session-required returns to this node's ordinary start command.")
    import capability_route_base as route_base
    for group in route_base._realized_group_ids(route):
        auxiliary = route_base._realized_auxiliary_nodes(route, group)
        if not auxiliary:
            continue
        try:
            kind, arbiter = route_base._resolve_auxiliary_arbiter(route, group)
        except ValueError:
            continue  # malformed routes retain the runtime's existing typed refusal
        obligation = (f"{group}: after every leg completes, read all findings and record "
                      f"auxiliary_findings_considered with exactly {len(auxiliary)} dispositions")
        if kind == route_base.AUXILIARY_ARBITER_OWNER_MERGE and output_dir:
            memo = str(Path(output_dir) / "_internal" / f"{route_base._safe_group_id(group)}-owner-merge.md")
            command = shlex.join(["python3", entrypoint(_REPO_ROOT, "utilities/capability-route.py"),
                                  "arbitrate", "--route", str(route_file), "--group", group, "--evidence", memo])
            lines.append(f"{obligation} in `{memo}`, then run: `{command}`.")
        elif kind == route_base.AUXILIARY_ARBITER_NODE:
            lines.append(f"{obligation} in arbiter node {arbiter}'s own completion evidence; "
                         "the owner does not run arbitrate for this group.")
    return start + "\n".join(lines) + "\n\n" + maker


def node_inputs_prompt(route, node_id, output_dir) -> str:
    """This cycle's earlier outputs a stage reads, as absolute paths; names it would otherwise guess."""
    if not output_dir or not node_id:
        return ""
    nodes = {n.get("id"): n for n in route.get("nodes") or [] if isinstance(n, dict)}
    node = nodes.get(node_id)
    if not node:
        return ""
    seen, pending, produced = set(), list(node.get("depends_on") or []), set()
    while pending:
        nid = pending.pop()
        if nid in seen or nid not in nodes:
            continue
        seen.add(nid)
        pending.extend(nodes[nid].get("depends_on") or [])
        produced.update(o for o in nodes[nid].get("outputs") or () if isinstance(o, str))
    import artifact_context
    rows = [f"{name}={artifact_context.render_outputs(output_dir, [name])[0]}" for name in node.get("inputs") or ()
            if isinstance(name, str) and name in produced and "*" not in name
            and not artifact_context.is_semantic_output(name)]
    return ("Inputs from this cycle: " + ", ".join(rows) + "\n") if rows else ""


def inherited_run_inputs_prompt(args, route) -> str:
    """One line for the review of a run its route inherited: the inputs that changed after the run started.

    "" for every other stage, for a run this route started itself, and when nothing changed."""
    nodes = {n.get("id"): n for n in _route_nodes(route)}
    node = nodes.get(getattr(args, "route_node", None)) or {}
    if node.get("kind") != "review-worker" or not str(route.get("reason") or "").startswith("owner-pin-handoff:"):
        return ""
    judged = {dep for dep in node.get("depends_on") or [] if (nodes.get(dep) or {}).get("kind") == "resource-runner"}
    judged |= {row["node_id"] for row in node.get("reused_dependencies") or [] if row.get("resource_execution_identity")}
    if not judged:
        return ""
    found = []
    try:
        from capability_route_continuation import _continuation_source_jobs
        from dispatch_contract_gates import handed_over_runs, launch_input_changes
        jobs = str(Path(getattr(args, "jobs_path", None) or _continuation_source_jobs(route)).resolve())
        for _, _, row in handed_over_runs(route, jobs, judged):
            if (row.get("launch_request") or {}).get("smoke_attestation"):
                found += [f"{row['run_id']}: `{path}` start sha256 {bound}, now {now}, "
                          + (f"start-time copy `{copy}`" if copy else "no start-time copy found")
                          for path, bound, now, copy in launch_input_changes(row)]
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as error:
        found.append(f"the comparison with its start could not be read ({error})")
    return ("Inputs changed since the inherited run started (judge that run with these differences in view; "
            "they are neither a pass nor a failure): " + "; ".join(found) + "\n") if found else ""


_PLAN_NOT_READ = object()


def qa_primary_items_sidecar(route, node_id, primary_report, *, plan=_PLAN_NOT_READ):
    """The exact required done-when sidecar for a bound QA primary report."""
    if not primary_report:
        return ""
    node = next((item for item in route.get("nodes") or []
                 if isinstance(item, dict) and item.get("id") == node_id), {})
    if not str(node.get("unit") or "").startswith("qa/"):
        return ""
    import route_plan as RP
    if plan is _PLAN_NOT_READ:
        plan = RP.leg_plan(route)
    if not ((plan or {}).get("leg") or {}).get("done_when"):
        return ""
    primary = Path(primary_report)
    sidecar = Path(str(primary) + ".items.json")
    if sidecar.resolve(strict=False) != sidecar:
        return ""
    return str(sidecar)


VERIFICATION_UNIT = "qa/test"
# One `handed-over:` line, also as a numbered, bulleted, checkbox, quoted, bold or first-cell table item.
_HANDED_OVER_RE = re.compile(
    r"(?im)^[ \t]*(?:[>|][ \t]*)*(?:(?:[-*+]|\d+[.)])[ \t]+)?(?:\[[ xX]\][ \t]+)?"
    r"(?:\*\*|__)?handed-over(?:\*\*|__)?:(?:\*\*|__)?[ \t]*(\S.*?)[ \t|]*$")
_HANDED_OVER_TEMPLATE = ("<exact command>", "<command>", "<why it cannot run here>", "(reason: ...)")
_HANDED_OVER_COMMAND_RE = re.compile(r"`([^`]+)`")
_HANDED_OVER_SUFFIXES = frozenset({".md", ".txt", ".log"})
_HANDED_OVER_LIMITS = {"items": 20, "chars": 300, "files": 200, "bytes": 1 << 20}


class HandedOver(NamedTuple):
    """Handed-over lines read for one receiver: listed rows, unlisted count, files read."""
    rows: list
    omitted: int
    files: list


def _route_nodes(route) -> list[dict]:
    return [n for n in (route or {}).get("nodes") or [] if isinstance(n, dict) and n.get("id")]


def judges_leg(node) -> bool:
    """Whether a node's own verdict judges the leg: the owner (no node), a review or
    verification stage, or an owner-executed node. Every other stage produces work
    that those judge."""
    if not isinstance(node, dict) or not node:
        return True
    return (node.get("kind") in {"review-worker", "capability-owner"}
            or str(node.get("unit") or "").startswith("qa/"))


def _related_nodes(route, node_id, *, later: bool) -> list[dict]:
    """The nodes after (`later`) or before this one in the sealed graph, in route order."""
    nodes = _route_nodes(route)
    by_id = {n["id"]: n for n in nodes}
    reached, pending = set(), [node_id]
    while pending:
        current = pending.pop()
        if later:
            step = [n["id"] for n in nodes if current in (n.get("depends_on") or ())]
        else:
            step = [d for d in (by_id.get(current) or {}).get("depends_on") or () if d in by_id]
        for nid in step:
            if nid not in reached and nid != node_id:
                reached.add(nid)
                pending.append(nid)
    return [n for n in nodes if n["id"] in reached]


def verification_receivers(route, node_id) -> list[str]:
    """The later stages that run checks a producing stage hands over; empty means the owner."""
    return [n["id"] for n in _related_nodes(route, node_id, later=True)
            if n.get("unit") == VERIFICATION_UNIT]


def _named(ids, fallback="the owner") -> str:
    ids = list(ids)
    if not ids:
        return fallback
    return ", ".join(ids[:4]) + (f" (+{len(ids) - 4} more)" if len(ids) > 4 else "")


def _scan_handed_over(scanned, output_dir) -> HandedOver:
    """`handed-over:` lines the `scanned` nodes wrote in their declared artifact outputs and
    write scopes (a sub-session report lives in the latter), under this cycle's output directory.

    Bounded and read-only: a missing or unreadable file contributes nothing, a line that copies the
    instruction template is not a check, and one command is listed once."""
    import artifact_context
    empty = HandedOver([], 0, [])
    if not output_dir or not scanned:
        return empty
    base = Path(output_dir)
    try:
        base_real = base.resolve(strict=True)
    except (OSError, RuntimeError):
        return empty
    patterns = list(dict.fromkeys(
        value for n in scanned
        for value in (*(n.get("outputs") or ()), *(n.get("write_scope") or ()))
        if isinstance(value, str) and value and not artifact_context.is_semantic_output(value)
        and artifact_context.classify_scope(value) == "artifact"))
    rows: list[tuple[str, str]] = []
    omitted, seen_items, seen_files, files_with_items = 0, set(), set(), []
    for pattern in patterns:
        prefix = []
        for part in Path(pattern).parts:
            if any(c in part for c in "*?[<"):
                break
            prefix.append(part)
        if not prefix or ".." in prefix:
            continue
        root = base.joinpath(*prefix)
        if root.is_symlink():
            continue
        if root.is_file():
            files = [root]
        elif root.is_dir():
            files = []
            for directory, dirnames, filenames in os.walk(root, followlinks=False):
                dirnames.sort()
                files.extend(Path(directory) / name for name in sorted(filenames))
                if len(files) >= _HANDED_OVER_LIMITS["files"]:
                    break
        else:
            continue
        for path in files:
            relative = path.relative_to(base).as_posix()
            if (relative in seen_files or len(seen_files) >= _HANDED_OVER_LIMITS["files"]
                    or path.suffix not in _HANDED_OVER_SUFFIXES or path.is_symlink()
                    or not artifact_context.scope_matches(relative, [pattern])):
                continue
            seen_files.add(relative)
            try:
                if base_real not in path.resolve(strict=True).parents:
                    continue
                if path.stat().st_size > _HANDED_OVER_LIMITS["bytes"]:
                    continue
                text = path.read_text(encoding="utf-8", errors="replace")
            except (OSError, RuntimeError):
                continue
            for match in _HANDED_OVER_RE.finditer(text):
                item = match.group(1)[:_HANDED_OVER_LIMITS["chars"]]
                if any(token in item for token in _HANDED_OVER_TEMPLATE):
                    continue
                command = _HANDED_OVER_COMMAND_RE.search(item)
                key = command.group(1).strip() if command else item
                if key in seen_items:
                    continue
                seen_items.add(key)
                if relative not in files_with_items:
                    files_with_items.append(relative)
                if len(rows) < _HANDED_OVER_LIMITS["items"]:
                    rows.append((item, relative))
                else:
                    omitted += 1
    return HandedOver(rows, omitted, files_with_items)


def handed_over_scan(route, node_id, output_dir) -> HandedOver:
    """The checks handed over to this node, as a receiver reads them.

    A `qa/test` stage receives what every earlier node handed over. The owner receives what a
    producing node hands over when no `qa/test` stage follows it; that is read for the producing
    node itself (``owner_handed_over``)."""
    node = {n["id"]: n for n in _route_nodes(route)}.get(node_id)
    if not node or node.get("unit") != VERIFICATION_UNIT:
        return HandedOver([], 0, [])
    return _scan_handed_over(_related_nodes(route, node_id, later=False), output_dir)


def handed_over_checks(route, node_id, output_dir) -> list[tuple[str, str]]:
    """``[(text, relative path)]`` handed over to a `qa/test` stage (``handed_over_scan``)."""
    return handed_over_scan(route, node_id, output_dir).rows


def owner_handed_over(route, node_id, output_dir) -> HandedOver:
    """The checks the owner itself runs because of this node: everything handed over to a `qa/test`
    stage the owner now runs itself (``inline``), or what a producing node with no later `qa/test`
    stage handed over."""
    node = {n["id"]: n for n in _route_nodes(route)}.get(node_id)
    if not node or judges_leg(node) or verification_receivers(route, node_id):
        return handed_over_scan(route, node_id, output_dir)
    return _scan_handed_over([node], output_dir)


def cycle_output_dir(route, route_file, environ=None) -> str | None:
    """The owner's cycle output directory: its inherited environment, else the route's producer binding."""
    env = os.environ if environ is None else environ
    return (artifact_cycle_environment(env)["AGENT_ARTIFACT_OUTPUT_DIR"]
            or resolve_node_scope(route, None, env, route_file=route_file).output_dir)


def handed_over_lines(found: HandedOver, prefix: str) -> list[str]:
    """One line per listed check, then one line naming how many more and where."""
    lines = [f"{prefix}{text} [{relative}]" for text, relative in found.rows]
    if found.omitted:
        lines.append(f"{prefix}+{found.omitted} more not listed; see {', '.join(found.files)}")
    return lines


def handed_over_prompt(route, node_id, output_dir) -> str:
    """Give a verification stage the checks earlier stages handed over to it."""
    found = handed_over_scan(route, node_id, output_dir)
    if not found.rows:
        return ""
    return ("Checks earlier stages handed over (their environment could not run them); assess their "
            "available evidence and run checks whose result can still change the decision. An unavailable "
            "check stays unverified (reason), never PASS: repeat its handed-over line and reason. "
            "A required unknown leaves the verdict BLOCKED. If the user already accepted that limit, "
            "retain it in the normal completion report without repeating the unavailable check.\n"
            + "\n".join(handed_over_lines(found, "- ")) + "\n")


_PRIOR_ROUND_LIMITS = {"paths": 20, "commits": 20, "chars": 300}
# One parse per unchanged registry file: a chain continuation asks once per session.
_LINEAGE_CACHE: dict = {}


def _lineage_rows(route, jobs) -> dict[str, list[tuple[str, dict]]]:
    """``{node id: [(status, metadata)]}`` for this route and its verified ancestors, in registry order."""
    from dispatch_contract import parse_registry_metadata, terminal_attempt_never_started
    identities = {route.get("route_id")}
    try:
        from route_lineage import verified_route_lineage
        identities |= {generation.get("route_id") for generation in verified_route_lineage(route)}
    except Exception:  # an unverifiable ancestor only narrows the history read
        pass
    rows: dict[str, list[tuple[str, dict]]] = {}
    try:
        # A private stat-keyed read, not the shared registry view: most callers are
        # one fresh launch process, where building the shared view costs more
        # (RV-BC-P2B: 0.62 s -> 1.05 s) than this read; repeat calls in one process
        # hit the stat cache below.
        path = Path(jobs).resolve()
        info = path.stat()
        key = (str(path), info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size,
               frozenset(map(str, identities)))
        if key in _LINEAGE_CACHE:
            return _LINEAGE_CACHE[key]
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except (OSError, TypeError):
        return rows
    from dispatch_registry_archive import moved_rows
    moved = moved_rows(path, lines, identities)   # generations closed long ago, before every live row
    for index, line in enumerate([*moved, *lines], -len(moved)):
        fields = line.split("\t")
        if len(fields) != 6:
            continue
        meta = parse_registry_metadata(fields[5])
        if ((meta.get("route_id") or meta.get("route")) not in identities or not meta.get("route_node")
                or terminal_attempt_never_started(fields[1], meta)):
            continue
        rows.setdefault(meta["route_node"], []).append((fields[1], {**meta, "_registry_line": index}))
    _LINEAGE_CACHE.clear()
    _LINEAGE_CACHE[key] = rows
    return rows


def judging_stages(route, node_id) -> list[dict]:
    """The round-capped stages that judge this node's work, in route order: its dependents and
    theirs through judging stages only, up to the next stage that produces work (so execute is
    judged by impl-review and the test after it, not by the report that follows)."""
    import review_round_cap as ROUND
    nodes = _route_nodes(route)
    found, pending = set(), [node_id]
    while pending:
        current = pending.pop(0)
        for node in nodes:
            if (current in (node.get("depends_on") or ()) and node["id"] not in found
                    and node["id"] != node_id and ROUND.is_round_capped_node(node)):
                found.add(node["id"])
                pending.append(node["id"])
    return [node for node in nodes if node["id"] in found]


def _decoded(encoded) -> str:
    import base64
    try:
        return base64.urlsafe_b64decode(str(encoded) + "=" * (-len(str(encoded)) % 4)).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return ""


def attempt_outcome(route, meta) -> dict:
    """The recorded end of one attempt: verdict, blocker line and root-bound artifact path, read
    from its own terminal envelope. Missing or unreadable parts are omitted, never inferred."""
    from codex_dispatch_terminal import inspect_terminal_attempt, inspect_terminal_log
    found = {}
    try:
        view = inspect_terminal_log(meta.get("log_file")) or {}
    except (OSError, ValueError, TypeError):
        view = {}
    blocker = " ".join(str(view.get("blocker") or "").split())
    if view.get("verdict"):
        found["verdict"] = str(view["verdict"])
    if blocker and blocker not in {"-", "none"}:
        found["blocker"] = blocker[:_PRIOR_ROUND_LIMITS["chars"]]
    artifact = _decoded(meta.get("review_artifact_b64") or "")
    if not artifact:
        try:
            terminal = inspect_terminal_attempt(
                meta.get("log_file"), worktree=meta.get("cwd") or route.get("cwd"),
                artifact_root_metadata=meta.get("artifact_root") or route.get("artifact_root"),
                artifact_binding=meta)
            artifact = _decoded(terminal.get("artifact_path_b64") or "")
        except (OSError, ValueError, TypeError):
            artifact = ""
    if artifact and Path(artifact).is_file():
        found["artifact"] = artifact
    return found


def attempt_changes(route, meta) -> list[str]:
    """Commits and paths changed since one attempt's recorded ``launch_head``, by read-only Git."""
    import artifact_context
    head, worktree = str(meta.get("launch_head") or ""), route.get("cwd")
    if (not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head) or not worktree
            or route.get("source_commit") == "unversioned"):
        return []

    def git(*args):
        try:
            result = subprocess.run(["git", "-C", str(worktree), *args], capture_output=True,
                                    env=artifact_context._readonly_git_env(), timeout=5, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return None
        return result.stdout.decode("utf-8", "replace") if result.returncode == 0 else None

    lines = []
    from dispatch_replacement import commits_after
    observed = commits_after(worktree, head, timeout=5)
    commits = [f"{commit[:12]} {subject}" for commit, subject in observed or ()]
    if observed is not None:
        shown = "; ".join(commits[:_PRIOR_ROUND_LIMITS["commits"]]) or "none"
        more = len(commits) - _PRIOR_ROUND_LIMITS["commits"]
        lines.append(f"commits since `{head[:12]}`: {shown}" + (f" (+{more} more)" if more > 0 else ""))
    diff = git("diff", "--name-only", head, "--")
    paths = [line for line in (diff or "").splitlines() if line.strip()]
    if diff is not None:
        shown = ", ".join(f"`{path}`" for path in paths[:_PRIOR_ROUND_LIMITS["paths"]]) or "none"
        more = len(paths) - _PRIOR_ROUND_LIMITS["paths"]
        lines.append(f"paths changed since `{head[:12]}`: {shown}" + (f" (+{more} more)" if more > 0 else ""))
    return lines


def judge_findings(route, node_id, rows=None, jobs=None) -> list[str]:
    """``<judge> <attempt>: <artifact>`` for each stage that judges this node (``judging_stages``)
    whose latest verdict still holds an open 🔴 list (``open_blocking_verdict``: not one the owner
    already disposed): the findings this node's next round closes."""
    import review_round_cap as ROUND
    rows = _lineage_rows(route, jobs) if rows is None else rows
    found = []
    for judge in judging_stages(route, node_id):
        worker = judge.get("worker_type") or ("review" if judge.get("kind") == "review-worker" else "test")
        meta = ROUND.open_blocking_verdict(rows.get(judge["id"], ()), worker)
        if meta is None:
            continue
        outcome = attempt_outcome(route, meta)
        text = f"{judge['id']} {meta.get('attempt_id', 'unknown')} ({meta.get('note', 'blocking')})"
        if meta.get("review_artifact_b64"):
            from review_convergence import handoff_report
            report = handoff_report(meta, jobs)
            text += f": `{report}`" if report else " (prior report unverified)"
        elif outcome.get("artifact"):
            text += f": `{outcome['artifact']}`"
        if outcome.get("blocker"):
            text += f" — blocker: {outcome['blocker']}"
        found.append(text)
    return found


def prior_round_context(route, node_id, jobs) -> str:
    """What the next round of a producing stage needs from the round before it, from records the
    runtime already keeps: the blocking findings of the stages that judge it, its own previous
    attempt's recorded end, the leg items it left unmet, and what changed since that attempt began.

    Empty when neither its own latest settled attempt nor a judging stage's latest verdict is
    blocking: an ordinary first run carries no history."""
    from dispatch_attempt_policy import OPEN_STATES, readable_result
    node = {n["id"]: n for n in _route_nodes(route)}.get(node_id)
    if not node or not jobs:
        return ""
    rows = _lineage_rows(route, jobs)
    findings = judge_findings(route, node_id, rows, jobs=jobs)
    settled = [meta for status, meta in rows.get(node_id, ()) if status not in OPEN_STATES]
    own = settled[-1] if settled else None
    own_result = readable_result(own) if own else ""
    if not findings and own_result not in {"FAIL", "BLOCKED"}:
        return ""
    lines = []
    if findings:
        lines.append("- Findings to close: " + "; ".join(findings))
        if node.get("completion_gate") == "code-execute" and route.get("capability") == "autopilot-code":
            from review_dialogue import correction_reports
            lines.extend(f"- Advisory review dialogue for the existing correction: {path}"
                         for path in correction_reports(route, node_id, rows))
    if own is not None:
        outcome = attempt_outcome(route, own)
        text = f"- Your previous attempt {own.get('attempt_id', 'unknown')} ended {own.get('note') or own_result or 'settled'}"
        if outcome.get("blocker"):
            text += f" — blocker: {outcome['blocker']}"
        if outcome.get("artifact"):
            text += f"; its report: `{outcome['artifact']}`"
        lines.append(text)
        if own_result == "BLOCKED":
            lines.append("- Continue only the unfinished items in that exact report; preserve existing partial work and commits.")
            try:
                import route_authority
                unmet = route_authority._blocked_round_items(route, own)
            except Exception:  # the items are a help, never a reason to withhold the context
                unmet = None
            if unmet:
                lines.append("- Leg items it left unmet: " + ", ".join(sorted(unmet)))
        lines += [f"- {line}" for line in attempt_changes(route, own)]
    return ("\n\n## Previous round (runtime record)\n" + "\n".join(lines) + "\n"
            "- Read the findings and your previous report first; close every 🔴 they list together, "
            "building on the changes already made rather than starting over.\n")


# A blocker line's class, from fixed patterns read in order. The class decides what changes
# when a failure repeats: an environment or host limit moves the work, a scope or input gap goes
# to the owner, any other one moves it to a stronger profile. Unmatched text is "other", whose
# only cost is a stronger model.
_BLOCKER_CLASSES = (
    ("environment", re.compile(
        r"EPERM|EACCES|permission denied|operation not permitted|sandbox|socket|AF_UNIX|loopback"
        r"|\bbind\b|network|tmux|/proc\b|index\.lock|chromium|browser|playwright|소켓|샌드박스"
        r"|\bnode(?:js)?\b[^.;]{0,30}(?:not found|missing|unavailable|absent)|command not found"
        r"|not installed", re.I)),
    ("host-resource", re.compile(
        r"out of memory|\bOOM\b|no space left|disk (?:full|quota)|\bGPU\b|CUDA|memory cap|cgroup|no-swap",
        re.I)),
    ("scope", re.compile(
        r"out-of-scope|outside (?:the |its |my )?(?:fixed[- ]file |write[_ -]?)?scope|fixed[_ -]files?"
        r"|not (?:in|within) (?:the )?scope", re.I)),
    ("input", re.compile(
        r"missing (?:input|artifact|plan|brief|handoff)|handoff (?:was |is )?(?:missing|absent)"
        r"|(?:predecessor|upstream) (?:stage|output|marker|artifact)s? (?:is |are )?"
        r"(?:missing|absent|not (?:ready|published))", re.I)),
    ("test-failure", re.compile(r"\btests? (?:fail|failed|failing)\b|assertion|\bFAILED\b|regression", re.I)),
)
PLACE_CLASSES = frozenset({"environment", "host-resource"})
# A scope or missing-input repeat needs the owner's decision, not a stronger model.
OWNER_CLASSES = frozenset({"scope", "input"})


def blocker_class(text) -> str:
    """The fixed class of one blocker line; "other" when no pattern matches."""
    text = str(text or "")
    return next((name for name, pattern in _BLOCKER_CLASSES if pattern.search(text)), "other")


def _own_round_signature(route, meta, result) -> dict:
    """One failed round of a producing stage: its blocker class and unmet leg items."""
    unmet = None
    if result == "BLOCKED":
        try:
            import route_authority
            unmet = route_authority._blocked_round_items(route, meta)
        except Exception:  # unjudgeable items leave the class to sign the round
            unmet = None
    return {"kind": "own", "cls": blocker_class(attempt_outcome(route, meta).get("blocker", "")),
            "unmet": unmet, "attempt": meta.get("attempt_id", "")}


def repeat_failure(route, node_id, jobs, rows=None) -> dict | None:
    """How many of a producing stage's latest settled rounds failed the same way.

    A round is one settled attempt of the stage that ended FAIL or BLOCKED -- a sub-session chain
    (serial sessions or parallel slices sharing ``session_chain_id``) is one round, signed by its
    latest failed session -- or one open blocking verdict of a stage that judges it
    (``judging_stages``, ``open_blocking_verdict``). Two rounds are the same failure when both
    come from the same judging stage, or both are the stage's own with the same blocker class and
    no progress on the unmet leg items (``route_authority.unmet_progress``, the rule
    ``blocked_progress`` reads). A judging PASS or a review the owner disposed ends the run, the
    stage's own pass ends a run of its own failures, and a transport death or a verdict-less judge
    is not a round. Returns ``{"streak", "signature", "class", "attempts"}``, None without a run."""
    import review_round_cap as ROUND
    import route_authority
    from dispatch_attempt_policy import OPEN_STATES, readable_result, verdict_pass
    rows = _lineage_rows(route, jobs) if rows is None else rows
    events = []
    chains: dict[str, list] = {}
    for status, meta in rows.get(node_id, ()):
        line = meta.get("_registry_line", -1)
        if meta.get("session_chain_id"):
            chains.setdefault(meta["session_chain_id"], []).append((line, status, meta))
            continue
        if status in OPEN_STATES:
            continue
        result = readable_result(meta)
        if result in {"FAIL", "BLOCKED"}:
            events.append((line, _own_round_signature(route, meta, result)))
        elif status == "done" and verdict_pass(meta):
            events.append((line, {"kind": "pass"}))
    for sessions in chains.values():
        if any(status in OPEN_STATES for _line, status, _meta in sessions):
            continue  # a chain still running is not a settled round
        sessions.sort(key=lambda item: item[0])
        failed = [(line, meta, readable_result(meta)) for line, _status, meta in sessions
                  if readable_result(meta) in {"FAIL", "BLOCKED"}]
        last_line = sessions[-1][0]
        if failed:
            _line, meta, result = failed[-1]
            events.append((last_line, _own_round_signature(route, meta, result)))
        elif any(status == "done" and verdict_pass(meta) for _l, status, meta in sessions):
            events.append((last_line, {"kind": "pass"}))
    for judge in judging_stages(route, node_id):
        worker = judge.get("worker_type") or ("review" if judge.get("kind") == "review-worker" else "test")
        for status, meta in rows.get(judge["id"], ()):
            if ROUND.classify_round_row(status, meta, worker_type=meta.get("worker_type") or worker) != "verdict":
                continue
            open_list = ROUND.open_blocking_verdict([(status, meta)], worker) is not None
            events.append((meta.get("_registry_line", -1),
                           {"kind": "judge", "judge": judge["id"], "attempt": meta.get("attempt_id", "")}
                           if open_list else {"kind": "break"}))
    events.sort(key=lambda item: item[0])

    def same(earlier, later):
        if earlier["kind"] != later["kind"]:
            return False
        if earlier["kind"] == "judge":
            return earlier["judge"] == later["judge"]
        return (earlier["cls"] == later["cls"]
                and not route_authority.unmet_progress(earlier["unmet"], later["unmet"]))

    run: list[dict] = []
    for _line, event in reversed(events):
        if event["kind"] == "break":
            break
        if event["kind"] == "pass":
            if not run or run[0]["kind"] == "own":
                break
            continue  # the stage passing its own checks is no news to a judge that keeps failing it
        if run and not same(event, run[-1]):
            break
        run.append(event)
    if not run:
        return None
    latest = run[0]
    signature = (("judge", latest["judge"]) if latest["kind"] == "judge"
                 else ("own", latest["cls"], tuple(sorted(latest["unmet"] or ()))))
    return {"streak": len(run), "signature": signature,
            "class": "judge" if latest["kind"] == "judge" else latest["cls"],
            "attempts": [event["attempt"] for event in reversed(run)]}


def plan_leg_prompt(route, node_id=None, primary_report=None) -> str:
    """The approved plan for this leg, read from the sealed decision: what finishes it, what
    verification looks at, what it hands over, and the direction the person chose. Empty for a
    route made from no plan. A verification stage is also told where to record each item.

    The owner and the stages that judge the leg base their verdict on it. A stage that
    produces the leg's work receives the same plan as context: its own verdict covers its
    assignment and the checks it can run, and the later stages or the owner judge the leg."""
    import route_plan as RP
    plan = RP.leg_plan(route)
    leg = (plan or {}).get("leg") or {}
    lines = []
    if leg.get("done_when"):
        lines.append("Done when (sealed ids, in this order):")
        lines += [f"- {item['id']}: {item['text']}" + (f" (check: `{item['check']}`)" if item.get("check") else "")
                  for item in leg["done_when"]]
    if leg.get("verify"):
        lines.append(f"Verify: {leg['verify']}")
    if leg.get("hands_over"):
        lines.append("Hands over to the next leg: " + "; ".join(leg["hands_over"]))
    for row in (plan or {}).get("handed_over") or []:
        lines.append(f"Handed over by leg {row['leg']}: " + "; ".join(row["items"]))
    if (plan or {}).get("later"):
        lines.append("Outside this plan (left for later in the approved plan; no leg starts them; "
                     "report each as remaining, not done): " + "; ".join(plan["later"]))
    if leg.get("parallel"):
        lines.append("Approved slices: use these when assigning workers or permitted sub-sessions; "
                     "report slices without results as unfinished: " + "; ".join(leg["parallel"]))
    added = {(n.get("plan_stage") or {}).get("id"): n["id"] for n in route.get("nodes") or [] if n.get("plan_stage")}
    for stage in leg.get("extra_stages") or []:
        if stage["id"] in added:
            lines.append(f"Stage the plan added: {added[stage['id']]} after {stage.get('after')}"
                         + (f" (verify: {stage['verify']})" if stage.get("verify") else ""))
        else:
            lines.append("Extra stage the plan suggests: " + ", ".join(f"{k} {v}" for k, v in stage.items()))
    if plan and plan.get("adopted_brief"):
        lines.append(f"Adopted direction: the brief {plan['adopted_brief']} (the person chose its route).")
    if not lines:
        return ""
    node = next((n for n in route.get("nodes") or [] if n.get("id") == node_id), {}) if node_id else {}
    if not judges_leg(node):
        judges = [n["id"] for n in _related_nodes(route, node_id, later=True) if judges_leg(n)]
        return ("Plan for this leg, as context (approved in the frame interview). The leg's verdict "
                f"belongs to {_named(judges, '')}{' and ' if judges else ''}the owner; base your verdict "
                "on your assignment and the checks your environment can run. A listed check it cannot "
                f"run is handed over to {_named(verification_receivers(route, node_id))}, "
                "not left unfinished:\n" + "\n".join(lines) + "\n\n")
    sidecar = qa_primary_items_sidecar(route, node_id, primary_report, plan=plan)
    if sidecar:
        lines.append(
            f"Record each done-when item in the required primary sidecar `{sidecar}`: "
            '{"schema": "leg_items_v1", "route_id": "' + str(route.get("route_id")) + '", "node": "'
            + str(node_id) + '", "attempt_id": "<your attempt id>", "items": [{"id": "d1", "state": '
            '"met|unmet|unknown", "note": "one line"}]} -- every sealed id once, no other id.')
    return "Plan for this leg (approved in the frame interview; base the verdict on it):\n" + "\n".join(lines) + "\n\n"


def auxiliary_arbitration_prompt(route, node_id, artifact="artifact") -> str:
    """Explain the existing gate using only the sealed realized groups and legs."""
    import dispatch_contract
    resolver = dispatch_contract._route_module()
    groups, required = resolver._auxiliary_groups_arbitrated_by(route, node_id)
    if not groups:
        return ""
    legs = [leg for group in groups for leg in resolver._realized_auxiliary_nodes(route, group)]
    lines = [
        f"Auxiliary arbitration for groups {', '.join(groups)}: {required} realized auxiliary leg(s) "
        f"({', '.join(leg['id'] for leg in legs)}). The {artifact} must carry "
        f"auxiliary_findings_considered with exactly {required} entries, one per auxiliary leg, "
        "stating how its findings affected the conclusion. Use Markdown frontmatter as follows:",
        "---", "auxiliary_findings_considered:",
        *(f'  - "{leg["id"]}: <finding and disposition>"' for leg in legs), "---",
    ]
    return "\n".join(lines) + "\n"


def automatic_consumer_prompt(route, node_id) -> str:
    additions = ((route.get("composed_recipe") or {}).get("compose") or {}).get("auto_completed_nodes", [])
    addition = next((row for row in additions if row["id"] == node_id
                     and row["reason"] != "terminal-anchor"), None)
    if addition is None:
        return ""
    node = next(node for node in route["nodes"] if node["id"] == node_id)
    return (
        f"Your automatic registry consumer {node_id}: read every predecessor result "
        f"({', '.join(node.get('depends_on') or [])}) and complete the existing "
        f"{node['completion_gate']} gate using only your sealed inputs, outputs and write scope.\n"
        + auxiliary_arbitration_prompt(route, node_id) + "\n")


def owner_close_prompt(args) -> str:
    """Project the automatic closing node and its existing arbitration obligation."""
    if getattr(args, "worker_type", None) != "owner":
        return ""
    route_file = getattr(args, "route_file", None) or getattr(getattr(args, "owner_route_binding", None), "route_file", None)
    if not route_file:
        return ""
    try:
        route = json.loads(Path(route_file).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return ""  # Preview-only bindings retain the existing prompt fallback.
    lines = []
    for node in route.get("nodes") or []:
        if node.get("completion_gate") != "compose-owner-close":
            continue
        lines.append(
            f"Your automatic closing node {node['id']}: finish every predecessor "
            f"({', '.join(node.get('depends_on') or [])}), read all their results, reconcile findings, "
            f"and write only {', '.join(node['outputs'])}. No publication, synchronization, or edits to prior artifacts.")
        arbitration = auxiliary_arbitration_prompt(route, node['id'], "closing summary")
        if arbitration:
            lines.append(arbitration.rstrip())
    return "\n".join(lines) + ("\n\n" if lines else "")


def _child_scope_environment(args, route, environ, source_worktree=None):
    """Project validated launch identity over the caller's context for scope lookup.

    Prompt construction runs before adapters build the child environment. Keep
    inherited producer-cycle and review bindings intact, while replacing the
    parent-specific route node/worktree with the child values already checked
    by the wrapper. The linked-slice worktree is supplied only by
    ``_linked_slice_source_worktree`` after its parent and repository checks.
    """
    child = dict(environ or {})
    route_file = getattr(args, "route_file", None)
    route_id = getattr(args, "route_id", None) or route.get("route_id")
    artifact_root = getattr(args, "artifact_root", None) or route.get("artifact_root")
    node_id = getattr(args, "route_node", None)
    binding = getattr(args, "review_output_binding", None)
    worktree = (source_worktree
                or (binding or {}).get("worktree")
                or getattr(args, "worktree", None)
                or route.get("cwd"))

    if route_file:
        child["AGENT_ROUTE_FILE"] = str(route_file)
    if route_id:
        child["AGENT_ROUTE_ID"] = str(route_id)
    child["AGENT_ROUTE_NODE"] = str(node_id or "")
    if artifact_root:
        child["AGENT_ARTIFACT_ROOT"] = str(artifact_root)
    if worktree:
        child["AGENT_DISPATCH_WORKTREE"] = str(worktree)
    parent_attempt_id = getattr(args, "parent_attempt_id", None)
    if parent_attempt_id:
        child["AGENT_DISPATCH_PARENT_ATTEMPT_ID"] = str(parent_attempt_id)
    attempt_id = getattr(args, "attempt_id", None)
    if attempt_id:
        child["AGENT_DISPATCH_ATTEMPT_ID"] = str(attempt_id)
    return child


def _scope_node_id(args, route):
    node_id = getattr(args, "route_node", None)
    if (not node_id and getattr(args, "worker_type", None) == "owner" and one_shot_owner(route)
            and any(node.get("id") == "one-shot" for node in route.get("nodes") or [])):
        return "one-shot"
    return node_id


def declared_scope_prompt(args, environ) -> str:
    """This node's declared scope (`node_scope_prompt`), resolved as `assignment_prompt` resolves it; '' without
    a route file."""
    route_file = getattr(args, "route_file", None)
    if not route_file:
        return ""
    route = json.loads(Path(route_file).read_text(encoding="utf-8"))
    source_worktree = _linked_slice_source_worktree(args, route)
    scope = resolve_node_scope(
        route, _scope_node_id(args, route), _child_scope_environment(args, route, environ, source_worktree),
        parent_attempt_id=getattr(args, "parent_attempt_id", None), route_file=route_file,
        source_worktree=source_worktree, source_worktree_verified=source_worktree is not None)
    return node_scope_prompt(scope, route, route_file) + run_outputs_prompt(route, _scope_node_id(args, route))


def assignment_prompt(args, task: str, environ) -> str:
    """Project the route's input/output boundary, rather than ask a caller to copy it.

    A frame consumes the requested work as analysis input. In particular the
    final task's report filename is not that frame's output filename. Route
    validation and the write oracle retain authority over paths.
    """
    if getattr(args, "worker_type", None) != "frame":
        route_file = getattr(args, "route_file", None)
        if not route_file:
            plan_prompt = ""
            owner_scope = ""
            binding = getattr(args, "owner_route_binding", None)
            bound_route_file = getattr(binding, "route_file", None)
            if getattr(args, "worker_type", None) == "owner" and bound_route_file:
                try:
                    route = json.loads(Path(bound_route_file).read_text(encoding="utf-8"))
                    plan_prompt = plan_leg_prompt(route)
                    if one_shot_owner(route):
                        scope_env = _child_scope_environment(args, route, environ)
                        scope_env["AGENT_ROUTE_FILE"] = str(bound_route_file)
                        scope = resolve_node_scope(route, "one-shot", scope_env, route_file=bound_route_file,
                                                   parent_attempt_id=getattr(args, "parent_attempt_id", None))
                        owner_scope = node_scope_prompt(scope, route, bound_route_file)
                except (OSError, ValueError, KeyError, TypeError, AttributeError):
                    pass
            steps = owner_route_steps_prompt(args, environ, task)
            return (f"Assignment:\n{task.rstrip()}\n\n{worker_decisions_prompt(args)}{completion_scope_prompt()}"
                    f"{plan_prompt}{owner_scope}{steps}{owner_gate_prompt(args)}"
                    f"{'' if steps else owner_inline_marker_prompt(args)}{owner_close_prompt(args)}")
        route = json.loads(Path(route_file).read_text(encoding="utf-8"))
        source_worktree = _linked_slice_source_worktree(args, route)
        scope_environment = _child_scope_environment(args, route, environ, source_worktree)
        scope = resolve_node_scope(
            route, _scope_node_id(args, route), scope_environment,
            parent_attempt_id=getattr(args, "parent_attempt_id", None),
            route_file=route_file,
            source_worktree=source_worktree,
            source_worktree_verified=source_worktree is not None,
        )
        from verification_runtime import assignment_hint
        steps = owner_route_steps_prompt(args, environ, task)
        plan_leg = plan_leg_prompt(route, getattr(args, 'route_node', None),
                                   getattr(args, 'report_file', None))
        return (f"Assignment:\n{task.rstrip()}\n\n{worker_decisions_prompt(args, task)}{completion_scope_prompt()}"
                f"{assignment_hint(route, getattr(args, 'route_node', None))}"
                f"{plan_leg}"
                f"{node_scope_prompt(scope, route, route_file)}{run_outputs_prompt(route, getattr(args, 'route_node', None))}"
                f"{reopened_output_prompt(args, route, scope)}"
                f"{node_inputs_prompt(route, getattr(args, 'route_node', None), scope.output_dir)}"
                f"{inherited_run_inputs_prompt(args, route)}"
                f"{handed_over_prompt(route, getattr(args, 'route_node', None), scope.output_dir)}"
                f"{input_sources_prompt(route, getattr(args, 'route_node', None))}"
                f"{stage_spec_transaction_prompt(args, route)}\n"
                f"{automatic_consumer_prompt(route, getattr(args, 'route_node', None))}"
                f"{steps}{owner_gate_prompt(args)}{'' if steps else owner_inline_marker_prompt(args)}{owner_close_prompt(args)}")
    outputs = []
    route_file = getattr(args, "route_file", None)
    if route_file:
        route = json.loads(Path(route_file).read_text(encoding="utf-8"))
        source_worktree = _linked_slice_source_worktree(args, route)
        scope_environment = _child_scope_environment(args, route, environ, source_worktree)
        scope = resolve_node_scope(
            route, getattr(args, "route_node", None), scope_environment,
            parent_attempt_id=getattr(args, "parent_attempt_id", None),
            route_file=route_file,
            source_worktree=source_worktree,
            source_worktree_verified=source_worktree is not None,
        )
        outputs = (
            _resolved_paths(scope.output_dir, scope.outputs) if scope.output_dir else list(scope.outputs)
        )
    return (
        "User goal to analyze (the later owner's task):\n"
        f"{task.rstrip()}\n\n"
        "Current assignment: produce your frame direction brief, with options and a direction verdict. "
        "Keep the analysis within the user's scope. Output filenames in the user goal describe the later "
        "task; this frame produces only its own declared brief.\n"
        + ("This frame's declared output: " + json.dumps(outputs, ensure_ascii=False) + "\n" if outputs else "")
        + "\n"
    )


def _linked_slice_source_worktree(args, route) -> Path | None:
    """Reuse the wrapper's exact live-parent validation for a declared slice.

    Only a stage-authority-zero sub-session with the exact resolved parent may
    use its linked execution worktree for source provenance. Ordinary children,
    incomplete bindings, and review-bound launches keep the route/environment
    worktree check unchanged.
    """
    candidate = getattr(args, "worktree", None)
    parent = getattr(args, "parent_binding", None)
    parent_attempt_id = getattr(args, "parent_attempt_id", None)
    if (not candidate or not parent or not parent_attempt_id
            or getattr(parent, "attempt_id", None) != parent_attempt_id
            or getattr(args, "review_output_binding", None)):
        return None
    metadata = {
        "subsession_id": getattr(args, "subsession_id", None),
        "stage_authority": str(getattr(args, "stage_authority", 1)),
    }
    import dispatch_contract
    if not dispatch_contract.is_linked_worktree_slice(metadata):
        return None
    sealed = route.get("cwd")
    parent_worktree = getattr(parent, "worktree", None)
    if not sealed or not parent_worktree:
        return None
    sealed_path = Path(str(sealed)).expanduser().resolve(strict=False)
    parent_path = Path(str(parent_worktree)).expanduser().resolve(strict=False)
    source_path = Path(str(candidate)).expanduser().resolve(strict=False)
    if parent_path != sealed_path or source_path == sealed_path:
        return None
    if (dispatch_contract.canonical_repository_identity(source_path)
            != dispatch_contract.canonical_repository_identity(sealed_path)):
        return None
    return source_path


def worker_ending_prompt(*, supervised_owner: bool = False) -> str:
    """One ending rule for every adapter; supervised wait turns are nonterminal."""
    wait = (
        "End an intermediate child-registration or resource-wait turn only with the "
        "standalone line `runtime_wait: registered-children`, without a three-line handoff. "
        "That line must be your entire message — no receipt, summary, or other text before "
        "or after it. Never write a completion receipt; the runtime supplies it. "
        if supervised_owner else ""
    )
    # State both ends: "nothing after it" alone allowed a summary before the
    # envelope in two 2026-07-28 pipelines, losing their terminal handoff.
    return (
        wait + "For the terminal final response, end with the kernel's exact three-line "
        "handoff as the entire message — no summary sentence before it, nothing after it.\n"
    )


def _makes_the_work_before_its_review(args) -> bool:
    """True for the owner `one_shot_review_prompt` addresses: its only children review work it has yet to make."""
    route_file = getattr(args, "route_file", None) or getattr(getattr(args, "owner_route_binding", None), "route_file", None)
    if not route_file:
        return False
    try:
        return one_shot_review_route(json.loads(Path(route_file).read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def supervised_owner_prompt(args=None) -> str:
    first = (
        "make, check and commit the work yourself first, and only then start its independent review with the "
        "command your task gives; until that start there is no child to wait for. "
        if _makes_the_work_before_its_review(args) else
        "launch the current batch through its checked dispatch surface. "
    )
    return (
        "Runtime-owned completion join: " + first +
        "A start receipt proves launch with registered=1, started=1, child_spawned=1. "
        "Yield exactly `runtime_wait: registered-children` as your entire message — no receipt, "
        "summary, or other text before or after it. Never write a completion receipt; the runtime "
        "supplies it. The runtime waits and resumes this owner "
        "after model children, the exact route-bound resource, or the route's parent deploy request. For a resource, use the normal "
        "runner receipt confirming payload_spawned and supervisor_alive, then yield instead of "
        "waiting for training inside a Bash turn. Resource exit is not verification PASS. "
        "with an exact receipt. It also acknowledges delivery and retains unresolved cleanup. "
        "Use the result to continue authorized work within the existing gates. "
        "Inspection commands are available when needed; they are not a delivery acknowledgement.\n\n"
    )


def unit_verdict_prompt(worker_type: str) -> str:
    """How a unit route's review opens its report so the runtime can read a FAIL end as a finished review.

    The runtime treats a `verdict: FAIL` end as finished work (a review that found blocking issues) only
    when the report opens on a closed review verdict line (`codex_dispatch_terminal.closed_review_kind`,
    the one an audit report carries, a unit's also without its head); the units name their own verdict tokens (clean/issues,
    CLEAN/FINDINGS), which that reading does not know."""
    if worker_type != "review":
        return ""
    return ("Open the report (its first line that is not a heading) with the review's closed verdict, as "
            "`Final verdict: changes requested — head <sha>` when you found blocking issues, or "
            "`Final verdict: mergeable — head <sha>` when you found none (`hold` for a held review); "
            "<sha> is the commit you reviewed (`git rev-parse HEAD`); where there is no git repository, leave out "
            "` — head <sha>` and keep the verdict wording. Then say what you found. "
            "If you could not do the review, end `BLOCKED` and say what stopped you.\n")


_TERMINAL_CONTRACT_START = "<!-- worker-terminal-contract:start -->"
_TERMINAL_CONTRACT_END = "<!-- worker-terminal-contract:end -->"


def unit_safety_prompt(worker_type: str) -> str:
    """The kernel's safety lines for a unit route's worker, whose first instruction is not the whole kernel.

    Only what keeps a bounded worker inside its node: its role, its guards and scope, what it leaves to
    the supervisor, and where its scratch goes. (Starting another worker is `unit_call_prompt`.)"""
    lines = ["You are a bounded worker, not the user-facing main session. Treat the assigned route, node "
             "scope and completion gate as fixed. Preserve permission, safety and git-state guards, and write "
             "only inside the assigned scope.",
             "Do not perform merge, release, installation, cleanup or UI/status publication, and do not publish "
             "task branches or PRs; integration and cleanup stay with the supervisor.",
             "Make temporary files, copies and test checkouts under `$TMPDIR`, never directly under `/tmp`; "
             "`$TMPDIR` is removed a day after the work ends. Keep output in the artifact; retire only your own "
             "scratch, never user worktrees, native HOME, existing experiments, parent or sibling roots, or "
             "shared runtime state."]
    if worker_type == "review":
        lines.append("Inspect only the assigned question and evidence; source is read-only unless the node's scope "
                     "says otherwise. Record prioritized findings, locations, checks and uncertainty in the review "
                     "artifact. Do not implement fixes or widen the review.")
    return "\n".join(lines) + "\n"


_WRITES_LINE_RE = re.compile(r"^writes:[ \t]*(\S+?)[ \t]*(?:#.*)?$", re.MULTILINE)


def unit_output_folder_prompt(root: Path, unit: str | None, scope: "NodeScope") -> str:
    """One line naming a unit route leg's own output folder, only for a unit whose head says `writes: output`.

    Such a unit's text names its place as `{output_dir}`, `{out_dir}` or the assigned artifact path; in a unit
    route that is the leg's folder. Any other leg (a read-only one) gets "", so its instruction is unchanged."""
    path = unit_persona_path(root, unit)
    front = _FRONTMATTER_RE.match(path.read_text(encoding="utf-8")) if path else None
    found = _WRITES_LINE_RE.search(front.group(0)) if front else None
    if not found or found.group(1) != "output":
        return ""
    folder = next((value[:-3] for value in _resolved_write_scopes(scope)[0]
                   if value.endswith("/**") and Path(value).is_absolute()), None)
    if folder is None:
        return ""
    return (f"Your output folder is {folder}/: the unit text's `{{output_dir}}`, `{{out_dir}}` and assigned artifact "
            "path all mean it. Name each file you made by its path in your report.\n")


def unit_call_prompt(root: Path) -> str:
    """How a unit route's worker hands a lookup to another worker (the one way a worker starts another).

    One read-only unit worker per question, opened by `compose --start --unit <u> --ephemeral`: nothing
    lands in the project's artifact folder, and its answer comes back as the `Answer:` text of the wait
    result. The called worker carries the same limits and its scope is its own read-only report: starting
    it widens nothing of yours. What a worker leaves running when it ends is stopped with it."""
    command = f"python3 {root / 'utilities' / 'capability-route.py'} compose --start --unit <family/name> --ephemeral --prompt-file <brief>"
    return ("Starting another worker: hand a read-only lookup you need (a search, many files to read, text to "
            f"transcribe) to a unit worker with `{command}`; the brief holds the question. Run the wait command its "
            "receipt prints and read the `Answer:` text. Wait for it before you end: a worker you started is "
            "stopped when you end. If the start is refused (the shared worker limit), say so in your result; "
            "never start the same question again.\n")


def worker_terminal_contract(root: Path) -> str:
    """The kernel's short completion contract, reusable after native compaction."""
    kernel = (root / "roles" / "worker-bootstrap.md").read_text(encoding="utf-8")
    return kernel.split(_TERMINAL_CONTRACT_START, 1)[1].split(_TERMINAL_CONTRACT_END, 1)[0].strip()


def render_worker_bootstrap(root: Path, worker_type: str, unit: str | None = None,
                            field: str | None = None) -> str:
    """Return exactly one canonical kernel plus one type fragment.

    When the assigned route node carries a catalog ``unit``, the unit BODY from
    ``roles/units/<unit>.md`` is appended as the worker persona (kernel +
    worker-type overlay + [review stance] + unit body); a unit whose ``stance:``
    resolves under ``roles/units/`` gets that text just before its body. ``field``
    is the route's sealed field (``unit_route_field``): every unit gets that field's
    fundamentals, and a unit with field-keyed reference sections carries that field's
    only (``unit_field_reference``). Kernel and overlay mechanics are unchanged.
    """
    if worker_type not in WORKER_TYPES:
        raise ValueError(f"invalid worker type: {worker_type}")
    if worker_type == "frame" and not unit:
        unit = "plan/frame"
    paths = (
        root / "roles" / "worker-bootstrap.md",
        root / "roles" / "worker-types" / f"{worker_type}.md",
    )
    fragments = [path.read_text(encoding="utf-8").strip() for path in paths]
    # The section markers locate the recurring contract; workers need only its text.
    fragments[0] = "\n".join(
        line for line in fragments[0].splitlines()
        if line not in {_TERMINAL_CONTRACT_START, _TERMINAL_CONTRACT_END})
    persona = unit_persona_body(root, unit, field)
    if persona:
        stance = unit_stance_text(root, unit)
        if stance and stance not in persona:
            fragments.append(stance)
        fragments.append(persona)
    return "\n\n".join(fragments) + "\n"


@functools.lru_cache(maxsize=8)
def _gate_contracts_cached(path: str, mtime_ns: int) -> dict:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    table = data.get("completion_gate_contracts")
    return table if isinstance(table, dict) else {}


def _gate_contracts(root: Path | None) -> dict:
    """The portable ``completion_gate_contracts`` table; ``{}`` when unreadable."""
    try:
        path = Path(root or _REPO_ROOT) / "capabilities" / "topologies.json"
        return _gate_contracts_cached(str(path), path.stat().st_mtime_ns)
    except (OSError, ValueError):
        return {}


def assigned_contract(
    *,
    capability: str,
    worker_type: str,
    route_node: str | None,
    completion_gate: str | None = None,
    explicit: str | None = None,
    root: Path | None = None,
    unit: str | None = None,
) -> str:
    """Resolve the assigned portable contract without consulting worker role.

    The gate table is the source: a ``capability-doc`` gate names its contract
    file stem, any other gate kind is read through the entry capability. The
    node-id fallback (plan/execute/test/report -> code-*) is autopilot-code
    legacy only, so another capability's ``report`` node is not read as code-report.
    """
    if worker_type == "frame":
        return unit or "plan/frame"  # The injected unit is the contract, not the owner recipe.
    if explicit:
        return explicit
    if worker_type in {"stage", "review", "support"}:
        entry = _gate_contracts(root).get(completion_gate) if completion_gate else None
        if isinstance(entry, dict):
            if entry.get("kind") == "capability-doc" and entry.get("contract"):
                return Path(str(entry["contract"])).stem
            return capability
        if completion_gate and root and (Path(root) / "capabilities" / f"{completion_gate}.md").is_file():
            return completion_gate
        if capability == "autopilot-code" and route_node and route_node.lower() in STAGE_NODE_CONTRACT:
            return STAGE_NODE_CONTRACT[route_node.lower()]
    return capability


def _report_reference_line(args) -> str:
    if getattr(args, "worker_type", None) != "stage":
        return ""
    refs = REPORT_CONTRACT_REFERENCES.get(getattr(args, "completion_gate", None) or "", ())
    existing = [str(_REPO_ROOT / rel) for rel in refs if (_REPO_ROOT / rel).is_file()]
    if not existing:
        return ""
    return ("- This node's report format is specified in: " + ", ".join(existing)
            + " — read their report/bundle sections before writing.\n")


def contract_read_prompt(args, harness: str) -> str:
    """Retain the current-turn record as an input when tiny work was promoted."""
    promotion = ""
    binding = getattr(args, 'owner_route_binding', None)
    route_file = getattr(args, 'route_file', None) or getattr(binding, 'route_file', None)
    try:
        route = json.loads(Path(route_file).read_text())
        rid = getattr(args, 'route_id', None) or getattr(binding, 'route_id', None)
        target = Path(route['artifact_root']) / '.runtime/auto-record' / f"{rid}.promotion.md"
        if route.get('route_id') == rid and target.is_file():
            promotion = (f"- Prior inline turn evidence: {target}. Read its start snapshot, changes and observed checks; "
                         "the evidence names the original and prepared worktrees. Dirty edits can remain only in the original; "
                         "read task-scoped diffs there and reapply only the task's changes if preparation made a new worktree. "
                         "Preserve unrelated user edits and both worktrees. This is evidence, not completion or write authority.\n")
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return promotion + _contract_read_prompt(args, harness)


def owner_runtime_commands_prompt(assigned_contract: str) -> str:
    parent_command = (" or a complete spec-transaction command from the parent's `correct` input for the same "
                      "route, node, and worktree" if assigned_contract == "autopilot-code" else "")
    return (f"Run only the runtime commands your Route steps and the latest receipt print{parent_command}. "
            "You must never assemble a runtime command yourself.")


def _unit_is_whole_contract(args, harness: str) -> bool:
    """Whether the assigned contract has no Skill in this adapter and the worker text already carries its unit."""
    skill = _REPO_ROOT / "adapters" / harness / "skills" / args.assigned_contract / "SKILL.md"
    return not skill.is_file() and unit_persona_path(_REPO_ROOT, getattr(args, "unit", None)) is not None


def _contract_read_prompt(args, harness: str) -> str:
    """One contract-loading instruction; frame units are already injected."""
    if args.worker_type == "frame":
        return ("- Your frame unit contract is already included above. Read its named inputs within "
                "the requested scope; no owner capability Skill or full harness bootstrap is needed.\n")
    if args.worker_type == "owner":
        # Absolute: an owner usually runs in another project, where a relative path misses.
        return (f"- Read only `{_REPO_ROOT}/capabilities/{args.assigned_contract}/references/owner-execution.md`. "
                f"{owner_runtime_commands_prompt(args.assigned_contract)} Read another reference or `core/` "
                "only when a receipt names that section.\n")
    if _unit_is_whole_contract(args, harness):
        return ("- Your unit instructions above are your whole contract; there is no "
                f"{args.assigned_contract} Skill to look for. Read only the inputs your assignment names; "
                "do not load a full harness bootstrap.\n" + _report_reference_line(args))
    if harness == "codex":
        line = (f"- Read only $AGENT_HOME/adapters/codex/skills/{args.assigned_contract}/SKILL.md; "
                "the typed bootstrap above already contains the exact portable unit persona.\n")
    elif harness == "claude":
        line = (f"- Read only the exposed {args.assigned_contract} Skill, named artifacts, and selected specialization. "
                "General Claude custom subagents may still inherit project CLAUDE.md; do not manually load a full harness bootstrap.\n")
    else:
        # By absolute path: OpenCode's native skill list withholds the stage and entry skills, and its
        # file reader expands no variable.
        skill = _REPO_ROOT / "adapters" / "opencode" / "skills" / args.assigned_contract / "SKILL.md"
        assigned = (f"`{skill}` (open the file; the skill tool does not list it)" if skill.is_file()
                    else f"the assigned {args.assigned_contract} Skill/mode")
        line = (f"- Read only {assigned} and named artifact inputs. "
                "Project instruction auto-load is not treated as physically masked; do not manually load a full harness bootstrap.\n")
    return line + _report_reference_line(args)


def _cycle_candidates(roots: list[Path], current_cycle: Path | None, deadline: float):
    """Yield cycle dirs: the current campaign first, then the whole project, newest name first."""
    def children(path: Path) -> list[Path]:
        try:
            with os.scandir(path) as it:
                return sorted((Path(e.path) for e in it if e.is_dir(follow_symlinks=False)),
                              key=lambda q: q.name, reverse=True)
        except OSError:
            return []

    seen: set[Path] = set()
    if current_cycle is not None:
        for cycle in children(current_cycle.parent):
            seen.add(cycle.resolve())
            yield cycle
    rest: list[Path] = []
    for root in roots:
        for campaign in children(root / "campaigns"):
            if time.monotonic() >= deadline:
                break
            rest.extend(children(campaign))
    for cycle in sorted(rest, key=lambda q: q.name, reverse=True):
        try:
            key = cycle.resolve()
        except OSError:
            continue
        if key not in seen:
            seen.add(key)
            yield cycle


def _first_valid(artifacts: Path, patterns) -> Path | None:
    for pattern in patterns:
        try:
            for match in sorted(artifacts.glob(pattern)):
                rel = match.relative_to(artifacts)
                if "_internal" in rel.parts or match.is_symlink() or not match.is_file():
                    continue
                if match.stat().st_size >= _EXEMPLAR_MIN_BYTES:
                    return match
        except OSError:
            continue
    return None


def _deliverable_exemplars(gate, artifact_root, environ, *, deadline_s: float = 1.5,
                           max_cycles: int = 60) -> list[Path]:
    """Newest sealed cycle's completed deliverable(s) for ``gate``: first MD and first HTML."""
    patterns = DELIVERABLE_EXEMPLARS.get(gate or "")
    if not patterns or not artifact_root:
        return []
    deadline = time.monotonic() + deadline_s
    base = Path(artifact_root)
    roots = [base]
    sibling = {".agent_reports": ".claude_reports", ".claude_reports": ".agent_reports"}.get(base.name)
    if sibling and (base.parent / sibling).is_dir():
        roots.append(base.parent / sibling)
    unique: list[Path] = []
    for root in roots:
        try:
            resolved = root.resolve()
        except OSError:
            continue
        if resolved not in unique:
            unique.append(resolved)
    cycle_env = artifact_cycle_environment(environ)
    cycle_dir = cycle_env["AGENT_ARTIFACT_CYCLE_DIR"] or (
        str(Path(cycle_env["AGENT_ARTIFACT_OUTPUT_DIR"]).parent) if cycle_env["AGENT_ARTIFACT_OUTPUT_DIR"] else "")
    current = Path(cycle_dir).resolve() if cycle_dir else None
    html_patterns, md_patterns = patterns
    inspected = 0
    for cycle in _cycle_candidates(unique, current, deadline):
        if inspected >= max_cycles or time.monotonic() >= deadline:
            break
        try:
            if current is not None and cycle.resolve() == current:
                continue
            inspected += 1
            if not (cycle / "manifest.json").is_file():
                continue
            artifacts = cycle / "artifacts"
            found = [p for p in (_first_valid(artifacts, md_patterns), _first_valid(artifacts, html_patterns)) if p]
        except OSError:
            continue
        if found:
            return found
    return []


def _query_tokens(task: str, worktree: str | None) -> str:
    """Project-name tokens plus up to 24 task words; path/URL-like and numeric tokens are dropped."""
    def usable(token: str) -> bool:
        return len(token) >= 2 and not token.isdigit() and not any(c in token for c in "/=:")

    picked = [t for t in (re.split(r"[-_.]", Path(worktree).name) if worktree else []) if usable(t)]
    task_words: list[str] = []
    for raw in (task or "")[:1200].split():
        token = raw.strip(".,;:()[]{}\"'`*#<>")
        if usable(token) and token not in task_words:
            task_words.append(token)
    return " ".join(dict.fromkeys(picked + task_words[:24]))


_MEMORY_AHEAD: dict = {}   # request -> (its reading thread, its one-item answer list)


def read_memory_ahead(args, environ) -> None:
    """Start the memory read of this worker's prompt beside the checks that come before the prompt.

    The prompt still asks for the same request and takes this answer only when the request is the
    same, so an argument a later step changes costs one more read, never another answer."""
    try:
        task = (Path(args.prompt_file).read_text(encoding="utf-8") if getattr(args, "prompt_file", None)
                else getattr(args, "prompt_text", None))
        request = _memory_request(args, task, environ) if task else None
        if request is None:
            return
        cmd, context, worktree, child_env = _memory_command(*request[0], **request[1])
        answer: list = []
        reader = threading.Thread(
            target=lambda: answer.append(_read_memory(cmd, context, worktree, child_env, 3.0)), daemon=True)
        _MEMORY_AHEAD[(tuple(cmd), context)] = (reader, answer)
        reader.start()
    except Exception:  # noqa: BLE001 - the prompt reads it itself
        pass


def _bootstrap_memory_block(topics, task, worktree, *, root=None, timeout_s: float = 3.0,
                            environ=None, labels=(), turn="", purpose="") -> str:
    """Bounded read-only preference bodies through ``mem bootstrap-context``; failure is ``""``.

    ``labels`` are exact capsule labels (``unit:<family/name>``, ``field:<id>``) and ``turn`` the piece of
    work. The user's records for everyone and the latest shared rules come without either; records tagged
    with a label follow the first, declared query groups fill the rest, one record once.
    """
    if not worktree:
        return ""
    cmd, context, worktree, child_env = _memory_command(
        topics, task, worktree, root=root, environ=environ, labels=labels, turn=turn, purpose=purpose)
    reader, answer = _MEMORY_AHEAD.pop((tuple(cmd), context), (None, None))
    if reader is not None:
        reader.join()
        if answer:
            return answer[0]
    return _read_memory(cmd, context, worktree, child_env, timeout_s)


def _memory_command(topics, task, worktree, *, root=None, environ=None, labels=(), turn="", purpose=""):
    """``(command, standard input, folder, environment)`` of one memory read."""
    q1 = " ".join(BOOTSTRAP_MEMORY_TOPICS[t] for t in topics if t in BOOTSTRAP_MEMORY_TOPICS)
    mem = Path(root or _REPO_ROOT) / "tools" / "memory" / "mem.py"
    cmd = [sys.executable, str(mem), "bootstrap-context", "--cwd", str(worktree)]
    for label in labels:
        cmd += ["--topic", label]
    if turn:
        cmd.append(f"--turn={turn}")
    if q1:
        cmd += ["--query", q1]
        q2 = _query_tokens(task, worktree)
        if q2:
            cmd += ["--query", q2]
    cmd += ["--max-bytes", str(_MEMORY_BLOCK_MAX_BYTES)]
    context = (purpose + task)[:1200] if task and labels else None
    if context:
        cmd.append("--examples-stdin")
    # The complete result and TimeoutExpired's partial bytes use the same wire encoding.
    child_env = dict(os.environ if environ is None else environ)
    child_env["PYTHONIOENCODING"] = "utf-8"
    return cmd, context, worktree, child_env


def _read_memory(cmd, context, worktree, child_env, timeout_s: float) -> str:
    try:
        done = subprocess.run(cmd, input=context, capture_output=True, encoding="utf-8",
                              timeout=timeout_s, cwd=str(worktree), env=child_env)
    except subprocess.TimeoutExpired as exc:
        # subprocess returns partial bytes on timeout, even in text mode.
        # Only a complete first section is usable. Drop any partial title.
        rules, complete, _ = (exc.stdout or b"").partition(b"\0")
        if context and complete and len(rules) <= _MEMORY_BLOCK_MAX_BYTES:
            return rules.decode("utf-8", "ignore").strip()
        return ""
    except (OSError, subprocess.SubprocessError, ValueError):
        return ""
    if done.returncode != 0:
        return ""
    out = done.stdout.encode("utf-8")[:_MEMORY_BLOCK_MAX_BYTES].decode("utf-8", "ignore").strip()
    return out


def rule_titles(label: str, worktree, count: int, *, timeout_s: float = 1.5) -> list[tuple[str, str]]:
    """``(id, title)`` of the first ``count`` user rules tagged ``label``, from the read a worker's prompt makes.

    One record takes the body the read always gives; its first line stands for its title. Any failure is ``[]``."""
    cmd, context, folder, child_env = _memory_command((), None, worktree, labels=(label,))
    lines = _read_memory([*cmd, "--limit", "1"], context, folder, child_env, timeout_s).splitlines()
    rows = [(row, lines[at + 1:at + 2]) for at, line in enumerate(lines) if (row := _delivered_line(line))]
    return [(row[1], row[3] or "".join(body).strip()[:119]) for row, body in rows if label in row[2]][:count]


BOOTSTRAP_SECTION_HEAD = "Unit bootstrap material (runtime-supplied, read-only reference):"
# What the assembly puts right after the bootstrap section (`assignment_prompt`, a frame's goal, a unit leg).
_BOOTSTRAP_NEXT_HEADS = ("Assignment:", "User goal to analyze (the later owner's task):")
_MEMORY_HEAD = ("# Saved preferences (bodies, read-only reference; prior user preferences "
                "and decisions, not overriding the assignment)")
_MEMORY_TITLE_LEADS = ("# Also matching, title and ID only", "# The user's latest shared rules, title and ID only")
# This unit writes down what one conversation said: a saved rule beside it could be written again as just said.
_MEMORY_WRITING_UNIT = "ops/session-tidy-memory"
_LATEST_WHY = "matched: latest"
_TITLE_BASELINE = "0" * 64   # no text has this digest: a title says nothing about the body behind it
_MEMORY_COUNT = re.compile(r"^\(\+\d+ more matching records not listed\)$")
_BOOTSTRAP_TAIL = "- If format guidance and your inputs disagree:"
_DELIVERED_HEAD = re.compile(
    r"^## \[(?P<kind>[^\]]+)\] (?P<id>\S+) \((?P<scope>[^)]*)\)(?: · (?P<why>matched: .*))?$")
_DELIVERED_TITLE = re.compile(r"^- \[(?P<kind>[^\]]+)\] (?P<id>\S+)(?: .*?)?(?: · (?P<why>matched: .*))?$")


# The launcher's request block opens with these words (``work_intent.REQUEST_PREFIX``, and its first form).
_REQUEST_OPENING = "Work request as written"
_MEMORY_CLOSE = "# End of saved preferences for attempt "
_CHANGES_HEAD = ("# Saved preferences changed since your earlier turn "
                 "(read-only; open a full record with mem show <id> --no-touch)")
_CHANGES_CLOSE = "# End of memory changes for attempt "
# The first complete heading after dispatch facts delimits the part written by the resume assembler.
_RESUME_INPUT = re.compile(
    r"^(?:Previous turn's result \(turn [0-9]+\):|Request for (?:this turn(?:, [^\n]+)?|the interrupted turn):"
    r"|Earlier requests for this turn, in order:|## Verified recovery context|## Batch leg / retry brief)\n", re.M)
_ATTEMPT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_CHANGE_REF = re.compile(r"([^\s=]+)=([0-9a-f]{64})")
_UPDATED_REF = re.compile(r"^- (\S+) \[이후 갱신\] ")
_REPLACED_REF = re.compile(r"^- (\S+) → (\S+) \[이후 대체\] ")
_WHY_SEP = " · matched: "


def _delivered_line(line: str):
    """``(form, id, why, title)`` of one current-format record or title line, else None (``title``: None for
    a body). The reason is the renderer's own tail: the last `` · matched: ``, so a title that carries those
    words stays a title."""
    head, title = _DELIVERED_HEAD.match(line), line.startswith("- [") and _DELIVERED_TITLE.match(line)
    at = line.rfind(_WHY_SEP)
    if at < 0:
        return None
    why = line[at + 3:]
    if head and head.group("why"):
        return "body", head.group("id"), why, None
    if title:
        return "title", title.group("id"), why, line[title.end("id"):at].strip()
    return None


def parse_delivered_memory(text: str, attempt_id: str | None = None, request: str | None = None) -> dict:
    """What one stored worker prompt's saved-preferences block carried, for the attempt that owns it.

    Returns ``{"evidence": ..., "records": [...]}``; each record has ``id``, ``form`` (body or title),
    ``why`` and ``body``, the text as delivered (a title line's is its title). ``evidence``:

    - ``current``: the block the assembly closed with this attempt's id (``# End of saved preferences for
      attempt <id>``), read exactly. The id exists only once the launch has begun, so no task text can carry
      it; any other block in the prompt is not evidence.
    - ``older-format``: a prompt from before that closing line, whose bootstrap section the launcher wrote
      (heading up to the empty line before the assignment or a frame's goal) holds record headers of the
      older renderer. Its bodies were not indented and could hold look-alike lines, so the ids are
      unconfirmed. That section is the one after the work request the prompt carries and before the first
      assignment heading; the request's end is proven only by ``request``, the route's sealed text, since
      the request may quote anything, its closing line included.
    - ``ambiguous``: such an older prompt where that is not the only candidate section, a section stands
      elsewhere, or the request it carries cannot be bounded; nothing is claimed.
    - ``none``: no block for this attempt (a block in the current format without this attempt's closing
      line is a quotation, not a delivery).
    """
    lines = text.split("\n")
    close = f"{_MEMORY_CLOSE}{attempt_id}" if attempt_id and _ATTEMPT_ID_RE.match(attempt_id) else None
    if close and close in lines:
        end = len(lines) - 1 - lines[::-1].index(close)
        start = next((n for n in range(end - 1, -1, -1) if lines[n] == _MEMORY_HEAD), None)
        if start is None:
            return {"evidence": "none", "records": []}
        records, current = [], None
        for line in lines[start + 1:end]:
            found = _delivered_line(line)
            if found:
                current = {"id": found[1], "form": found[0], "why": found[2], "body": found[3]}
                records.append(current)
                current = current if found[0] == "body" else None
            elif line.startswith("  ") and current is not None:
                current["body"] = (current["body"] + "\n" if current["body"] is not None else "") + line[2:]
            elif line.startswith(_MEMORY_TITLE_LEADS) or _MEMORY_COUNT.match(line):
                current = None
            else:   # the assembly writes nothing else here
                return {"evidence": "none", "records": []}
        return {"evidence": "current", "records": records}
    # Older prompts: the bootstrap section by its structure, record headers of the older renderer only.
    # A section whose block is in the current format but lacks this attempt's closing line is a quotation.
    # The launcher writes its section after the work request (``work_intent.request_block``) and before the
    # first assignment heading; the request's span is skipped only where the route's own text proves it.
    ambiguous = {"evidence": "ambiguous", "records": []}
    opening = next((n for n, line in enumerate(lines) if line.startswith(_REQUEST_OPENING)), None)
    start = skip = 0
    if opening is not None:
        if not isinstance(request, str) or not request.strip():
            return ambiguous
        import work_intent
        sealed = (request if request.endswith("\n") else request + "\n") + work_intent.REQUEST_END
        if not "\n".join(lines[opening + 1:]).startswith(sealed + "\n"):
            return ambiguous
        skip, start = opening + 1, opening + 1 + sealed.count("\n") + 1
    stop = next((n for n in range(start, len(lines)) if lines[n] in _BOOTSTRAP_NEXT_HEADS), len(lines))
    older_blocks = []
    for n, line in enumerate(lines):
        if line != BOOTSTRAP_SECTION_HEAD or skip <= n < start:
            continue
        end = next((e for e in range(n + 1, len(lines) - 1)
                    if lines[e] == "" and lines[e + 1] in _BOOTSTRAP_NEXT_HEADS), None)
        section = lines[n + 1:end] if end is not None else []
        if _MEMORY_HEAD not in section:
            continue
        block = section[section.index(_MEMORY_HEAD) + 1:]
        ids, quotation = [], False
        for at, item in enumerate(block):
            if item.startswith(_BOOTSTRAP_TAIL):
                break
            m = _DELIVERED_HEAD.match(item)
            # Only the current renderer indents bodies or closes a block: such a block without this
            # attempt's closing line is a quotation, not an older delivery.
            if item.startswith(_MEMORY_CLOSE) or (
                    m and m.group("why") and at + 1 < len(block) and block[at + 1].startswith("  ")):
                quotation = True
                break
            if m:
                ids.append((m.group("id"), m.group("why")))
        if ids and not quotation:
            older_blocks.append((n, end, ids))
    if not older_blocks:
        return {"evidence": "none", "records": []}
    if len(older_blocks) > 1:
        return ambiguous
    head, end, ids = older_blocks[0]
    if not (start <= head < stop and end == stop - 1):
        return ambiguous   # a section outside the launcher's own place is a quotation, not a delivery
    return {"evidence": "older-format",
            "records": [{"id": rid, "form": "body", "why": why, "body": None} for rid, why in ids]}


def fresh_memory_input(text: str, attempt_id: str, whole: bool, request: str | None = None) -> dict | None:
    """What a fresh session was handed; None for a block this attempt closed that cannot be read.

    Quoted text can carry any heading this file writes, so headings prove nothing about where a copy was
    cut. A block closed with this attempt's own line is read as it stands. Without that line, only a copy
    that still matches the digest the launcher recorded (``whole``) proves no block was supplied; an older
    copy is read only in the launcher's own section (``request``: the route's sealed request text)."""
    if f"{_MEMORY_CLOSE}{attempt_id}" in text.split("\n"):
        block = parse_delivered_memory(text, attempt_id)
        return block if block["evidence"] == "current" else None
    if whole:   # this launcher closes every block it supplies
        return {"evidence": "none", "records": []}
    # An older form lists ids at most; it never says that an id was not supplied.
    block = parse_delivered_memory(text, attempt_id, request)
    return block if block["evidence"] == "older-format" else {"evidence": "ambiguous", "records": []}


KEPT_INPUT_LIMIT = 4 * 1024 * 1024


def read_kept_input(jobs, meta, slug=None):
    """``(bytes, state, mtime)`` of the input the launcher kept for one attempt; ``state`` is ``kept``,
    ``missing`` or ``unreadable`` (bytes and mtime None). Only the registered adapter's own sibling of the
    attempt's log is opened, inside that registry's state root (``jobs``), never through a link or a path
    from a request; with ``slug`` the log must carry the row's own name. ``mtime`` is the opened file's."""
    from dispatch_contract_roots import validate_dispatch_log_dir
    from dispatch_log_retention import _prompt_name_for_log_name
    log = Path(str(meta.get("log_file") or ""))
    harness = meta.get("harness")
    name = _prompt_name_for_log_name(log.name, harness) if log.name else None
    if not name:
        return None, "missing", None
    try:
        if jobs is None or not log.is_absolute() or validate_dispatch_log_dir(jobs, log.parent) != log.parent:
            return None, "unreadable", None
        if slug is not None and log.name not in {f"{slug}.{meta.get('attempt_id')}.{harness}.jsonl",
                                                 f"{slug}.{harness}.jsonl"}:
            return None, "unreadable", None
        fd = os.open(log.with_name(name), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            status = os.fstat(handle.fileno())
            if not stat.S_ISREG(status.st_mode):
                return None, "unreadable", None
            data = handle.read(KEPT_INPUT_LIMIT + 1)
    except FileNotFoundError:
        return None, "missing", None
    except Exception:  # noqa: BLE001 -- one unreadable attempt never costs the others
        return None, "unreadable", None
    if len(data) > KEPT_INPUT_LIMIT:
        return None, "unreadable", None
    return data, "kept", status.st_mtime


def kept_input_evidence(data, kept, meta, attempt_id, *, request=None) -> dict:
    """What one attempt's kept input proves; the one judgement the work basis panel, ``status --memory``
    and the resume assembly share. ``data``/``kept`` come from ``read_kept_input``; ``request`` is the
    route's sealed request text (``_route_request_of``), which bounds an older copy's launcher section.

    ``state`` (``evidence`` in parentheses):

    - ``not-started`` (``none``): the registry says the native start never happened.
    - ``unknown-copy`` / ``unknown-unreadable``: no kept copy, or one that cannot be opened, is too large
      or is not strict UTF-8. ``unknown-start``: a copy, but no start evidence on the row.
      ``unknown-torn``: the copy differs from the digest the launcher recorded, its own block cannot be
      read, or a resumed turn lost its turn heading. ``unknown-format``: an older or digest-less copy
      whose delivery cannot be bounded. The ``evidence`` is the same word; nothing is claimed.
    - ``confirmed``: a fresh session's input. ``current`` (its own closed block, read exactly),
      ``none`` (the digest proves the whole copy held no block) or ``older-format`` (the launcher's own
      section of an older copy; ids unconfirmed).
    - ``resumed`` (``resumed``): a later turn of a session; it carries only its own corrections
      (``changes``), the baselines its footer handed on (``carried``) and, when it has one, its own closed
      block. ``delivered_evidence`` says which (``current``, ``none`` or ``older-format``).

    Records (``id``, ``form``, ``why``, ``body``) come only with ``confirmed`` and ``resumed``; a failed
    state has none, which means unknown, never zero. ``whole``: the copy matched the launcher's digest.
    ``head``: the text judged (a resumed turn's part before its first turn heading)."""
    result = {"state": "unknown-copy", "evidence": "unknown-copy", "whole": False, "older": False,
              "records": [], "changes": [], "carried": None, "head": None}

    def failed(state):
        return dict(result, state=state, evidence="none" if state == "not-started" else state)

    launched = attempt_launch_evidence(meta)
    if launched is False:
        return failed("not-started")
    if data is None:
        return failed("unknown-copy" if kept == "missing" else "unknown-unreadable")
    if launched is None:
        return failed("unknown-start")
    digest = meta.get("input_sha256")
    if digest and hashlib.sha256(data).hexdigest() != digest:
        return failed("unknown-torn")       # cut or changed since the launcher wrote it
    try:
        text = data.decode("utf-8")         # damaged bytes are never compared as if they were delivered text
    except UnicodeDecodeError:
        return failed("unknown-unreadable")
    resumed = meta.get("session") == "resumed"
    head = memory_turn_head(text, resumed)
    if head is None:
        return failed("unknown-torn")
    delivered = (parse_delivered_memory(head, attempt_id, request) if resumed
                 else fresh_memory_input(head, attempt_id, bool(digest), request))
    if delivered is None:
        return failed("unknown-torn")
    if delivered["evidence"] == "ambiguous":
        return failed("unknown-format")
    changes = parse_memory_changes(head, attempt_id)
    carried = _carried_memory_baselines(head, attempt_id) if resumed else None
    if resumed and not changes and delivered["evidence"] == "none" and carried is None:
        return failed("unknown-torn")
    return dict(result, state="resumed" if resumed else "confirmed",
                evidence="resumed" if resumed else delivered["evidence"], whole=bool(digest),
                older=delivered["evidence"] == "older-format", records=delivered["records"], changes=changes,
                carried=carried, head=head, delivered_evidence=delivered["evidence"])


def _route_request_of(meta):
    """The sealed request text of the route an attempt ran under, or None. Read from the route file its
    row names (``route_file``, else ``owner_route_file``, as the launcher chose), only when that file is
    the row's own route (``route_id``, else ``owner_route_id``)."""
    path = meta.get("route_file") or meta.get("owner_route_file")
    expected = meta.get("route_id") or meta.get("owner_route_id")
    if not path or not expected:
        return None
    try:
        route = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(route, dict) or route.get("route_id") != expected:
        return None
    request = route.get("work_request")
    text = request.get("text") if isinstance(request, dict) else None
    return text if isinstance(text, str) and text.strip() else None


def memory_reader_refusal(env=None):
    """Why the caller may not read the memory delivery detail, or None. The detail is for the person
    and the main session (the adopted direction); a registered worker keeps the ordinary status."""
    import session_tidy
    env = os.environ if env is None else env
    if session_tidy.is_worker(env) or env.get("AGENT_SESSION_ROLE", "").lower() in {
            "owner", "worker", "auxiliary", "reviewer"}:
        return ("memory-detail-main-session-only: the memory delivery detail is read by the person and "
                "the main session; a worker reads status without --memory/--attempt")
    return None


def attempt_launch_evidence(meta):
    """What the registry says about the native start: ``True`` once the launch fence attested it
    (``launch_started=1``, written right before the payload runs), ``False`` for a typed never-started
    outcome, else ``None``. A log or prompt file on disk is not start evidence: both exist before launch."""
    if meta.get("launch_started") == "1":
        return True
    if meta.get("launch_outcome") in {"never-launched", "reaped-before-publish"}:
        return False
    return None


def memory_turn_head(text: str, resumed: bool) -> str | None:
    """The part of a stored prompt the assembly wrote before quoted turn text: the whole prompt for a
    fresh session, the part before the first turn heading for a resumed one (None when that heading is
    gone, so a torn prompt never reads as a turn without memory)."""
    if not resumed:
        return text
    boundary = _RESUME_INPUT.search(text)
    return text[:boundary.start()] if boundary else None


def parse_memory_changes(text: str, attempt_id: str) -> list[dict]:
    """The corrections one resumed prompt carried: ``{"id", "to", "kind", "text"}`` (``to`` only for a
    replacement), from the block this attempt's closing line ends. Anything malformed is no evidence."""
    if not attempt_id or not _carried_memory_baselines(text, attempt_id):
        return []
    lines = text.split("\n")
    start = lines.index(_CHANGES_HEAD)
    end = next(n for n in range(start, len(lines)) if lines[n].startswith(_CHANGES_CLOSE))
    changes = []
    for line in lines[start + 1:end]:
        replaced, updated = _REPLACED_REF.match(line), _UPDATED_REF.match(line)
        match = replaced or updated
        if not match:
            continue
        said = line[match.end():]
        target = match[2] if replaced else None
        pointer = f" (mem show {target or match[1]} --no-touch)"
        changes.append({"id": match[1], "to": target, "kind": "replaced" if replaced else "updated",
                        "text": said[:-len(pointer)] if said.endswith(pointer) else said,
                        "title_only": said.endswith(pointer)})
    return changes


def _carried_memory_baselines(text, attempt_id) -> dict[str, str | None] | None:
    """Return {} for a quiet turn, None for broken evidence. A retired ID maps to None."""
    lines = text.split("\n")
    starts = [n for n, line in enumerate(lines) if line == _CHANGES_HEAD]
    ends = [n for n, line in enumerate(lines) if line.startswith(_CHANGES_CLOSE)]
    if not starts and not ends:
        if not text.strip() or any(_UPDATED_REF.match(line) or _REPLACED_REF.match(line) for line in lines):
            return None
        return {}
    if len(starts) != 1 or len(ends) != 1 or ends[0] <= starts[0] + 1:
        return None
    close = _CHANGES_CLOSE + attempt_id + " · "
    footer = lines[ends[0]]
    if not footer.startswith(close):
        return None
    refs = {}
    for pair in footer[len(close):].split():
        match = _CHANGE_REF.fullmatch(pair)
        if not match or match[1] in refs:
            return None
        refs[match[1]] = match[2]
    for line in lines[starts[0] + 1:ends[0]]:
        replacement = _REPLACED_REF.match(line)
        if replacement:
            source, target = replacement.groups()
            if source in refs or not refs.get(target):
                return None
            refs[source] = None
        else:
            update = _UPDATED_REF.match(line)
            if not update or not refs.get(update[1]):
                return None
    return refs


def memory_predecessor(meta):
    """The session an attempt resumed. A retried owner can still name the original follow-up."""
    if meta.get("worker_type") == "owner" and meta.get("automatic_retry_of"):
        return meta["automatic_retry_of"]
    return meta.get("continues_attempt_id")


def _retained_memory_baselines(jobs, previous, attempt_id, worktree, owner_field_only, mem):
    """``({id: body digest}, {id: title})`` of what the session still holds: the bodies, and the latest shared
    rules it knows by title alone, each as it was last told. Walks the retained chain newest first. A missing
    ID in a footer may have been hidden then, or be a title: a footer carries body digests only, so a title is
    read where it was given."""
    from dispatch_completion_join import JoinContractError, exact_attempt_row
    from dispatch_registry_cache import registry_read_scope
    from unit_continue import session_id_of

    baselines, titles, bodies, told, seen, lineage = {}, {}, set(), [], {attempt_id}, None
    session_id = None
    with registry_read_scope():
        while previous:
            if previous in seen or not _ATTEMPT_ID_RE.fullmatch(previous):
                return {}, {}
            seen.add(previous)
            try:
                row = exact_attempt_row(jobs, previous)
            except JoinContractError:
                break
            meta = row.metadata
            if meta.get("launch_started") != "1" or Path(row.raw.split("\t")[3]).resolve() != worktree:
                return {}, {}
            worker_type = meta.get("worker_type")
            if owner_field_only and (worker_type != "owner" or meta.get("dispatch_depth") != "1"):
                return {}, {}
            binding = (meta.get("owner_route_id") or meta.get("route_id"),
                       meta.get("owner_route_hash") or meta.get("route_hash"),
                       meta.get("route_node"), meta.get("harness"), worker_type, meta.get("unit"))
            if lineage is not None and lineage != binding:
                return {}, {}
            lineage = binding
            data, kept, _mtime = read_kept_input(jobs, meta, slug=row.slug)
            if data is None:
                break  # Keep newer confirmed deliveries, but never bridge a gap in the archive.
            recorded_session = session_id_of(meta)
            if recorded_session:
                if session_id and session_id != recorded_session:
                    break
                session_id = recorded_session
            # The panel's and the status's own judgement: a copy they leave unknown is no baseline here.
            judged = kept_input_evidence(data, kept, meta, previous, request=_route_request_of(meta))
            if judged["state"] not in ("confirmed", "resumed"):
                break
            if judged["delivered_evidence"] == "current":
                for record in judged["records"]:
                    rid, body = record["id"], record["body"]
                    if body is None or "=" in rid:
                        continue
                    if record["form"] == "title":
                        if record["why"].startswith(_LATEST_WHY):
                            titles[rid] = body
                        continue
                    bodies.add(rid)
                    if not body.endswith(mem.BOOTSTRAP_TRUNCATION_SUFFIX):
                        baselines.setdefault(rid, hashlib.sha256(body.encode("utf-8")).hexdigest())
                break
            if (judged["state"] != "resumed" or judged["delivered_evidence"] != "none"
                    or _MEMORY_HEAD in judged["head"] or judged["carried"] is None):
                break
            for rid, digest in judged["carried"].items():
                baselines.setdefault(rid, digest)
            told += reversed(judged["changes"])
            previous = memory_predecessor(meta)
    # Oldest notice first: a title told again, or a record in its place, is what the session knows now. Told
    # in full it is a body from then on, whatever was known of it, and its digest is in that footer.
    for change in reversed(told):
        target = change["to"] or change["id"]
        by_title = titles.pop(change["id"], None) is not None or target in titles
        if not change["title_only"]:
            bodies.add(target)
            titles.pop(target, None)
        elif by_title and target not in bodies:
            titles[target] = change["text"]
    return ({rid: digest for rid, digest in baselines.items() if digest is not None and rid not in titles}, titles)


def memory_changes_block(jobs, prev_attempt_id, *, attempt_id, labels, worktree, owner_field_only=False) -> str:
    """Report changes since a registered predecessor's kept input, for a resumed session only."""
    try:
        if not (attempt_id and _ATTEMPT_ID_RE.fullmatch(attempt_id) and prev_attempt_id):
            return ""
        mem_dir = str(_REPO_ROOT / "tools" / "memory")
        if mem_dir not in sys.path:
            sys.path.insert(0, mem_dir)
        import mem

        jobs, worktree = Path(jobs), Path(worktree or ".").resolve(strict=True)
        if not worktree.is_dir() or not mem.DB.is_file():
            return ""
        baselines, titles = _retained_memory_baselines(jobs, prev_attempt_id, attempt_id, worktree,
                                                       owner_field_only, mem)
        if not (baselines or titles):
            return ""
        project = mem.project_key(worktree)
        refs = [{"id": rid, "body_sha256": digest}
                for rid, digest in {**baselines, **dict.fromkeys(titles, _TITLE_BASELINE)}.items()]
        visible, changes = mem.reference_view(refs, project=project, labels=labels,
                                              owner_field_only=owner_field_only)
        # Of a rule known by title alone, only another title or a record in its place is news. The title
        # was told by a first prompt or by a notice, each with its own length.
        same = {rid for rid, title in titles.items() if rid in visible
                and title in (visible[rid]["headline"], mem.bootstrap_title(visible[rid]["headline"]))}
        changes = [change for change in changes if "to" in change or change["id"] not in same]
        lines, reported = [], {}
        for change, line in mem.reference_change_lines(changes):
            lines.append(line)
            baselines.pop(change["id"], None)
            reported[change.get("to", change["id"])] = change["body_sha256"]
        if not lines:
            return ""
        # A footer is part of the prompt too. Do not copy IDs that are no longer visible.
        # A visible change dropped by the budget keeps its old baseline for the next turn.
        deferred = {change["id"] for change in changes}
        baseline = {rid: digest for rid, digest in baselines.items() if rid in visible or rid in deferred}
        baseline.update(reported)
        footer = " ".join(f"{rid}={digest}" for rid, digest in baseline.items())
        return "\n".join([_CHANGES_HEAD, *lines, _CHANGES_CLOSE + attempt_id + " · " + footer])
    except Exception:  # A missing or unreadable baseline never prevents continuation.
        return ""


def memory_record_states(items, since: str = "", *, labels=None, worktree=None,
                         evidence: str = "current") -> dict[str, str]:
    """Each delivered record's state now, read-only, as ``<record>; <text>; <recipient>``.

    ``<record>`` is the current row against the lookup's own fences: ``active``, ``expired``,
    ``superseded by <id>``, ``merged into <id>`` (a settled split key; its last state from the log),
    ``withheld (flagged)``, ``not found``. ``<text>`` compares what the prompt
    carried: a whole body ``unchanged``/``changed since delivery``; a body the renderer cut is only an
    excerpt (``delivered excerpt unchanged; full text not compared``); a title or an older prompt falls back
    to the record's date (``changed since delivery`` or ``delivered text not recoverable``). ``<recipient>``
    asks whether the record's conditions still hold for that worker's ``labels`` in its ``worktree``'s project
    (the same predicate the lookup uses); without those facts, or once the worktree is gone, it is
    ``recipient qualification unknown``. Nothing of a
    record's text or labels is returned. Failure: ``unknown``."""
    items = list(items)
    states = {item["id"]: "unknown" for item in items}
    if not items:
        return states
    try:
        mem_dir = str(Path(_REPO_ROOT) / "tools" / "memory")
        if mem_dir not in sys.path:
            sys.path.insert(0, mem_dir)
        import mem as _mem
        if not _mem.DB.is_file():
            return states
        ids = list(dict.fromkeys(item["id"] for item in items))
        project = (_mem.project_key(Path(worktree)) if worktree and Path(str(worktree)).is_dir() else None)

        def read(con):   # one committed state, no file created or changed beside the store
            con.execute("BEGIN")
            placeholders = ",".join("?" * len(ids))
            found = {row[0]: row for row in con.execute(
                "SELECT id,status,superseded_by,updated,expires,injection_flag,body,topics,scope,cwd_origin,"
                f"{_mem.settled_preference_sql(con, 'r.id')} FROM records r WHERE id IN ({placeholders})", ids)}
            conflicts = {}
            if len(found) < len(ids) and _mem.has_sync_conflicts(con):
                conflicts = dict(con.execute(
                    "SELECT record_id,min(json_extract(CAST(variant_bytes AS TEXT),'$.type')='preference') "
                    "FROM sync_conflicts WHERE resolved_by IS NULL AND project_key IN (SELECT value FROM json_each(?)) "
                    f"AND record_id IN ({placeholders}) GROUP BY record_id",
                    [json.dumps(["global", *(_mem.project_names(project, con) if project else ())]), *ids]))
            merged = {rid: _mem.merge_trail(con, rid, project=project)
                      for rid in ids if rid not in found and rid not in conflicts}
            return found, conflicts, merged

        found, conflicts, merged = _mem._one_committed_state(read)
        today = datetime.now().date().isoformat()
        for item in items:
            row = found.get(item["id"])
            trail = merged.get(item["id"])
            if trail and trail["visible"]:
                target = trail["chain"][0][0] or "a record that is not visible here"
                last = trail["prior"]
                if last is None:
                    text = "delivered text not recoverable"
                    if evidence == "older-format":
                        text += " (older prompt format: delivery unconfirmed)"
                    states[item["id"]] = f"merged into {target}; {text}; recipient qualification unknown"
                    continue
                row = (item["id"], "merged", target, last.get("updated"), last.get("expires"),
                       last.get("injection_flag"), last.get("body"), json.dumps(last.get("topics") or []),
                       last.get("scope"), last.get("cwd_origin"), 1)
            if row is None:
                rid = item["id"]
                if rid in conflicts:
                    kind = "preference" if conflicts[rid] else "record"
                    states[rid] = f"withheld (conflicting {kind}); current text unresolved; no longer qualifies for this recipient"
                else:
                    states[rid] = "not found"
                continue
            _id, status, successor, updated, expires, flagged, body, topics, scope, origin, settled = row
            if status == "superseded" and successor:
                state = f"superseded by {successor}"
            elif status == "merged":
                state = f"merged into {successor}"
            elif status != "active":
                state = str(status or "unknown")
            elif flagged:
                state = "withheld (flagged)"
            elif not settled:
                state = "withheld (conflicting preference)"
            elif expires and str(expires) < today:
                state = "expired"
            else:
                state = "active"
            delivered = item.get("body")
            if evidence == "current" and item.get("form") == "body" and delivered is not None:
                same = _mem.bootstrap_clean_body(body) == delivered
                if delivered.endswith(" … (truncated)"):
                    text = ("delivered excerpt unchanged; full text not compared" if same
                            else "changed since delivery")
                else:
                    text = "unchanged since delivery" if same else "changed since delivery"
            elif since and updated and str(updated)[:10] > since[:10]:
                text = "changed since delivery"
            else:
                text = "delivered text not recoverable"
            if evidence == "older-format":
                text += " (older prompt format: delivery unconfirmed)"
            if not settled:
                recipient = "no longer qualifies for this recipient"
            elif labels is None or not project:
                recipient = "recipient qualification unknown"
            elif ((scope == "global" or origin in _mem.project_names(project))
                  and _mem.bootstrap_qualifies(topics, labels, project)):
                recipient = "still qualifies for this recipient"
            else:
                recipient = "no longer qualifies for this recipient"
            states[item["id"]] = f"{state}; {text}; {recipient}"
    except Exception:
        pass
    return states


_FIELD_LABEL_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


def _worker_route(args) -> dict:
    """This worker's route record; ``{}`` when it has none or it cannot be read."""
    try:
        route_file = getattr(args, "route_file", None) or getattr(
            getattr(args, "owner_route_binding", None), "route_file", None)
        loaded = json.loads(Path(route_file).read_text(encoding="utf-8")) if route_file else {}
        return loaded if isinstance(loaded, dict) else {}
    except Exception:
        return {}


def _request_purpose(args, task: str, route: dict) -> str:
    """The ``Intent:`` and ``Why:`` lines of the work's request, for a stage worker whose first 1,200 task
    characters have none (a stage's task is one fixed text); ``""`` for every other, and on any failure.
    ``_memory_command`` puts them in front of the task, so the rules near what the work is for come first."""
    if getattr(args, "worker_type", None) not in BOOTSTRAP_STAGE_TYPES:
        return ""
    try:
        request = (route.get("work_request") or {}).get("text")
        if not request:
            return ""
        mem_dir = str(_REPO_ROOT / "tools" / "memory")
        if mem_dir not in sys.path:
            sys.path.insert(0, mem_dir)
        from reach import _PURPOSE   # the lines the order reads are the lines taken

        if _PURPOSE.search(task[:1200]):
            return ""
        return "".join(found.group(0) + "\n" for found in _PURPOSE.finditer(request))
    except Exception:
        return ""


def _work_style_labels(args, route: dict | None = None) -> tuple[str, ...]:
    """Exact capsule labels for this node: its ``unit:`` label, then the route's sealed ``field:``.

    A conductor owner (a route whose stages run at dispatch depth 2) gets none: its stages' units do
    that work. A route's one-shot owner is the whole worker, so it gets the ``field:`` label only.
    Any failure is no label.
    """
    try:
        worker_type = getattr(args, "worker_type", None)
        unit = getattr(args, "unit", None) or ("plan/frame" if worker_type == "frame" else None)
        labels: list[str] = []
        if unit and unit not in RESERVED_UNITS and UNIT_REF_RE.match(unit) and worker_type in WORKER_TYPES[1:]:
            labels.append(f"unit:{unit}")
        # An unreadable route costs only its own labels; the unit label stays.
        route = _worker_route(args) if route is None else route
        nodes = route.get("nodes") or []
        # A one-shot owner does the work itself even when its route also has independent review
        # nodes at depth 2; only an owner that runs the stages is a conductor.
        if worker_type == "owner" and not one_shot_owner(route) and any(
                isinstance(n, dict) and n.get("dispatch_depth") == 2 for n in nodes):
            return ()
        field = route.get("field")
        if not field and worker_type == "frame":
            # A frame route seals no field; the field the caller typed is recorded as a request hint.
            hints = (route.get("work_request") or {}).get("routing_hints")
            field = hints.get("field") if isinstance(hints, dict) else None
        if isinstance(field, str) and _FIELD_LABEL_RE.match(field):
            labels.append(f"field:{field}")
        return tuple(labels)
    except Exception:
        return ()


def _work_turn(args) -> str:
    """The piece of work this worker belongs to: its route, else its own attempt. Workers of one route are
    given the same share when more records match than a prompt holds."""
    route = getattr(args, "route_file", None) or getattr(getattr(args, "owner_route_binding", None), "route_file", None)
    return Path(route).stem if route else str(getattr(args, "attempt_id", None) or "")


def _worker_declaration(args, root: Path) -> dict | None:
    """What this worker's unit declared to be attached; None for a worker that gets no material."""
    worker_type = getattr(args, "worker_type", None)
    decl = {}
    if worker_type in BOOTSTRAP_STAGE_TYPES:
        decl = unit_bootstrap_declaration(root, getattr(args, "unit", None))
        gate = getattr(args, "completion_gate", None)
        if decl.get("gates") and gate not in decl["gates"]:
            decl = {}
    if worker_type not in WORKER_TYPES or getattr(args, "unit", None) == _MEMORY_WRITING_UNIT:
        return None
    return decl


def _memory_request(args, task: str, environ, *, root: Path | None = None, decl: dict | None = None):
    """The arguments of this worker's one memory read, or None when it gets no material."""
    root = Path(root or _REPO_ROOT)
    decl = _worker_declaration(args, root) if decl is None else decl
    worktree = getattr(args, "worktree", None)
    if decl is None or not worktree:
        return None
    route = _worker_route(args)
    return ((decl.get("memory", ()), task, worktree),
            {"root": root, "environ": environ, "labels": _work_style_labels(args, route), "turn": _work_turn(args),
             "purpose": _request_purpose(args, task, route)})


def unit_bootstrap_prompt(args, task: str, environ, *, root: Path | None = None) -> str:
    """Read-only material attached while a worker's prompt is assembled, or ``""``.

    Two sources, both runtime-supplied and read-only: the user's saved rules (for everyone, tagged with
    this node's unit label or the route's field label, and the latest shared ones; every worker, no
    declaration), and what a unit declared in its ``bootstrap:`` frontmatter. Neither is automatic memory
    injection and a worker never writes memory; the unit whose output becomes memory gets none. Nothing
    found, or any failure, drops the material, never the launch.
    """
    try:
        root = Path(root or _REPO_ROOT)
        decl = _worker_declaration(args, root)
        if decl is None:
            return ""
        gate = getattr(args, "completion_gate", None)
        lines = []
        if decl.get("exemplar") in BOOTSTRAP_EXEMPLAR_KINDS:
            found = _deliverable_exemplars(gate, getattr(args, "artifact_root", None), environ)
            if found:
                shown = "; ".join(f"{p} ({max(1, round(p.stat().st_size / 1024))} KB)" for p in found)
                lines.append(
                    f"- Format exemplar — a completed {gate} deliverable from this project: {shown}\n"
                    "  Follow its section order, layout, tone, and visualization style. "
                    "Take every fact only from your assigned inputs.\n"
                    "  For HTML, skim the structure; do not load embedded media.\n")
        request = _memory_request(args, task, environ, root=root, decl=decl)
        memory = _bootstrap_memory_block(*request[0], **request[1]) if request else ""
        # The optional NUL separator keeps examples outside the saved-rule block.
        memory, _, examples = memory.partition("\0")
        if memory:
            attempt = str(getattr(args, "attempt_id", None) or "")
            # The closing line names the attempt this block was assembled for: the status readback takes
            # only a block it closes, so a copy quoted in a task can never pass for the delivered one.
            close = f"{_MEMORY_CLOSE}{attempt}\n" if _ATTEMPT_ID_RE.match(attempt) else ""
            lines.append("- Your user's saved rules and working style, from memory (after this turn's instruction "
                         "and the project's conventions, before the unit's defaults; reference only; apply only "
                         "what fits your assignment; do not write, curate, or sync memory):\n"
                         + memory + "\n" + close)
        if examples:
            lines.append(examples + "\n")
        if not lines:
            return ""
        tail = ("- If format guidance and your inputs disagree: content follows the inputs, "
                "format follows these conventions.\n" if decl else "")
        return BOOTSTRAP_SECTION_HEAD + "\n" + "".join(lines) + tail + "\n"
    except Exception:
        return ""
