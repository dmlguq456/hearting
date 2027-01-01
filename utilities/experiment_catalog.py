#!/usr/bin/env python3
"""Project experiment catalog: what each experiment condition is called, why it was tried, what it is
compared with, and what it scored.

File (public, one per project artifact root):
  .runtime/artifact-producer/v1/experiment-catalog.json     contract `experiment-catalog/v1`

This module owns names, goals, comparison meaning, and scored values (`conditions[].results`).  A
running run's values (progress, ETA, metric points, stagnation) stay in the public run record
`<artifact-root>/resource-runs/<run_id>.json`, which `resource_progress` owns; `status` reads both
and never copies a live value into the catalog.

Every writer goes through `run_write`: one admission lock, one validation, one atomic replace, one
history recorder (`artifact_history`, `kind=meta`, `target.type=project`).  Reads, `show`, `status`,
`lint`, and `--dry-run` take no lock and create nothing.

Nothing here is a gate, an input requirement, or an obligation for an agent or a user.  A missing
name, goal, or target is a warning that names its place in the catalog; it never stops a run or a
write.  A missing value stays missing: no zero, no estimate, no difference between values that are
not measured under the same conditions.
"""
from __future__ import annotations

import argparse
import contextlib
import copy
import itertools
import json
import math
import os
import re
import shlex
import subprocess
import sys
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import artifact_admission as admission  # noqa: E402
import artifact_history as H  # noqa: E402
import artifact_lifecycle as lifecycle  # noqa: E402
import artifact_locator  # noqa: E402
import artifact_meta as meta  # noqa: E402
import artifact_producer as producer  # noqa: E402
import artifact_workflow_groups as W  # noqa: E402
import resource_progress as rp  # noqa: E402

CONTRACT = "experiment-catalog/v1"
STATUS_CONTRACT = "experiment-status/v1"
CATALOG_REL = ".runtime/artifact-producer/v1/experiment-catalog.json"
SIZE_CAP = 1024 * 1024

MAX_CONDITIONS = 256
MAX_GROUPS = 64
MAX_TERMS = 128
MAX_RUN_REFS = 32
MAX_ALIASES = 16
MAX_FORMER = 16
MAX_PATH_REFS = 16
MAX_RESULTS = 128
NAME_MAX = 80
GOAL_MAX = 200
MEANING_MAX = 200
CHANGES_MAX = 300
PROBLEM_MAX = 200
PATH_MAX = 300
UNLINKED_MAX = 64
# The raw observation cadence is 60 s; a running row not observed for 15 cadences is called stale.
# One constant with its reason, not a setting: a remote run that is observed rarely may read stale.
STALE_OBSERVATION_SECONDS = 900

GROUP_STATUSES = ("planned", "running", "done", "stopped", "unknown")
DIRECTIONS = ("min", "max")
TARGET_KINDS = ("fixed", "condition")
VALIDATION_SPLITS = frozenset(("valid", "val", "validation"))
FAILED_STATUSES = frozenset(("failed", "error", "crashed"))
ID_RE = {"grp": re.compile(r"grp_[0-9a-f]{12}\Z"), "cnd": re.compile(r"cnd_[0-9a-f]{12}\Z")}
RFC3339 = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\Z")
DATE = re.compile(r"\d{4}-\d\d-\d\d\Z")

TOP_ORDER = ("schema_version", "contract", "artifact_root_id", "revision", "updated_at",
             "terms", "groups", "conditions", "merged")
TERM_ORDER = ("term", "meaning", "note")
GROUP_ORDER = ("id", "display_name", "goal", "metric", "target", "status", "results")
METRIC_ORDER = ("key", "unit", "direction", "split", "scoring")
TARGET_ORDER = ("kind", "label", "value", "condition", "split", "scoring")
CONDITION_ORDER = ("id", "group", "display_name", "aliases", "former_names", "changes",
                   "compared_to", "problem", "refs", "results")
RESULT_ORDER = ("metric", "value", "measured_on", "epoch", "checkpoint", "measured_at", "run_id",
                "output_dir", "evidence", "note")
REFS_ORDER = ("runs", "output_dirs", "configs")
MERGED_ORDER = ("from", "into", "at")


class CatalogError(Exception):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}:{detail}" if detail else code)
        self.code = code
        self.detail = detail


@dataclass
class CatalogRead:
    status: str  # missing | ok | invalid
    path: Path
    doc: Optional[Dict[str, Any]] = None
    code: Optional[str] = None
    revision: Optional[int] = None
    digest: Optional[str] = None


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------


def _rfc3339(epoch: Optional[float] = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() if epoch is None else epoch))


def _ts(value: Any) -> Optional[float]:
    """A time as epoch seconds from a number or an RFC 3339 `...Z` string; anything else is unknown."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(float(value)) else None
    if isinstance(value, str) and RFC3339.fullmatch(value):
        import calendar
        return float(calendar.timegm(time.strptime(value, "%Y-%m-%dT%H:%M:%SZ")))
    return None


def _num(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(float(value)) else None


def _fold(value: Any) -> str:
    return unicodedata.normalize("NFKC", str(value)).casefold()


def _new_id(kind: str) -> str:
    return f"{kind}_{os.urandom(6).hex()}"


def catalog_path(root: Path) -> Path:
    return Path(root) / CATALOG_REL


def _dumps(doc: Mapping[str, Any]) -> bytes:
    return (json.dumps(_ordered(doc), ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _order_map(value: Mapping[str, Any], order: Sequence[str]) -> Dict[str, Any]:
    known = {key: value[key] for key in order if key in value}
    extra = {key: value[key] for key in sorted(value) if key not in order}
    return {**known, **extra}


def _ordered(doc: Mapping[str, Any]) -> Dict[str, Any]:
    """Keys in a fixed order so the same catalog is the same bytes; unknown fields are kept."""
    out = _order_map(doc, TOP_ORDER)
    out["terms"] = [_order_map(row, TERM_ORDER) for row in doc.get("terms", [])]
    groups = []
    for row in doc.get("groups", []):
        row = _order_map(row, GROUP_ORDER)
        if isinstance(row.get("metric"), dict):
            row["metric"] = _order_map(row["metric"], METRIC_ORDER)
        if isinstance(row.get("target"), dict):
            row["target"] = _order_map(row["target"], TARGET_ORDER)
        groups.append(row)
    out["groups"] = groups
    conditions = []
    for row in doc.get("conditions", []):
        row = _order_map(row, CONDITION_ORDER)
        if isinstance(row.get("refs"), dict):
            row["refs"] = _order_map(row["refs"], REFS_ORDER)
        if isinstance(row.get("results"), list):
            row["results"] = [_order_map(item, RESULT_ORDER) for item in row["results"]]
            for item in row["results"]:
                if isinstance(item.get("metric"), dict):
                    item["metric"] = _order_map(item["metric"], METRIC_ORDER)
        conditions.append(row)
    out["conditions"] = conditions
    out["merged"] = [_order_map(row, MERGED_ORDER) for row in doc.get("merged", [])]
    return out


# ---------------------------------------------------------------------------
# validation (known fields only; unknown fields are kept and never rejected)
# ---------------------------------------------------------------------------


def _text(value: Any, maximum: int, where: str, *, allow_empty: bool = True) -> str:
    try:
        return meta.check_text(value, maximum, "text-invalid", allow_empty=allow_empty)
    except meta.MetaError as exc:
        raise CatalogError("schema-invalid", where) from exc


def _list(value: Any, maximum: int, where: str) -> List[Any]:
    if not isinstance(value, list) or len(value) > maximum:
        raise CatalogError("schema-invalid", where)
    return value


def _dict(value: Any, where: str) -> Dict[str, Any]:
    if not isinstance(value, dict):
        raise CatalogError("schema-invalid", where)
    return value


def _check_run_ref(ref: Any, where: str) -> None:
    ref = _dict(ref, where)
    run_id = ref.get("run_id")
    if not isinstance(run_id, str) or not rp._SAFE_RUN_ID.fullmatch(run_id):
        raise CatalogError("schema-invalid", where + ".run_id")
    row = ref.get("row_id")
    if row is not None:
        _text(row, 160, where + ".row_id", allow_empty=False)


def _check_metric(metric: Any, where: str) -> None:
    metric = _dict(metric, where)
    _text(metric.get("key"), 80, where + ".key", allow_empty=False)
    _text(metric.get("unit", ""), 20, where + ".unit")
    if metric.get("direction") not in DIRECTIONS:
        raise CatalogError("schema-invalid", where + ".direction")
    for name in ("split", "scoring"):
        if metric.get(name) is not None:
            _text(metric[name], 120, f"{where}.{name}")


def _check_target(target: Any, where: str) -> None:
    target = _dict(target, where)
    kind = target.get("kind")
    if kind not in TARGET_KINDS:
        raise CatalogError("schema-invalid", where + ".kind")
    if kind == "fixed":
        if _num(target.get("value")) is None:
            raise CatalogError("schema-invalid", where + ".value")
        _text(target.get("label", ""), NAME_MAX, where + ".label")
    elif not isinstance(target.get("condition"), str) or not ID_RE["cnd"].fullmatch(target["condition"]):
        raise CatalogError("schema-invalid", where + ".condition")
    for name in ("split", "scoring"):
        if target.get(name) is not None:
            _text(target[name], 120, f"{where}.{name}")


def _check_result(row: Mapping[str, Any], where: str) -> None:
    """One scored value: a group-shaped metric, a number (or null: it could not be measured), and
    what it was measured on."""
    _check_metric(row.get("metric"), where + ".metric")
    if "value" not in row or (row["value"] is not None and _num(row["value"]) is None):
        raise CatalogError("schema-invalid", where + ".value")
    if row.get("epoch") is not None and _num(row["epoch"]) is None:
        raise CatalogError("schema-invalid", where + ".epoch")
    _text(row.get("measured_on"), PROBLEM_MAX, where + ".measured_on", allow_empty=False)
    for name, maximum in (("checkpoint", PATH_MAX), ("output_dir", PATH_MAX), ("evidence", PATH_MAX),
                          ("note", CHANGES_MAX)):
        if row.get(name) is not None:
            _text(row[name], maximum, f"{where}.{name}")
    day = row.get("measured_at")
    if day is not None and not (isinstance(day, str) and DATE.fullmatch(day)):
        raise CatalogError("schema-invalid", where + ".measured_at")
    run_id = row.get("run_id")
    if run_id is not None and not (isinstance(run_id, str) and rp._SAFE_RUN_ID.fullmatch(run_id)):
        raise CatalogError("schema-invalid", where + ".run_id")


def check_doc(doc: Any, *, strict: bool = True) -> Dict[str, Any]:
    """Raise CatalogError('schema-invalid', where) on a known-field violation.

    `strict` (writes) also checks text limits and that every reference points somewhere; a read only
    checks the structure it relies on, so a hand edit with a long name is still readable."""
    if not isinstance(doc, dict):
        raise CatalogError("schema-invalid", "root")
    if type(doc.get("schema_version")) is not int or doc.get("schema_version") != 1 \
            or doc.get("contract") != CONTRACT:
        raise CatalogError("contract-unknown")
    if not isinstance(doc.get("artifact_root_id"), str) or not doc["artifact_root_id"]:
        raise CatalogError("schema-invalid", "artifact_root_id")
    if type(doc.get("revision")) is not int or doc["revision"] < 0:
        raise CatalogError("schema-invalid", "revision")
    if not isinstance(doc.get("updated_at"), str) or not RFC3339.fullmatch(doc["updated_at"]):
        raise CatalogError("schema-invalid", "updated_at")
    terms = _list(doc.get("terms"), MAX_TERMS, "terms")
    groups = _list(doc.get("groups"), MAX_GROUPS, "groups")
    conditions = _list(doc.get("conditions"), MAX_CONDITIONS, "conditions")
    merged = _list(doc.get("merged"), MAX_CONDITIONS * 4, "merged")

    def text(value: Any, maximum: int, where: str, allow_empty: bool = True) -> None:
        if strict:
            _text(value, maximum, where, allow_empty=allow_empty)
        elif not isinstance(value, str):
            raise CatalogError("schema-invalid", where)

    seen_terms = set()
    for index, row in enumerate(terms):
        where = f"terms[{index}]"
        row = _dict(row, where)
        text(row.get("term"), NAME_MAX, where + ".term", False)
        text(row.get("meaning", ""), MEANING_MAX, where + ".meaning")
        text(row.get("note", ""), MEANING_MAX, where + ".note")
        if row["term"] in seen_terms:
            raise CatalogError("schema-invalid", where + ".term-duplicate")
        seen_terms.add(row["term"])
    group_ids = set()
    for index, row in enumerate(groups):
        where = f"groups[{index}]"
        row = _dict(row, where)
        if not isinstance(row.get("id"), str) or not ID_RE["grp"].fullmatch(row["id"]) or row["id"] in group_ids:
            raise CatalogError("schema-invalid", where + ".id")
        group_ids.add(row["id"])
        text(row.get("display_name", ""), NAME_MAX, where + ".display_name")
        text(row.get("goal", ""), GOAL_MAX, where + ".goal")
        if row.get("metric") is not None:
            _check_metric(row["metric"], where + ".metric")
        if row.get("target") is not None:
            _check_target(row["target"], where + ".target")
        if row.get("status", "unknown") not in GROUP_STATUSES:
            raise CatalogError("schema-invalid", where + ".status")
        if row.get("results") is not None:
            text(row["results"], PATH_MAX, where + ".results")
    condition_ids = set()
    for index, row in enumerate(conditions):
        where = f"conditions[{index}]"
        row = _dict(row, where)
        if not isinstance(row.get("id"), str) or not ID_RE["cnd"].fullmatch(row["id"]) \
                or row["id"] in condition_ids:
            raise CatalogError("schema-invalid", where + ".id")
        condition_ids.add(row["id"])
        text(row.get("display_name", ""), NAME_MAX, where + ".display_name")
        text(row.get("changes", ""), CHANGES_MAX, where + ".changes")
        text(row.get("problem", ""), PROBLEM_MAX, where + ".problem")
        for name, maximum in (("aliases", MAX_ALIASES), ("former_names", MAX_FORMER)):
            for item in _list(row.get(name, []), maximum, f"{where}.{name}"):
                text(item, NAME_MAX, f"{where}.{name}", False)
        refs = _dict(row.get("refs", {}), where + ".refs")
        for ref_index, ref in enumerate(_list(refs.get("runs", []), MAX_RUN_REFS, where + ".refs.runs")):
            _check_run_ref(ref, f"{where}.refs.runs[{ref_index}]")
        for name in ("output_dirs", "configs"):
            for item in _list(refs.get(name, []), MAX_PATH_REFS, f"{where}.refs.{name}"):
                text(item, PATH_MAX, f"{where}.refs.{name}", False)
        results = [] if row.get("results") is None else row["results"]
        for item_index, item in enumerate(_list(results, MAX_RESULTS, where + ".results")):
            item = _dict(item, f"{where}.results[{item_index}]")
            if strict:
                _check_result(item, f"{where}.results[{item_index}]")
    for index, row in enumerate(merged):
        where = f"merged[{index}]"
        row = _dict(row, where)
        if not isinstance(row.get("from"), str) or not isinstance(row.get("into"), str):
            raise CatalogError("schema-invalid", where)
    if strict:
        for index, row in enumerate(conditions):
            if row.get("group") is not None and row["group"] not in group_ids:
                raise CatalogError("group-unknown", f"conditions[{index}].group")
            if row.get("compared_to") is not None and row["compared_to"] not in condition_ids:
                raise CatalogError("compared-to-unknown", f"conditions[{index}].compared_to")
        for index, row in enumerate(groups):
            target = row.get("target")
            if isinstance(target, dict) and target.get("kind") == "condition" \
                    and target["condition"] not in condition_ids:
                raise CatalogError("compared-to-unknown", f"groups[{index}].target.condition")
    return doc


# ---------------------------------------------------------------------------
# reading
# ---------------------------------------------------------------------------


def load(root: Path) -> CatalogRead:
    """Read the catalog without a lock, without writing, without creating a directory."""
    root = Path(root)
    path = catalog_path(root)
    try:
        W._no_symlink(root, Path(CATALOG_REL))
        raw = W._regular(path, missing=True, cap=SIZE_CAP)
    except W.WorkflowGroupError as exc:
        return CatalogRead("invalid", path, code="path-unsafe")
    if raw is None:
        return CatalogRead("missing", path)
    digest = H.digest_of(raw)
    try:
        doc = W._json(raw)
    except W.WorkflowGroupError:
        return CatalogRead("invalid", path, code="json-invalid", digest=digest)
    try:
        ident = lifecycle.read_root_identity(root)
    except lifecycle.LifecycleError:
        return CatalogRead("invalid", path, code="root-identity-unreadable", digest=digest)
    if ident is None:
        return CatalogRead("invalid", path, code="root-identity-missing", digest=digest)
    try:
        check_doc(doc, strict=False)
    except CatalogError as exc:
        return CatalogRead("invalid", path, code=exc.code, digest=digest)
    if doc["artifact_root_id"] != ident.artifact_root_id:
        return CatalogRead("invalid", path, code="foreign-root", digest=digest)
    return CatalogRead("ok", path, doc=doc, revision=doc["revision"], digest=digest)


def _conditions_by_id(doc: Mapping[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {row["id"]: row for row in doc.get("conditions", [])}


def _groups_by_id(doc: Mapping[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {row["id"]: row for row in doc.get("groups", [])}


def _run_ref_keys(cond: Mapping[str, Any]) -> List[Tuple[str, Optional[str]]]:
    return [(ref["run_id"], ref.get("row_id")) for ref in (cond.get("refs") or {}).get("runs", [])]


def _claims(doc: Mapping[str, Any], token: str) -> List[Tuple[Dict[str, Any], str]]:
    """Every (condition, place) that answers to a token other than its stable id: display name,
    alias, former name (all folded), run id, or `run:row`."""
    folded = _fold(token)
    run_id, colon, row_id = token.partition(":")
    out: List[Tuple[Dict[str, Any], str]] = []
    for cond in doc.get("conditions", []):
        if cond.get("display_name") and _fold(cond["display_name"]) == folded:
            out.append((cond, "display_name"))
        for place in ("aliases", "former_names"):
            if any(_fold(name) == folded for name in cond.get(place, [])):
                out.append((cond, place))
        keys = _run_ref_keys(cond)
        if (any(key[0] == token for key in keys) if not colon
                else any(key in ((run_id, row_id), (run_id, None)) for key in keys)):
            out.append((cond, "refs.runs"))
    return out


def _ambiguity_detail(doc: Mapping[str, Any], token: Any) -> str:
    """`token → cnd_a(former_names) in G1, cnd_b(display_name) in G2`: what a refused write overlaps with."""
    groups = _groups_by_id(doc)
    places = ", ".join(
        f"{cond['id']}({place}) in {(groups.get(cond.get('group')) or {}).get('display_name') or 'no group'}"
        for cond, place in _claims(doc, str(token)))
    return f"{str(token)[:80]} → {places}"[:400]


def resolve_ex(doc: Optional[Mapping[str, Any]], token: Any) -> Tuple[Optional[Dict[str, Any]], str]:
    """Find one condition by id, display name, alias, former name, run id, `run:row`, or merged id.

    A stable id decides alone.  Every other kind of name is gathered together, so a former name or
    a run id is never hidden behind another condition's current name: two different conditions
    answering to the token is `ambiguous` and nothing is picked (the condition id still works).
    Returns `(condition, "ok" | "unknown" | "ambiguous")`."""
    if not doc or not isinstance(token, str) or not token:
        return None, "unknown"
    by_id = _conditions_by_id(doc)
    if token in by_id:
        return by_id[token], "ok"
    claims = _claims(doc, token)
    owners = {cond["id"] for cond, _place in claims}
    if len(owners) == 1:
        return claims[0][0], "ok"
    if len(owners) > 1:
        return None, "ambiguous"
    current = token
    for _ in range(64):  # a merged id follows its chain to a condition that still exists
        hop = next((row["into"] for row in doc.get("merged", []) if row.get("from") == current), None)
        if hop is None:
            break
        current = hop
        if current in by_id:
            return by_id[current], "ok"
    return None, "unknown"


def resolve(doc: Optional[Mapping[str, Any]], token: Any) -> Optional[Dict[str, Any]]:
    return resolve_ex(doc, token)[0]


def _resolve_group(doc: Mapping[str, Any], token: Any) -> Optional[Dict[str, Any]]:
    groups = doc.get("groups", [])
    by_id = _groups_by_id(doc)
    if isinstance(token, str) and token in by_id:
        return by_id[token]
    found = [g for g in groups if isinstance(token, str) and g.get("display_name")
             and _fold(g["display_name"]) == _fold(token)]
    return found[0] if len(found) == 1 else None


def _one_group(doc: Mapping[str, Any], token: Any) -> Dict[str, Any]:
    """The group a write names: by id or name; a name two groups carry is refused with their ids."""
    group = _resolve_group(doc, token)
    if group is None:
        same = _named(doc.get("groups", []), token)
        if len(same) > 1:
            raise CatalogError("group-ambiguous", f"{str(token)[:80]} → {', '.join(g['id'] for g in same)}"[:400])
        raise CatalogError("group-unknown", str(token)[:40])
    return group


def _named(rows: Sequence[Mapping[str, Any]], name: Any) -> List[Mapping[str, Any]]:
    if not isinstance(name, str) or not name:
        return []
    return [row for row in rows if row.get("display_name") and _fold(row["display_name"]) == _fold(name)]


def describe_run(doc: Optional[Mapping[str, Any]], run_id: str, row_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """The catalog name for a run (and row): what notices, cards, and tables call it.  None when
    the run is not linked, when two conditions claim it, or when another condition answers to the
    run id by name — the same judgment `resolve_ex` makes for that token (nothing is guessed)."""
    if not doc or not isinstance(run_id, str):
        return None
    found = []
    for cond in doc.get("conditions", []):
        for ref_run, ref_row in _run_ref_keys(cond):
            if ref_run == run_id and (row_id is None or ref_row is None or ref_row == row_id):
                found.append(cond)
                break
    if len(found) != 1:
        return None
    cond = found[0]
    for token in [run_id] + ([f"{run_id}:{row_id}"] if row_id else []):
        if any(other["id"] != cond["id"] for other, place in _claims(doc, token) if place != "refs.runs"):
            return None
    group = _groups_by_id(doc).get(cond.get("group"))
    return {"name": cond.get("display_name") or None, "condition_id": cond["id"],
            "group_id": group["id"] if group else None,
            "group_name": (group or {}).get("display_name") or None,
            "goal": (group or {}).get("goal") or None, "path": CATALOG_REL}


def resolve_root(path: Optional[str] = None) -> Path:
    """The artifact root for a project path, through `artifact-root.sh`.

    With a path the caller's `AGENT_ARTIFACT_ROOT` is dropped, so asking about another project does
    not return this session's own root.  Without a path the environment decides, as for any agent."""
    script = Path(__file__).resolve().parent / "artifact-root.sh"
    env = dict(os.environ)
    if path is not None:
        env.pop("AGENT_ARTIFACT_ROOT", None)
    command = ["sh", str(script)] + ([str(path)] if path is not None else [])
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=10, env=env, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise CatalogError("root-unresolved", type(exc).__name__) from exc
    out = done.stdout.strip()
    if done.returncode != 0 or not out:
        raise CatalogError("root-unresolved", (done.stderr or "").strip()[:120])
    return Path(out)


