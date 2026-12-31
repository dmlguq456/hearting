#!/usr/bin/env python3
"""Read side of the finished artifact-layout migration, plus shared route lookups.

  resolve-legacy  map a legacy root-relative path to its live target through the
                  maps `compat.json` lists (latest map wins), or list the
                  canonical prd candidates (`--prd-candidates`).

The commands that moved the old layout (last run 2026-09-07) are gone. The maps,
journals and `compat.json` they left in an artifact root are only read here.
"""
from __future__ import annotations

import argparse
import functools
import hashlib
import importlib.util
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import artifact_producer as P  # noqa: E402
import dispatch_contract as DISPATCH  # noqa: E402
from owner_route_binding import (  # noqa: E402
    OwnerRouteBinding,
    OwnerRouteBindingError,
    resolve_owner_route_lifecycle,
)

OK, BLOCKED = 0, 65


class CutoverError(Exception):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(code if not detail else f"{code}: {detail}")
        self.code = code
        self.detail = detail


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def _route_module():
    path = Path(__file__).with_name("capability-route.py")
    spec = importlib.util.spec_from_file_location("artifact_cutover_capability_route", path)
    if spec is None or spec.loader is None:
        raise CutoverError("route-module-unavailable", str(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _registry_attempts(paths: Sequence[Path]) -> Dict[str, Dict[str, Any]]:
    latest: Dict[str, Dict[str, Any]] = {}
    for jobs in sorted({Path(p).expanduser().resolve() for p in paths}, key=str):
        if not jobs.is_file():
            continue
        with jobs.open(encoding="utf-8", errors="replace") as handle:
            for ordinal, line in enumerate(handle):
                parts = line.rstrip("\n").split("\t", 5)
                if len(parts) != 6:
                    continue
                timestamp, status, _worktree, _cwd, _label, pipe = parts
                metadata = DISPATCH.parse_registry_metadata(pipe)
                attempt_id = metadata.get("attempt_id") or f"{jobs}:{ordinal}"
                candidate = {
                    "timestamp": timestamp,
                    "status": status,
                    "metadata": metadata,
                    "jobs": str(jobs),
                    "ordinal": ordinal,
                }
                previous = latest.get(attempt_id)
                if previous is None or (timestamp, str(jobs), ordinal) >= (
                    previous["timestamp"], previous["jobs"], previous["ordinal"]
                ):
                    latest[attempt_id] = candidate
    return latest


def _current_owner_route_id(attempt_id: str, metadata: Dict[str, Any], jobs: str) -> Tuple[Optional[str], bool]:
    """Resolve a registered owner's verified current route id, if any.

    Returns ``(route_id_or_None, conflict)``. The launch-sealed
    ``owner_route_id`` remains in the caller's identity set regardless, so an
    open owner's anchor route is never lost; this only adds the verified
    successor -- or, on conflicting/tampered advance evidence, reports the
    conflict so the caller can degrade to ``unverifiable`` instead of ``dead``.
    """
    sealed = (metadata.get("owner_route_file"), metadata.get("owner_route_id"), metadata.get("owner_route_hash"))
    try:
        anchor = OwnerRouteBinding(*sealed) if all(sealed) else None
        current, status = resolve_owner_route_lifecycle(
            jobs, owner_attempt_id=attempt_id, sealed_binding=anchor
        )
    except OwnerRouteBindingError:
        return None, True
    if status == "owner-route-advance-loop":
        return None, True
    if current is None or status == "owner-route-advance-anchor-unresolvable":
        return None, False
    return current.route_id, False


def _read_jsonl(path: Path) -> List[Dict[str, Any]]:
    rows = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def compat_path(root: Path) -> Path:
    return P.producer_dir(root) / "compat.json"


def load_map_state(root: Path) -> Dict[str, Any]:
    """Pure read of the `compat.json` map chain: presence and drift per row.

    Never mutates and never changes `resolve_legacy`'s silent-skip behavior.
    """
    root = Path(root).resolve()
    compat = P._read_json(compat_path(root)) or {}
    maps: List[Dict[str, Any]] = []
    missing: List[str] = []
    drifted: List[str] = []
    for entry in compat.get("maps", []):
        raw_path = entry.get("path")
        path = Path(raw_path)
        present = path.is_file()
        recorded_sha256 = entry.get("sha256")
        sha256 = _sha(path) if present else None
        sha256_matches = (sha256 == recorded_sha256) if present else None
        if not present:
            missing.append(raw_path)
        elif sha256_matches is False:
            drifted.append(raw_path)
        maps.append({
            "path": raw_path, "present": present, "sha256": sha256,
            "recorded_sha256": recorded_sha256, "sha256_matches": sha256_matches,
            "rows": entry.get("rows"), "superseded_by": entry.get("superseded_by"),
            "superseded_at": entry.get("superseded_at"),
        })
    return {"maps": maps, "missing": missing, "drifted": drifted}


def _load_maps(root: Path) -> List[Tuple[str, Dict[str, str]]]:
    state = load_map_state(root)
    out = []
    for entry in state["maps"]:
        if not entry["present"]:
            continue
        table = {}
        for row in _read_jsonl(Path(entry["path"])):
            table[row["source_locator"]] = row["target_locator"]
        out.append((entry["path"], table))
    return out


def resolve_legacy(root: Path, rel: str) -> Dict[str, Any]:
    root = Path(root).resolve()
    rel = rel.strip("/")
    from artifact_spec_storage import resolve_path as resolve_spec
    logical = resolve_spec(root, rel)
    if logical is not None:
        return logical
    direct = root / rel
    # Cleanup may retain a directory solely to hold nested relocation pointers.
    # A real successor payload still wins over a stale sibling pointer.
    pointer_wrapper = (direct.is_dir() and not direct.is_symlink()
                       and _relocated_pointer_target(direct.parent / (direct.name + _RELOCATED_SUFFIX)) is not None
                       and all(not p.is_symlink() and ((p.is_dir() and any(
                                   _relocated_pointer_target(q) is not None
                                   for q in p.rglob("*" + _RELOCATED_SUFFIX))) or
                               (p.name.endswith(_RELOCATED_SUFFIX) and _relocated_pointer_target(p) is not None))
                               for p in direct.rglob("*")))
    if direct.exists() and not os.path.islink(str(direct)) and not pointer_wrapper:
        return {"path": rel, "resolution": "present", "target": rel, "absolute": str(direct)}
    maps = _load_maps(root)
    def mapped(target, resolution, name):
        logical = resolve_spec(root, target)
        if logical is not None:
            return {**logical, 'path': rel, 'map': name, 'logical_target': target,
                'storage_resolution': logical['resolution'],
                'resolution': resolution if logical.get('absolute') else 'unknown'}
        if (root / target).exists():
            return {'path': rel, 'resolution': resolution, 'target': target,
                'absolute': str(root / target), 'map': name}
        return None
    missed: List[str] = [os.path.normpath(str(direct))]
    for name, table in reversed(maps):  # latest map wins
        if rel in table:
            result = mapped(table[rel], 'mapped', name)
            if result is not None: return result
            missed.append(os.path.normpath(str(root / table[rel])))
    # longest mapped ancestor directory
    parts = rel.split("/")
    for depth in range(len(parts) - 1, 0, -1):
        ancestor = "/".join(parts[:depth])
        tail = "/".join(parts[depth:])
        for name, table in reversed(maps):
            if ancestor in table:
                result = mapped(table[ancestor] + '/' + tail, 'mapped-ancestor', name)
                if result is not None: return result
                missed.append(os.path.normpath(str(root / table[ancestor] / tail)))
    for candidate in dict.fromkeys(missed):
        target, evidence = _follow_relocated(Path(candidate), require_exists=True)
        if target is None:
            target, evidence = _follow_relocated(Path(candidate), require_exists=False)
        if target is not None:
            try:
                target_rel = target.relative_to(root).as_posix()
            except ValueError:
                target_rel = str(target)
            result: Dict[str, Any] = {"path": rel, "resolution": "relocated",
                                      "target": target_rel, "absolute": str(target),
                                      "pointer": evidence[-1]}
            if len(evidence) > 1:
                result["chain"] = evidence
            return result
    return {"path": rel, "resolution": "unresolved", "target": None, "absolute": None}


_RELOCATED_SCHEMA = "fleet-payload-pointer.v1"
_RELOCATED_SUFFIX = ".RELOCATED.json"
_RELOCATED_MAX_BYTES = 1 << 20
_RELOCATED_MAX_HOPS = 8


def _relocated_pointer_target(pointer: Path, require_exists: bool = True) -> Optional[Path]:
    """Validate one sibling `<name>.RELOCATED.json` pointer file (read-only).

    Returns the absolute new location, or None when the pointer is absent,
    unreadable, a symlink, schema-mismatched, fieldless, relative, itself a
    symlink, or -- with `require_exists` -- its target is missing. Anything
    invalid is simply not evidence. Vanished intermediate targets are only
    followed in the second pass, so previously resolving queries keep their
    exact answers.
    """
    try:
        if not pointer.is_file() or os.path.islink(str(pointer)):
            return None
        if pointer.stat().st_size > _RELOCATED_MAX_BYTES:
            return None
        record = json.loads(pointer.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict):
        return None
    if record.get("schema") != _RELOCATED_SCHEMA:
        return None
    new_path = record.get("new_path")
    if not isinstance(new_path, str) or not new_path:
        return None
    target = Path(os.path.normpath(new_path))
    if not target.is_absolute():
        return None
    if require_exists:
        try:
            if not target.exists() or os.path.islink(str(target)):
                return None
        except OSError:
            return None
    else:
        try:
            if os.path.islink(str(target)):
                return None
        except OSError:
            return None
    return target


def _deepest_relocated_slot(current: Path, require_exists: bool) -> Optional[Tuple[Path, str, str]]:
    """Deepest ancestor-or-self slot of `current` holding a valid pointer.

    Returns (new base, remaining tail, pointer path). Walks from `current`
    up to the filesystem root; deeper slots win over outer ones,
    deterministically. Read-only.
    """
    node, tail_parts = current, []
    while True:
        if node.name:
            pointer = node.parent / (node.name + _RELOCATED_SUFFIX)
            target = _relocated_pointer_target(pointer, require_exists=require_exists)
            if target is not None:
                return target, "/".join(reversed(tail_parts)), str(pointer)
        if node == node.parent:
            return None
        tail_parts.append(node.name)
        node = node.parent


def _follow_relocated(candidate: Path, require_exists: bool = True) -> Tuple[Optional[Path], List[str]]:
    """Follow sibling RELOCATED pointers from a missed candidate path.

    Returns (landed absolute target, pointer evidence paths oldest-first) or
    (None, []). Only a hop landing on an existing target succeeds; hops are
    bounded with a visited-set cycle guard. Read-only: no file or map is
    written.
    """
    evidence: List[str] = []
    seen = {os.path.normpath(str(candidate))}
    current = candidate
    for _hop in range(_RELOCATED_MAX_HOPS):
        slot = _deepest_relocated_slot(current, require_exists)
        if slot is None:
            return None, []
        target_base, tail, pointer = slot
        current = target_base if not tail else target_base / tail
        evidence.append(pointer)
        norm = os.path.normpath(str(current))
        if norm in seen:
            return None, []
        seen.add(norm)
        try:
            landed = current.exists() and not os.path.islink(str(current))
        except OSError:
            return None, []
        if landed:
            return current, evidence
    return None, []


def latest_shared_revision(root: Path, kind: str) -> Optional[Path]:
    base = Path(root) / "shared" / kind
    if not base.is_dir():
        return None
    best: Optional[Tuple[str, Path]] = None
    for ref in sorted(base.iterdir()):
        record = P._read_json(ref / "reference.json")
        if record and record.get("latest_revision_id"):
            candidate = ref / "revisions" / record["latest_revision_id"]
            stamp = str(record.get("updated_on") or record.get("created_on") or "")
        else:
            revs = sorted(p for p in (ref / "revisions").iterdir() if p.is_dir()) if (ref / "revisions").is_dir() else []
            if not revs:
                continue
            candidate = revs[-1]
            stamp = ""
        if candidate.is_dir() and (best is None or stamp >= best[0]):
            best = (stamp, candidate)
    return best[1] if best else None


def _prd_candidates_in(base: Path) -> List[str]:
    out: List[str] = []
    if not base.is_dir():
        return out
    if (base / "prd.md").is_file():
        out.append(str(base / "prd.md"))
    for d in sorted(base.iterdir()):
        if d.is_dir() and d.name != "_internal" and (d / "prd.md").is_file():
            out.append(str(d / "prd.md"))
    return out


def _is_prd_entry(name: str) -> bool:
    """A root or one-level component `prd.md` of a shared spec inventory."""
    return name == 'prd.md' or (name.count('/') == 1 and name.endswith('/prd.md')
                                and not name.startswith('_internal/'))


def prd_candidates(root: Path) -> List[str]:
    """Canonical prd.md candidates in `artifact_reader.spec_dir` order: the
    latest immutable shared/spec revision first, the legacy `spec/` bucket only
    while no shared revision exists.

    Defect K (cairn, 2026-09-03): this used to be legacy-first while the
    reader was shared-first, so the spec gate grounded agents on a PRD two
    versions behind the one every other consumer resolved, and operators kept
    the legacy file alive to satisfy it. One order, one definition.

    Only the returned files' bytes are read and verified: every start and every
    spec read asks this, and a full revision is hundreds of MB. The complete
    metadata and physical roster are still checked.
    """
    root = Path(root).resolve()
    revision = latest_shared_revision(root, "spec")
    if revision is not None:
        from artifact_spec_storage import revision_address, read_files
        address = revision_address(root, revision)
        if address is not None:
            files, _ = read_files(root, address[0], address[1], paths=_is_prd_entry)
            return [str(files[name].path) for name in sorted(files, key=lambda name: (name.count('/'), name))]
        shared = _prd_candidates_in(revision)
        if shared:
            return shared
    return _prd_candidates_in(root / "spec")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0], allow_abbrev=False)
    sub = parser.add_subparsers(dest="command", required=True,
                                parser_class=functools.partial(argparse.ArgumentParser, allow_abbrev=False))
    p = sub.add_parser("resolve-legacy")
    p.add_argument("--artifact-root", required=True)
    p.add_argument("--path")
    p.add_argument("--prd-candidates", action="store_true")
    args = parser.parse_args(argv)
    root = Path(args.artifact_root)
    try:
        if args.prd_candidates:
            for line in prd_candidates(root):
                print(line)
            return OK
        if not args.path:
            parser.error("--path or --prd-candidates required")
        result = resolve_legacy(root, args.path)
        print(json.dumps(result, sort_keys=True))
        return OK if result["resolution"] != "unresolved" else BLOCKED
    except (CutoverError, P.ProducerError) as exc:
        print(json.dumps({"status": "blocked", "reason": exc.code, "detail": exc.detail}, sort_keys=True))
        return BLOCKED
    except P.artifact_admission.AdmissionRecoveryRequired as exc:
        print(json.dumps({"status": "blocked", "reason": "recovery-required", "detail": str(exc)}, sort_keys=True))
        return BLOCKED


if __name__ == "__main__":
    raise SystemExit(main())