# ---------------------------------------------------------------------------
# comparison
# ---------------------------------------------------------------------------


def _split_name(value: Any) -> str:
    text = _fold(value).strip()
    return "validation" if text in VALIDATION_SPLITS else text


def _point_view(point: Optional[Mapping[str, Any]], label: Optional[str] = None) -> Dict[str, Any]:
    point = point or {}
    return {"value": point.get("value"), "epoch": point.get("epoch"), "label": label}


def _declaration_mismatch(metric: Mapping[str, Any], other: Any) -> Optional[str]:
    """Why a control measured under the declaration `other` cannot be subtracted from a value
    measured under `metric`; None when the two agree.  A control without a declaration (no group,
    or a group without a metric) cannot be checked, so it is unverified, never assumed alike."""
    if not isinstance(other, Mapping) or not other.get("key"):
        return "split-or-scoring-unverified"
    if other["key"] != metric["key"] or other.get("direction") != metric.get("direction"):
        return "metric-mismatch"
    if _fold(other.get("unit") or "").strip() != _fold(metric.get("unit") or "").strip():
        return "unit-mismatch"
    for name, normal in (("split", _split_name), ("scoring", _fold)):
        mine, theirs = metric.get(name) or None, other.get(name) or None
        if mine is None and theirs is None:
            continue  # neither side declares it: the same (silent) declaration, as within one group
        if mine is None or theirs is None:
            return "split-or-scoring-unverified"
        if normal(mine) != normal(theirs):
            return f"{name}-mismatch"
    return None


def _time_point(row: Mapping[str, Any]) -> Tuple[Optional[float], str]:
    return _num(row.get("epoch")), _fold(row.get("checkpoint") or "").strip()


def _result_slot(row: Mapping[str, Any]) -> Tuple[Any, ...]:
    """Which line of a condition a value belongs to: metric, split, scoring, data, and time point.
    A row with neither epoch nor checkpoint has only its date to tell the time."""
    metric = row.get("metric") if isinstance(row.get("metric"), Mapping) else {}
    point: Tuple[Any, ...] = _time_point(row)
    if point == (None, ""):
        point += (row.get("measured_at"),)
    return (metric.get("key"), _split_name(metric.get("split") or ""), _fold(metric.get("scoring") or "").strip(),
            _fold(row.get("measured_on") or "").strip(), point)


def compare(group: Optional[Mapping[str, Any]], cond_point: Optional[Mapping[str, Any]],
            target_point: Optional[Mapping[str, Any]] = None,
            target_metric: Optional[Mapping[str, Any]] = None, *, scored: bool = False) -> Dict[str, Any]:
    """The only place that decides whether two values may be subtracted.

    `cond_point` is `{"key", "epoch", "value", "nonfinite"}` for the condition's LATEST value (a
    best value is never mixed in).  A `fixed` target comes from the group; a `condition` target
    comes in as `target_point` (the control's latest point) with `target_metric`, the metric
    declaration of the control's own group: key, unit, direction, split, and scoring must agree
    with this group's before an epoch is looked at.  The first rule that applies wins.  `scored`: the
    values are written results, which say what split they are of; a run record only holds validation."""
    group = group or {}
    metric = group.get("metric") if isinstance(group.get("metric"), dict) else None
    target = group.get("target") if isinstance(group.get("target"), dict) else None

    def result(state: str, reason: Optional[str], **extra: Any) -> Dict[str, Any]:
        base = {"state": state, "reason": reason, "value": _point_view(cond_point), "baseline": None,
                "delta": None, "delta_unit": None, "relative_percent": None, "better": None}
        base.update(extra)
        return base

    if not metric or not metric.get("key"):
        return result("no-target", "metric-undeclared")
    if not target:
        return result("no-target", "target-undeclared")
    missing = not isinstance(cond_point, Mapping) or (cond_point.get("value") is None
                                                      and not cond_point.get("nonfinite"))
    if missing:
        return result("no-data", "no-observation")
    fixed = target.get("kind") == "fixed"
    if not fixed and (target_point is None or (target_point.get("value") is None
                                               and not target_point.get("nonfinite"))):
        return result("no-data", "control-no-observation")
    baseline = ({"value": target.get("value"), "epoch": None, "label": target.get("label") or None}
                if fixed else _point_view(target_point))
    if cond_point.get("key") != metric["key"] or (not fixed and target_point.get("key") != metric["key"]):
        return result("not-comparable", "metric-mismatch", baseline=baseline)
    value, other = _num(cond_point.get("value")), _num(baseline["value"])
    if cond_point.get("nonfinite") or value is None or other is None:
        return result("not-comparable", "nonfinite", baseline=baseline)
    declared_split = metric.get("split") or None
    if fixed:
        if not target.get("split") or not target.get("scoring") or not declared_split \
                or not metric.get("scoring"):
            return result("not-comparable", "split-or-scoring-unverified", baseline=baseline)
        if _split_name(target["split"]) != _split_name(declared_split):
            return result("not-comparable", "split-mismatch", baseline=baseline)
        if _fold(target["scoring"]) != _fold(metric["scoring"]):
            return result("not-comparable", "scoring-mismatch", baseline=baseline)
    else:
        mismatch = _declaration_mismatch(metric, target_metric)
        if mismatch:
            return result("not-comparable", mismatch, baseline=baseline)
    if not scored and declared_split and _split_name(declared_split) != "validation" and not re.search(
            r"(?<![a-z])(?:cv|dev|val|valid|validation)(?![a-z])", _fold(declared_split)):
        return result("not-comparable", "split-not-observed", baseline=baseline)
    if not fixed:
        epochs = (cond_point.get("epoch"), target_point.get("epoch"))
        if not all(type(e) is int for e in epochs):
            return result("not-comparable", "epoch-unverified", baseline=baseline)
        if epochs[0] != epochs[1]:
            return result("not-comparable", "epoch-mismatch", baseline=baseline)
    delta = round(value - other, 9)
    unit = metric.get("unit") or None
    relative = round(delta / abs(other) * 100, 6) if unit == "%" and other != 0 else None
    better = (delta < 0 if metric.get("direction") == "min" else delta > 0 if metric.get("direction") == "max"
              else None) if delta != 0 else None
    return result("ok", None, baseline=baseline, delta=delta, delta_unit="pp" if unit == "%" else unit,
                  relative_percent=relative, better=better)


def describe_observation(root: Path, run_id: str, row_id: Optional[str], summary: Mapping[str, Any], *,
                         doc: Optional[Mapping[str, Any]] = None, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """What a notice about a live observation calls this run, and how its condition's newest value stands
    against the target: `{name, condition_id, group_name, goal, metric_key, decision_point, comparison}`.

    `summary` is the observation's metric summary (`latest_metrics`, `metric`, `latest`), read before the
    public record is written, so the first notice already has the name.  The comparison is the same
    `compare()` a status makes; a control's value is read from its own public record and results.
    `decision_point` stays this run's own.  None when the run is not linked, or two conditions claim it
    (`describe_run` decides)."""
    root = Path(root)
    if doc is None:
        read = load(root)
        doc = read.doc if read.status == "ok" else None
    info = describe_run(doc, run_id, row_id)
    if info is None or doc is None:
        return None
    by_id, groups_by_id = _conditions_by_id(doc), _groups_by_id(doc)
    cond, group = by_id[info["condition_id"]], groups_by_id.get(by_id[info["condition_id"]].get("group"))
    metric = (group or {}).get("metric") if isinstance((group or {}).get("metric"), dict) else None
    key = (metric or {}).get("key")
    latest, _best = _observed(summary if isinstance(summary, Mapping) else {}, key)
    target = (group or {}).get("target") if isinstance((group or {}).get("target"), dict) else None
    control_id = target.get("condition") if target and target.get("kind") == "condition" else None
    control_cond = by_id.get(control_id) if control_id else None
    stamp = time.time() if now is None else now
    row = _condition_status(root, group, cond, doc, by_id, stamp, {})
    if latest and not (key and (row["latest"] or {}).get("key") == key != latest.get("key")):
        row.update(latest=latest, best=_best)        # this look is newer than the record
        row["history"] = _with_latest(row.get("history"), latest)
    control = control_metric = None
    if control_cond is not None and control_id != cond["id"]:
        control_group = groups_by_id.get(control_cond.get("group"))
        control_metric = (control_group or {}).get("metric")
        control = _condition_status(root, control_group, control_cond, doc, by_id, stamp, {})
    newest, best = _newest(row, metric or {}, _way_ranks(doc, group))
    comparison = _condition_comparison(group, cond, newest, control_id, control_cond, control, control_metric)
    point = {"metric": key, "epoch": latest.get("epoch"), "value": latest.get("value")} \
        if latest and key and latest.get("key") == key and latest.get("value") is not None else None
    return {**info, "metric_key": key, "metric_unit": (metric or {}).get("unit"), "latest": newest, "best": best,
            "decision_point": point, "comparison": comparison,
            # The words the notice's first line carries: the table's metric line and the catalog's terms.
            "metric": metric, "target": target,
            "base_name": (control_cond or {}).get("display_name") or None,
            "other_names": _other_names(cond), "terms": list(doc.get("terms") or [])}


# ---------------------------------------------------------------------------
# lint (warnings only; never blocks)
# ---------------------------------------------------------------------------


def _warn(code: str, where: str, detail: str = "") -> Dict[str, str]:
    return {"code": code, "where": where, "detail": detail}


def _identifiers(cond: Mapping[str, Any]) -> List[str]:
    refs = cond.get("refs") or {}
    names = [cond.get("id", "")]
    for ref in refs.get("runs", []):
        names += [ref.get("run_id") or "", ref.get("row_id") or ""]
    names += [os.path.basename(str(p).rstrip("/")) for p in refs.get("output_dirs", [])]
    names += [os.path.splitext(os.path.basename(str(p)))[0] for p in refs.get("configs", [])]
    names += list(cond.get("aliases", []))
    return [_fold(name) for name in names if name]


def _name_overlaps(conditions: Sequence[Mapping[str, Any]]) -> List[Dict[str, str]]:
    """`name-overlap`: one name that two conditions answer to, so `resolve` picks neither.

    A rename or register that reuses another condition's former name or run id lands; this says
    where.  Same-kind pairs already have their own code (`display-name-duplicate`,
    `alias-duplicate`), and one run split into rows across conditions is ordinary."""
    claims: Dict[str, Dict[str, List[str]]] = {}
    spelled: Dict[str, str] = {}
    for cond in conditions:
        names = [("display_name", cond.get("display_name") or "")]
        names += [(place, name) for place in ("aliases", "former_names") for name in cond.get(place, [])]
        for run_id, row_id in _run_ref_keys(cond):
            names.append(("refs.runs", run_id))
            if row_id:
                names.append(("refs.runs", f"{run_id}:{row_id}"))
        for place, name in names:
            if not name:
                continue
            folded = _fold(name)
            spelled.setdefault(folded, name)
            places = claims.setdefault(folded, {}).setdefault(cond["id"], [])
            if place not in places:
                places.append(place)
    out = []
    for folded, owners in claims.items():
        kinds = {place for places in owners.values() for place in places}
        if len(owners) < 2 or any(kinds <= {same} for same in ("display_name", "aliases", "refs.runs")):
            continue
        where = ", ".join(f"conditions[{cid}].{place}" for cid, places in owners.items() for place in places)
        out.append(_warn("name-overlap", where, spelled[folded]))
    return out


def lint(doc: Optional[Mapping[str, Any]], expect: Sequence[str] = (),
         unlinked: Sequence[str] = ()) -> List[Dict[str, str]]:
    """Warnings with the place they are about.  Always a list; callers never fail on it."""
    out: List[Dict[str, str]] = []
    for index, name in enumerate(expect):
        found, why = resolve_ex(doc, name)
        if found is None:
            out.append(_warn("name-overlap" if why == "ambiguous" else "condition-missing", f"expect[{index}]", str(name)))
    for run_id in unlinked:
        out.append(_warn("condition-missing", f"resource-runs/{run_id}.json", run_id))
    if not doc:
        return out
    where_name = lambda c: f"conditions[{c['id']}].display_name"  # noqa: E731
    conditions = doc.get("conditions", [])
    seen_names: Dict[str, str] = {}
    seen_alias: Dict[str, str] = {}
    term_names = {_fold(row["term"]): row["term"] for row in doc.get("terms", [])}
    ids = {c["id"] for c in conditions}
    for cond in conditions:
        name = cond.get("display_name") or ""
        if not name:
            out.append(_warn("display-name-missing", where_name(cond)))
        else:
            folded = _fold(name)
            if folded in _identifiers(cond):
                out.append(_warn("display-name-is-identifier", where_name(cond), name))
            if folded in seen_names:
                out.append(_warn("display-name-duplicate", f"{seen_names[folded]}, {where_name(cond)}", name))
            else:
                seen_names[folded] = where_name(cond)
            if folded in term_names:
                out.append(_warn("term-conflict", where_name(cond), term_names[folded]))
        for alias in cond.get("aliases", []):
            folded = _fold(alias)
            if folded in seen_alias and seen_alias[folded] != cond["id"]:
                out.append(_warn("alias-duplicate", f"conditions[{cond['id']}].aliases", alias))
            seen_alias.setdefault(folded, cond["id"])
            if folded in term_names:
                out.append(_warn("term-conflict", f"conditions[{cond['id']}].aliases", alias))
        if cond.get("compared_to") is not None and cond["compared_to"] not in ids:
            out.append(_warn("compared-to-missing", f"conditions[{cond['id']}].compared_to", str(cond["compared_to"])))
    out.extend(_name_overlaps(conditions))
    for group in doc.get("groups", []):
        gid = f"groups[{group['id']}]"
        if not group.get("goal"):
            out.append(_warn("group-goal-missing", gid + ".goal"))
        metric = group.get("metric")
        if not isinstance(metric, dict) or not metric.get("key"):
            out.append(_warn("metric-undeclared", gid + ".metric"))
        elif not metric.get("unit"):
            out.append(_warn("metric-unit-missing", gid + ".metric.unit"))
        if not isinstance(group.get("target"), dict):
            out.append(_warn("target-undeclared", gid + ".target"))
    return out


# ---------------------------------------------------------------------------
# writing
# ---------------------------------------------------------------------------


class Ctx:
    """What a mutation sees: a private copy of the latest catalog and its own warnings."""

    def __init__(self, doc: Dict[str, Any]) -> None:
        self.doc = doc

    def condition(self, token: Any, unknown: str = "condition-unknown", group: Any = None) -> Dict[str, Any]:
        """The one condition a write names; an ambiguous name is refused with what it overlaps.
        `group` narrows a name to that group; a condition id works with or without it."""
        doc = self.doc
        if group is not None and not ID_RE["cnd"].fullmatch(str(token)):
            gid = _one_group(doc, group)["id"]
            doc = {**doc, "conditions": [c for c in doc["conditions"] if c.get("group") == gid]}
        cond, why = resolve_ex(doc, token)
        if cond is None:
            if why == "ambiguous":
                raise CatalogError("condition-ambiguous", _ambiguity_detail(doc, token))
            raise CatalogError(unknown, str(token)[:80])
        return cond

    def linked_elsewhere(self, run_id: str, row_id: Optional[str], owner: Optional[str]) -> Optional[str]:
        for cond in self.doc["conditions"]:
            if cond["id"] == owner:
                continue
            for ref_run, ref_row in _run_ref_keys(cond):
                if ref_run == run_id and (row_id is None or ref_row is None or ref_row == row_id):
                    return cond["id"]
        return None


def _empty_doc(root_id: str, now: float) -> Dict[str, Any]:
    return {"schema_version": 1, "contract": CONTRACT, "artifact_root_id": root_id, "revision": 0,
            "updated_at": _rfc3339(now), "terms": [], "groups": [], "conditions": [], "merged": []}


def _set_name(cond: Dict[str, Any], new: str) -> None:
    old = cond.get("display_name") or ""
    if old and old != new:
        former = [n for n in cond.get("former_names", []) if n != old and n != new]
        cond["former_names"] = (former + [old])[-MAX_FORMER:]
    cond["display_name"] = new


def _diff_events(before: Mapping[str, Any], after: Mapping[str, Any]) -> List[Tuple[str, str, Any, Any]]:
    """(operation, field, before value, after value) for every changed place, by stable id.

    Result rows are recorded line by line and field by field: history keeps a long value as a digest
    only, and a score that was replaced has to stay readable."""
    changes: List[Tuple[str, str, Any, Any]] = []
    survivors = [row for cond in after.get("conditions", []) for row in cond.get("results") or []]

    def table(name: str, key: str) -> None:
        old = {row[key]: row for row in before.get(name, [])}
        new = {row[key]: row for row in after.get(name, [])}
        for ident in new:
            path = f"experiments.{name}.{ident}"
            if ident not in old:
                changes.append(("add", path, None, new[ident]))
                continue
            if old[ident] == new[ident]:
                continue
            for field in [*new[ident], *[k for k in old[ident] if k not in new[ident]]]:
                if old[ident].get(field) == new[ident].get(field):
                    continue
                if field == "results":  # rows are replaced where they stand or appended
                    pairs = itertools.zip_longest(old[ident].get(field) or [], new[ident].get(field) or [])
                    for index, (was, row) in enumerate(pairs):
                        at = f"{path}.results[{index}]"
                        if was is None:
                            changes.append(("add", at, None, row))
                            continue
                        row = row or {}
                        changes.extend(("update", f"{at}.{key}", was.get(key), row.get(key))
                                       for key in {**was, **row} if was.get(key) != row.get(key))
                    continue
                changes.append(("update", f"{path}.{field}", old[ident].get(field), new[ident].get(field)))
        for ident in old:
            if ident not in new:
                path = f"experiments.{name}.{ident}"
                changes.append(("delete", path, old[ident], None))
                for index, row in enumerate(old[ident].get("results") or [] if name == "conditions" else []):
                    if row not in survivors:  # a line a merge did not carry over
                        changes.extend(("delete", f"{path}.results[{index}].{key}", value, None)
                                       for key, value in row.items() if value not in (None, ""))

    table("terms", "term")
    table("groups", "id")
    table("conditions", "id")
    for index in range(len(before.get("merged", [])), len(after.get("merged", []))):
        changes.append(("add", f"experiments.merged[{index}]", None, after["merged"][index]))
    return changes


def run_write(root: Path, mutate: Callable[[Ctx], Any], *, dry_run: bool = False, reason: str = "요청에 따른 실험 정본 수정",
              now: Optional[float] = None, lock_timeout: Optional[float] = None) -> Dict[str, Any]:
    """The one write path.  `--dry-run` takes no lock and writes nothing, not even a directory."""
    root = Path(root).resolve()
    stamp = time.time() if now is None else now
    if dry_run:
        read = load(root)
        if read.status == "invalid":
            raise CatalogError("catalog-invalid", read.code or "")
        try:
            ident = lifecycle.read_root_identity(root)
        except lifecycle.LifecycleError:
            ident = None
        doc = read.doc if read.doc is not None else _empty_doc(ident.artifact_root_id if ident else "root_pending", stamp)
        return _apply(root, doc, mutate, stamp, reason, write=False)
    root.mkdir(parents=True, exist_ok=True)
    try:
        lock = admission._acquire_lock(root, admission.LOCK_TIMEOUT_DEFAULT if lock_timeout is None else lock_timeout)
    except (admission.AdmissionBusy, admission.dispatch_lock_order.LockOrderError) as exc:
        raise CatalogError("admission-busy") from exc
    try:
        ident = admission.ensure_root_identity(root)
        read = load(root)
        if read.status == "invalid":
            raise CatalogError("catalog-invalid", read.code or "")
        doc = read.doc if read.doc is not None else _empty_doc(ident.artifact_root_id, stamp)
        return _apply(root, doc, mutate, stamp, reason, write=True)
    finally:
        admission._release_lock(root, lock)


def _apply(root: Path, doc: Dict[str, Any], mutate: Callable[[Ctx], Any], stamp: float, reason: str,
           *, write: bool) -> Dict[str, Any]:
    before = copy.deepcopy(doc)
    ctx = Ctx(copy.deepcopy(doc))
    result = mutate(ctx)
    after = ctx.doc
    changes = _diff_events(before, after)
    out: Dict[str, Any] = {"path": CATALOG_REL, "result": result, "revision": before["revision"],
                           "changes": [row[1] for row in changes], "events": 0}
    if not changes:
        out["status"] = "dry-run" if not write else "no-change"
        out["warnings"] = lint(after)
        return out
    after["revision"] = before["revision"] + 1
    after["updated_at"] = _rfc3339(stamp)
    check_doc(after, strict=True)
    out["revision"] = after["revision"]
    out["warnings"] = lint(after)
    if not write:
        out["status"] = "dry-run"
        return out
    path = catalog_path(root)
    try:
        W._no_symlink(root, Path(CATALOG_REL).parent)
    except W.WorkflowGroupError as exc:
        raise CatalogError("path-unsafe") from exc
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = _dumps(after)
    if len(raw) > SIZE_CAP:
        raise CatalogError("catalog-too-large")
    producer._write_atomic(path, raw, 0o644)
    out["status"] = "applied"
    txn = H.new_transaction_id()
    actor = H.actor_from_env("human")
    try:
        events = [H.make_event(
            kind="meta", target_type="project", target_id=after["artifact_root_id"], target_path=CATALOG_REL,
            operation=operation, field=field, before=H.value_ref(old), after=H.value_ref(new),
            reason=reason[:400] or "요청에 따른 실험 정본 수정", transaction_id=txn, actor=actor, now=stamp)
            for operation, field, old, new in changes]
        H.publish_events_locked(root, events)
        out["events"] = len(events)
    except (H.HistoryError, OSError):
        # The file is already replaced; nothing is rolled back and the caller is told.
        out["warnings"] = out["warnings"] + [_warn("history-publish-failed", CATALOG_REL)]
    return out


# -- operations ---------------------------------------------------------------


def _merge_fields(target: Dict[str, Any], spec: Mapping[str, Any], names: Sequence[str]) -> None:
    for name in names:
        if name in spec:
            target[name] = copy.deepcopy(spec[name])


def _upsert_group(ctx: Ctx, spec: Mapping[str, Any], existing: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    spec = _dict(spec, "group")
    if spec.get("id") is None and _named(existing, spec.get("display_name")):
        # The group the catalog already has, not a second one of that name; two of them are refused.
        spec = {**spec, "id": _one_group({"groups": list(existing)}, spec["display_name"])["id"]}
    if spec.get("id") is not None:
        group = _groups_by_id(ctx.doc).get(spec["id"])
        if group is None:
            raise CatalogError("group-unknown", str(spec["id"])[:40])
    else:
        group = {"id": _new_id("grp"), "display_name": "", "goal": "", "metric": None, "target": None,
                 "status": "unknown"}
        ctx.doc["groups"].append(group)
    _merge_fields(group, spec, ("display_name", "goal", "metric", "target", "status", "results"))
    return group


def _upsert_condition(ctx: Ctx, spec: Mapping[str, Any], pending: List[Tuple[Dict[str, Any], Any]]) -> Dict[str, Any]:
    spec = _dict(spec, "condition")
    if spec.get("id") is not None:
        cond = _conditions_by_id(ctx.doc).get(spec["id"])
        if cond is None:
            raise CatalogError("condition-unknown", str(spec["id"])[:40])
    else:
        cond = {"id": _new_id("cnd"), "group": None, "display_name": "", "aliases": [], "former_names": [],
                "changes": "", "compared_to": None, "problem": "", "refs": {"runs": [], "output_dirs": [], "configs": []}}
        ctx.doc["conditions"].append(cond)
    if "display_name" in spec:
        _text(spec["display_name"], NAME_MAX, "display_name")
        _set_name(cond, spec["display_name"])
    _merge_fields(cond, spec, ("aliases", "changes", "problem"))
    if "former_names" in spec:
        cond["former_names"] = copy.deepcopy(spec["former_names"])
    if "group" in spec:
        if spec["group"] is None:
            cond["group"] = None
        else:
            cond["group"] = _one_group(ctx.doc, spec["group"])["id"]
    if "refs" in spec:
        refs = _dict(spec["refs"], "refs")
        current = cond.setdefault("refs", {"runs": [], "output_dirs": [], "configs": []})
        for name in ("runs", "output_dirs", "configs"):
            if name in refs:
                current[name] = copy.deepcopy(refs[name])
        for ref in current.get("runs", []):
            _check_run_ref(ref, "refs.runs")
            other = ctx.linked_elsewhere(ref["run_id"], ref.get("row_id"), cond["id"])
            if other:
                raise CatalogError("run-linked-elsewhere", f"{ref['run_id']}→{other}")
    if "compared_to" in spec:
        pending.append((cond, spec["compared_to"]))
    return cond


def _added(old: Sequence[Any], new: Sequence[Any]) -> List[Any]:
    """`old` followed by what `new` adds; a run is the same run whether or not its empty row is spelled."""
    def key(item: Any) -> Any:
        return (item.get("run_id"), item.get("row_id")) if isinstance(item, dict) else item
    out = list(old)
    keys = [key(item) for item in out]
    for item in new:
        if key(item) not in keys:
            out.append(item)
            keys.append(key(item))
    return out


def _onto_existing(ctx: Ctx, spec: Any, existing: Sequence[Mapping[str, Any]]) -> Any:
    """A register that names a condition the catalog already has edits that one; its runs, other
    refs, and aliases are added to it.  A spec that names a group looks only in that group, so the
    same name elsewhere is another condition."""
    if not isinstance(spec, dict) or spec.get("id") is not None:
        return spec
    found = _named(existing, spec.get("display_name"))
    if found and "group" in spec:
        gid = None if spec["group"] is None else _one_group(ctx.doc, spec["group"])["id"]
        found = [c for c in found if c.get("group") == gid]
    if not found:
        return spec
    if len(found) > 1:
        raise CatalogError("condition-ambiguous",
                           f"{_ambiguity_detail(ctx.doc, spec['display_name'])}; give its group"[:400])
    cond = found[0]
    out = {key: value for key, value in spec.items() if key != "display_name"}
    out["id"] = cond["id"]
    if "aliases" in spec:
        out["aliases"] = _added(cond.get("aliases", []), _list(spec["aliases"], MAX_ALIASES, "aliases"))
    if "refs" in spec:
        refs = _dict(spec["refs"], "refs")
        out["refs"] = {name: _added((cond.get("refs") or {}).get(name, []), _list(refs[name], MAX_RUN_REFS, "refs"))
                       for name in ("runs", "output_dirs", "configs") if name in refs}
    return out


def op_register(ctx: Ctx, spec: Mapping[str, Any]) -> Dict[str, Any]:
    """Groups, conditions, and terms in one call (the experiment-plan grid goes in as one spec)."""
    spec = _dict(spec, "spec")
    out: Dict[str, Any] = {"groups": [], "conditions": [], "terms": 0}
    for term in _list(spec.get("terms", []), MAX_TERMS, "terms"):
        op_add_term(ctx, term.get("term") if isinstance(term, dict) else None,
                    term.get("meaning", "") if isinstance(term, dict) else "",
                    term.get("note", "") if isinstance(term, dict) else "")
        out["terms"] += 1
    # Only what the catalog held before this call answers to its name; two rows of one spec stay two.
    groups_before, conditions_before = list(ctx.doc["groups"]), list(ctx.doc["conditions"])
    for group in _list(spec.get("groups", []), MAX_GROUPS, "groups"):
        row = _upsert_group(ctx, group, groups_before)
        out["groups"].append({"id": row["id"], "display_name": row.get("display_name")})
    pending: List[Tuple[Dict[str, Any], Any]] = []
    for cond in _list(spec.get("conditions", []), MAX_CONDITIONS, "conditions"):
        row = _upsert_condition(ctx, _onto_existing(ctx, cond, conditions_before), pending)
        out["conditions"].append({"id": row["id"], "display_name": row.get("display_name")})
    for cond, token in pending:  # a comparison may name a condition from the same spec
        if token is None:
            cond["compared_to"] = None
            continue
        cond["compared_to"] = ctx.condition(token, "compared-to-unknown")["id"]
    for row, spec_group in zip(out["groups"], spec.get("groups", [])):
        target = spec_group.get("target") if isinstance(spec_group, dict) else None
        if isinstance(target, dict) and target.get("kind") == "condition":
            other = ctx.condition(target.get("condition"), "compared-to-unknown")
            _groups_by_id(ctx.doc)[row["id"]]["target"]["condition"] = other["id"]
    return out


def _result_row(group: Optional[Mapping[str, Any]], spec: Mapping[str, Any], today: str) -> Dict[str, Any]:
    """The stored row for one result.  The metric is the group's, changed by what the row says; a
    different metric key takes nothing from the group's."""
    unknown = sorted(set(spec) - set(RESULT_ORDER))
    if unknown:  # a misspelled field would otherwise file the value under the wrong conditions
        raise CatalogError("result-field-unknown", ", ".join(unknown)[:120])
    given = _dict(spec.get("metric") or {}, "metric")
    base = (group or {}).get("metric") if isinstance((group or {}).get("metric"), dict) else {}
    if given.get("key") and given["key"] != base.get("key"):
        base = {}
    metric = {name: value for name, value in {**base, **given}.items() if value is not None}
    if not metric.get("key"):
        raise CatalogError("result-metric-undeclared", "give --metric and --direction")
    row = {"epoch": None, "checkpoint": None, "measured_at": today, "run_id": None, "output_dir": None,
           "evidence": None, "note": "", **spec, "metric": metric}
    return {name: row[name] for name in RESULT_ORDER if name in row}


def _put_result(cond: Dict[str, Any], row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """One line per slot: the same slot is replaced where it stands (returned), another one is added."""
    rows = cond.get("results") or []
    slot = _result_slot(row)
    for index, old in enumerate(rows):
        if _result_slot(old) == slot:
            rows[index] = {**{k: v for k, v in old.items() if k not in RESULT_ORDER}, **row}
            return old
    cond["results"] = [*rows, row]
    return None


def op_result(ctx: Ctx, specs: Sequence[Any], today: str) -> Dict[str, Any]:
    """Scored values onto their conditions; each spec names its `condition` (and `group`, when the
    name alone is not enough)."""
    groups = _groups_by_id(ctx.doc)
    out = []
    for spec in specs:
        spec = dict(_dict(spec, "result"))
        token, group = spec.pop("condition", None), spec.pop("group", None)
        try:
            cond = ctx.condition(token, group=group)
        except CatalogError as exc:
            if exc.code != "condition-ambiguous":
                raise
            raise CatalogError(exc.code, f"{exc.detail}; give its group or id"[:400]) from exc
        row = _result_row(groups.get(cond.get("group")), spec, today)
        previous = _put_result(cond, row)
        entry = {"condition": cond["id"], "display_name": cond.get("display_name"),
                 "action": "added" if previous is None else "replaced", "result": row}
        if previous is not None:
            entry["previous"] = previous
        out.append(entry)
    return {"results": out}


def op_add_term(ctx: Ctx, term: Any, meaning: Any, note: Any = "") -> Dict[str, Any]:
    _text(term, NAME_MAX, "term", allow_empty=False)
    _text(meaning, MEANING_MAX, "meaning")
    _text(note, MEANING_MAX, "note")
    for row in ctx.doc["terms"]:
        if row["term"] == term:
            row["meaning"], row["note"] = meaning, note
            return {"term": term}
    ctx.doc["terms"].append({"term": term, "meaning": meaning, "note": note})
    return {"term": term}


def op_rename(ctx: Ctx, token: str, new_name: str) -> Dict[str, Any]:
    cond = ctx.condition(token)
    _text(new_name, NAME_MAX, "display_name", allow_empty=False)
    if cond.get("display_name") != new_name:
        _set_name(cond, new_name)
    return {"id": cond["id"], "display_name": new_name}


def op_merge(ctx: Ctx, from_token: str, into_token: str, now: float) -> Dict[str, Any]:
    source, target = ctx.condition(from_token), ctx.condition(into_token)
    if source["id"] == target["id"]:
        raise CatalogError("merge-same-condition")
    if source.get("group") != target.get("group"):
        raise CatalogError("merge-group-mismatch")
    former = list(target.get("former_names", []))
    for name in [source.get("display_name"), *source.get("former_names", [])]:
        if name and name != target.get("display_name") and name not in former:
            former.append(name)
    target["former_names"] = former[-MAX_FORMER:]
    target["aliases"] = [*target.get("aliases", []),
                         *[a for a in source.get("aliases", []) if a not in target.get("aliases", [])]]
    tr, sr = target.setdefault("refs", {}), source.get("refs") or {}
    for name in ("runs", "output_dirs", "configs"):
        merged = list(tr.get(name, []))
        merged += [item for item in sr.get(name, []) if item not in merged]
        tr[name] = merged
    kept = list(target.get("results") or [])
    slots = [_result_slot(row) for row in kept]
    moved = [row for row in source.get("results") or [] if _result_slot(row) not in slots]
    dropped = [row for row in source.get("results") or [] if row not in moved and row not in kept]
    if moved:
        target["results"] = kept + moved
    for cond in ctx.doc["conditions"]:
        if cond.get("compared_to") == source["id"]:
            cond["compared_to"] = target["id"]
    if target.get("compared_to") == target["id"]:
        target["compared_to"] = None
    for group in ctx.doc["groups"]:
        if isinstance(group.get("target"), dict) and group["target"].get("condition") == source["id"]:
            group["target"]["condition"] = target["id"]
    ctx.doc["conditions"] = [c for c in ctx.doc["conditions"] if c["id"] != source["id"]]
    ctx.doc["merged"].append({"from": source["id"], "into": target["id"], "at": _rfc3339(now)})
    out: Dict[str, Any] = {"from": source["id"], "into": target["id"]}
    if dropped:  # the target's line stands; the other value is named, not silently lost
        out["dropped_results"] = dropped
    return out


def op_link(ctx: Ctx, token: str, run_id: str, row_id: Optional[str] = None) -> Dict[str, Any]:
    cond = ctx.condition(token)
    ref: Dict[str, Any] = {"run_id": run_id, "row_id": row_id}
    _check_run_ref(ref, "run")
    other = ctx.linked_elsewhere(run_id, row_id, cond["id"])
    if other:
        raise CatalogError("run-linked-elsewhere", f"{run_id}→{other}")
    runs = cond.setdefault("refs", {}).setdefault("runs", [])
    if ref not in runs:
        runs.append(ref)
    return {"id": cond["id"], "run_id": run_id, "row_id": row_id}


# ---------------------------------------------------------------------------
# status (read only)
# ---------------------------------------------------------------------------


def _public_point(raw: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    value = raw.get("value")     # a live look has the NaN itself, a record its `nonfinite` mark
    return {"epoch": raw.get("epoch"), "value": _num(value),
            "nonfinite": bool(raw.get("nonfinite")) or isinstance(value, float) and not math.isfinite(value)}


def _keyed_point(key: str, raw: Any) -> Optional[Dict[str, Any]]:
    point = _public_point(raw)
    return None if point is None else {"key": key, **point}


def _observed(summary: Mapping[str, Any], key: Optional[str]) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """(latest, best) for the declared metric; falls back to the run's own decision metric so a
    different metric shows up as a mismatch rather than as no value.  Both points carry the key
    they were measured in, so another metric's best never reads as the declared metric's value."""
    latest_metrics = summary.get("latest_metrics") if isinstance(summary.get("latest_metrics"), dict) else {}
    best_metrics = summary.get("best_metrics") if isinstance(summary.get("best_metrics"), dict) else {}
    if key and isinstance(latest_metrics.get(key), dict):
        return _keyed_point(key, latest_metrics[key]), _keyed_point(key, best_metrics.get(key))
    own = summary.get("metric") if isinstance(summary.get("metric"), str) else None
    if own and isinstance(summary.get("latest"), dict):
        return _keyed_point(own, summary.get("latest")), _keyed_point(own, summary.get("best"))
    return None, None


def _record_view(root: Path, ref: Mapping[str, Any], now: float, key: Optional[str]) -> Dict[str, Any]:
    run_id, row_id = ref["run_id"], ref.get("row_id")
    view: Dict[str, Any] = {"run_id": run_id, "row_id": row_id, "readable": False, "anomalies": [], "unknown": {}}
    path = rp.public_record_path(root, run_id)
    try:
        record = rp.read_public_run_record(root, run_id)
    except Exception:  # noqa: BLE001 -- one broken record never hides the others
        record = None
    if record is None:
        exists = path is not None and os.path.lexists(path)
        view["anomalies"].append("record-unreadable" if exists else "record-missing")
        return view
    view["readable"] = True
    status = record.get("status")
    # A local resource run's observer publishes its live process as `working`; the board's word
    # for a live run is `running` (and only a running record can read as observation-stale).
    view["status"] = ("running" if status == "working" else status) if isinstance(status, str) else None
    view["exit_code"] = record.get("exit_code")
    view["started_at"] = _ts(record.get("started_at"))
    source: Mapping[str, Any] = record
    if row_id is not None and row_id != "run":
        rows = [r for r in record.get("rows") or [] if isinstance(r, dict) and r.get("row_id") == row_id]
        if not rows:
            view["readable"] = False  # a dangling row link has no values; it is reported, not used
            view["anomalies"].append("row-missing")
            return view
        source = rows[0]
        # A row is read on its own.  The run's start, progress, and ETA belong to the run as a
        # whole (often a later row), so none of them stands in for a value the row lacks.
        view["started_at"] = _ts(source.get("started_at"))
        ended = _ts(source.get("ended_at"))
        if ended is not None and (view["status"] in (None, "running") or _ts(record.get("ended_at")) != ended):
            # The row ended and the public row records no outcome: not running, and not a guess.
            # Only a row that ended together with a finished run carries that run's status.
            view["status"] = None
            view["unknown"]["run_status"] = "row-ended"
    summary = source.get("metric_summary") if isinstance(source.get("metric_summary"), dict) else {}
    checkpoint = source.get("last_checkpoint") if isinstance(source.get("last_checkpoint"), dict) else {}
    view["latest"], view["best"] = _observed(summary, key)
    histories = summary.get("history_metrics") if isinstance(summary.get("history_metrics"), dict) else {}
    observed_key = (view["latest"] or {}).get("key")
    points = histories.get(observed_key)
    view["history"] = [{"key": observed_key, "epoch": point[0], "value": point[1]}
                       for point in points if isinstance(point, list) and len(point) == 2
                       and type(point[0]) is int and _num(point[1]) is not None] if isinstance(points, list) else []
    view["nonfinite"] = bool(summary.get("nonfinite")) or bool(view["latest"] and view["latest"].get("nonfinite"))
    progress = source.get("progress") if isinstance(source.get("progress"), dict) else {}
    view["progress"] = ({"reached": progress.get("reached"), "total": progress.get("total"),
                         "unit": progress.get("unit")}
                        if any(progress.get(k) is not None for k in ("reached", "total")) else None)
    if view["progress"] is None:
        view["unknown"]["progress"] = "progress-unknown"
    running = view["status"] == "running"
    observed_at, eta = _ts(checkpoint.get("at")), _num(source.get("eta"))
    view["observed_at"] = _rfc3339(observed_at) if observed_at is not None else None
    age = None if observed_at is None else now - observed_at
    if age is not None and age < 0:
        age = None
        view["unknown"]["observed_age_seconds"] = "observed-in-future"
    view["observed_age_seconds"] = None if age is None else int(age)
    if observed_at is None:
        view["unknown"].setdefault("observed_age_seconds", "observation-unknown")
    if observed_at is not None and eta is not None and running and observed_at + eta > now:   # never a moment already gone
        view["expected_at"] = _rfc3339(observed_at + eta)
    else:
        view["expected_at"] = None
        view["unknown"]["expected_at"] = "eta-unknown" if running else "not-running"
    stagnation = source.get("stagnation") if isinstance(source.get("stagnation"), dict) else None
    seconds = _num(stagnation.get("seconds_since_anchor")) if stagnation else None
    view["since_last_progress_seconds"] = None if seconds is None else int(seconds)
    if stagnation is None:
        view["unknown"]["since_last_progress_seconds"] = "stagnation-unknown"
        if running:
            view["anomalies"].append("stagnation-unknown")
    elif stagnation.get("state") == "stagnant":
        view["anomalies"].append("stagnant")
    if view["status"] in FAILED_STATUSES:
        view["anomalies"].append("status-failed")
    if view["nonfinite"]:
        view["anomalies"].append("nonfinite")
    if running and age is not None and age > STALE_OBSERVATION_SECONDS:
        view["anomalies"].append("observation-stale")
    return view


def _list_runs(root: Path) -> List[str]:
    """Public run records by recency; symlinks and odd names are not runs."""
    folder = Path(root) / "resource-runs"
    rows = []
    try:
        with os.scandir(folder) as it:
            for entry in it:
                if not entry.name.endswith(".json") or entry.is_symlink():
                    continue
                run_id = entry.name[:-5]
                if not rp._SAFE_RUN_ID.fullmatch(run_id):
                    continue
                try:
                    rows.append((entry.stat(follow_symlinks=False).st_mtime_ns, run_id))
                except OSError:
                    continue
    except OSError:
        return []
    rows.sort(key=lambda row: (-row[0], row[1]))
    return [run_id for _mtime, run_id in rows]


def _condition_status(root: Path, group: Optional[Mapping[str, Any]], cond: Mapping[str, Any], doc: Mapping[str, Any],
                      by_id: Mapping[str, Mapping[str, Any]], now: float, views: Dict[str, Any]) -> Dict[str, Any]:
    metric = (group or {}).get("metric") if isinstance((group or {}).get("metric"), dict) else None
    key = (metric or {}).get("key")
    refs = _run_ref_keys(cond)
    views_for = [_record_view(root, {"run_id": r, "row_id": row}, now, key) for r, row in refs]
    readable = [v for v in views_for if v["readable"]]
    # A run still observed as running comes first: a scoring run started later may already have ended.
    current = (max(readable, key=lambda v: (v["status"] == "running" and "observation-stale" not in v["anomalies"],
                                            v.get("started_at") is not None, v.get("started_at") or 0.0))
               if readable else (views_for[-1] if views_for else None))
    others = [v["run_id"] for v in views_for if current is not None and v is not current]
    out: Dict[str, Any] = {
        "id": cond["id"], "display_name": cond.get("display_name") or None, "changes": cond.get("changes") or None,
        "problem": cond.get("problem") or None, "aliases": list(cond.get("aliases", [])),
        "compared_to": cond.get("compared_to"), "results": list(cond.get("results") or []), "current_run": None, "other_runs": {"count": len(others), "run_ids": others},
        "progress": None, "latest": None, "best": None, "comparison": None, "expected_at": None,
        "observed_at": None, "observed_age_seconds": None, "since_last_progress_seconds": None,
        "run_status": None, "anomalies": [], "unknown": {}}
    views[cond["id"]] = current
    if current is None:
        out["unknown"]["run"] = "no-run-linked"
        return out
    out["current_run"] = {"run_id": current["run_id"], "row_id": current["row_id"],
                          "status": current.get("status"), "exit_code": current.get("exit_code"),
                          "started_at": current.get("started_at")}
    out["anomalies"] = list(current["anomalies"])
    for other in views_for:  # a broken link on another attempt is not hidden by a healthy one
        for anomaly in other["anomalies"]:
            if other is not current and anomaly in ("record-missing", "record-unreadable", "row-missing") \
                    and anomaly not in out["anomalies"]:
                out["anomalies"].append(anomaly)
    out["unknown"] = dict(current["unknown"])
    # A scoring run linked beside the training holds the metric the group compares: its values are the condition's.
    measured = current
    if key and (current.get("latest") or {}).get("key") != key:
        measured = max((v for v in readable if (v.get("latest") or {}).get("key") == key),
                       key=lambda v: v.get("started_at") or 0.0, default=current)
    for source, names in ((measured, ("latest", "best", "history")),
                          (current, ("progress", "expected_at", "observed_at", "observed_age_seconds",
                                     "since_last_progress_seconds"))):
        out.update((name, source[name]) for name in names if name in source)
    out["history"] = _with_latest(out.get("history"), out["latest"])
    out["run_status"] = current.get("status")
    return out


def _with_latest(history: Any, latest: Optional[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """A run's recorded points of one metric with its latest one (also a diverged one) last."""
    if not latest or latest.get("value") is None and not latest.get("nonfinite"):
        return list(history or [])
    return [p for p in history or [] if (p.get("key"), p.get("epoch")) != (latest.get("key"), latest.get("epoch"))
            and p.get("key") == latest.get("key")] + [dict(latest)]


def _way_ranks(doc: Mapping[str, Any], group: Optional[Mapping[str, Any]]) -> Dict[Tuple[Any, ...], Tuple[Any, ...]]:
    """`_way_rank` of each way the group's results were measured."""
    found: Dict[Tuple[Any, ...], Tuple[Any, set]] = {}
    for cond in doc.get("conditions") or ():
        if group and cond.get("group") == group["id"]:
            for value in cond.get("results") or ():
                found.setdefault(_method(value), (value.get("metric"), set()))[1].add(cond["id"])
    metric = (group or {}).get("metric") or {}
    return {way: _way_rank(metric, declared, len(ids)) for way, (declared, ids) in found.items()}


def _newest(row: Mapping[str, Any], metric: Mapping[str, Any], ranks: Mapping[Tuple[Any, ...], Any]
            ) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """(latest, best) of a condition, scored or recorded by its run: of the group's metric where it has one,
    else of its results, else what its run recorded.  The highest epoch; at one epoch the result, and of
    two results the one the group's first table holds.  A run that diverged since is its own newest.  A
    result's point also carries its `metric` and `measured_on`; its best is of values measured the same way."""
    run = row.get("latest") or {}
    of_group = bool(run) and run.get("key") == metric.get("key")
    results = [value for value in row.get("results") or () if _num(value.get("value")) is not None]
    results = [value for value in results if value["metric"].get("key") == metric.get("key")] or ([] if of_group else results)
    if not results:
        return row.get("latest"), row.get("best")

    def rank(value):
        epoch = _num(value.get("epoch"))
        return (epoch is not None, epoch or 0, [-x for x in ranks.get(_method(value), ())], str(value.get("measured_at") or ""))

    def point(value):
        return {"key": value["metric"].get("key"), "epoch": value.get("epoch"), "value": _num(value["value"]),
                "nonfinite": False, "metric": dict(value["metric"]), "measured_on": value.get("measured_on")}
    newest = max(results, key=rank)
    if (run.get("nonfinite") or any(run.get("key") == value["metric"].get("key") for value in results)) and \
            (_num(run.get("epoch")) or 0) > (_num(newest.get("epoch")) or 0):
        return run, row.get("best")
    alike = [value for value in results if _method(value) == _method(newest)]
    direction = newest["metric"].get("direction")
    best = (min if direction == "min" else max)(alike, key=lambda value: _num(value["value"])) if direction else None
    return point(newest), point(best) if best else None


def _condition_comparison(group: Optional[Mapping[str, Any]], cond: Mapping[str, Any], latest: Optional[Mapping[str, Any]],
                          control_id: Optional[str], control_cond: Optional[Mapping[str, Any]],
                          control: Optional[Mapping[str, Any]], control_metric: Any) -> Dict[str, Any]:
    """One condition's `comparison`, the same for `status()` and for a notice written from a live
    observation: the control itself has no target, any other condition goes through `compare()` with the
    control's value measured the same way at the same epoch.  Where the control has that way at other
    epochs only, `baseline["epochs"]` names them."""
    if control_id == cond["id"]:
        return {"state": "no-target", "reason": "is-control", "value": None, "baseline": None,
                "delta": None, "delta_unit": None, "relative_percent": None, "better": None}
    metric = (group or {}).get("metric") or {}
    measured = (latest or {}).get("metric")       # a written result says itself how it was measured
    if measured and (control_id or measured.get("key") == metric.get("key")):
        group = {**(group or {}), "metric": measured}
    target, alike = None, []
    if control and latest:
        way = _method({"metric": measured or metric, "measured_on": latest.get("measured_on")})
        values = _table_values({**control, "results": None}, control_metric or {}) + list(control.get("results") or ())
        values = [value for value in values if _num(value.get("value")) is not None]
        alike = [value for value in values if _method(value) == way]
        at = {value.get("epoch"): value for value in alike}
        found = at.get(latest.get("epoch")) or max(alike or values, key=lambda v: _num(v.get("epoch")) or 0, default=None)
        target = {**found, "key": found["metric"].get("key")} if found else control.get("latest")
        if found and "measured_on" in found:
            control_metric = found["metric"]      # a written result says how it was measured; a run's own is its group's
    comparison = compare(group, latest, target, control_metric if isinstance(control_metric, dict) else None,
                         scored=bool(measured) and (not control_id or "measured_on" in (target or {})))
    if target and not alike and comparison["reason"] in (None, "epoch-mismatch") and "metric" in target:
        comparison = {**comparison, "state": "not-comparable", "reason": "data-mismatch", "delta": None,
                      "delta_unit": None, "relative_percent": None, "better": None}
    if comparison["baseline"] and control_id and control_cond:
        comparison["baseline"]["label"] = control_cond.get("display_name") or None
        if comparison["reason"] == "epoch-mismatch":
            comparison["baseline"]["epochs"] = sorted({v["epoch"] for v in alike if type(v.get("epoch")) is int})
    return comparison


def status(root: Path, now: Optional[float] = None, expect: Sequence[str] = ()) -> Dict[str, Any]:
    """`experiment-status/v1`: the catalog and the public run records, read together, read only."""
    root = Path(root)
    stamp = time.time() if now is None else now
    read = load(root)
    doc = read.doc if read.status == "ok" else None
    out: Dict[str, Any] = {
        "schema": STATUS_CONTRACT, "generated_at": _rfc3339(stamp), "artifact_root": str(root),
        "catalog": {"status": read.status, "path": CATALOG_REL, "revision": read.revision, "code": read.code,
                    "updated_at": (doc or {}).get("updated_at")},
        "terms": list((doc or {}).get("terms", [])), "groups": [], "waiting": [],
        "unlinked_runs": {"run_ids": [], "truncated": 0}, "warnings": []}
    linked = set()
    views: Dict[str, Any] = {}
    if doc is not None:
        by_id = _conditions_by_id(doc)
        groups_by_id = _groups_by_id(doc)
        group_rows: List[Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]] = [
            (g, []) for g in doc.get("groups", [])]
        loose: List[Dict[str, Any]] = []
        for cond in doc.get("conditions", []):
            linked.update(r for r, _row in _run_ref_keys(cond))
            owner = next((rows for g, rows in group_rows if g["id"] == cond.get("group")), loose)
            owner.append(cond)
        if loose:
            group_rows.append((None, loose))
        # Every condition is read once; a control's point is looked up afterward.
        statuses: Dict[str, Dict[str, Any]] = {}
        for group, conds in group_rows:
            for cond in conds:
                statuses[cond["id"]] = _condition_status(root, group, cond, doc, by_id, stamp, views)
        for group, conds in group_rows:
            rows = []
            target = (group or {}).get("target") if isinstance((group or {}).get("target"), dict) else None
            control_id = target.get("condition") if target and target.get("kind") == "condition" else None
            control = statuses.get(control_id) if control_id else None
            # The control's value was measured under its own group's declaration, not this one's.
            control_group = groups_by_id.get((by_id.get(control_id) or {}).get("group")) if control_id else None
            control_metric = (control_group or {}).get("metric")
            ranks = _way_ranks(doc, group)
            for cond in conds:
                row = statuses[cond["id"]]
                row["latest"], row["best"] = _newest(row, (group or {}).get("metric") or {}, ranks)
                row["comparison"] = _condition_comparison(
                    group, cond, row["latest"], control_id, by_id.get(control_id), control, control_metric)
                if row["run_status"] == "running" and row["latest"] is None:
                    out["waiting"].append({"condition_id": cond["id"], "display_name": cond.get("display_name") or None,
                                           "expected_at": row["expected_at"]})
                rows.append(row)
            out["groups"].append({
                "id": group["id"] if group else None,
                "display_name": (group or {}).get("display_name") or None, "goal": (group or {}).get("goal") or None,
                "metric": (group or {}).get("metric"), "target": target,
                "status": (group or {}).get("status"), "results": (group or {}).get("results"),
                "conditions": rows})
    runs = _list_runs(root)
    unlinked = [run_id for run_id in runs if run_id not in linked]
    out["unlinked_runs"] = {"run_ids": unlinked[:UNLINKED_MAX], "truncated": max(0, len(unlinked) - UNLINKED_MAX)}
    out["warnings"] = lint_read(read, expect=expect, unlinked=unlinked[:UNLINKED_MAX])
    return out


# ---------------------------------------------------------------------------
# cards: the catalog's names for the card writing guide and the start context (a card is never rewritten)
# ---------------------------------------------------------------------------

_PROJECT_STATUS: Any = None


def root_for_cwd(cwd: Any) -> Optional[Path]:
    """The artifact root for a work folder, from file reads only (Fleet's `project_status.artifact_root`)."""
    global _PROJECT_STATUS
    try:
        if not cwd:
            return None
        if _PROJECT_STATUS is None:
            import importlib.util
            path = Path(__file__).resolve().parents[1] / "tools" / "fleet" / "collectors" / "project_status.py"
            spec = importlib.util.spec_from_file_location("experiment_catalog_project_status", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            _PROJECT_STATUS = module
        root = _PROJECT_STATUS.artifact_root(str(cwd))
        return Path(root) if root else None
    except Exception:  # noqa: BLE001 -- a card or a start never waits on this
        return None


def card_context(cwd: Any) -> Optional[Tuple[Path, Dict[str, Any]]]:
    """`(root, catalog doc)` for a folder whose catalog reads ok and names at least one condition, else None."""
    root = root_for_cwd(cwd)
    if root is None:
        return None
    try:
        read = load(root)
        if read.status != "ok" or not read.doc or not any(c.get("display_name") for c in read.doc.get("conditions", [])):
            return None
        return root, read.doc
    except Exception:  # noqa: BLE001
        return None


def catalog_brief(doc: Mapping[str, Any], path: str, limit: int, lang: Optional[str] = None) -> str:
    """The results-table command, each group's goal, metric line and condition names, and the catalog's
    words for them, in at most `limit` bytes.

    The words are the ones the table itself carries (`words_line`): a term only when a shown name, goal
    or metric says it, and a condition's other names (aliases, former names) beside the name they lead
    to; the words take the room the rest leaves, whole items only.  Tries the whole thing, then without
    the location and the goals (the words whole), then with the words counted, without the other names,
    the words and the metric line, then fewer names with "… and N more", and at the end only the table
    command; "" when no group has a named condition."""
    t = _translator(lang)
    groups = []
    for group in doc.get("groups", []):
        conds = [c for c in doc.get("conditions", []) if c.get("group") == group.get("id") and c.get("display_name")]
        if conds:
            groups.append((group, conds))
    if not groups:
        return ""
    names = {c["id"]: c.get("display_name") for c in doc.get("conditions", []) if c.get("id")}

    def build(location: bool, goals: bool, metric: str, words: str, others: bool, keep: int) -> Optional[str]:
        lines = [t("experiment.card.catalog", path=path)] if location else []
        lines.append(t("experiment.card.table", command=TABLE_COMMAND))
        shown_all: List[Mapping[str, Any]] = []
        metrics: List[Mapping[str, Any]] = []
        for group, conds in groups:
            head = f"[{group.get('display_name') or t('experiment.no_group')}]"
            if goals and group.get("goal"):
                head += " " + t("experiment.goal", goal=group["goal"])
            lines.append(head)
            if metric and (group.get("metric") or group.get("target")):   # nothing declared: Fleet says so, a brief need not
                lines.append(metric_head(group, names, t, short=metric == "short"))
                metrics.append(group.get("metric") or {})
            shown = conds[:keep]
            shown_all += shown
            lines.append(t("experiment.card.conditions", names=", ".join(c["display_name"] for c in shown) + (
                t("experiment.card.more", n=len(conds) - len(shown)) if len(conds) > len(shown) else "")))
        lines.append(t("experiment.card.rule"))
        if words:
            pairs = [(c["display_name"], _other_names(c)) for c in shown_all] if others else []
            if words_line(lines, doc.get("terms") or [], pairs, metrics, t, signs=False):
                room = limit - len("\n".join(lines).encode("utf-8")) - 1
                line = words_line(lines, doc.get("terms") or [], pairs, metrics, t, budget=room, signs=False)
                if not line or (words == "whole" and line != words_line(lines, doc.get("terms") or [], pairs,
                                                                      metrics, t, signs=False)):
                    return None             # the words do not fit as this form needs: the next, shorter form
                lines.insert(len(lines) - 1, line)
        return "\n".join(lines)

    # The words come whole before a goal stays; counted ("… and N more") only once the goals are gone.
    for flags in ((True, True, "full", "whole", True, 99), (False, True, "full", "whole", True, 99),
                  (False, False, "full", "whole", True, 99), (False, False, "short", "whole", True, 99),
                  (False, False, "full", "some", True, 99), (False, False, "short", "some", True, 99),
                  (False, False, "short", "some", False, 99), (False, False, "short", "", False, 99),
                  (False, False, "", "", False, 99), (False, False, "", "", False, 6),
                  (False, False, "", "", False, 3), (False, False, "", "", False, 1)):
        text = build(*flags)
        if text is not None and len(text.encode("utf-8")) <= limit:
            return text
    only = t("experiment.card.table", command=TABLE_COMMAND)
    return only if len(only.encode("utf-8")) <= limit else ""


def folder_brief(cwd: Any, limit: int, lang: Optional[str] = None) -> Tuple[str, bool]:
    """`(text, from_catalog)` for a work folder's start context and card guide, in at most `limit` bytes.

    A folder whose catalog names a condition gets `catalog_brief`.  A folder with public run records and
    no catalog file gets one line that says how to make one (`register`), so the advice the catalog
    gives elsewhere reaches a project that has none yet; it is advice, never a requirement.  Anything
    else, or any failure, gives `("", False)`."""
    try:
        context = card_context(cwd)
        if context is not None:
            root, doc = context
            return catalog_brief(doc, str(catalog_path(root)), limit, lang), True
        root = root_for_cwd(cwd)
        if root is None or load(root).status != "missing":
            return "", False
        runs = _list_runs(root)
        if not runs:
            return "", False
        text = _translator(lang)("experiment.card.missing", count=len(runs), command=register_command())
        return (text if len(text.encode("utf-8")) <= limit else ""), False
    except Exception:  # noqa: BLE001 -- a card or a start never waits on this
        return "", False


def lint_read(read: CatalogRead, expect: Sequence[str] = (), unlinked: Sequence[str] = ()) -> List[Dict[str, str]]:
    head: List[Dict[str, str]] = []
    if read.status == "missing":
        head.append(_warn("catalog-missing", CATALOG_REL))
    elif read.status == "invalid":
        head.append(_warn("catalog-invalid", CATALOG_REL, read.code or ""))
    return head + lint(read.doc if read.status == "ok" else None, expect, unlinked)


# ---------------------------------------------------------------------------
# scan: an internal name said without its catalog name (advice only)
# ---------------------------------------------------------------------------
#
# A wrong warning is worse than a missed one, so the scan stays quiet whenever a token may be something
# else: an ordinary word, number, or version string; code; a quoted saying; a path, URL, or file name; a
# command line.  Only a token that by itself points at an experiment is reported: a run id or `run:row`,
# an identifier-shaped alias (`rev-a`, `keep012`), or a former catalog name.

_FENCE_LINE = re.compile(r" {0,3}(`{3,}|~{3,})")
_INDENTED_CODE = re.compile(r"(?: {4,}|\t)(?![-*+] |\d+[.)] )\S")
_QUOTE_LINE = re.compile(r"\s*>")
_QUIET_SPANS = re.compile(
    r"`+[^`\n]*`+"                                                          # inline code
    r"|\"[^\"\n]*\"|“[^”\n]*”|‘[^’\n]*’|'[^'\n]*'|「[^」\n]*」|『[^』\n]*』"     # words quoted as said
    r"|[A-Za-z][A-Za-z0-9+.-]*://\S*|www\.\S+"                              # URLs
    r"|\S*[/\\]\S*")                                                        # paths (a slash or backslash)
_COMMAND = re.compile(
    r"(?:^|(?<=[\s(\"'`]))(?:\$\s+|(?:sudo|git|gh|python3?|pip3?|uv|conda|npm|npx|pnpm|yarn|node|cargo|make|"
    r"docker|kubectl|ssh|scp|rsync|curl|wget|bash|sh|zsh|cd|ls|cat|rm|mv|cp|mkdir|chmod|tar|grep|sed|awk|"
    r"torchrun|accelerate|sbatch|srun)\s+(?=\S))[^\n]*", re.MULTILINE)       # a command, to the end of its line
_OPTION_BEFORE = re.compile(r"(?:^|\s)--?[A-Za-z][\w-]*[ =]\Z")
_ID_TAIL = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-")
_ASCII_ALNUM = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789")
_NUMBER = re.compile(r"[+-]?(?:\d+(?:[.,_]\d+)*|\.\d+)(?:e[+-]?\d+)?%?\Z", re.IGNORECASE)
_VERSION = re.compile(r"v\d+(?:[._]\d+)*\Z", re.IGNORECASE)
_JOINED = re.compile(r"[^\W_][-_:.][^\W_]")
_START = re.compile(r"(?<![\w-])\S")


def _names_an_experiment(token: str, kind: str) -> bool:
    """Whether `token` alone points at an experiment rather than an ordinary word, number, or version.

    Run ids and aliases must look like an identifier: 3+ characters, no space, with a digit or a joined
    part (`run-rev-1`, `rev-a`, `keep012`; not `E`, `base`, `v2`, `0.3`).  A former name is a catalog
    name the condition used to have, so a phrase counts; a single plain English word does not."""
    token = token.strip()
    if not any(ch.isalpha() for ch in token) or _NUMBER.match(token) or _VERSION.match(token):
        return False
    if kind == "former-name":
        return len(token) >= 2 and re.fullmatch(r"[A-Za-z]+", token) is None
    return (len(token) >= 3 and not any(ch.isspace() for ch in token)
            and (any(ch.isdigit() for ch in token) or _JOINED.search(token) is not None))


def _lower_same_length(text: str) -> str:
    low = text.lower()
    if len(low) == len(text):
        return low
    return "".join(ch.lower() if len(ch.lower()) == 1 else ch for ch in text)


def scan_index(doc: Optional[Mapping[str, Any]], *, unlinked: Sequence[str] = ()) -> Dict[str, Any]:
    """The lookup table `scan_text` and `scan_fields` read: built once per catalog, used for every text.

    Tokens two conditions answer to (the same judgment `resolve_ex` makes) and tokens that are not
    clearly an experiment name are left out here, so a scan never walks the catalog again."""
    conditions = [c for c in ((doc or {}).get("conditions") or []) if isinstance(c, Mapping) and c.get("id")]
    name_owners: Dict[str, set] = {}
    run_owners: Dict[str, set] = {}
    row_owners: Dict[Tuple[str, Optional[str]], set] = {}
    for cond in conditions:
        for name in [cond.get("display_name")] + list(cond.get("aliases") or []) + list(cond.get("former_names") or []):
            if name:
                name_owners.setdefault(_fold(name), set()).add(cond["id"])
        for run_id, row_id in _run_ref_keys(cond):
            run_owners.setdefault(run_id, set()).add(cond["id"])
            row_owners.setdefault((run_id, row_id), set()).add(cond["id"])

    def owners(token: str) -> set:
        run_id, colon, row_id = token.partition(":")
        found = set(name_owners.get(_fold(token), ()))
        if colon:
            found |= row_owners.get((run_id, row_id), set()) | row_owners.get((run_id, None), set())
        else:
            found |= run_owners.get(token, set())
        return found

    table: Dict[str, Tuple[str, Optional[Dict[str, Any]]]] = {}
    clashes = set()
    for cond in conditions:
        tokens = []
        for run_id, row_id in _run_ref_keys(cond):
            tokens.append((run_id, "run-id"))
            if row_id:
                tokens.append((f"{run_id}:{row_id}", "run-id"))
        tokens += [(alias, "alias") for alias in cond.get("aliases") or [] if alias]
        tokens += [(old, "former-name") for old in cond.get("former_names") or [] if old]
        for token, kind in tokens:
            key = _lower_same_length(str(token))
            if not _names_an_experiment(str(token), kind) or len(owners(str(token))) > 1:
                continue
            if key in table and table[key][1] is not cond:
                clashes.add(key)              # two conditions spelled alike: no name to offer
            table.setdefault(key, (kind, cond))
    for key in clashes:
        table.pop(key, None)
    for run_id in unlinked:
        key = _lower_same_length(str(run_id or ""))
        if key and key not in table and _names_an_experiment(key, "unregistered-run"):
            table[key] = ("unregistered-run", None)
    by_length: Dict[int, Dict[str, Tuple[str, Optional[Dict[str, Any]]]]] = {}
    for key, entry in table.items():
        by_length.setdefault(len(key), {})[key] = entry
    return {"by_length": by_length, "lengths": sorted(by_length, reverse=True),
            "first": frozenset(key[0] for key in table),
            "names": [(cond["id"], _fold(cond["display_name"])) for cond in conditions if cond.get("display_name")]}


def _quiet_mask(text: str) -> bytearray:
    """1 where a token is not read as an experiment name: code, quotes, paths, URLs, commands."""
    mask = bytearray(len(text))
    offset, fence = 0, ""
    for line in text.split("\n"):
        marker = _FENCE_LINE.match(line)
        quiet = bool(fence) or bool(marker) or _INDENTED_CODE.match(line) is not None or _QUOTE_LINE.match(line) is not None
        if marker:
            if not fence:
                fence = marker.group(1)
            elif marker.group(1)[0] == fence[0] and len(marker.group(1)) >= len(fence):
                fence = ""
        if quiet:
            mask[offset:offset + len(line)] = b"\x01" * len(line)
        offset += len(line) + 1
    for pattern in (_QUIET_SPANS, _COMMAND):
        for match in pattern.finditer(text):
            mask[match.start():match.end()] = b"\x01" * (match.end() - match.start())
    return mask


def _scan_one(text: str, index: Mapping[str, Any], named: set) -> List[Dict[str, Any]]:
    if not text or not index["lengths"]:
        return []
    low = _lower_same_length(text)
    mask = _quiet_mask(text)
    found: List[Dict[str, Any]] = []
    after = 0
    for start in _START.finditer(text):
        begin = start.start()
        if begin < after or low[begin] not in index["first"]:
            continue
        for length in index["lengths"]:
            entry = index["by_length"][length].get(low[begin:begin + length])
            end = begin + length
            if entry is None or (end < len(text) and text[end] in _ID_TAIL):
                continue
            kind, cond = entry
            after = end
            if cond is not None and cond["id"] in named:
                break                          # the reader has the catalog name right here
            before = text[begin - 1:begin]
            nxt = text[end:end + 2]
            if (any(mask[begin:end]) or (before and before in ".@#$=") or nxt[:1] == "="
                    or (nxt[:1] == "." and nxt[1:2] in _ASCII_ALNUM)
                    or _OPTION_BEFORE.search(text[max(0, begin - 40):begin])):
                break                          # a file name, a key, an option value, code, a path, ...
            line_start = text.rfind("\n", 0, begin) + 1
            found.append({"token": text[begin:end], "line": text.count("\n", 0, begin) + 1,
                          "col": begin - line_start + 1, "kind": kind,
                          "name": (cond or {}).get("display_name") or None,
                          "condition_id": (cond or {}).get("id")})
            break
    return found


def scan_fields(fields: Sequence[Tuple[str, Any]], doc: Optional[Mapping[str, Any]], *,
                unlinked: Sequence[str] = (), index: Optional[Mapping[str, Any]] = None) -> List[Dict[str, Any]]:
    """`scan_text` over texts the reader sees together (a question, its options): `[{field, token, ...}]`.

    One lookup table serves every field, and a catalog name in any field counts for all of them."""
    try:
        index = index if index is not None else scan_index(doc, unlinked=unlinked)
        texts = [(field, text if isinstance(text, str) else "") for field, text in fields]
        folded = _fold("\n".join(text for _field, text in texts))
        named = {cid for cid, name in index["names"] if name and name in folded}
        return [{"field": field, **hit} for field, text in texts for hit in _scan_one(text, index, named)]
    except Exception:  # noqa: BLE001 -- a warning never fails its caller
        return []


def scan_text(text: str, doc: Optional[Mapping[str, Any]], *, unlinked: Sequence[str] = ()) -> List[Dict[str, Any]]:
    """Internal names in `text` that the reader cannot place: `[{token, line, col, kind, name, condition_id}]`.

    `kind`: `run-id` (a run or `run:row` the catalog links to a condition), `alias`, `former-name`, or
    `unregistered-run` (an id in `unlinked`, which the catalog does not know).  A token of a condition is
    skipped when that condition's catalog name is in the same text; so is a token two conditions answer
    to (no name to offer), a token that is not clearly an experiment name, and a token in code, quotes, a
    path, URL, file name, or command (see `_names_an_experiment`, `_quiet_mask`).  Never raises, blocks,
    or rewrites: it reports."""
    hits = scan_fields([("", text if isinstance(text, str) else "")], doc, unlinked=unlinked)
    return [{key: value for key, value in hit.items() if key != "field"} for hit in hits]


# ---------------------------------------------------------------------------
# text output (shared catalog `experiment.*`)
# ---------------------------------------------------------------------------


def _plain(message: str, /, **fields: Any) -> str:
    return "; ".join(f"{k}={v}" for k, v in fields.items()) if fields else message.rsplit(".", 1)[-1].replace("_", " ")


def _translator(lang: Optional[str] = None) -> Callable[..., str]:
    try:
        import importlib.util
        path = Path(__file__).resolve().parents[1] / "tools" / "i18n" / "ui_text.py"
        spec = importlib.util.spec_from_file_location("ui_text", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.translator(lang)
    except Exception:  # noqa: BLE001 -- a missing catalog never blocks a status
        return _plain


def _fmt(value: float) -> str:
    return f"{value:.4g}" if abs(value) < 1 else f"{value:.2f}"


def _signed(value: float) -> str:
    return ("+" if value > 0 else "") + _fmt(value)


def _unit_text(value: float, unit: Optional[str]) -> str:
    return _fmt(value) + (unit if unit == "%" else f" {unit}" if unit else "")


def _measured_text(point: Mapping[str, Any], key: Optional[str], unit: Optional[str]) -> str:
    """A point's value in the group's unit; a value measured in another metric names that metric and
    takes no unit (a loss is never written as a WER percent)."""
    measured = point.get("key")
    if measured and measured != key:
        return f"{_fmt(point['value'])} ({measured})"
    return _unit_text(point["value"], unit)


def _clock(iso: Optional[str]) -> str:
    epoch = _ts(iso)
    return "" if epoch is None else time.strftime("%m-%d %H:%M", time.localtime(epoch))


def _age_text(seconds: int, t: Callable[..., str]) -> str:
    if seconds < 90:
        return t("experiment.age_seconds", n=seconds)
    if seconds < 5400:
        return t("experiment.age_minutes", n=round(seconds / 60))
    return t("experiment.age_hours", n=round(seconds / 3600, 1))


def _value_parts(latest: Optional[Mapping[str, Any]], comparison: Optional[Mapping[str, Any]], unit: Optional[str],
                 t: Callable[..., str], metric: Optional[Mapping[str, Any]] = None) -> List[str]:
    """The latest value and how it stands against the target, in words: one place for a status line and a notice.
    `metric` is the declared one and `unit` its unit: a latest value measured in another metric is named,
    not given `unit`, and a scored one says what differs from the declaration."""
    metric = metric or {}
    key = metric.get("key")
    parts: List[str] = []
    measured = (latest or {}).get("metric")
    if measured:
        unit = measured.get("unit") or None
        way = [measured.get("key") if measured.get("key") != key else "",
               measured.get("split") if measured.get("key") == key and measured.get("split") != metric.get("split") else "",
               _short(measured.get("scoring")) if _fold(measured.get("scoring") or "") != _fold(metric.get("scoring") or "") else ""]
        text = t("experiment.latest", value=_unit_text(latest["value"], unit),
                 epoch=latest["epoch"]) if latest.get("epoch") is not None else \
            t("experiment.latest_no_epoch", value=_unit_text(latest["value"], unit))
        parts.append(text + (f" ({' · '.join(filter(None, way))})" if any(way) else ""))
    elif latest and latest.get("value") is not None:
        parts.append(t("experiment.latest", value=_measured_text(latest, key, unit), epoch=latest.get("epoch")))
    elif latest and latest.get("nonfinite"):
        parts.append(t("experiment.latest_nonfinite", epoch=latest.get("epoch")))
    else:
        parts.append(t("experiment.latest_none"))
    comparison = comparison or {}
    state, reason = comparison.get("state"), comparison.get("reason")
    if state == "ok":
        baseline = comparison["baseline"]
        relative = comparison.get("relative_percent")
        parts.append(t("experiment.vs_ok", label=baseline.get("label") or t("experiment.baseline"),
                       base=_unit_text(baseline["value"], unit),
                       delta=_signed(comparison["delta"]) + ("%p" if comparison.get("delta_unit") == "pp"
                                                             else f" {comparison['delta_unit']}" if comparison.get("delta_unit") else ""),
                       relative=(t("experiment.relative", value=_signed(round(relative, 1))) if relative is not None else "")))
    elif state == "not-comparable" and (comparison.get("baseline") or {}).get("epochs"):
        epochs = [str(epoch) for epoch in comparison["baseline"]["epochs"]]
        epochs = epochs if len(epochs) <= 8 else [*epochs[:3], "…", *epochs[-3:]]
        parts.append(t("experiment.vs_epochs", label=comparison["baseline"].get("label") or t("experiment.baseline"),
                       epochs=" · ".join(epochs)))
    elif state == "not-comparable":
        parts.append(t("experiment.not_comparable", reason=t(f"experiment.reason.{reason}")))
    elif state == "no-target":
        parts.append(t(f"experiment.reason.{reason}"))
    elif state == "no-data" and reason == "control-no-observation":
        parts.append(t("experiment.reason.control-no-observation"))
    return parts


# ---------------------------------------------------------------------------
# the results table, and the words a card and a notice share with it
# ---------------------------------------------------------------------------

TABLE_COMMAND = "hearting run experiment_catalog leaderboard"
REGISTER_COMMAND = "hearting run experiment_catalog register"
TABLE_POINTS = 4         # time points one results table shows as columns
TABLE_TEXT_CELLS = 80    # what changed, why, a run's job title: the first sentence, cut at this width
TABLE_NAMES = 3          # names the "no value yet" line spells out, and recent jobs the last lines name
TABLE_JOBS_COUNTED = 300  # unlinked runs up to which their jobs are counted (each record is opened)
OTHER_NAMES_MAX = 3      # other names (aliases, former names) a words line gives one condition
NOTICE_WORDS_BYTES = 240  # a notice's words line: one notice part stays within its 600 characters


def table_command(group: Optional[str] = None) -> str:
    """The command that prints the results table, for one group when its name is given."""
    return TABLE_COMMAND + (" --group " + shlex.quote(group) if group else "")


def register_command(run_id: Optional[str] = None, lang: Optional[str] = None) -> str:
    t = _translator(lang)
    return (f"{REGISTER_COMMAND} --group-name <{t('experiment.placeholder.group')}> "
            f"--condition-name <{t('experiment.placeholder.condition')}> --run {run_id or '<run>'}")


def _other_names(cond: Mapping[str, Any]) -> List[str]:
    """A condition's former names, then its aliases: the names someone may still use for it."""
    out: List[str] = []
    for name in list(cond.get("former_names") or []) + list(cond.get("aliases") or []):
        if name and name != cond.get("display_name") and name not in out:
            out.append(str(name))
    return out[:OTHER_NAMES_MAX]


def metric_text(metric: Optional[Mapping[str, Any]], *, short: bool = False) -> str:
    """Fleet LAB's metric row: `wer (%) ↓ · validation · Letters Dev`; `short` leaves the split and scoring
    out (`wer (%) ↓`); "" without a declared key."""
    if not isinstance(metric, Mapping) or not metric.get("key"):
        return ""
    arrow = {"max": " ↑", "min": " ↓"}.get(metric.get("direction"), "")
    text = str(metric["key"]) + (f" ({metric['unit']})" if metric.get("unit") else "") + arrow
    return text + ("" if short else "".join(" · " + str(metric[k]) for k in ("split", "scoring") if metric.get(k)))


def _fixed_base(target: Mapping[str, Any], unit: Optional[str], t: Callable[..., str]) -> str:
    """`기준: small 20.25%` for a fixed target; "" for any other."""
    if target.get("kind") != "fixed" or _num(target.get("value")) is None:
        return ""
    value = _unit_text(target["value"], unit) if unit else _fmt(target["value"])
    label = str(target.get("label") or "").strip()
    return f"{t('fleet.lab.base')}: " + (f"{label} " if label and label != t("fleet.lab.base") else "") + value


def metric_head(group: Mapping[str, Any], names: Mapping[str, Any], t: Callable[..., str], *, short: bool = False) -> str:
    """A card's and a notice's metric line: Fleet LAB's METRIC and BASE rows in one line, in their words.

    `지표: wer (%) ↓ · validation · Letters Dev · 기준: small 20.25%`; `names` gives a control condition its
    name.  A metric or a baseline the catalog does not declare is said in Fleet's own words."""
    metric = group.get("metric") if isinstance(group.get("metric"), Mapping) else {}
    text = metric_text(metric, short=short)
    parts = [f"{t('fleet.lab.metric')}: {text}" if text else t("fleet.lab.metric_missing")]
    target = group.get("target") if isinstance(group.get("target"), Mapping) else {}
    unit = metric.get("unit")
    if _fixed_base(target, unit, t):
        parts.append(_fixed_base(target, unit, t))
    elif target.get("kind") == "condition":
        parts.append(f"{t('fleet.lab.base')}: " + t("fleet.lab.base_condition",
                                                      name=names.get(target.get("condition")) or t("experiment.unnamed")))
    else:
        parts.append(t("fleet.lab.base_missing"))
    return " · ".join(parts)


def _mentions(folded: str, term: str) -> bool:
    """Whether a (case-folded) text says `term` as a word: `wide` in `E-wide 0.3`, not in `widen`."""
    word = _fold(term).strip()
    if not word:
        return False
    left = r"(?<![0-9a-z])" if word[0].isascii() and word[0].isalnum() else ""
    right = r"(?![0-9a-z])" if word[-1].isascii() and word[-1].isalnum() else ""
    return re.search(left + re.escape(word) + right, folded) is not None


def words_line(texts: Sequence[str], terms: Sequence[Mapping[str, Any]], names: Sequence[Tuple[str, Sequence[str]]],
               metrics: Sequence[Mapping[str, Any]], t: Callable[..., str], budget: Optional[int] = None,
               signs: bool = True, size: Optional[Callable[[str], int]] = None) -> str:
    """`낱말: ↓ 낮을수록 좋음 · %p 퍼센트포인트 · keep012 → E-wide · wide: …`, or "" when there is nothing to say.

    Only what the shown text carries: the direction of each shown metric, `%p` when a value says it, the
    other names of each shown condition beside its name (a former name leads to the current one; nothing
    is refused), and a catalog term the text says as a word.  `signs=False` leaves the arrow and `%p`
    words out (an agent-facing line whose metric line already shows the arrow).  With `budget` (UTF-8
    bytes, or what `size` measures) whole items are kept in that order while they fit, and the rest are
    counted, never cut."""
    size = size or (lambda text: len(text.encode("utf-8")))
    folded = _fold("\n".join(texts))
    items: List[str] = []
    for metric in metrics if signs else ():
        direction = (metric or {}).get("direction")
        arrow = {"max": "↑", "min": "↓"}.get(direction)
        word = f"{arrow} " + t(f"experiment.direction.{direction}") if arrow else ""
        if word and word not in items:
            items.append(word)
    if signs and "%p" in folded:
        items.append(t("experiment.words.pp"))
    for name, others in names:
        if others:
            items.append(t("experiment.words.other_names", names=", ".join(others), name=name))
    for row in terms:
        if isinstance(row, Mapping) and row.get("meaning") and _mentions(folded, str(row.get("term") or "")):
            items.append(f"{row['term']}: {row['meaning']}")
    if not items:
        return ""
    line = t("experiment.words", items=" · ".join(items))
    if budget is None or size(line) <= budget:
        return line
    for keep in range(len(items) - 1, 0, -1):
        line = t("experiment.words", items=" · ".join(items[:keep]) + t("experiment.card.more", n=len(items) - keep))
        if size(line) <= budget:
            return line
    return ""


def notice_line(info: Mapping[str, Any], lang: Optional[str] = None) -> str:
    """The first line of an experiment notice: `name — goal; latest, versus the target`."""
    t = _translator(lang)
    return t("experiment.notice.line", name=info["name"], goal=info.get("goal") or t("experiment.notice.goal_missing"),
             values="; ".join(_value_parts(info.get("latest"), info.get("comparison"), info.get("metric_unit"), t,
                                           info.get("metric"))))


def notice_metric(info: Optional[Mapping[str, Any]], lang: Optional[str] = None, room: Optional[int] = None) -> str:
    """The metric line for a linked run's notice (`metric_head`), in at most `room`
    characters: the whole line, else without the split and scoring; "" without a name or room."""
    if not info or not info.get("name") or "metric" not in info:
        return ""
    target = info.get("target") if isinstance(info.get("target"), Mapping) else {}
    for short in (False, True):
        line = metric_head({"metric": info.get("metric"), "target": target},
                           {target.get("condition"): info.get("base_name")}, _translator(lang), short=short)
        if room is None or len(line) <= room:
            return line
    return ""


def notice_words(info: Optional[Mapping[str, Any]], room: int, lang: Optional[str] = None) -> str:
    """The catalog's words for a linked run's notice, in at most `room` characters (whole items)."""
    if not info or not info.get("name"):
        return ""
    t = _translator(lang)
    texts = [notice_line(info, lang), notice_metric(info, lang, None)]
    return words_line(texts, info.get("terms") or [], [(info["name"], info.get("other_names") or [])],
                      [info.get("metric") or {}], t, budget=room, signs=False, size=len)


def notice_tail(info: Optional[Mapping[str, Any]], lang: Optional[str] = None) -> str:
    """The last line of a linked run's notice: the command that prints its group's results table."""
    if not info or not info.get("name"):
        return ""
    return _translator(lang)("experiment.notice.table", command=table_command(info.get("group_name")))


UNREGISTERED_NOTICE = "experiment.notice.unregistered"


def unregistered_line(lang: Optional[str] = None) -> str:
    return _translator(lang)(UNREGISTERED_NOTICE)


def register_line(run_id: Optional[str] = None, lang: Optional[str] = None) -> str:
    """The run has no catalog name: the one command that gives it one (advice, never a requirement)."""
    return _translator(lang)("experiment.notice.register", command=register_command(run_id, lang))


def _condition_line(row: Mapping[str, Any], group: Mapping[str, Any], t: Callable[..., str]) -> str:
    name = row.get("display_name") or t("experiment.unnamed")
    metric = group.get("metric") or {}
    unit = metric.get("unit") or None
    parts: List[str] = []
    # The row's own run state in words (RV-PR1596-R2): running, or ended without a recorded outcome.
    if row.get("run_status") == "running":
        parts.append(t("experiment.run_state.running"))
    elif (row.get("unknown") or {}).get("run_status") == "row-ended":
        parts.append(t("experiment.run_state.row-ended"))
    elif row.get("run_status") == "stopped":
        parts.append(t("experiment.run_state.stopped"))
    progress = row.get("progress") or {}
    if row.get("run_status") in ("finished", "exited") and (row.get("current_run") or {}).get("exit_code") != 0 \
            and progress.get("reached") is not None and progress["reached"] < (progress.get("total") or 0):
        parts.append(t("experiment.run_state.short"))      # a record of before its end was written in it
    if progress and progress.get("reached") is not None:
        parts.append(t("experiment.progress", reached=progress["reached"],
                       total=progress.get("total") if progress.get("total") is not None else "?",
                       unit=progress.get("unit") or ""))
    parts.extend(_value_parts(row.get("latest"), row.get("comparison"), unit, t, metric))
    if row.get("run_status") == "running":
        if row.get("expected_at"):
            parts.append(t("experiment.expected", time=_clock(row["expected_at"])))
        else:
            parts.append(t("experiment.expected_unknown"))
    if row.get("observed_age_seconds") is not None:
        parts.append(t("experiment.observed", age=_age_text(row["observed_age_seconds"], t)))
    elif row.get("current_run"):
        parts.append(t("experiment.observed_unknown"))
    if row.get("anomalies"):
        parts.append(t("experiment.anomalies", items=", ".join(t(f"experiment.anomaly.{a}") for a in row["anomalies"])))
    return f"- {name} — " + " · ".join(parts)


def render_status(doc: Mapping[str, Any], lang: Optional[str] = None) -> str:
    t = _translator(lang)
    catalog = doc["catalog"]
    lines: List[str] = []
    if catalog["status"] == "ok":
        lines.append(t("experiment.header", path=catalog["path"], revision=catalog["revision"],
                       updated=catalog.get("updated_at") or "?"))
    elif catalog["status"] == "missing":
        lines.append(t("experiment.header_missing", path=catalog["path"]))
    else:
        lines.append(t("experiment.header_invalid", path=catalog["path"], code=catalog.get("code") or "?"))
    for group in doc["groups"]:
        metric = group.get("metric") or {}
        if group.get("display_name") or group.get("goal"):
            head = f"[{group.get('display_name') or t('experiment.unnamed')}]"
        else:
            head = f"[{t('experiment.no_group')}]"
        if group.get("goal"):
            tail = t("experiment.goal", goal=group["goal"])
            if metric.get("key"):
                tail += " " + t("experiment.metric", key=metric["key"], unit=metric.get("unit") or "?",
                                direction=t(f"experiment.direction.{metric.get('direction') or 'min'}"))
            head += " " + tail
        lines.append(head)
        lines.extend(_condition_line(row, group, t) for row in group["conditions"])
    unlinked = doc["unlinked_runs"]
    if unlinked["run_ids"]:
        shown = unlinked["run_ids"][:3]
        extra = len(unlinked["run_ids"]) + unlinked["truncated"] - len(shown)
        lines.append(t("experiment.unlinked", count=len(unlinked["run_ids"]) + unlinked["truncated"],
                       ids=", ".join(shown) + (t("experiment.and_more", n=extra) if extra > 0 else "")))
    for warning in doc["warnings"]:
        if warning["where"].startswith("resource-runs/"):
            continue  # summarized by the unnamed-runs line above
        lines.append(t("experiment.warning", code=t(f"experiment.warning.{warning['code']}"),
                       where=warning["where"], detail=warning.get("detail") or "-"))
    return "\n".join(lines)


def _md_cell(text: str) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def _first_sentence(text: Any) -> str:
    """The first sentence of a text, without its closing period."""
    first = re.split(r"(?<=[.!?。])\s|\n", str(text or "").strip(), maxsplit=1)[0]
    return " ".join(first.split()).rstrip(".。")


def _short(text: Any) -> str:
    """The first sentence, at most `TABLE_TEXT_CELLS` columns wide (`…` when cut)."""
    tools = str(Path(__file__).resolve().parents[1] / "tools")
    if tools not in sys.path:
        sys.path.insert(0, tools)
    from fleet.explorer.grid import clip_cells
    return clip_cells(_first_sentence(text), TABLE_TEXT_CELLS)


def _table_values(row: Mapping[str, Any], metric: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    """Use scored results and the public run's validation history and latest value: the run's own beside
    results only where they were measured one way, and at the epochs no result of that way holds."""
    results = list(row.get("results") or [])
    points = [p for p in row.get("history") or [] if metric.get("key") in (None, p.get("key"))]
    if not points:
        return results
    declared = dict(metric) if metric.get("key") else {"key": points[-1].get("key")}
    told = {value.get("epoch") for value in results if _method(value) == _method({"metric": declared})}
    if results and not told:
        return results
    return [{"metric": declared, "value": p.get("value"), "epoch": p.get("epoch"),
             "nonfinite": bool(p.get("nonfinite"))} for p in points if p.get("epoch") not in told] + results


def _data(row: Mapping[str, Any]) -> str:
    """What a value was measured on, or "" when that is, word for word, one whole item of its metric's
    scoring (`utterance WER, Sample Set (3 files), 1,000 words`)."""
    data, scoring = row.get("measured_on") or "", (row.get("metric") or {}).get("scoring") or ""
    item = r"(?:^|[,·;])\s*" + re.escape(_fold(data).strip()) + r"\s*(?:[,·;]|$)"
    return "" if re.search(item, _fold(scoring)) else data


def _method(row: Mapping[str, Any]) -> Tuple[Any, ...]:
    """How a value was measured, one table each: metric, split, scoring, data, unit, direction."""
    metric = row.get("metric") or {}
    return (*_result_slot({**row, "measured_on": _data(row)})[:4], _fold(metric.get("unit") or "").strip(),
            metric.get("direction") or "")


def _way_rank(metric: Mapping[str, Any], measured: Any, conditions: int) -> Tuple[int, int, int]:
    """Which way of measuring comes first in a group: its own metric's, then the one most conditions have,
    then the one measured as the group declares."""
    measured = measured if isinstance(measured, Mapping) else {}
    return (int(measured.get("key") != metric.get("key")), -conditions,
            int(bool(metric.get("key")) and _declaration_mismatch(metric, measured) is not None))


def _column(row: Mapping[str, Any]) -> Tuple[int, float, str]:
    """A value's time point in column order: epochs, then checkpoints without one, then neither
    (values with neither share one column; the later measurement stands)."""
    epoch, checkpoint = _time_point(row)
    if epoch is not None:
        return (0, epoch, checkpoint)
    return (1, 0.0, checkpoint) if checkpoint else (2, 0.0, "")


def _put_cell(cells: Dict[str, Dict[Tuple[int, float, str], Mapping[str, Any]]], cid: str,
              row: Mapping[str, Any]) -> None:
    points = cells.setdefault(cid, {})
    old = points.get(_column(row))
    if old is None or str(row.get("measured_at") or "") >= str(old.get("measured_at") or ""):
        points[_column(row)] = row


def _columns(cells: Mapping[str, Mapping[Tuple[int, float, str], Any]],
             control: Optional[str] = None) -> List[Tuple[int, float, str]]:
    """The latest time point, then those where another condition can be read beside the control, then
    those the most conditions share; spread tied epochs across the run."""
    beside = set(cells.get(control) or ())
    counts: Dict[Tuple[int, float, str], int] = {}
    for points in cells.values():
        for column in points:
            counts[column] = counts.get(column, 0) + 1
    numeric = [c for c in counts if c[0] == 0]
    latest = max(numeric or counts, key=lambda c: (c[0], c[1], counts[c], c[2]))
    selected = [latest]
    remaining = set(counts) - {latest}
    while remaining and len(selected) < TABLE_POINTS:
        def rank(c):
            distance = (min(abs(c[1]), *(abs(c[1] - chosen[1]) for chosen in selected if chosen[0] == 0))
                        if c[0] == 0 and any(chosen[0] == 0 for chosen in selected) else 0)
            return (c in beside and counts[c] > 1, counts[c], distance, c)
        chosen = max(remaining, key=rank)
        selected.append(chosen)
        remaining.remove(chosen)
    return sorted(selected)


def _row_rank(points: Mapping[Tuple[int, float, str], Mapping[str, Any]], columns: Sequence[Any],
              direction: str) -> Tuple[int, int, float]:
    """A value further along the shown time points comes first, then the better value there."""
    for index in range(len(columns) - 1, -1, -1):
        value = _num((points.get(columns[index]) or {}).get("value"))
        if value is not None:
            return (0, -index, value if direction == "min" else -value if direction == "max" else 0.0)
    return (1, 0, 0.0)


def _point_name(column: Tuple[int, float, str], row: Mapping[str, Any], epoch_word: bool) -> str:
    """`epoch 10`, `20`, `30 <checkpoint>`, `<checkpoint>`; "" for a value with no time point."""
    words = []
    if column[0] == 0:
        number = int(column[1]) if column[1] == int(column[1]) else column[1]
        words.append(f"epoch {number}" if epoch_word else str(number))
    if row.get("checkpoint"):
        words.append(str(row["checkpoint"]).strip())
    return " ".join(words)


def _value_cell(row: Optional[Mapping[str, Any]], t: Callable[..., str]) -> str:
    if row is None:
        return "–"
    value = _num(row.get("value"))
    if value is not None:
        return _fmt(value)
    return t("fleet.lab.invalid") if row.get("nonfinite") else t("experiment.table.unmeasured")


def _method_line(sample: Mapping[str, Any], with_split: bool, group: Mapping[str, Any],
                 t: Callable[..., str]) -> str:
    """`WER (%), lower is better · <data> · <scoring>`, the split only when it alone tells two tables
    apart, and the group's fixed target on the tables it was declared for."""
    metric = sample.get("metric") or {}
    head = str(metric.get("key")) + (f" ({metric['unit']})" if metric.get("unit") else "")
    if metric.get("direction") in DIRECTIONS:
        head += ", " + t(f"experiment.direction.{metric['direction']}")
    parts = [head]
    if with_split and metric.get("split"):
        parts.append(str(metric["split"]))
    parts += [str(text) for text in (_data(sample), metric.get("scoring")) if text]
    declared = group.get("metric") or {}
    target = group.get("target") or {}
    if (metric.get("key") == declared.get("key")
            and _fold(metric.get("unit") or "").strip() == _fold(declared.get("unit") or "").strip()
            and all(not target.get(name) or normal(target[name]) == normal(metric.get(name) or "")
                    for name, normal in (("split", _split_name), ("scoring", _fold)))):
        base = _fixed_base(target, declared.get("unit"), t)
        parts += [base] if base else []
    return " · ".join(parts)


def _group_sections(group: Mapping[str, Any], statuses: Mapping[str, Tuple[Mapping[str, Any], Mapping[str, Any]]],
                    running: set, terms: Sequence[Mapping[str, Any]], t: Callable[..., str]) -> List[str]:
    """One group as text: a section per way of measuring, the first under the group's goal and with
    what changed and why."""
    metric = group.get("metric") or {}
    target = group.get("target") or {}
    control = target.get("condition") if target.get("kind") == "condition" else None
    ids = [row["id"] for row in group["conditions"]]
    methods: Dict[Tuple[Any, ...], Tuple[Mapping[str, Any], Dict[str, Any]]] = {}
    for cid in ids:
        for value in _table_values(statuses[cid][0], metric):
            _put_cell(methods.setdefault(_method(value), (value, {}))[1], cid, value)
    if control in statuses and control not in ids:    # another group's control: only where measured alike
        for value in _table_values(statuses[control][0], statuses[control][1].get("metric") or {}):
            if _method(value) in methods:
                _put_cell(methods[_method(value)][1], control, value)
    # The group's own metric first, then the way the most conditions were measured.
    ordered = sorted(methods, key=lambda m: _way_rank(metric, methods[m][0].get("metric"), sum(cid in methods[m][1] for cid in ids)))

    def name_of(cid: str, bold: bool = False) -> str:
        name = statuses[cid][0].get("display_name") or t("experiment.unnamed")
        return (f"**{name}**" if bold else name) + (" " + t("fleet.lab.state.running") if cid in running else "")

    title = _first_sentence(group.get("goal")) or group.get("display_name") or t("experiment.no_group")
    valued = {cid for _sample, cells in methods.values() for cid in cells}
    missing = sorted((cid for cid in ids if cid not in valued), key=lambda cid: cid not in running)
    no_value = ""
    if missing:
        more = len(missing) - TABLE_NAMES
        no_value = (f"- **{t('experiment.table.no_value')}** · " + ", ".join(name_of(c) for c in missing[:TABLE_NAMES])
                    + (t("experiment.table.and_more", n=more) if more > 0 else ""))
    sections: List[str] = []
    first_order: List[str] = []
    for index, method in enumerate(ordered):
        sample, cells = methods[method]
        columns = _columns(cells, control)
        catalog_order = [cid for cid in ([control] if control in cells and control not in ids else []) + ids if cid in cells]
        shown = sorted((cid for cid in catalog_order if any(c in cells[cid] for c in columns)), key=lambda cid: (
            cid != control, first_order.index(cid) if cid in first_order else len(first_order),
            _row_rank(cells[cid], columns, method[5])))
        first_order = first_order or shown
        samples = {c: next(cells[cid][c] for cid in cells if c in cells[cid]) for c in columns}
        headers = [_point_name(c, samples[c], not i) or str(method[0]) for i, c in enumerate(columns)]
        texts = [] if index else [t("experiment.table.changed"), t("experiment.table.why")]
        lines = [] if index else [f"### {title}"]
        split_only = any(other != method and (other[0], *other[2:]) == (method[0], *method[2:]) for other in ordered)
        lines += [_method_line(sample, split_only, group, t),
                  "| " + " | ".join(_md_cell(h) for h in [t("fleet.lab.col.name"), *texts, *headers]) + " |",
                  "|" + "|".join(["---"] * (1 + len(texts)) + ["---:"] * len(headers)) + "|"]
        for cid in shown:
            row = statuses[cid][0]
            values = [name_of(cid, bold=True)]
            values += [] if index else [_short(row.get("changes")), _short(row.get("problem"))]
            values += [_value_cell(cells[cid].get(c), t) for c in columns]
            lines.append("| " + " | ".join(_md_cell(v) for v in values) + " |")
        elsewhere = []
        for cid in catalog_order:    # the columns are few: a newest value none of them holds is said, never left out
            held = [c for c, v in cells[cid].items() if _num(v.get("value")) is not None or v.get("nonfinite")] or cells[cid]
            column = max([c for c in held if c[0] == 0] or held, key=lambda c: (c[:2], c in columns, c))
            if column in columns:
                continue
            value, point = _value_cell(cells[cid][column], t), _point_name(column, cells[cid][column], True)
            elsewhere.append(f"{name_of(cid)}: " + (t("experiment.table.at", point=point, value=value) if point else value))
        if elsewhere:
            lines.append(f"- **{t('experiment.table.other_points')}** · " + " · ".join(elsewhere))
        if not index and no_value:
            lines.append(no_value)
        words = words_line(lines, terms, [], [], t, signs=False)
        if words:
            lines.append("- " + words)
        sections.append("\n".join(lines))
    if not sections:
        sections.append("\n".join([f"### {title}", no_value]))
    return sections


def _cycle_titles(root: Path, campaign: str, folders: Mapping[str, str]) -> Mapping[str, Any]:
    """The cycles a campaign's `meta.json` describes.  The folder comes from the published campaign index,
    not from `read_campaign_meta`, whose lookup walks every campaign (a second on a large root)."""
    try:
        doc = json.loads((root / "campaigns" / folders.get(campaign, campaign) / "meta.json").read_text(encoding="utf-8"))
        return doc["cycles"] if doc.get("campaign_id") == campaign else {}
    except (OSError, ValueError, UnicodeError, KeyError, TypeError, AttributeError):
        return {}


def _job_title(root: Path, run_id: str, record: Mapping[str, Any], folders: Mapping[str, str]) -> str:
    """What the job that made a run was about: its title in the campaign's `meta.json`, else the first
    sentence of its request's intent, else the run id."""
    campaign, cycle = record.get("campaign_id"), record.get("cycle_id")
    if isinstance(campaign, str) and isinstance(cycle, str):
        row = _cycle_titles(root, campaign, folders).get(cycle)
        title = row.get("title") if isinstance(row, Mapping) else None
        if isinstance(title, str) and title:
            return _short(title)
    route = str(record.get("route_id") or "")
    if re.fullmatch(r"rt-[0-9a-f]+", route):
        try:
            import work_intent
            doc = json.loads((root / ".runtime" / "routes" / f"{route}.json").read_text(encoding="utf-8"))
            intent = work_intent.draft(doc["work_request"]["text"]).get("intent") or ""
            intent = re.sub(r"^#{1,6}\s+", "", work_intent.redact_secrets(intent))
            if intent:
                return _short(intent)
        except Exception:  # noqa: BLE001 -- without a request the run id stands
            pass
    return run_id


def _public_record(root: Path, run_id: str) -> Mapping[str, Any]:
    try:
        return rp.read_public_run_record(root, run_id) or {}
    except Exception:  # noqa: BLE001 -- one broken record never hides the others
        return {}


def _scored_point(record: Mapping[str, Any], keys: set) -> Mapping[str, Any]:
    """The latest value a run's record holds of one of the metrics `keys`, or {}."""
    summary = record.get("metric_summary")
    latest = summary.get("latest_metrics") if isinstance(summary, dict) else None
    points = [latest[key] for key in sorted(keys & set(latest))] if isinstance(latest, dict) else []
    return next((p for p in points if isinstance(p, dict) and _num(p.get("value")) is not None), {})


def _unlinked_lines(doc: Mapping[str, Any], t: Callable[..., str]) -> str:
    """The runs no condition claims (by a link or a scored value): those with a value of a metric some
    group compares, then how many there are and the latest jobs."""
    if not doc.get("artifact_root"):
        return ""
    root = Path(doc["artifact_root"])
    linked = set()
    for group in doc.get("groups") or ():
        for row in group.get("conditions") or ():
            linked.add((row.get("current_run") or {}).get("run_id"))
            linked.update((row.get("other_runs") or {}).get("run_ids") or ())
            linked.update(value.get("run_id") for value in row.get("results") or ())
    runs = [run_id for run_id in _list_runs(root) if run_id not in linked]
    if not runs:
        return ""
    counted = len(runs) <= TABLE_JOBS_COUNTED
    jobs: Dict[str, Tuple[str, Mapping[str, Any]]] = {}
    keys = {(group.get("metric") or {}).get("key") for group in doc.get("groups") or ()} - {None}
    # Another run that read the same metric file, no further, has nothing the table lacks.
    told: Dict[str, float] = {}
    for point in (_scored_point(_public_record(root, run_id), keys) for run_id in linked if run_id):
        told[str(point.get("path"))] = max(told.get(str(point.get("path")), -1), _num(point.get("epoch")) or 0)
    scored: Dict[str, str] = {}
    for read, run_id in enumerate(runs):
        if read >= TABLE_JOBS_COUNTED and len(jobs) >= TABLE_NAMES:
            break
        record = _public_record(root, run_id)
        jobs.setdefault(str(record.get("cycle_id") or record.get("route_id") or run_id), (run_id, record))
        point = _scored_point(record, keys)
        source = str(point.get("path") or run_id)
        if point and (_num(point.get("epoch")) or 0) > told.get(source, -1):
            scored.setdefault(source, f"- {run_id}: {_fmt(float(point['value']))}@{point.get('epoch')}")
    folders = artifact_locator.indexed_campaign_folders(root)
    latest = [_job_title(root, run_id, record, folders) for run_id, record in list(jobs.values())[:TABLE_NAMES]]
    few = t(f"experiment.table.few.{len(latest)}")
    head = (t("experiment.table.unlinked", count=len(runs), jobs=len(jobs), few=few) if counted
            else t("experiment.table.unlinked_uncounted", count=len(runs), few=few))
    lead = [t("experiment.table.unlinked_scored"), *list(scored.values())[:TABLE_NAMES], ""] if scored else []
    return "\n".join(lead + [head] + [f"- {title}" for title in latest])


def render_leaderboard(doc: Mapping[str, Any], group: Optional[str] = None, lang: Optional[str] = None) -> str:
    """Per group, what each condition changed, why, and what it scored, from a `status()` document.

    A table holds values measured one way (`_method`), its columns time points; the control leads,
    then the conditions measured furthest along.  A newest value at a point no column holds, and conditions with
    none yet, are named under it, and the runs no condition claims are summed up by job.  Markdown that
    pastes whole: only list lines follow a table without a blank line.  The same catalog and run
    records give the same text on every call."""
    t = _translator(lang)
    catalog = doc.get("catalog") or {}
    if catalog.get("status") == "invalid":
        return t("experiment.leaderboard.unreadable", code=catalog.get("code") or "?")
    groups = list(doc.get("groups") or ())
    wanted = _fold(group) if group else None
    chosen = [g for g in groups if g.get("conditions")
              and (not group or wanted in (_fold(g.get("id") or ""), _fold(g.get("display_name") or "")))]
    if not chosen:
        if catalog.get("status") == "missing":
            return t("experiment.leaderboard.missing", command=register_command(None, lang))
        return t("experiment.leaderboard.empty")
    statuses = {row["id"]: (row, g) for g in groups for row in g.get("conditions") or ()}
    running = {cid for cid, (row, _g) in statuses.items()    # an observation gone stale confirms nothing
               if row.get("run_status") == "running" and "observation-stale" not in (row.get("anomalies") or ())}
    out = [section for g in chosen for section in _group_sections(g, statuses, running, doc.get("terms") or [], t)]
    tail = _unlinked_lines(doc, t)
    return "\n\n".join(out + ([tail] if tail else []))


REPORT_TABLES_CHARS = 6000


def report_tables(text: str, limit: int = REPORT_TABLES_CHARS, lang: Optional[str] = None) -> str:
    """The results tables a report carries as `leaderboard` printed them, whole tables, at most `limit`
    characters.

    A group is found by the header row of its first table (in either language); each of its tables runs
    from the metric line through the list lines below it, under the group's heading.  They are joined
    without a blank line (the summary is one block), a repeat is kept once, and a table that does not
    fit is counted with the rest of its group, never cut; "" when the report has none."""
    if "|" not in (text or ""):
        return ""
    try:
        words = [_translator(code) for code in ("en", "ko")]
        firsts = tuple(f"| {t('fleet.lab.col.name')} | {t('experiment.table.changed')} | {t('experiment.table.why')} |"
                       for t in words)
        names = tuple(f"| {t('fleet.lab.col.name')} |" for t in words)
        lines = [line.strip() for line in text.splitlines()]

        def line(at: int) -> str:
            return lines[at] if 0 <= at < len(lines) else ""

        def prose(at: int) -> bool:
            return bool(line(at)) and not line(at).startswith(("|", "#", "-"))

        def table_end(at: int) -> int:
            while line(at).startswith("|"):
                at += 1
            while line(at).startswith("- "):
                at += 1
            return at

        groups: List[List[str]] = []
        index = 0
        while index < len(lines):
            if not (line(index).startswith(firsts) and line(index + 1).startswith("|---")):
                index += 1
                continue
            start = index - 1 if prose(index - 1) else index
            head = [line(start - 1)] if line(start - 1).startswith("### ") else []
            end = table_end(index)
            sections = ["\n".join(head + lines[start:end])]
            while True:     # the group's other ways of measuring: a metric line and name-and-values columns
                at = end
                while at < len(lines) and not lines[at]:
                    at += 1
                if not (prose(at) and line(at + 1).startswith(names)
                        and re.fullmatch(r"\|---(\|---:)+\|", line(at + 2))):
                    break
                end = table_end(at + 1)
                sections.append("\n".join(head + lines[at:end]))
            groups.append(sections)
            index = end
        kept: List[str] = []
        used = left = 0
        for sections in groups:
            for number, section in enumerate(sections):
                if section in kept:
                    continue
                if used + len(section) + 1 > limit:
                    left += len(sections) - number
                    break
                kept.append(section)
                used += len(section) + 1
        if left:
            kept.append("- " + _translator(lang)("experiment.tables_more", n=left))
        return "\n".join(kept)
    except Exception:  # noqa: BLE001 -- a summary is the same without it
        return ""


def render_show(read: CatalogRead, lang: Optional[str] = None) -> str:
    t = _translator(lang)
    if read.status != "ok":
        return t("experiment.header_missing" if read.status == "missing" else "experiment.header_invalid",
                 **({"path": CATALOG_REL} if read.status == "missing" else {"path": CATALOG_REL, "code": read.code or "?"}))
    doc = read.doc
    lines = [t("experiment.header", path=CATALOG_REL, revision=doc["revision"], updated=doc["updated_at"])]
    names = {c["id"]: c.get("display_name") or c["id"] for c in doc["conditions"]}
    for row in doc["terms"]:
        lines.append(t("experiment.show_term", term=row["term"], meaning=row.get("meaning") or "-"))
    for group in [*doc["groups"], None]:
        conds = [c for c in doc["conditions"] if c.get("group") == (group["id"] if group else None)]
        if group is None and not conds:
            continue
        lines.append(f"[{(group or {}).get('display_name') or t('experiment.no_group')}] "
                     + t("experiment.goal", goal=(group or {}).get("goal") or "-"))
        for cond in conds:
            extra = []
            if cond.get("aliases"):
                extra.append(t("experiment.show_aliases", items=", ".join(cond["aliases"])))
            if cond.get("compared_to"):
                extra.append(t("experiment.show_compared", name=names.get(cond["compared_to"], cond["compared_to"])))
            if cond.get("changes"):
                extra.append(cond["changes"])
            runs = [ref["run_id"] + (f":{ref['row_id']}" if ref.get("row_id") else "")
                    for ref in (cond.get("refs") or {}).get("runs", [])]
            if runs:
                extra.append(t("experiment.show_runs", items=", ".join(runs)))
            lines.append(f"- {cond.get('display_name') or t('experiment.unnamed')} ({cond['id']})"
                         + (" — " + " · ".join(extra) if extra else ""))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _print(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="experiment_catalog.py", description=__doc__.split("\n")[0])
    where = argparse.ArgumentParser(add_help=False)
    where.add_argument("--artifact-root", help="the artifact root itself")
    where.add_argument("--path", help="a project path; the root is resolved from it")
    where.add_argument("--json", action="store_true", help="machine-readable output")
    where.add_argument("--lang", choices=("en", "ko"), help=argparse.SUPPRESS)
    write = argparse.ArgumentParser(add_help=False)
    write.add_argument("--dry-run", action="store_true", help="show what would change; write nothing")
    write.add_argument("--reason", default="요청에 따른 실험 정본 수정")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("show", parents=[where], help="the catalog as written")
    st = sub.add_parser("status", parents=[where], help="catalog + public run records, read together")
    st.add_argument("--expect", action="append", default=[], metavar="NAME")
    lb = sub.add_parser("leaderboard", parents=[where],
                        help="per group: what each condition changed, why, and what it scored; never blocks")
    lb.add_argument("--group", help="one group, by id or name")
    lb.add_argument("--format", choices=("md",), default="md")
    sc = sub.add_parser("scan", parents=[where], help="internal names in a text that lack their catalog name; never blocks")
    sc.add_argument("--file", help="the text to read; `-` or nothing reads stdin")
    li = sub.add_parser("lint", parents=[where], help="warnings with their place; never blocks")
    li.add_argument("--expect", action="append", default=[], metavar="NAME")
    reg = sub.add_parser("register", parents=[where, write], help="add or update groups, conditions, and terms")
    reg.add_argument("--file", help="a JSON spec: {terms, groups, conditions}")
    reg.add_argument("--group-name")
    reg.add_argument("--goal")
    reg.add_argument("--condition-name", help="says by itself what was changed; a private number goes after it in parentheses")
    reg.add_argument("--group", help="group id or name for --condition-name")
    reg.add_argument("--changes", help="what differs from the condition it is compared with; scores go in `result`")
    reg.add_argument("--why", help="why this condition was tried (`problem`)")
    reg.add_argument("--alias", action="append", default=[])
    reg.add_argument("--compared-to")
    reg.add_argument("--run", action="append", default=[], metavar="RUN[:ROW]")
    res = sub.add_parser("result", parents=[where, write], help="record a scored value on one condition")
    res.add_argument("token", nargs="?", help="condition name, alias, or run id")
    res.add_argument("--file", help="several rows: a JSON list or one JSON object per line, each with `condition`")
    res.add_argument("--group", help="group id or name, when two conditions share the name")
    res.add_argument("--value", help="the number, or `null` when it could not be measured (say why in --note)")
    res.add_argument("--measured-on", help="evaluation data and input conditions")
    res.add_argument("--epoch")
    res.add_argument("--checkpoint")
    res.add_argument("--measured-at", help="YYYY-MM-DD; today when absent")
    res.add_argument("--metric", help="metric key; the group's metric when absent")
    res.add_argument("--unit")
    res.add_argument("--direction", choices=DIRECTIONS)
    res.add_argument("--split")
    res.add_argument("--scoring")
    res.add_argument("--run", metavar="RUN", help="the run id the value came from")
    res.add_argument("--evidence", help="a path under the artifact root")
    res.add_argument("--note")
    ren = sub.add_parser("rename", parents=[where, write], help="rename one condition; the old name stays resolvable")
    ren.add_argument("token")
    ren.add_argument("--name", required=True)
    mer = sub.add_parser("merge", parents=[where, write], help="fold one condition into another")
    mer.add_argument("token")
    mer.add_argument("--into", required=True)
    lnk = sub.add_parser("link", parents=[where, write], help="attach a run (and row) to one condition")
    lnk.add_argument("token")
    lnk.add_argument("--run", required=True, metavar="RUN[:ROW]")
    term = sub.add_parser("add-term", parents=[where, write], help="add or update a vocabulary term")
    term.add_argument("--term", required=True)
    term.add_argument("--meaning", required=True)
    term.add_argument("--note", default="")
    return parser


def _root_from(args: argparse.Namespace) -> Path:
    if args.artifact_root:
        return Path(args.artifact_root).resolve()
    return resolve_root(args.path).resolve()


def _split_run(value: str) -> Tuple[str, Optional[str]]:
    run_id, _, row = value.partition(":")
    return run_id, row or None


def _spec_from(args: argparse.Namespace) -> Dict[str, Any]:
    if args.file:
        try:
            return json.loads(Path(args.file).read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeError) as exc:
            raise CatalogError("spec-unreadable", type(exc).__name__) from exc
    spec: Dict[str, Any] = {}
    if args.group_name:
        group = {"display_name": args.group_name}
        if args.goal is not None:
            group["goal"] = args.goal
        spec["groups"] = [group]
    if args.condition_name:
        cond: Dict[str, Any] = {"display_name": args.condition_name}
        if args.group:
            cond["group"] = args.group
        elif args.group_name:
            cond["group"] = args.group_name
        if args.changes is not None:
            cond["changes"] = args.changes
        if args.why is not None:
            cond["problem"] = args.why
        if args.alias:
            cond["aliases"] = args.alias
        if args.compared_to:
            cond["compared_to"] = args.compared_to
        if args.run:
            cond["refs"] = {"runs": [{"run_id": r, "row_id": row} for r, row in map(_split_run, args.run)]}
        spec["conditions"] = [cond]
    if not spec:
        raise CatalogError("nothing-to-register")
    return spec


def _cli_number(text: str) -> Any:
    if text == "null":
        return None
    for kind in (int, float):
        try:
            return kind(text)
        except ValueError:
            continue
    raise CatalogError("result-value-invalid", text[:40])


def _result_specs(args: argparse.Namespace) -> List[Any]:
    if args.file:
        try:
            text = Path(args.file).read_text(encoding="utf-8")
            try:
                data = json.loads(text)
            except ValueError:
                data = [json.loads(line) for line in text.splitlines() if line.strip()]
        except (OSError, ValueError, UnicodeError) as exc:
            raise CatalogError("spec-unreadable", type(exc).__name__) from exc
        return data if isinstance(data, list) else [data]
    spec: Dict[str, Any] = {"condition": args.token}
    for name in ("group", "measured_on", "checkpoint", "measured_at", "evidence", "note"):
        if getattr(args, name) is not None:
            spec[name] = getattr(args, name)
    for name in ("value", "epoch"):
        if getattr(args, name) is not None:
            spec[name] = _cli_number(getattr(args, name))
    if args.run is not None:
        spec["run_id"] = args.run
    metric = {key: value for key, value in (("key", args.metric), ("unit", args.unit), ("direction", args.direction),
                                            ("split", args.split), ("scoring", args.scoring)) if value is not None}
    if metric:
        spec["metric"] = metric
    return [spec]


def _read_command(args: argparse.Namespace) -> int:
    try:
        root = _root_from(args)
        if args.command == "show":
            read = load(root)
            if args.json:
                _print({"catalog": {"status": read.status, "path": CATALOG_REL, "revision": read.revision,
                                    "code": read.code}, "doc": read.doc, "warnings": lint_read(read)})
            else:
                print(render_show(read, args.lang))
            return 0
        report = status(root, expect=getattr(args, "expect", []))
    except Exception as exc:  # noqa: BLE001 -- a read never fails the caller
        code = exc.code if isinstance(exc, CatalogError) else "read-failed"
        report = {"schema": STATUS_CONTRACT, "generated_at": _rfc3339(), "artifact_root": None,
                  "catalog": {"status": "invalid", "path": CATALOG_REL, "revision": None, "code": code,
                              "updated_at": None},
                  "terms": [], "groups": [], "waiting": [], "unlinked_runs": {"run_ids": [], "truncated": 0},
                  "warnings": [_warn("catalog-invalid", CATALOG_REL, code)]}
    if args.command == "leaderboard":
        print(render_leaderboard(report, args.group, args.lang))
    elif args.command == "lint":
        _print({"catalog": report["catalog"], "warnings": report["warnings"]}) if args.json else \
            print(render_status({**report, "groups": [], "unlinked_runs": {"run_ids": [], "truncated": 0}}, args.lang))
    elif args.json:
        _print(report)
    else:
        print(render_status(report, args.lang))
    return 0


def _scan_command(args: argparse.Namespace) -> int:
    """`scan`: JSON of the internal names in a text; exit 0 whatever happens (advice, never a gate)."""
    report: Dict[str, Any] = {"catalog": {"status": "unknown"}, "warnings": []}
    try:
        text = sys.stdin.read() if args.file in (None, "-") else Path(args.file).read_text(encoding="utf-8")
        root = _root_from(args)
        read = load(root)
        report["catalog"] = {"status": read.status, "path": CATALOG_REL, "code": read.code}
        if read.status == "missing":    # no catalog to read names from: say how to start one (advice)
            report["advice"] = _translator(args.lang)("experiment.leaderboard.missing",
                                                      command=register_command(None, args.lang))
        if read.status == "ok":
            unlinked: List[str] = []
            try:
                unlinked = list(status(root)["unlinked_runs"]["run_ids"])
            except Exception:  # noqa: BLE001 -- without the run list only registered names are checked
                pass
            report["warnings"] = scan_text(text, read.doc, unlinked=unlinked)
    except Exception as exc:  # noqa: BLE001
        report["catalog"] = {"status": "unreadable", "code": type(exc).__name__}
    _print(report)
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)
    if args.command == "scan":
        return _scan_command(args)
    if args.command in ("show", "status", "lint", "leaderboard"):
        return _read_command(args)
    try:
        root = _root_from(args)
        now = time.time()
        if args.command == "register":
            spec = _spec_from(args)
            mutate: Callable[[Ctx], Any] = lambda ctx: op_register(ctx, spec)  # noqa: E731
        elif args.command == "result":
            rows, today = _result_specs(args), time.strftime("%Y-%m-%d", time.localtime(now))
            for row in rows:  # a path under this root is kept as one that also holds on another host
                if isinstance(row, dict) and isinstance(row.get("evidence"), str) and os.path.isabs(row["evidence"]):
                    with contextlib.suppress(ValueError, OSError):
                        row["evidence"] = Path(row["evidence"]).resolve().relative_to(root).as_posix()
            mutate = lambda ctx: op_result(ctx, rows, today)  # noqa: E731
        elif args.command == "rename":
            mutate = lambda ctx: op_rename(ctx, args.token, args.name)  # noqa: E731
        elif args.command == "merge":
            mutate = lambda ctx: op_merge(ctx, args.token, args.into, now)  # noqa: E731
        elif args.command == "link":
            run_id, row_id = _split_run(args.run)
            mutate = lambda ctx: op_link(ctx, args.token, run_id, row_id)  # noqa: E731
        else:
            mutate = lambda ctx: op_add_term(ctx, args.term, args.meaning, args.note)  # noqa: E731
        _print(run_write(root, mutate, dry_run=args.dry_run, reason=args.reason, now=now))
        return 0
    except CatalogError as exc:
        _print({"error": exc.code, "detail": exc.detail})
        return 2


if __name__ == "__main__":
    sys.exit(main())
