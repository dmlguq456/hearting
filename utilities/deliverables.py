"""Evidence and read-side helpers for project deliverables.

The journal, sealed cycles and person decisions remain the sources; any list
is a rebuildable reading copy. Project files are never written here.
"""
from __future__ import annotations

import argparse
import contextlib
from contextvars import ContextVar
from datetime import datetime, timezone
import fcntl
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import time
import zlib

import artifact_journal
import artifact_context
import artifact_identity
import artifact_lifecycle
import artifact_locator
import artifact_manifest
import artifact_manifest_copies
import artifact_producer_store
import route_identity


DECISIONS_REL = ".runtime/artifact-producer/v1/deliverable-decisions.jsonl"
DECISIONS_LOCK_REL = ".runtime/artifact-producer/v1/deliverable-decisions.lock"
DECISIONS_PIECE_BYTES = 4 * 1024 * 1024
LIST_DIR = ".runtime/deliverables"
UPDATE_LOCK_REL = LIST_DIR + "/update.lock"
CLOCK_REL = LIST_DIR + "/clock"
REPAIR_DIR = LIST_DIR + "/repair"
FACT_PIECE_BYTES = 4 * 1024 * 1024
RECENT_LIMIT = 500
RESCAN_WINDOW_NS = 60 * 1_000_000_000
LINE_BYTES = 64 * 1024
FAILURE_FAST_TRIES = 20
FAILURE_SLOW_SECONDS = 3600
WORKER_SECONDS = 20
WORKER_SOURCES = 2000
WORKER_GIT_SECONDS = 10
FOREGROUND_SECONDS = 2
_GIT_BUDGET = ContextVar("deliverables_git_budget", default=None)
_READ_SIGNATURES = ContextVar("deliverables_read_signatures", default=None)
FINISH_DEADLINE = 10
CANDIDATES_PER_TURN = 20
HASH_FILE_BYTES = 16 * 1024 * 1024
FOLDER_OBSERVE_FILES = 200
OBSERVE_LIMIT = 64
OBSERVE_SECONDS = 2.0
SLACK_NS = 2 * 1_000_000_000


def hex_sha256(value):
    """Normalize a manifest or plain SHA256 without inventing missing evidence."""
    if not isinstance(value, str):
        return None
    if value.startswith("sha256:"):
        value = value[len("sha256:"):]
    return value if re.fullmatch(r"[0-9a-f]{64}", value) else None


def _has_note(row, value):
    notes = row.get("note") or []
    return value in (notes if isinstance(notes, list) else [notes])


def _lexical_path(raw, base):
    """Join an original path only after checking its unnormalized components."""
    if not isinstance(raw, str) or not raw or "\0" in raw:
        raise ValueError("path-unsafe")
    parts = raw.split("/")
    if raw.startswith("/"):
        parts = parts[1:]
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise ValueError("path-unsafe")
    if not os.path.isabs(raw):
        base = os.fspath(base)
        if not os.path.isabs(base):
            raise ValueError("base-not-absolute")
        path = Path(base) / raw
    else:
        path = Path(raw)
    return path


def declared_path(raw, base, *, missing=False):
    """Validate original components, then check the live path without following links."""
    path = _lexical_path(raw, base)
    artifact_journal.safe_path(Path("/"), path, missing=missing)
    return path


def check_replaces(paths, *, cwd):
    """Validate requested replacement paths without modifying project files."""
    result = []
    for raw in paths:
        if not isinstance(raw, str) or os.path.isabs(raw):
            raise ValueError("replace-path-invalid")
        try:
            path = declared_path(raw, cwd)
            if not stat.S_ISREG(path.lstat().st_mode):
                raise ValueError("replace-path-not-regular")
        except (OSError, artifact_journal.JournalError) as exc:
            raise ValueError("replace-path-invalid") from exc
        if raw not in result:
            result.append(raw)
    if len(result) > CANDIDATES_PER_TURN:
        raise ValueError("replace-paths-too-many")
    return result


def _completion_route(root, document, fallback):
    """Use the manifest's sealing route, which can be a continuation."""
    refs = document.get("routes") or []
    if not refs:
        return fallback
    reference = refs[-1]
    if not isinstance(reference, dict):
        raise ValueError("completion-route-invalid")
    rid = reference.get("route_id")
    if not isinstance(rid, str) or not re.fullmatch(r"rt-[A-Za-z0-9-]+", rid):
        raise ValueError("completion-route-invalid")
    path = Path(root) / ".runtime/routes" / (rid + ".json")
    route = json.loads(_read_regular(path, limit=4 * 1024 * 1024))
    if (route.get("route_id") != rid or route.get("route_hash") != route_identity.route_hash(route)
            or reference.get("route_hash", route["route_hash"]) != route["route_hash"]):
        raise ValueError("completion-route-mismatch")
    return route


def resolve_applies(root, parent_cycle_id, paths, *, cwd):
    """Resolve approved paths to copies and digests from one completed parent."""
    root = Path(root)
    requests = check_replaces(paths, cwd=cwd)
    try:
        record = artifact_producer_store.read_cycle_record(root, parent_cycle_id)
        if not isinstance(record, dict) or record.get("state") != "sealed" or record.get("cycle_state") != "completed":
            return [], requests
        document, note = completion_snapshot(root, record)
        if note or (record.get("completion") or {}).get("truncated"):
            return [], requests
        parent_route_path = Path(record["route_file"])
        artifact_journal.safe_path(root, parent_route_path, missing=False)
        parent = json.loads(_read_regular(parent_route_path, limit=4 * 1024 * 1024))
        if (parent.get("route_id") != record.get("route_id")
                or parent.get("route_hash") != route_identity.route_hash(parent)):
            return [], requests
        parent = _completion_route(root, document, parent)
        parents = [route for route, _ in _cycle_routes(root, record, document)]
        if not parents and not document.get("routes"):
            parents = [parent]
        cycle = artifact_producer_store.cycle_dir(root, record["campaign_id"], record["cycle_id"], record)
        revisions = {row["locator"]["path"]: row for row in document.get("artifact_revisions") or []
                     if isinstance(row, dict) and isinstance(row.get("locator"), dict)
                     and isinstance(row["locator"].get("path"), str)}
        matches, missing = [], []
        for requested in requests:
            candidates = [(route, item) for route in parents for item in record["completion"].get("targets") or []
                          if isinstance(item, dict) and item.get("path") == str(Path(route["cwd"]) / requested)
                          and _target_belongs_to_result(route, item) and item.get("applied") is False]
            if len(candidates) != 1:
                missing.append(requested)
                continue
            _, target = candidates[0]
            copy, digest = None, None
            source = target.get("from")
            if isinstance(source, str) and not source.startswith("/") and all(
                    part not in ("", ".", "..") for part in source.split("/")):
                rel = source if source.startswith("artifacts/") else "artifacts/" + source
                fact = revisions.get(rel)
                if fact and (digest := hex_sha256(fact.get("content_digest"))):
                    copy = (cycle / rel).relative_to(root).as_posix()
            matches.append({"path": requested, "repo_path": None, "copy": copy,
                            "sha256": digest, "cycle_id": parent_cycle_id})
        return matches, missing
    except (OSError, ValueError, KeyError, TypeError, AttributeError, artifact_journal.JournalError,
            artifact_producer_store.ProducerError):
        return [], requests


def _current_digest(path, *, deadline=None, strict=False, folder_filter=None):
    """Bound current file/folder observation; None means it could not be checked."""
    try:
        info = path.lstat()
        if stat.S_ISREG(info.st_mode):
            if info.st_size > HASH_FILE_BYTES:
                return None
            return hashlib.sha256(_read_regular(path, limit=HASH_FILE_BYTES)).hexdigest()
        if not stat.S_ISDIR(info.st_mode):
            if strict:
                raise ValueError("path-not-file-or-folder")
            return None
        entries, total = [], 0
        pending = [(path, "")]
        while pending:
            if deadline is not None and time.monotonic() >= deadline:
                return None
            folder, prefix = pending.pop()
            descriptor = artifact_journal.directory_fd(folder)
            try:
                with os.scandir(descriptor) as listing:
                    children = sorted(list(listing), key=lambda row: row.name)
                for child in children:
                    if deadline is not None and time.monotonic() >= deadline:
                        return None
                    info = child.stat(follow_symlinks=False)
                    mode = info.st_mode
                    relative = prefix + child.name
                    if folder_filter and ((not stat.S_ISDIR(mode) and _cycle_record_path(relative)) or
                            (stat.S_ISDIR(mode) and (child.name in artifact_producer_store.RECORD_SEGMENTS or child.name == "_internal")) or
                            (folder_filter == "design-components" and relative.split("/")[0] == "render") or
                            (folder_filter == "experiment-run" and any(part in ("logs", "report")
                                                                       for part in relative.split("/")))):
                        continue
                    if stat.S_ISDIR(mode):
                        pending.append((folder / child.name, relative + "/"))
                    elif stat.S_ISREG(mode):
                        if len(entries) >= FOLDER_OBSERVE_FILES or info.st_size > HASH_FILE_BYTES - total:
                            return None
                        data = _read_regular(folder / child.name, limit=HASH_FILE_BYTES - total)
                        total += len(data)
                        entries.append((relative, hashlib.sha256(data).hexdigest()))
                    else:
                        if strict:
                            raise ValueError("folder-entry-not-regular")
                        return None
            finally:
                os.close(descriptor)
        return folder_digest(entries)
    except (OSError, ValueError, artifact_journal.JournalError):
        if strict:
            raise
        return None


def _owning_cycle(root, path):
    for ancestor in (path, *path.parents):
        if not ancestor.is_relative_to(root):
            break
        binding = artifact_locator.read_cycle_binding(ancestor)
        if binding:
            record = artifact_producer_store.read_cycle_record(root, binding["cycle_id"])
            resolved = artifact_locator.locate(root, binding["cycle_id"], heal=False)
            if record and resolved and Path(resolved) == ancestor:
                return record, ancestor
            break
    return None, None


def _cycle_folder_filter(rel):
    if rel == "artifacts/designs/03_components":
        return "design-components"
    if rel.startswith("artifacts/experiments/") and "/report" not in rel:
        return "experiment-run"
    return "cycle-output"


def read_chosen(root, paths, *, cwd, parent_cycle_id=None):
    """Seal a choice and compare it to the exact completed cycle, if any."""
    root = Path(root)
    rows = []
    captured_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    for raw in paths:
        path = declared_path(raw, cwd)
        info = path.lstat()
        if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
            raise ValueError("chosen-path-invalid")
        current = _current_digest(path)
        row = {"path": str(path), "sha256": current, "match": "outside-cycle", "at": captured_at,
               "unit": "file" if stat.S_ISREG(info.st_mode) else "folder",
               "artifact_id": artifact_identity.IdAllocator().allocate("artifact")}
        record, cycle = None, None
        if parent_cycle_id:
            record = artifact_producer_store.read_cycle_record(root, parent_cycle_id)
            if record:
                cycle = artifact_producer_store.cycle_dir(root, record["campaign_id"], parent_cycle_id, record)
                if not path.is_relative_to(cycle):
                    record, cycle = None, None
        if cycle is None and path.is_relative_to(root):
            record, cycle = _owning_cycle(root, path)
        if record and cycle:
            rel = path.relative_to(cycle).as_posix()
            folder_filter = _cycle_folder_filter(rel)
            if stat.S_ISDIR(info.st_mode):
                current = _current_digest(path, folder_filter=folder_filter)
                row["sha256"] = current
            row.update(cycle_id=record["cycle_id"], rel=rel, match="unverified")
            document, note = completion_snapshot(root, record)
            if note is None:
                facts = [((fact.get("locator") or {}).get("path"), hex_sha256(fact.get("content_digest")))
                         for fact in document.get("artifact_revisions") or [] if isinstance(fact, dict)]
                if stat.S_ISREG(info.st_mode):
                    finished = next((digest for name, digest in facts if name == rel), None)
                else:
                    folder_rows = [(name[len(rel) + 1:], digest) for name, digest in facts
                                   if isinstance(name, str) and name.startswith(rel + "/") and digest
                                   and not _cycle_record_path(name)
                                   and not (folder_filter == "design-components" and
                                            name.startswith(rel + "/render/"))
                                   and not (folder_filter == "experiment-run" and any(
                                       part in ("logs", "report") for part in name[len(rel) + 1:].split("/")))]
                    finished = folder_digest(folder_rows) if folder_rows else None
                row["completed_sha256"] = finished
                if current is not None and finished is not None:
                    row["match"] = "completed-copy" if current == finished else "changed-after-completion"
        rows.append(row)
    return rows


def folder_digest(rows):
    """Hash sorted (relative path, content SHA256) entries from bound evidence."""
    normalized = []
    for path, value in rows:
        digest = hex_sha256(value)
        if (not isinstance(path, str) or not path or "\0" in path
                or path.startswith("/") or any(p in ("", ".", "..") for p in path.split("/"))
                or digest is None):
            raise ValueError("invalid-folder-entry")
        normalized.append((path, digest))
    if len({path for path, _ in normalized}) != len(normalized):
        raise ValueError("duplicate-folder-entry")
    content = b"".join(path.encode("utf-8") + b"\0" + digest.encode("ascii") + b"\n"
                       for path, digest in sorted(normalized))
    return hashlib.sha256(content).hexdigest()


def research_purpose(route):
    """Use only purpose already sealed into this route; missing stays ambiguous."""
    purpose = route.get("delivers")
    if purpose == "deliverable":
        return "deliverable"
    if purpose == "reference":
        return "reference"
    return "candidate"


def _target_belongs_to_result(route, target):
    """A declaration belongs to the result node that produced its manifest path."""
    rel = target.get("rel")
    if not isinstance(rel, str):
        return False
    if target.get("route_id") and target["route_id"] != route.get("route_id"):
        return False
    capability = route.get("capability")
    if target.get("source") == "snapshot-receipt" and capability in ("autopilot-draft", "autopilot-refine"):
        return True
    nodes = route.get("nodes") or []
    if "_internal" in rel.split("/") or (capability == "autopilot-design" and
            any(part in ("01_refs", "02_tokens", "04_review") for part in rel.split("/"))):
        return False
    owners = [node for node in nodes if node.get("kind") == "capability-owner"]
    owner_path = rel.removeprefix("artifacts/")
    owner_allowed = any(fnmatch.fnmatchcase(owner_path, re.sub(r"<[^/]+>", "*", scope)) for node in owners
                        for scope in node.get("write_scope") or [] if isinstance(scope, str) and "/" in scope)
    if capability == "autopilot-design":
        if rel.startswith("artifacts/designs/05_handoff/"):
            return any(node.get("id") == "handoff" or node.get("kind") == "capability-owner" for node in nodes)
        if rel.startswith("artifacts/designs/03_components/render/"):
            return any(node.get("id") == "render" or node.get("kind") == "capability-owner" for node in nodes)
        return owner_allowed
    if capability == "autopilot-research":
        return "/report/" in rel or rel.startswith("artifacts/report/") or owner_allowed
    return True


def derive_research_delivers(root, route, binding):
    """Seal research purpose once from the approved leg or current handover."""
    if binding is not None:
        leg = binding.get("leg") or {}
        if leg.get("delivers") in ("deliverable", "reference"):
            return leg["delivers"]
        legs = binding.get("legs")
        if isinstance(legs, list) and legs and all(
                isinstance(item, dict) and item.get("capability") == "autopilot-research" for item in legs):
            return "deliverable"
        return None
    if route.get("delivers") in ("deliverable", "reference"):
        return route["delivers"]
    parent = route.get("parent_cycle_id")
    if not parent:
        return None
    try:
        record = artifact_producer_store.read_cycle_record(Path(root), parent)
        if not isinstance(record, dict) or not record.get("route_file"):
            return None
        path = Path(record["route_file"])
        artifact_journal.safe_path(Path(root), path, missing=False)
        prior = json.loads(_read_regular(path, limit=4 * 1024 * 1024))
        if (not isinstance(prior, dict) or prior.get("route_id") != record.get("route_id")
                or prior.get("route_hash") != route_identity.route_hash(prior)):
            return None
        if prior.get("capability") == "autopilot-research":
            value = prior.get("delivers")
            return value if value in ("deliverable", "reference") else None
        return "reference"
    except (OSError, ValueError, KeyError, TypeError, artifact_journal.JournalError):
        return None


def completion_snapshot(root, record):
    """Return (bound manifest, note) from the exact completed snapshot only."""
    completion = record.get("completion")
    if not isinstance(completion, dict):
        return None, "unbound-completion"

    root = Path(root)

    def read_stored(path):
        artifact_journal.safe_path(root, path, missing=False)
        return _read_regular(path, limit=None)

    try:
        path = artifact_lifecycle.manifest_snapshot_path(
            root, record["cycle_id"], completion["revision_id"])
        document = json.loads(artifact_manifest_copies.read_bytes(path, read_stored=read_stored))
    except (OSError, EOFError, zlib.error, ValueError, KeyError, TypeError, artifact_lifecycle.LifecycleError,
            artifact_journal.JournalError):
        return None, "completion-copy-missing"
    cycle = document.get("cycle") if isinstance(document, dict) else None
    if (not isinstance(cycle, dict) or document.get("manifest_revision_id") != completion.get("revision_id")
            or cycle.get("cycle_id") != record.get("cycle_id") or cycle.get("state") != "completed"
            or artifact_manifest.manifest_digest(document) != completion.get("manifest_digest")):
        return None, "refreshed-after-seal"
    return document, None


def apply_check(route):
    """Check approved cycle copies against their sealed digests; write nothing."""
    if route.get("route_hash") != route_identity.route_hash(route):
        return {"ok": False, "reason": "route-changed", "targets": []}
    root = route.get("artifact_root")
    targets = route.get("applies") or []
    if not isinstance(root, str) or not os.path.isabs(root) or not isinstance(targets, list):
        return {"ok": False, "reason": "route-invalid", "targets": []}
    rows = []
    for target in targets:
        if not isinstance(target, dict):
            return {"ok": False, "reason": "route-invalid", "targets": rows}
        copy = target.get("copy")
        expected = hex_sha256(target.get("sha256"))
        current = None
        if isinstance(copy, str) and not os.path.isabs(copy) and expected:
            try:
                path = declared_path(copy, root)
                parent = artifact_journal.directory_fd(path.parent)
                try:
                    fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent)
                    with os.fdopen(fd, "rb") as stream:
                        info = os.fstat(stream.fileno())
                        if stat.S_ISREG(info.st_mode) and info.st_size <= HASH_FILE_BYTES:
                            data = stream.read(HASH_FILE_BYTES + 1)
                            after = os.fstat(stream.fileno())
                            if (len(data) == info.st_size and len(data) <= HASH_FILE_BYTES
                                    and (info.st_mtime_ns, info.st_ctime_ns, info.st_ino)
                                    == (after.st_mtime_ns, after.st_ctime_ns, after.st_ino)):
                                current = hashlib.sha256(data).hexdigest()
                finally:
                    os.close(parent)
            except (OSError, ValueError, artifact_journal.JournalError):
                pass
        rows.append({"path": target.get("path"), "copy": copy, "sha256": expected,
                     "current_sha256": current, "match": current is not None and current == expected})
    return {"ok": all(row["match"] for row in rows), "targets": rows}


def _read_regular(path, *, limit):
    """Read stable regular-file bytes, never following any path component."""
    path = Path(path)
    observed = _READ_SIGNATURES.get()
    if observed is not None:
        signature = _stat_signature(str(path))
        key = str(path)
        if key in observed and observed[key] != signature:
            raise ValueError("dependency-changed-during-read")
        observed[key] = signature
    artifact_journal.safe_path(Path("/"), path, missing=False)
    parent = artifact_journal.directory_fd(path.parent)
    try:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    finally:
        os.close(parent)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or (limit is not None and before.st_size > limit):
            raise ValueError("not-bounded-regular-file")
        data = stream.read(before.st_size + 1)
        after = os.fstat(stream.fileno())
        if (len(data) != before.st_size
                or (before.st_mtime_ns, before.st_ctime_ns, before.st_ino)
                != (after.st_mtime_ns, after.st_ctime_ns, after.st_ino)):
            raise ValueError("file-changed-during-read")
        return data


def _probe_target(raw, cwd, *, deadline):
    """Capture a target's bytes and actual repository membership at completion."""
    from dispatch_contract_base import diagnose_repository_start

    try:
        path = declared_path(raw, cwd, missing=True)
    except (OSError, ValueError, artifact_journal.JournalError):
        return None
    row = {"path": str(path)}
    try:
        row["completed_sha256"] = hashlib.sha256(_read_regular(path, limit=HASH_FILE_BYTES)).hexdigest()
    except (OSError, ValueError, artifact_journal.JournalError):
        pass
    ancestor = path.parent
    while not ancestor.exists() and ancestor != ancestor.parent:
        ancestor = ancestor.parent
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        row["membership"] = "error"
        return row
    env = dict(os.environ)
    env.update(GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="",
               GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    try:
        result = subprocess.run(["git", "-C", str(ancestor), "rev-parse", "--git-common-dir",
                                 "--show-toplevel", "--show-prefix"], stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, timeout=remaining, env=env, check=False)
        if result.returncode == 0:
            common, checkout, prefix = result.stdout.decode("utf-8").splitlines()
            common_path = Path(common)
            if not common_path.is_absolute():
                common_path = ancestor / common_path
            checkout_path = Path(checkout)
            repo_path = prefix + path.relative_to(ancestor).as_posix()
            if (checkout_path.is_absolute() and str(checkout_path / repo_path) == str(path)
                    and all(part not in ("", ".", "..") for part in repo_path.split("/"))):
                row.update(repository=str(common_path.resolve()), checkout_top=checkout, repo_path=repo_path)
            else:
                row["membership"] = "error"
        else:
            diagnosis = diagnose_repository_start(ancestor, deadline=deadline)
            if diagnosis.get("state") == "non-git":
                row["repository"] = None
            else:
                row["membership"] = "error"
    except (OSError, ValueError, UnicodeError, subprocess.SubprocessError):
        row["membership"] = "error"
    return row


def repository_paths(cwd, source_repository, *, artifact_root, preparation_key=None,
                     source_commit=None, parent_cycle_id=None):
    """Bind checkout and primary locations after worktree preparation."""
    common_record = (source_repository or {}).get("git_common_dir") or {}
    expected = common_record.get("path") if isinstance(common_record, dict) else None
    if not expected:
        return None
    env = dict(os.environ)
    env.update(GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="",
               GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    try:
        probe = subprocess.run(["git", "-C", str(cwd), "rev-parse", "--absolute-git-dir", "--git-common-dir",
                                "--show-toplevel", "--show-prefix"], stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, timeout=2, env=env, check=False)
        if probe.returncode:
            return None
        gitdir, common, checkout, prefix = probe.stdout.decode("utf-8").splitlines()
        common_path = Path(common)
        if not common_path.is_absolute():
            common_path = Path(cwd) / common_path
        common_path = str(common_path.resolve())
        if common_path != str(Path(expected).resolve()) or not Path(checkout).is_absolute():
            return None
        if prefix and (not prefix.endswith("/") or any(part in ("", ".", "..") for part in prefix[:-1].split("/"))):
            return None
        primary = None
        if isinstance(preparation_key, str) and re.fullmatch(r"[0-9a-f]{64}", preparation_key):
            location = Path(artifact_root) / ".runtime/worktree-preparation" / (preparation_key + ".json")
            try:
                prepared = json.loads(_read_regular(location, limit=LINE_BYTES))
                if (os.path.realpath(prepared.get("common_dir") or "") == common_path
                        and os.path.realpath(prepared.get("path") or "") == os.path.realpath(checkout)
                        and prepared.get("base_sha") == source_commit and prepared.get("primary_top")):
                    primary = prepared["primary_top"]
            except (OSError, ValueError, TypeError, artifact_journal.JournalError):
                pass
        if not primary and os.path.realpath(gitdir) == common_path:
            primary = checkout
        if not primary and parent_cycle_id:
            try:
                parent = artifact_producer_store.read_cycle_record(Path(artifact_root), parent_cycle_id)
                if isinstance(parent, dict) and parent.get("route_file"):
                    path = Path(parent["route_file"])
                    artifact_journal.safe_path(Path(artifact_root), path, missing=False)
                    earlier = json.loads(_read_regular(path, limit=4 * 1024 * 1024))
                    earlier_common = ((earlier.get("source_repository") or {}).get("git_common_dir") or {}).get("path")
                    if (earlier.get("route_id") == parent.get("route_id")
                            and earlier.get("route_hash") == route_identity.route_hash(earlier)
                            and earlier_common and os.path.realpath(earlier_common) == common_path):
                        primary = (earlier.get("repository_paths") or {}).get("primary_top")
            except (OSError, ValueError, TypeError, KeyError, artifact_journal.JournalError):
                pass
        if not primary and Path(common_path).name == ".git":
            # The ordinary common-dir layout identifies a candidate primary.
            # Verify its local configuration without scanning other worktrees.
            config = subprocess.run(["git", "-C", str(cwd), "config", "--get-regexp", r"^core\.(worktree|bare)$"],
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=2, env=env, check=False)
            settings = dict(line.split(None, 1) for line in config.stdout.decode("utf-8").splitlines() if " " in line)
            marker = Path(common_path)
            if (config.returncode in (0, 1) and "core.worktree" not in settings
                    and settings.get("core.bare", "false").lower() == "false"
                    and stat.S_ISDIR(marker.lstat().st_mode)):
                primary = str(marker.parent)
        return {"prefix": prefix, "checkout_top": checkout, "primary_top": primary}
    except (OSError, ValueError, TypeError, KeyError, UnicodeError, subprocess.SubprocessError,
            artifact_journal.JournalError):
        return None


def target_membership(root, record, document):
    """Capture verified declarations and target membership before publication.

    The caller journals this result and passes it unchanged to recovery. A
    failure yields no guessed target and must never prevent cycle sealing.
    """
    deadline = time.monotonic() + 2.0
    result = {"targets": [], "publication": None, "truncated": False, "targets_complete": True}
    failed_routes = set()
    unknown_failure = False

    def incomplete(owner=None):
        nonlocal unknown_failure
        result["truncated"] = True
        result["targets_complete"] = False
        if isinstance(owner, dict) and owner.get("route_id"):
            failed_routes.add(owner["route_id"])
        else:
            unknown_failure = True

    try:
        route_path = Path(record["route_file"])
        artifact_journal.safe_path(Path(root), route_path, missing=False)
        route = json.loads(_read_regular(route_path, limit=1024 * 1024))
        if (route.get("route_id") != record.get("route_id")
                or route.get("route_hash") != route_identity.route_hash(route)):
            incomplete()
            return result
        route = _completion_route(root, document, route)
        # Earlier routes must have a proved terminal outcome. The sealing route
        # is in flight here, so its completed manifest supplies the binding.
        proven = [item for item, _ in _cycle_routes(root, record, document)]
        routes_by_id = {item.get("route_id"): item for item in proven}
        routes_by_id[route.get("route_id")] = route
        routes = list(routes_by_id.values())
        route_ids = {item.get("route_id") for item in routes}
        if any(not isinstance(ref, dict) or ref.get("route_id") not in route_ids
               for ref in document.get("routes") or []):
            incomplete()
        directory = artifact_producer_store.cycle_dir(Path(root), record["campaign_id"], record["cycle_id"], record)
    except (OSError, ValueError, KeyError, TypeError, artifact_journal.JournalError,
            artifact_producer_store.ProducerError):
        incomplete()
        return result

    # Commit-diff candidates without a declaration still need opaque IDs that
    # survive cache deletion and retries. Allocate a bounded pool once in the
    # existing pre-publication journal, even if Git is temporarily unreadable.
    candidate_routes = [item for item in routes if item.get("capability") in ("autopilot-draft", "autopilot-refine", "autopilot-apply")
            and (item.get("source_repository") or {}).get("git_common_dir")
            and any("target-artifact" in (node.get("write_scope") or []) for node in item.get("nodes") or [])]
    if candidate_routes:
        allocator = artifact_identity.IdAllocator()
        pools = {item["route_id"]: [allocator.allocate("artifact") for _ in range(CANDIDATES_PER_TURN)]
                 for item in candidate_routes[:CANDIDATES_PER_TURN]}
        result["candidate_ids_by_route"] = pools
        result["candidate_route_order"] = list(pools)
        if len(candidate_routes) == 1:
            result["candidate_ids"] = pools[candidate_routes[0]["route_id"]]
        if len(candidate_routes) > CANDIDATES_PER_TURN:
            result["truncated"] = True
    declarations = []
    for fact in document.get("artifact_revisions") or []:
        if time.monotonic() >= deadline:
            incomplete()
            break
        if not isinstance(fact, dict) or not isinstance(fact.get("locator"), dict):
            continue
        rel = fact["locator"].get("path")
        if not isinstance(rel, str) or not rel.startswith("artifacts/") or "_internal" in rel.split("/"):
            continue
        if Path(rel).name not in ("target.json", "bundle-publication.json"):
            continue
        if (Path(rel).name == "target.json" and rel.startswith("artifacts/designs/")
                and any(part in ("01_refs", "02_tokens", "04_review") for part in rel.split("/"))):
            continue
        matching = [item for item in routes if _target_belongs_to_result(item, {"rel": rel})]
        if Path(rel).name == "target.json":
            # A same-named reference is not a result declaration at all.
            if not matching:
                # A result location without an eligible producer is different:
                # it must not silently turn into an ordinary reference.
                if (any(item.get("capability") == "autopilot-design" for item in routes)
                        and rel.startswith(("artifacts/designs/05_handoff/",
                                            "artifacts/designs/03_components/render/"))):
                    incomplete()
                continue
            provenance = fact.get("provenance")
            producer = provenance.get("producer_route_id") if isinstance(provenance, dict) else None
            if producer is not None:
                matching = [item for item in matching if item.get("route_id") == producer]
            if len(matching) != 1:
                incomplete()
                continue
            owner = matching[0]
        try:
            path = declared_path(rel, directory)
            data = _read_regular(path, limit=LINE_BYTES)
            if len(data) != fact.get("byte_size") or "sha256:" + hashlib.sha256(data).hexdigest() != fact.get("content_digest"):
                incomplete(owner if Path(rel).name == "target.json" else None)
                continue
            payload = json.loads(data)
        except (OSError, ValueError, TypeError, artifact_journal.JournalError):
            incomplete(owner if Path(rel).name == "target.json" else None)
            continue
        if Path(rel).name == "bundle-publication.json":
            if isinstance(payload, dict):
                result["publication"] = {key: payload[key] for key in ("bundle_id", "version", "entrypoint") if key in payload}
            else:
                result["truncated"] = True
            continue
        if isinstance(payload, dict):
            payload = payload.get("targets", [payload])
        if isinstance(payload, list):
            declarations.extend(("target.json", rel, row, owner) for row in payload if isinstance(row, dict))
            if any(not isinstance(row, dict) for row in payload):
                incomplete(owner)
        else:
            incomplete(owner)

    # Snapshot receipts are outside the manifest; bind the route and preimage
    # bytes before accepting them as completion evidence.
    receipt_paths = []
    if any(item.get("capability") in ("autopilot-draft", "autopilot-refine") for item in routes):
        version_roots = {directory / "artifacts/_internal/versions"}
        for fact in document.get("artifact_revisions") or []:
            rel = ((fact.get("locator") or {}).get("path") if isinstance(fact, dict) else None)
            parts = rel.split("/") if isinstance(rel, str) else []
            if len(parts) >= 4 and parts[0] == "artifacts" and parts[1] in ("documents", "research"):
                version_roots.add(directory.joinpath(*parts[:3]) / "_internal/versions")
        for versions in sorted(version_roots):
            try:
                artifact_journal.safe_path(Path(root), versions, missing=False)
                with os.scandir(versions) as entries:
                    receipt_paths.extend(Path(entry.path) / ".snapshot-receipt.json" for entry in entries
                                         if re.fullmatch(r"v[0-9]+", entry.name) and entry.is_dir(follow_symlinks=False))
            except FileNotFoundError:
                continue
            except (OSError, ValueError, artifact_journal.JournalError):
                incomplete()
    try:
        for receipt_path in sorted(receipt_paths):
            if time.monotonic() >= deadline:
                incomplete()
                break
            try:
                receipt = json.loads(_read_regular(receipt_path, limit=LINE_BYTES))
                owner = next((item for item in routes if item.get("capability") in ("autopilot-draft", "autopilot-refine")
                              and receipt.get("route_id") == item.get("route_id")
                              and receipt.get("route_hash") == item.get("route_hash")), None)
                if owner is None:
                    continue
                for relative, target in (receipt.get("targets") or {}).items():
                    if not isinstance(target, dict) or not isinstance(relative, str):
                        incomplete()
                        continue
                    try:
                        preimage = declared_path(relative, receipt_path.parent)
                        data = _read_regular(preimage, limit=HASH_FILE_BYTES)
                        verified = hashlib.sha256(data).hexdigest() == hex_sha256(target.get("preimage_sha256"))
                    except (OSError, ValueError, TypeError, artifact_journal.JournalError):
                        verified = False
                    if not verified:
                        result["truncated"] = True
                        declarations.append(("snapshot-receipt", receipt_path.relative_to(directory).as_posix(),
                                             {"path": target.get("path"), "unverified_preimage": True}, owner))
                        continue
                    declarations.append(("snapshot-receipt", receipt_path.relative_to(directory).as_posix(), target, owner))
            except FileNotFoundError:
                incomplete()
                continue
            except (OSError, ValueError, TypeError, AttributeError, artifact_journal.JournalError):
                incomplete()
                continue
    except OSError:
        incomplete()

    for source, rel, declaration, owner in declarations:
        if len(result["targets"]) >= CANDIDATES_PER_TURN or time.monotonic() >= deadline:
            incomplete()
            break
        raw = declaration.get("path")
        cwd = owner["cwd"]
        evidence = _probe_target(raw, cwd, deadline=deadline)
        if evidence is None:
            if not isinstance(raw, str) or not raw or "\0" in raw:
                incomplete()
                continue
            try:
                original = str(_lexical_path(raw, cwd))
            except ValueError:
                original = raw if raw.startswith("/") else f"{cwd}/{raw}"
                evidence = {"path": original, "membership": "error", "note": "path-unsafe"}
            else:
                # The lexical location is evidence of what the document declared.
                # Failed live checks confer no repository membership or version.
                evidence = {"path": original, "membership": "error"}
        row = {"source": source, "rel": rel, "route_id": owner.get("route_id"), **evidence}
        if declaration.get("unverified_preimage"):
            row = {"source": source, "rel": rel, "route_id": owner.get("route_id"),
                   "path": evidence["path"], "membership": "error", "note": "location-unverified"}
        for key in ("from", "applied", "version", "prior", "preimage_sha256"):
            if key in declaration:
                row[key] = declaration[key]
        # A declaration can contain several independent destinations.  Its
        # manifest ID alone cannot identify each one.  Bind opaque fallback
        # identities before publication so recovery reuses the journaled IDs.
        if owner.get("capability") in ("autopilot-draft", "autopilot-refine", "autopilot-apply"):
            row["artifact_id"] = artifact_identity.IdAllocator().allocate("artifact")
        result["targets"].append(row)
        if len(json.dumps(result, ensure_ascii=False).encode()) > LINE_BYTES:
            result["targets"].pop()
            incomplete()
            break
    if not unknown_failure and failed_routes:
        # This seal identified every failure's producer; preserve that narrow
        # evidence for routes with no declaration, including legacy ID pools.
        result["incomplete_target_routes"] = sorted(failed_routes)
        if len(json.dumps(result, ensure_ascii=False).encode()) > LINE_BYTES:
            del result["incomplete_target_routes"]
    return result


def target_repo_path(route, record, path):
    """Use only the checkout membership captured at completion."""
    common = ((route.get("source_repository") or {}).get("git_common_dir") or {}).get("path")
    checkout = (route.get("repository_paths") or {}).get("checkout_top")
    if not common or not checkout:
        return None
    completion = record.get("completion") or {}
    for target in completion.get("targets") or []:
        if (not isinstance(target, dict) or target.get("path") != str(path)
                or (target.get("route_id") and target["route_id"] != route.get("route_id"))):
            continue
        repo = target.get("repository")
        if (repo and os.path.realpath(repo) == os.path.realpath(common)
                and target.get("checkout_top") == checkout):
            return target.get("repo_path")
    return None


def journal_results(root, entry, route, outcome, *, revisions=None):
    """Return only result rows of the finish-bound immutable journal revision."""
    if not isinstance(outcome, dict) or outcome.get("terminal_gate_proven") is not True:
        return []
    route_id = route.get("route_id")
    if not isinstance(route_id, str) or not re.fullmatch(r"rt-[A-Za-z0-9-]+", route_id):
        return []
    if outcome.get("route_hash") != route.get("route_hash"):
        return []
    day = entry.get("_day_path")
    if not isinstance(day, str):
        return []
    bound, unbound = None, False
    finish = Path(root) / ".runtime/inline-finish/v1" / route_id / "finish.json"
    try:
        state = json.loads(_read_regular(finish, limit=4 * 1024 * 1024))
        intent = state.get("intent") or {}
        if (state.get("inline_finish_id") != outcome.get("inline_finish_id")
                or state.get("inline_finish_id") != hashlib.sha256(artifact_journal.canonical(intent)).hexdigest()
                or intent.get("route_hash") != route.get("route_hash")):
            raise ValueError("finish-binding-mismatch")
        for ref in intent.get("entries") or []:
            if not isinstance(ref, dict):
                continue
            parts = artifact_journal.split_reference(ref.get("path"))
            if not parts or parts[0] != Path(day) or parts[1] != entry.get("artifact_id"):
                continue
            artifact_journal.safe_path(Path(root), parts[0], missing=False)
            candidate = (revisions.get(parts[2]) if revisions is not None
                         else artifact_journal.read_reference(ref["path"]))
            if candidate and candidate.get("artifact_id") == parts[1] and candidate.get("digest") == ref.get("digest"):
                bound = candidate
                break
    except FileNotFoundError:
        pass
    except OSError:
        raise
    except (ValueError, TypeError, artifact_journal.JournalError):
        pass
    if bound is None:
        if revisions is None:
            data = artifact_journal.read_day(Path(day), limit=100000, byte_limit=artifact_journal.WRITE_BYTES)
            if data["coverage"] != "complete":
                raise ValueError("journal-unreadable")
            revisions = {row["revision_id"]: row for row in data["rows"]}
        bound = next((row for row in revisions.values() if row.get("artifact_id") == entry.get("artifact_id")
                      and not row.get("previous_revision")), None)
        unbound = not bool((bound or {}).get("origin", {}).get("follow_up"))
    if not bound:
        return []
    facts = []
    for row in bound.get("results") or []:
        if not isinstance(row, dict):
            continue
        if row.get("role") not in ("candidate", "deliverable"):
            if row.get("observed") == "native-write" and _dropped_count(row):
                facts.append({"source_key": f"journal:{bound['artifact_id']}:outside-coverage",
                              "coverage": row.get("coverage"), "finished_at": row.get("finished_at")})
            continue
        identifier = row.get("artifact_id")
        if not artifact_identity.is_well_formed(identifier, "artifact"):
            continue
        fact = {**row, "source_key": f"journal:{bound['artifact_id']}:{identifier}",
                "finished_at": row.get("finished_at") or bound.get("recorded_at"),
                "record_link": artifact_journal.reference(Path(day), bound),
                "title": row.get("title") or bound.get("summary"), "capability": route.get("capability")}
        notes = ["unbound-revision"] if unbound else []
        if entry.get("revision_id") and entry["revision_id"] != bound["revision_id"]:
            notes.append("corrected")
        if notes:
            old = fact.get("note")
            fact["note"] = [*(old if isinstance(old, list) else [old] if old else []), *notes]
        facts.append(fact)
    return facts


def _source_listing(root, listing):
    """List source files without confusing a missing directory with an I/O failure."""
    root = Path(root)
    found = []
    def entries(path):
        try:
            artifact_journal.safe_path(root, path, missing=False)
            with os.scandir(path) as iterator:
                return list(iterator)
        except FileNotFoundError:
            return []
    def add(key, path):
        try:
            artifact_journal.safe_path(root, path, missing=False)
            info = path.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("source-not-regular")
        found.append({"key": key, "path": str(path), "mtime_ns": info.st_mtime_ns, "size": info.st_size})
    cycles = root / ".runtime/artifact-producer/v1/cycles"
    for entry in entries(cycles):
        if re.fullmatch(r"cyc_[0-9a-f]{32}\.json", entry.name):
            add("cycle:" + entry.name[:-5], Path(entry.path))
    campaigns = root / "campaigns"
    for campaign in entries(campaigns):
        if not campaign.is_dir(follow_symlinks=False):
            continue
        for day in entries(Path(campaign.path) / "journals"):
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}\.md", day.name):
                path = Path(day.path)
                add("day:" + path.relative_to(root).as_posix(), path)
    routes = root / ".runtime/routes"
    for rid, values in (listing or {}).items():
        if not isinstance(rid, str) or not re.fullmatch(r"rt-[A-Za-z0-9-]+", rid):
            continue
        add("route:" + rid, routes / (rid + ".json"))
        if isinstance(values, (list, tuple)) and len(values) > 1 and values[1] is not None:
            add("close:" + rid, routes / (rid + ".outcome.json"))
    return sorted(found, key=lambda row: (row["mtime_ns"], row["key"]))


def _source_facts(root, source, *, git):
    """Extract one source, keeping unreadable evidence distinct from absence."""
    root = Path(root)
    key, path = source["key"], Path(source["path"])
    kind, _, suffix = key.partition(":")
    if kind == "cycle":
        record = artifact_producer_store.read_cycle_record(root, suffix)
        if not isinstance(record, dict):
            raise ValueError("cycle-record-unreadable")
        dependencies = []
        facts = cycle_results(root, record, git=git, dependencies=dependencies)
        if (record.get("completion") or {}).get("truncated"):
            facts.append({"source_key": f"cycle:{suffix}:incomplete-targets", "coverage": {"failed": True},
                          "completion_targets_incomplete": True})
        return facts, dependencies
    if kind in ("route", "close"):
        route_path = root / ".runtime/routes" / (suffix + ".json")
        route = json.loads(_read_regular(route_path, limit=4 * 1024 * 1024))
        if route.get("route_hash") != route_identity.route_hash(route):
            raise ValueError("route-hash-mismatch")
        if kind == "route":
            return chosen_results(root, route), []
        outcome = json.loads(_read_regular(path, limit=4 * 1024 * 1024))
        return applied_results(root, route, outcome, git=git), [str(route_path)]
    if kind == "day":
        day = artifact_journal.read_day(path, limit=100000, byte_limit=artifact_journal.WRITE_BYTES)
        if day.get("coverage") != "complete":
            raise ValueError("journal-unreadable")
        latest, revisions = {}, {}
        for row in day["rows"]:
            latest[row["artifact_id"]] = row
            revisions[row["revision_id"]] = row
        facts, dependencies = [], set()
        for row in latest.values():
            rid = row.get("route_id")
            if not isinstance(rid, str) or not re.fullmatch(r"rt-[A-Za-z0-9-]+", rid):
                continue
            route_path = root / ".runtime/routes" / (rid + ".json")
            outcome_path = root / ".runtime/routes" / (rid + ".outcome.json")
            finish_path = root / ".runtime/inline-finish/v1" / rid / "finish.json"
            dependencies.update((str(route_path), str(outcome_path), str(finish_path)))
            try:
                route = json.loads(_read_regular(route_path, limit=4 * 1024 * 1024))
                outcome = json.loads(_read_regular(outcome_path, limit=4 * 1024 * 1024))
            except FileNotFoundError:
                continue
            if route.get("route_hash") != route_identity.route_hash(route):
                raise ValueError("route-hash-mismatch")
            facts.extend(journal_results(root, {**row, "_day_path": str(path)}, route, outcome, revisions=revisions))
        return facts, sorted(dependencies)
    raise ValueError("source-kind-invalid")


def _cycle_routes(root, record, document, *, dependencies=None):
    """Read only routes with a matching, proven close in the completed manifest."""
    references = document.get("routes") or []
    if not references and record.get("route_id"):
        references = [{"route_id": record["route_id"]}]
    result = []
    for reference in references:
        if not isinstance(reference, dict):
            continue
        rid = reference.get("route_id")
        if not isinstance(rid, str) or not re.fullmatch(r"rt-[A-Za-z0-9-]+", rid):
            continue
        route_path = Path(root) / ".runtime/routes" / (rid + ".json")
        outcome_path = route_path.with_name(rid + ".outcome.json")
        if dependencies is not None:
            dependencies.extend((str(route_path), str(outcome_path)))
        try:
            route = json.loads(_read_regular(route_path, limit=4 * 1024 * 1024))
            outcome = json.loads(_read_regular(outcome_path, limit=4 * 1024 * 1024))
            if (route.get("route_id") != rid or route.get("route_hash") != route_identity.route_hash(route)
                    or reference.get("route_hash", route["route_hash"]) != route["route_hash"]
                    or outcome.get("route_hash") != route["route_hash"]):
                raise ValueError("route-evidence-mismatch")
            if outcome.get("terminal_gate_proven") is not True:
                continue
            result.append((route, outcome))
        except FileNotFoundError:
            continue
        except (OSError, ValueError, KeyError, TypeError, artifact_journal.JournalError) as exc:
            raise ValueError("route-evidence-unreadable") from exc
    return result


def _manifest_facts(document):
    rows = []
    for row in document.get("artifact_revisions") or []:
        if not isinstance(row, dict) or not isinstance(row.get("locator"), dict):
            continue
        path = row["locator"].get("path")
        digest = hex_sha256(row.get("content_digest"))
        if (isinstance(path, str) and path.startswith("artifacts/") and digest
                and artifact_identity.is_well_formed(row.get("artifact_id"), "artifact")):
            rows.append((path, digest, row["artifact_id"], row.get("artifact_revision_id")))
    return sorted(rows)


def _cycle_record_path(path):
    parts = path.split("/")
    patterns = ("final_report.*", "completion-summary.md", "owner-report*.md", "pipeline_summary.md",
                "pipeline_state.yaml", "*-receipt.*", "manifest.json", ".cycle.json", "target.json",
                "bundle-publication.json", "handoff.md", "render-notes.md", "summary.md", "STORY.md", "run.json")
    return (any(part in artifact_producer_store.RECORD_SEGMENTS or part == "_internal" for part in parts)
            or any(fnmatch.fnmatchcase(parts[-1], pattern) for pattern in patterns))


def _cycle_fact(record, directory, path, manifest_rows, *, kind, role, unit, primary=None, note=None):
    """Construct a file or folder fact using the completed manifest only."""
    selected = [row for row in manifest_rows if row[0] == path] if unit == "file" else [
        row for row in manifest_rows if row[0].startswith(path.rstrip("/") + "/")]
    if not selected:
        return None
    chosen = next((row for row in selected if primary and row[0] == path.rstrip("/") + "/" + primary), selected[0])
    digest = selected[0][1] if unit == "file" else folder_digest(
        [(row[0][len(path.rstrip("/")) + 1:], row[1]) for row in selected])
    fact = {"path": str(directory / path), "version": {"kind": "sha256", "value": digest,
            "sha256": digest, "source": "manifest"}, "role": role, "unit": unit, "kind": kind,
            "artifact_id": chosen[2], "observed": "cycle", "source_key": f"cycle:{record['cycle_id']}:{kind}:{path}",
            "finished_at": record["completion"].get("at"), "title": Path(path).name,
            "material_link": str(directory), "record_link": str(directory / "manifest.json")}
    if unit == "folder":
        fact["version"]["folder_filter"] = ("design-components" if path == "artifacts/designs/03_components" else
                                            "experiment-run" if kind == "experiment" and "/report" not in path else
                                            "cycle-output")
    if primary:
        fact["primary"] = primary
    if note:
        fact["note"] = note
    return fact


def name_status(cwd, source, head):
    """Read commit-to-commit names without replacement refs or rename heuristics."""
    result = _git_read(cwd, ["diff", "--name-status", "-z", "--no-textconv", "--no-ext-diff",
                             "--no-renames", source, head], timeout=5)
    if result.returncode:
        raise ValueError("git-diff-unavailable")
    parts = result.stdout.split(b"\0")
    return {os.fsdecode(parts[i + 1]): os.fsdecode(parts[i]) for i in range(0, len(parts) - 1, 2) if parts[i]}


# Where a repository's default branch is, the first that exists.
_DEFAULT_BRANCH_REFS = ("refs/remotes/origin/HEAD", "refs/remotes/origin/main", "refs/remotes/origin/master",
                        "refs/heads/main", "refs/heads/master")
_REF_LIST = ["for-each-ref", "--format=%(refname) %(objectname)"]
_LINE_COUNT = ["diff", "--numstat", "-z", "--find-renames", "--no-textconv", "--no-ext-diff"]
# Test files by the usual forms of any project: a test folder, a test name, or a test suffix.
_TEST_PATH = re.compile(
    r"(?:^|/)(?:[Tt]ests?|__(?:tests|mocks|snapshots)__|\w*[Ff]ixtures?|testdata|e2e|androidTest|\w+Tests)/"
    r"|(?:^|/)(?:test_[^/]*|conftest\.py)$|[._]test\.[^/]+$|[._]spec\.(?:[cm]?[jt]sx?|rb|php)$"
    r"|Tests?\.(?:java|kt|kts|swift|cs|scala|groovy|mm?)$")
_GENERATED_PATH = re.compile(
    r"(?:^|/)(?:package-lock\.json|npm-shrinkwrap\.json|pnpm-lock\.yaml|packages\.lock\.json|go\.sum|bun\.lockb"
    r"|gradle\.lockfile)$|\.lock$|\.min\.(?:js|css)$")


def default_branch(common, *, seconds=5):
    """The commit the repository's default branch is at, or None when it has none."""
    listed = _git_read(common, [*_REF_LIST, *_DEFAULT_BRANCH_REFS], timeout=seconds)
    found = dict(line.split(" ", 1) for line in os.fsdecode(listed.stdout).splitlines())
    return next((found[ref] for ref in _DEFAULT_BRANCH_REFS if ref in found), None)


def product_lines(common, head, *, since=None, seconds=5):
    """Lines `head` added plus removed since it left the default branch, in product files only: no test, `.md`
    document, lock file or binary. None when it has no change of its own, or Git cannot say within `seconds`.
    With `since`, an earlier commit of the same branch, only what changed after it (0 when nothing did)."""
    deadline = time.monotonic() + seconds
    try:
        base = since or default_branch(common, seconds=_remaining(deadline))
        if base is None:
            return None
        changed = _git_read(common, [*_LINE_COUNT, f"{base}...{head}"], timeout=_remaining(deadline))
    except (ValueError, OSError, subprocess.SubprocessError):
        return None
    if changed.returncode or not changed.stdout and since is None:
        return None
    count, fields = 0, iter(os.fsdecode(changed.stdout).split("\0"))
    for entry in fields:
        if not entry:
            continue
        added, removed, path = entry.split("\t", 2)
        if not path:                      # a rename: the old and the new path follow
            next(fields, None)
            path = next(fields, "")
        if (added.isdigit() and removed.isdigit() and not path.lower().endswith(".md")
                and not _TEST_PATH.search(path) and not _GENERATED_PATH.search(path)):
            count += int(added) + int(removed)
    return count


def _blob_at(common, commit, path):
    parts = path.split("/")
    ancestors = ["/".join(parts[:index]) for index in range(1, len(parts))]
    result = _git_read(common, ["ls-tree", "-z", "-l", commit, "--", *ancestors, path], timeout=5)
    if result.returncode:
        # Some Git versions fail the entire sized listing when a promised
        # blob is missing. The unsized tree still proves its object identity.
        result = _git_read(common, ["ls-tree", "-z", commit, "--", *ancestors, path], timeout=5)
        if result.returncode:
            raise ValueError("git-tree-unavailable")
    for entry in result.stdout.split(b"\0"):
        if entry.startswith(b"160000 "):
            return {"gitlink": True}
    blob = _tree_entries(result.stdout).get(path)
    if blob is None:
        return None
    hashes = _batch_blob_hashes(common, [blob], time.monotonic() + 5)
    return {"oid": blob[0], "sha256": hashes.get(blob[0])}


def _document_reference(record, route, target, manifest_rows, *, owned_rows=None):
    """Choose the document version and its manifest evidence together."""
    path = target.get("path") or "/"
    final = [row for row in manifest_rows if "/final/" in row[0] and not _cycle_record_path(row[0])
             and Path(row[0]).name == Path(path).name]
    common = ((route.get("source_repository") or {}).get("git_common_dir") or {}).get("path")
    completion = record.get("completion") or {}
    complete = completion.get("targets_complete", not completion.get("truncated"))
    source = target.get("from")
    rel = (source if isinstance(source, str) and source.startswith("artifacts/") else
           "artifacts/" + source if isinstance(source, str) else None)
    version = target.get("version") or {}
    writer = hex_sha256(version.get("sha256")) if isinstance(version, dict) else None
    completed = hex_sha256(target.get("completed_sha256"))
    # A basename alone is usable only when it identifies one target. Explicit
    # sources belong to their declaring target, not another same-named target.
    others = [item for item in completion.get("targets") or []
              if isinstance(item, dict) and item is not target and item != target
              and _target_belongs_to_result(route, item) and item.get("path") != target.get("path")]
    def source_path(item):
        value = item.get("from")
        return (value if isinstance(value, str) and value.startswith("artifacts/") else
                "artifacts/" + value if isinstance(value, str) else None)
    same_name_other = any(Path(str(item.get("path") or "/")).name == Path(path).name for item in others)
    claimed = {source_path(item) for item in others if source_path(item)}
    # Git documents compare the commit with final/ or writer evidence only.
    # Do not attach a final copy to another target with the same basename.
    if (common and len(final) == 1 and final[0][0] not in claimed and
            (not same_name_other or rel == final[0][0])):
        return final[0][1], "manifest", final[0]
    declaration = target.get("rel")
    nodes = [node for node in route.get("nodes") or []
             if node.get("kind") == "capability-owner" or "target-artifact" in (node.get("write_scope") or [])]
    evidence = next((row for row in manifest_rows if row[0] == declaration), None)
    if not common and complete and isinstance(declaration, str) and declaration.startswith("artifacts/"):
        # A unique final copy belongs to the target even when an older `from`
        # points elsewhere. It must still be owned by this route and node.
        final_owned = [row for row in (owned_rows if owned_rows is not None else manifest_rows)
                       if "/final/" in row[0] and not _cycle_record_path(row[0])
                       and Path(row[0]).name == Path(path).name
                       and row[0] not in claimed and (not same_name_other or rel == row[0])
                       and any(artifact_context.scope_matches(declaration.removeprefix("artifacts/"), node.get("write_scope"))
                               and artifact_context.scope_matches(row[0].removeprefix("artifacts/"), node.get("write_scope"))
                               for node in nodes)]
        explicit_final = next((row for row in final_owned if row[0] == rel), None)
        selected_final = explicit_final or (final_owned[0] if len(final_owned) == 1 else None)
        if selected_final:
            digest = selected_final[1]
            prior = hex_sha256(target.get("preimage_sha256")) or hex_sha256((target.get("prior") or {}).get("sha256"))
            if completed and digest != completed:
                if writer == completed:
                    return writer, "writer-record", evidence
                if not (writer == digest and prior == completed):
                    return None, "target-mismatch", evidence
            elif not completed and writer and writer != digest:
                return None, "target-mismatch", evidence
            return digest, "manifest", selected_final
        same_node = [row for row in (owned_rows if owned_rows is not None else manifest_rows)
                     if not _cycle_record_path(row[0]) and row[0] not in claimed
                     and ((rel is not None and row[0] == rel)
                          or (rel is None and not same_name_other and Path(row[0]).name == Path(path).name))
                     and any(artifact_context.scope_matches(declaration.removeprefix("artifacts/"), node.get("write_scope"))
                             and artifact_context.scope_matches(row[0].removeprefix("artifacts/"), node.get("write_scope"))
                             for node in nodes)]
        if len(same_node) == 1:
            copy = same_node[0]
            # An ordinary output is not necessarily the completed copy. Prefer
            # two agreeing project witnesses over a conflicting draft; otherwise
            # keep an unresolved conflict visible instead of guessing a version.
            if writer and completed and writer == completed and copy[1] != writer:
                return writer, "writer-record", evidence
            if ((completed and completed != copy[1]) or
                    (writer and writer != copy[1] and not completed)):
                return None, "target-mismatch", evidence
            return copy[1], "manifest", copy
        # A source claimed by another destination is not evidence for either
        # one.  Do not silently resolve conflicting project witnesses with it.
        if rel in claimed and writer and completed and writer != completed:
            prior = hex_sha256(target.get("preimage_sha256")) or hex_sha256((target.get("prior") or {}).get("sha256"))
            if prior != completed:
                return None, "target-mismatch", evidence
    if not common and not complete and len(final) == 1 and final[0][0] not in claimed and (
            (rel is None and not same_name_other) or rel == final[0][0]):
        return final[0][1], "manifest", final[0]
    copy = next((row for row in manifest_rows if row[0] == rel), None)
    if not complete and copy and copy[0] not in claimed and copy[1] == completed:
        return copy[1], "manifest", copy
    return writer, "writer-record", evidence


def staged_target_change(record, route, outcome, target, *, git=False, manifest_rows=(), owned_rows=None):
    """Judge a stage document from bound membership and Git objects only."""
    path = target.get("path")
    if not isinstance(path, str):
        return None
    common = ((route.get("source_repository") or {}).get("git_common_dir") or {}).get("path")
    reference_hash, source, _ = _document_reference(record, route, target, manifest_rows, owned_rows=owned_rows)
    if target.get("membership") == "error" or (common and target_repo_path(route, record, path) is None):
        return {"path": path, "role": "candidate", "version": (
            {"kind": "sha256", "value": reference_hash, "sha256": reference_hash, "source": source}
            if reference_hash else {"kind": "unknown"}), "note": target.get("note") or "location-unverified"}
    if not common:
        if "repository" not in target or target.get("repository") is not None:
            return {"path": path, "role": "candidate", "version": {"kind": "unknown"}, "note": "location-unverified"}
        if source == "target-mismatch":
            return {"path": path, "role": "candidate", "version": {"kind": "unknown"}, "note": "target-mismatch"}
        digest = reference_hash or hex_sha256(target.get("completed_sha256"))
        prior = hex_sha256(target.get("preimage_sha256")) or hex_sha256((target.get("prior") or {}).get("sha256"))
        if not digest or digest == prior:
            return None
        chosen_source = source if reference_hash else "completion-read"
        return {"path": path, "role": "deliverable", "version": {"kind": "sha256", "value": digest,
                "sha256": digest, "source": chosen_source}, **({"prior": {"sha256": prior}} if prior else {})}
    if not git:
        raise ValueError("needs-git")
    repo_path = target_repo_path(route, record, path)
    source_commit, head = route.get("source_commit"), outcome.get("head_commit")
    if not source_commit or not head:
        return {"path": path, "role": "candidate", "version": {"kind": "unknown"}, "note": "location-unverified"}
    changes = name_status(common, source_commit, head)
    previous, current = _blob_at(common, source_commit, repo_path), _blob_at(common, head, repo_path)
    if (previous and previous.get("gitlink")) or (current and current.get("gitlink")):
        return {"path": path, "role": "candidate", "version": {"kind": "unknown"}, "note": "location-unverified"}
    canonical = (route.get("repository_paths") or {}).get("primary_top")
    result_path = str(Path(canonical) / repo_path) if canonical else path
    result = {"path": result_path, "declared_path": path, "role": "deliverable"}
    if not canonical:
        result["note"] = "location-unverified"
    prior = previous.get("sha256") if previous else None
    if prior:
        result["prior"] = {"sha256": prior}
    if changes.get(repo_path) == "D" or (previous and not current):
        result.update(version={"kind": "unknown"}, note="deleted")
        return result
    if changes.get(repo_path) in ("M", "A", "T") and current:
        digest = current.get("sha256")
        if not digest:
            result.update(version={"kind": "unknown"}, note="object-unavailable")
        elif reference_hash and digest != reference_hash:
            result.update(version={"kind": "unknown"}, note="target-mismatch")
        else:
            result["version"] = {"kind": "blob", "value": current["oid"], "commit": head,
                                 "sha256": digest, "source": "commit-tree"}
        return result
    if reference_hash and previous and not prior:
        # Without the prior bytes an unchanged Git path may or may not be a
        # dirty result. It must not count as a confirmed identity collision.
        raise ValueError("git-read-unavailable")
    if reference_hash and reference_hash != prior:
        result.update(version={"kind": "sha256", "value": reference_hash, "sha256": reference_hash,
                               "source": source}, note="dirty")
        return result
    return None


def _stage_undeclared_candidates(root, record, route, outcome, *, git):
    """Use the seal-bound opaque pool for commit changes with no target record."""
    completion = record.get("completion") or {}
    pools = completion.get("candidate_ids_by_route")
    identifiers = (pools.get(route.get("route_id")) if isinstance(pools, dict)
                   else completion.get("candidate_ids")) or []
    order = completion.get("candidate_route_order")
    if isinstance(pools, dict):
        if not isinstance(order, list) or route.get("route_id") not in order:
            raise ValueError("candidate-route-order-unbound")
        route_index = order.index(route["route_id"])
    locations = route.get("repository_paths") or {}
    checkout = locations.get("checkout_top")
    common = ((route.get("source_repository") or {}).get("git_common_dir") or {}).get("path")
    source, head = route.get("source_commit"), outcome.get("head_commit")
    if not common or not source or not head:
        return []
    if not identifiers:
        raise ValueError("candidate-identity-unbound")
    if not checkout:
        raise ValueError("location-unverified")
    if not git:
        raise ValueError("needs-git")
    deadline = time.monotonic() + FINISH_DEADLINE
    changes = name_status(common, source, head)
    paths = sorted(path for path, status in changes.items() if status in ("M", "A", "T")
                   and not (Path(checkout) / path).is_relative_to(Path(root)))
    selected = paths[:min(CANDIDATES_PER_TURN, len(identifiers))]
    if not selected:
        return []
    head_result = _git_read(common, ["ls-tree", "-z", "-l", head, "--", *selected], timeout=min(5, _remaining(deadline)))
    source_result = _git_read(common, ["ls-tree", "-z", "-l", source, "--", *selected], timeout=min(5, _remaining(deadline)))
    if head_result.returncode or source_result.returncode:
        raise ValueError("git-tree-unavailable")
    current, previous = _tree_entries(head_result.stdout), _tree_entries(source_result.stdout)
    hashes = _batch_blob_hashes(common, [*current.values(), *previous.values()], min(deadline, time.monotonic() + 5))
    primary = locations.get("primary_top")
    rows = []
    for index, path in enumerate(selected):
        identifier = identifiers[index]
        if not artifact_identity.is_well_formed(identifier, "artifact"):
            raise ValueError("candidate-id-invalid")
        blob = current.get(path)
        digest = hashes.get(blob[0]) if blob else None
        row = {"path": str(Path(primary or checkout) / path), "declared_path": str(Path(checkout) / path),
               "role": "candidate", "unit": "file", "kind": "document", "artifact_id": identifier,
               "observed": "cycle", "finished_at": record["completion"].get("at"),
               "source_key": (f"cycle:{record['cycle_id']}:inferred:{route_index:08d}:{route.get('route_id')}:{path}"
                              if isinstance(pools, dict) else f"cycle:{record['cycle_id']}:inferred:{path}"),
               "version": ({"kind": "blob", "value": blob[0], "commit": head, "sha256": digest,
                            "source": "commit-tree"} if blob and digest else {"kind": "unknown"})}
        notes = (["object-unavailable"] if blob and not digest else []) + (["location-unverified"] if not primary else [])
        if notes:
            row["note"] = notes[0] if len(notes) == 1 else notes
        earlier = previous.get(path)
        prior = hashes.get(earlier[0]) if earlier else None
        if prior:
            row["prior"] = {"sha256": prior}
        rows.append(row)
    if rows and len(paths) > len(selected):
        rows[0]["coverage"] = {"dropped": len(paths) - len(selected)}
    return rows


def cycle_results(root, record, *, git=False, dependencies=None):
    """Extract completed design/research/code facts without consulting checkout bytes."""
    if (record.get("state") != "sealed" or record.get("cycle_state") != "completed"
            or record.get("derived_from_cycle_id") or not record.get("completion")):
        return []
    document, note = completion_snapshot(root, record)
    if note:
        raise ValueError(note)
    directory = artifact_producer_store.cycle_dir(Path(root), record["campaign_id"], record["cycle_id"], record)
    manifest_rows = _manifest_facts(document)
    output_rows = [row for row in manifest_rows if not _cycle_record_path(row[0])]
    routes = _cycle_routes(root, record, document, dependencies=dependencies)
    provenance = {row.get("locator", {}).get("path"): (row.get("provenance") or {}).get("producer_route_id")
                  for row in document.get("artifact_revisions") or []
                  if isinstance(row, dict) and isinstance(row.get("locator"), dict)}
    def owned_rows(route):
        return [row for row in manifest_rows if provenance.get(row[0]) == route.get("route_id")
                or (provenance.get(row[0]) is None and len(routes) == 1)]
    facts = []
    completion = record["completion"]
    targets_complete = completion.get("targets_complete", not completion.get("truncated"))
    legacy_candidate_routes = [route for route, _ in routes
                               if route.get("capability") in ("autopilot-draft", "autopilot-refine", "autopilot-apply")
                               and (route.get("source_repository") or {}).get("git_common_dir")
                               and any("target-artifact" in (node.get("write_scope") or [])
                                       for node in route.get("nodes") or [])]
    def route_targets(route):
        targets = [target for target in completion.get("targets") or []
                   if isinstance(target, dict) and _target_belongs_to_result(route, target)]
        if targets_complete:
            return targets
        # With an incomplete declaration set, the only external file version
        # safe to publish is one independently observed at the final seal and
        # bound to the manifest copy or writer's declared digest.  An unknown
        # later declaration may have written the same path.
        safe = []
        for target in targets:
            source = target.get("from")
            rel = (source if isinstance(source, str) and source.startswith("artifacts/") else
                   "artifacts/" + source if isinstance(source, str) else None)
            copy_rows = (manifest_rows if route.get("capability") in ("autopilot-draft", "autopilot-refine", "autopilot-apply")
                         else output_rows)
            copied = next((row for row in copy_rows if row[0] == rel), None)
            folder_rows = [row for row in output_rows if rel and row[0].startswith(rel + "/")] if not copied else []
            writer = target.get("version")
            digest = copied[1] if copied else hex_sha256(writer.get("sha256")) if isinstance(writer, dict) else None
            if route.get("capability") in ("autopilot-draft", "autopilot-refine", "autopilot-apply"):
                if target.get("membership") == "error":
                    # staged_target_change retains this as an unverified candidate.
                    safe.append(target)
                    continue
                digest, _, _ = _document_reference(record, route, target, manifest_rows, owned_rows=owned_rows(route))
            if ((copied or folder_rows) and target.get("applied") is False
                    and route.get("capability") in ("autopilot-design", "autopilot-research")):
                safe.append(target)
            elif digest and digest == hex_sha256(target.get("completed_sha256")):
                safe.append(target)
        return safe

    legacy_pool_users = [route for route in legacy_candidate_routes if not route_targets(route)]
    ambiguous_legacy_pool = (not isinstance(completion.get("candidate_ids_by_route"), dict)
                             and len(legacy_pool_users) > 1)
    if ambiguous_legacy_pool:
        facts.append({"source_key": f"cycle:{record['cycle_id']}:unbound-candidates", "coverage": {"failed": True},
                      "completion_targets_incomplete": True})
    for route, outcome in routes:
        capability = route.get("capability")
        nodes = route.get("nodes") or []
        source_scope = any(scope in ("source-scoped", "source/**")
                           for node in nodes for scope in node.get("write_scope") or [])
        if (capability == "autopilot-code" or source_scope) and manifest_rows:
            commit, source = outcome.get("head_commit"), route.get("source_commit")
            common = ((route.get("source_repository") or {}).get("git_common_dir") or {}).get("path")
            if common and commit and commit != source:
                locations = route.get("repository_paths") or {}
                path = locations.get("primary_top") or locations.get("checkout_top") or route.get("cwd")
                fact = {"path": path, "repository": common, "unit": "repository", "kind": "code",
                        "role": "deliverable", "artifact_id": manifest_rows[0][2], "observed": "cycle",
                        "version": {"kind": "commit", "value": commit, "source": "finish"},
                        "prior": {"commit": source}, "finished_at": record["completion"].get("at"),
                        "source_key": f"cycle:{record['cycle_id']}:code:{route['route_id']}",
                        "record_link": str(directory / "manifest.json"), "material_link": str(directory)}
                if not locations.get("primary_top"):
                    fact["note"] = "location-unverified"
                facts.append(fact)
        if capability == "autopilot-research":
            purpose = research_purpose(route)
            if purpose == "reference":
                continue
            report_dirs = set()
            for path, _, _, _ in output_rows:
                parts = path.split("/")
                for index, part in enumerate(parts):
                    if part == "report":
                        report_dirs.add("/".join(parts[:index + 1]))
            if not report_dirs:
                for path, _, _, _ in output_rows:
                    if path.startswith("artifacts/research/") and Path(path).name in ("report.html", "report.md", "00_briefing.md"):
                        report_dirs.add(path.rsplit("/", 1)[0])
            for report in sorted(report_dirs):
                names = [row[0][len(report) + 1:] for row in output_rows if row[0].startswith(report + "/")]
                primary = next((name for name in ("index.html", "00_briefing.md", "REPORT.md", "report.md") if name in names),
                               next((name for name in sorted(names) if name.endswith(".md")), None))
                fact = _cycle_fact(record, directory, report, output_rows, kind="research",
                                   role="deliverable" if purpose == "deliverable" else "candidate", unit="folder",
                                   primary=primary, note="purpose-ambiguous" if purpose == "candidate" else None)
                if fact:
                    facts.append(fact)
                break
        elif capability == "autopilot-design":
            component = "artifacts/designs/03_components"
            component_rows = [row for row in output_rows if row[0].startswith(component + "/")
                              and not row[0].startswith(component + "/render/")]
            handoff = any(node.get("id") == "handoff" for node in nodes) or (
                not any(node.get("id") == "handoff" for node in nodes)
                and any(node.get("kind") == "capability-owner" for node in nodes)
                and any(row[0].startswith("artifacts/designs/05_handoff/") for row in manifest_rows))
            if component_rows and handoff:
                fact = _cycle_fact(record, directory, component, component_rows, kind="design", role="deliverable", unit="folder")
                if fact:
                    facts.append(fact)
            elif component_rows:
                children = sorted({row[0][len(component) + 1:].split("/", 1)[0] for row in component_rows})
                for child in children:
                    path = component + "/" + child
                    unit = "file" if any(row[0] == path for row in component_rows) else "folder"
                    fact = _cycle_fact(record, directory, path, component_rows, kind="design", role="candidate", unit=unit)
                    if fact:
                        facts.append(fact)
            if handoff:
                for path, _, _, _ in output_rows:
                    if path.startswith("artifacts/designs/05_handoff/exports/"):
                        fact = _cycle_fact(record, directory, path, output_rows, kind="design", role="deliverable", unit="file")
                        if fact:
                            facts.append(fact)
                handoff_record = "artifacts/designs/05_handoff/handoff.md"
                if any(row[0] == handoff_record for row in manifest_rows):
                    for fact in facts:
                        if fact.get("kind") == "design":
                            fact["record_link"] = str(directory / handoff_record)
            render_declared = any(isinstance(target, dict) and
                                  str(target.get("rel") or "").startswith("artifacts/designs/03_components/render/")
                                  for target in route_targets(route))
            if any(node.get("id") == "render" for node in nodes) and not render_declared:
                render_files = [row for row in output_rows if "/render/" in row[0] and
                                not row[0].endswith(("/report_manifest.json", "/metadata.json"))]
                if render_files:
                    path = render_files[0][0]
                    fact = _cycle_fact(record, directory, path, render_files, kind="design", role="candidate",
                                       unit="file", note="location-unverified")
                    notes = next((row[0] for row in manifest_rows if row[0].endswith("/render-notes.md")), None)
                    if notes:
                        fact["record_link"] = str(directory / notes)
                    facts.append(fact)
        elif capability == "autopilot-lab":
            reports = sorted({row[0].rsplit("/", 1)[0] for row in output_rows
                              if row[0].endswith(("/REPORT.md", "/index.html"))
                              and "/report/" in row[0]})
            if reports:
                report = reports[0]
                names = [row[0][len(report) + 1:] for row in output_rows if row[0].startswith(report + "/")]
                primary = "index.html" if "index.html" in names else "REPORT.md"
                fact = _cycle_fact(record, directory, report, output_rows, kind="experiment", role="deliverable",
                                   unit="folder", primary=primary,
                                   note="published-unverified" if record["completion"].get("publication") else None)
                if fact:
                    publication = record["completion"].get("publication")
                    sealed = next((row[1] for row in output_rows if row[0] == report + "/report_manifest.json"), None)
                    if publication:
                        fact["publication"] = {**publication, "manifest_sha256": sealed}
                    facts.append(fact)
            elif any(node.get("id") in ("full-run", "resume-run") for node in nodes):
                # The run's manifest may contain several outputs beside its logs.
                # Group its own published files at their common cycle-relative folder.
                run_rows = [row for row in output_rows if row[0].startswith("artifacts/experiments/") and
                            not any(part in ("logs", "report") for part in row[0].split("/"))]
                if run_rows:
                    path = os.path.commonpath([str(Path(row[0]).parent) for row in run_rows])
                    fact = _cycle_fact(record, directory, path, run_rows, kind="experiment", role="deliverable", unit="folder")
                    if fact:
                        facts.append(fact)
        targets = route_targets(route)
        if capability in ("autopilot-draft", "autopilot-refine", "autopilot-apply"):
            failed_routes = completion.get("incomplete_target_routes")
            route_complete = (targets_complete or
                              (isinstance(failed_routes, list) and route.get("route_id") not in failed_routes))
            declared = any(isinstance(target, dict) and _target_belongs_to_result(route, target)
                           for target in completion.get("targets") or [])
            if route_complete and not declared and route in legacy_candidate_routes and not ambiguous_legacy_pool:
                pools = completion.get("candidate_ids_by_route")
                if isinstance(pools, dict) and route.get("route_id") not in pools:
                    facts.append({"source_key": f"cycle:{record['cycle_id']}:unbound:{route.get('route_id')}",
                                  "coverage": {"failed": True}, "completion_targets_incomplete": True})
                    continue
                inferred = _stage_undeclared_candidates(root, record, route, outcome, git=git)
                for row in inferred:
                    row.update(record_link=str(directory / "manifest.json"), material_link=str(directory))
                facts.extend(inferred)
            document_results = []
            uncertain_evidence = []
            for target in targets:
                if not isinstance(target, dict):
                    continue
                _, _, version_evidence = _document_reference(record, route, target, manifest_rows, owned_rows=owned_rows(route))
                evidence = version_evidence or (manifest_rows[0] if manifest_rows else None)
                try:
                    result = staged_target_change(record, route, outcome, target, git=git, manifest_rows=manifest_rows,
                                                  owned_rows=owned_rows(route))
                except ValueError as exc:
                    if str(exc) not in ("git-diff-unavailable", "git-tree-unavailable", "git-budget", "git-read-unavailable"):
                        raise
                    retry_reason = str(exc)
                except (OSError, subprocess.SubprocessError):
                    retry_reason = "git-read-unavailable"
                else:
                    retry_reason = None
                if retry_reason:
                    # An unreadable target may still own its evidence ID. Keep
                    # that ambiguity until the existing source retry succeeds.
                    uncertain_evidence.append((target, evidence))
                    facts.append({"source_key": f"cycle:{record['cycle_id']}:unbound:{route.get('route_id')}:{target.get('path')}",
                                  "coverage": {"failed": True}, "completion_targets_incomplete": True,
                                  "document_retry_reason": retry_reason,
                                  "document_deferred_source_key": f"cycle:{record['cycle_id']}:document:{target.get('rel')}:{target.get('path')}",
                                  "document_evidence_verified": False})
                    continue
                if result is None:
                    continue
                if not evidence:
                    continue
                document_results.append((target, result, evidence, version_evidence))
            for target, result, evidence, version_evidence in document_results:
                other_results = [(item, row) for item, _, row, _ in document_results
                                 if item.get("path") != target.get("path")] + [
                                     (item, row) for item, row in uncertain_evidence
                                     if item.get("path") != target.get("path")]
                # A copy is not target-specific if *any* other declaration
                # claims it, even one that produced no displayed result.
                other_targets = [item for item in completion.get("targets") or [] if isinstance(item, dict)
                                 and item.get("path") != target.get("path")]
                other_evidence = [row for _, row in other_results]
                identifier = evidence[2]
                confirmed_collision = any(row[2] == identifier for item, _, row, _ in document_results
                                          if item.get("path") != target.get("path"))
                if (not confirmed_collision
                        and any(row and row[2] == identifier for _, row in uncertain_evidence)):
                    # A sole confirmed claimant could acquire a different ID
                    # after the unreadable claimant is resolved. Preserve an
                    # existing ID, but replace its facts with this read's facts.
                    facts.append({"source_key": f"cycle:{record['cycle_id']}:unbound:{route.get('route_id')}:{target.get('path')}",
                                  "coverage": {"failed": True}, "completion_targets_incomplete": True,
                                  "document_deferred_source_key": f"cycle:{record['cycle_id']}:document:{target.get('rel')}:{target.get('path')}",
                                  "document_deferred_result": result,
                                  "document_evidence_verified": "object-unavailable" not in (result.get("note") or ())})
                    continue
                if any(row and row[2] == identifier for row in other_evidence):
                    source = target.get("from")
                    rel = (source if isinstance(source, str) and source.startswith("artifacts/") else
                           "artifacts/" + source if isinstance(source, str) else None)
                    claims = [item.get("from") for item in other_targets]
                    copy = next((row for row in owned_rows(route) if row[0] == rel
                                 and not _cycle_record_path(row[0])), None)
                    if (copy and source not in claims and rel not in claims
                            and rel.removeprefix("artifacts/") not in claims
                            and not any(row and row[2] == copy[2] for row in other_evidence)):
                        identifier = copy[2]
                    else:
                        identifier = target.get("artifact_id")
                    if not artifact_identity.is_well_formed(identifier, "artifact"):
                        facts.append({"source_key": f"cycle:{record['cycle_id']}:unbound:{route.get('route_id')}:{target.get('path')}",
                                      "coverage": {"failed": True}, "completion_targets_incomplete": True})
                        continue
                facts.append({**result, "artifact_id": identifier, "unit": "file", "kind": "document",
                              "document_evidence_verified": True,
                              "artifact_revision_id": version_evidence[3] if version_evidence else None,
                              "observed": "cycle", "source_key": f"cycle:{record['cycle_id']}:document:{target.get('rel')}:{target.get('path')}",
                              "finished_at": record["completion"].get("at"),
                              "record_link": str(directory / "manifest.json"), "material_link": str(directory)})
        elif capability in ("autopilot-design", "autopilot-research") and (
                capability != "autopilot-research" or research_purpose(route) != "reference"):
            for target in targets:
                if not isinstance(target, dict) or not isinstance(target.get("path"), str):
                    continue
                source = target.get("from")
                rel = (source if isinstance(source, str) and source.startswith("artifacts/") else
                       "artifacts/" + source if isinstance(source, str) else None)
                copied = next((row for row in output_rows if row[0] == rel), None)
                folder_rows = [row for row in output_rows if rel and row[0].startswith(rel + "/")] if not copied else []
                copy_digest = (copied[1] if copied else
                               folder_digest((row[0][len(rel) + 1:], row[1]) for row in folder_rows) if folder_rows else None)
                writer = target.get("version") or {}
                digest = copy_digest or (hex_sha256(writer.get("sha256")) if isinstance(writer, dict) else None)
                digest = digest or hex_sha256(target.get("completed_sha256"))
                evidence = copied or (folder_rows[0] if folder_rows else None) or next(
                    (row for row in manifest_rows if row[0] == target.get("rel")), None)
                if not evidence:
                    continue
                unapplied = target.get("applied") is False and (copied or folder_rows)
                result_path = str(directory / rel) if unapplied else target["path"]
                purpose = research_purpose(route) if capability == "autopilot-research" else "deliverable"
                if purpose == "candidate" and copy_digest:
                    result_path = str(directory / rel)
                existing = next((row for row in facts if row.get("path") == str(directory / rel)), None) if copy_digest else None
                if existing is None and capability == "autopilot-research" and copy_digest:
                    existing = next((row for row in facts if row.get("kind") == "research"
                                     and row.get("unit") == "folder" and (directory / rel).is_relative_to(row["path"])), None)
                item = {"path": result_path, "unit": "folder" if folder_rows else "file",
                        "kind": "design" if capability == "autopilot-design" else "research",
                        "role": "candidate" if purpose == "candidate" else "deliverable", "artifact_id": evidence[2],
                        "version": ({"kind": "sha256", "value": digest, "sha256": digest,
                                     "source": "manifest" if copy_digest else "writer-record" if isinstance(writer, dict) and writer.get("sha256") else "completion-read"}
                                    if digest else {"kind": "unknown"}),
                        "observed": "cycle", "finished_at": record["completion"].get("at"),
                        "source_key": f"cycle:{record['cycle_id']}:target:{target.get('rel')}:{target['path']}",
                        "record_link": str(directory / "manifest.json"), "material_link": str(directory)}
                prior = target.get("prior")
                prior_digest = hex_sha256(prior.get("sha256")) if isinstance(prior, dict) else None
                if prior_digest:
                    item["prior"] = {"sha256": prior_digest}
                if folder_rows and digest:
                    item["version"]["folder_filter"] = "cycle-output"
                if unapplied and purpose == "candidate":
                    item["note"] = ["not-applied-tracked", "purpose-ambiguous"]
                    item["declared_path"] = target["path"]
                elif unapplied:
                    item["note"] = "not-applied-tracked"
                elif purpose == "candidate":
                    item["note"] = "purpose-ambiguous"
                    item["declared_path"] = target["path"]
                repo_path = target_repo_path(route, record, target["path"])
                commit = route.get("source_commit")
                if repo_path and commit and target.get("applied") is not False and purpose != "candidate":
                    if not git:
                        raise ValueError("needs-git")
                    common = target["repository"]
                    tracked = _git_read(common, ["ls-tree", "-z", commit, "--", repo_path], timeout=5)
                    if tracked.returncode:
                        item["note"] = "object-unavailable"
                    elif tracked.stdout:
                        item["note"] = "tracked-written"
                if unapplied:
                    relative = Path(target["path"])
                    if relative.is_relative_to(route["cwd"]):
                        item["apply_path"] = relative.relative_to(route["cwd"]).as_posix()
                else:
                    locations = route.get("repository_paths") or {}
                    checkout = locations.get("checkout_top")
                    if (checkout and checkout != locations.get("primary_top")
                            and Path(result_path).is_relative_to(checkout)):
                        note = item.get("note")
                        item["note"] = [*(note if isinstance(note, list) else [note] if note else []), "in-linked-worktree"]
                if existing:
                    existing.update(item)
                else:
                    facts.append(item)
    revision = record["completion"].get("revision_id")
    if artifact_identity.is_well_formed(revision, "manifest_revision"):
        by_artifact = {row[2]: row[3] for row in manifest_rows}
        completion_path = artifact_lifecycle.manifest_snapshot_path(Path(root), record["cycle_id"], revision)
        with contextlib.suppress(OSError):
            completion_path = artifact_manifest_copies.existing_path(completion_path)
        for fact in facts:
            fact["completion_revision_id"] = revision
            fact.setdefault("artifact_revision_id", by_artifact.get(fact.get("artifact_id")))
            fact["completion_link"] = f"__hearting_completion__/{record['cycle_id']}/{revision}"
            fact["completion_file"] = completion_path.relative_to(root).as_posix()
    return facts


def applied_results(root, route, outcome, *, git=False):
    """Link only approved replacements whose commit blob matches the sealed copy."""
    if not isinstance(outcome, dict) or outcome.get("terminal_gate_proven") is not True:
        return []
    if outcome.get("route_hash") != route.get("route_hash") or not route.get("applies"):
        return []
    if not git:
        raise ValueError("needs-git")
    common = ((route.get("source_repository") or {}).get("git_common_dir") or {}).get("path")
    source, head = route.get("source_commit"), outcome.get("head_commit")
    if not common or not source or not head:
        return []
    changes = name_status(common, source, head)
    facts = []
    for item in route.get("applies") or []:
        if not isinstance(item, dict) or changes.get(item.get("repo_path")) not in ("A", "M", "T"):
            continue
        parent = artifact_producer_store.read_cycle_record(Path(root), item.get("cycle_id"))
        if not isinstance(parent, dict) or not isinstance(parent.get("completion"), dict):
            continue
        document, note = completion_snapshot(root, parent)
        if note:
            raise ValueError(note)
        if parent["completion"].get("truncated"):
            continue
        parent_route_path = Path(parent.get("route_file") or "")
        try:
            artifact_journal.safe_path(Path(root), parent_route_path, missing=False)
            parent_route = json.loads(_read_regular(parent_route_path, limit=4 * 1024 * 1024))
            if parent_route.get("route_hash") != route_identity.route_hash(parent_route):
                continue
            parent_route = _completion_route(root, document, parent_route)
            parent_routes = [candidate for candidate, _ in _cycle_routes(root, parent, document)]
            if not parent_routes and not document.get("routes"):
                parent_routes = [parent_route]
        except FileNotFoundError:
            continue
        candidates = [(candidate, target) for candidate in parent_routes
                      for target in parent["completion"].get("targets") or []
                      if isinstance(target, dict) and target.get("path") == str(Path(candidate["cwd"]) / item["path"])
                      and _target_belongs_to_result(candidate, target) and target.get("applied") is False]
        if len(candidates) != 1:
            continue
        parent_route, target = candidates[0]
        source_rel = target.get("from")
        if not isinstance(source_rel, str):
            continue
        source_rel = source_rel if source_rel.startswith("artifacts/") else "artifacts/" + source_rel
        evidence = next((row for row in _manifest_facts(document) if row[0] == source_rel), None)
        if not evidence or evidence[1] != hex_sha256(item.get("sha256")):
            continue
        blob = _blob_at(common, head, item["repo_path"])
        digest = blob.get("sha256") if blob else None
        match = bool(digest and digest == item["sha256"])
        primary = (route.get("repository_paths") or {}).get("primary_top")
        result_path = str(Path(primary) / item["repo_path"]) if primary else str(Path(route["cwd"]) / item["path"])
        fact = {"path": result_path, "unit": "file", "kind": "research" if parent_route.get("capability") == "autopilot-research" else "design", "role": "deliverable",
                "artifact_id": evidence[2], "observed": "applied", "finished_at": outcome.get("closed_at"),
                "source_key": f"applied:{route['route_id']}:{item['path']}",
                "target_source": f"cycle:{parent['cycle_id']}:target:{target.get('rel')}:{target['path']}",
                "version": ({"kind": "blob", "value": blob["oid"], "commit": head,
                             "sha256": digest, "source": "commit-tree"} if blob and digest else {"kind": "unknown"}),
                "continuity": "applied" if match else "unverified"}
        if not match:
            fact["note"] = "applied-bytes-differ" if digest else "object-unavailable"
        elif not primary:
            fact["note"] = "location-unverified"
        facts.append(fact)
    if facts:
        import artifact_producer_routes
        try:
            cycle = artifact_producer_routes.route_cycle_for(Path(root), route)
        except (OSError, artifact_producer_store.ProducerError):
            cycle = None
        for fact in facts:
            fact["capability"] = route.get("capability")
            fact["title"] = outcome.get("summary")
            if cycle:
                directory = artifact_producer_store.cycle_dir(Path(root), cycle["campaign_id"], cycle["cycle_id"], cycle)
                fact["record_link"] = str(directory / "manifest.json")
                fact["material_link"] = str(directory)
    return facts


def chosen_results(root, route):
    """Turn route-sealed choices into facts without rereading selected files."""
    result = []
    for choice in route.get("chosen") or []:
        if not isinstance(choice, dict) or choice.get("match") not in (
                "completed-copy", "changed-after-completion", "unverified", "outside-cycle"):
            continue
        digest = hex_sha256(choice.get("sha256"))
        row = {"path": choice.get("path"), "artifact_id": choice.get("artifact_id"), "role": "deliverable",
               "unit": choice.get("unit"), "kind": "design", "observed": "chosen", "match": choice["match"],
               "version": ({"kind": "sha256", "value": digest, "sha256": digest, "source": "chosen"}
                           if digest else {"kind": "unknown"}),
               "finished_at": choice.get("at"), "source_key": f"chosen:{route.get('route_id')}:{choice.get('path')}"}
        if choice.get("cycle_id") and choice.get("rel"):
            row["target_source"] = f"cycle:{choice['cycle_id']}:design:{choice['rel']}"
            if row["unit"] == "folder" and digest:
                row["version"]["folder_filter"] = _cycle_folder_filter(choice["rel"])
            if row["unit"] is None:
                row["version"] = {"kind": "unknown"}  # the target fact still supplies its sealed unit and version
        elif row["unit"] is None:
            continue
        result.append(row)
    return result


def observe(entry, *, budget=None):
    """Observe current availability separately from the version recorded at completion."""
    state = entry.get("state")
    if state in ("retired", "undetermined", "pending"):
        return state
    deadline = budget if isinstance(budget, (int, float)) else time.monotonic() + OBSERVE_SECONDS
    if time.monotonic() >= deadline:
        return "not-observed"
    if entry.get("unit") == "repository":
        common = entry.get("repository")
        commit = (entry.get("version") or {}).get("value")
        if not common or not commit:
            return "not-observed"
        try:
            head = _git_read(common, ["rev-parse", "HEAD"], timeout=min(2, _remaining(deadline)))
            if head.returncode:
                return "not-observed"
            current = head.stdout.decode("ascii").strip()
            result = _git_read(common, ["merge-base", "--is-ancestor", commit, current], timeout=min(2, _remaining(deadline)))
            return "included" if result.returncode == 0 else "not-included" if result.returncode == 1 else "not-observed"
        except (OSError, ValueError, UnicodeError, TimeoutError, subprocess.SubprocessError):
            return "not-observed"
    try:
        path = declared_path(entry.get("path"), "/")
    except FileNotFoundError:
        return "missing"
    except (OSError, ValueError, artifact_journal.JournalError):
        return "unreadable"
    version = _version_hash(entry.get("version"))
    if not version:
        return "not-observed"
    try:
        current = _current_digest(path, deadline=deadline, strict=True,
                                  folder_filter=(entry.get("version") or {}).get("folder_filter"))
    except FileNotFoundError:
        return "missing"
    except (OSError, ValueError):
        return "unreadable"
    if current is None or time.monotonic() >= deadline:
        return "not-observed"
    return "current" if current == version else "changed-after-record"


def apply_followup(route):
    """Describe, but never start, the approved replacement work after completion."""
    if (route.get("capability") not in ("autopilot-design", "autopilot-research")
            or route.get("route_plan") is not None
            or (route.get("capability") == "autopilot-research" and research_purpose(route) != "deliverable")):
        return None
    try:
        import route_plan
        from parent_next_directive import entrypoint
        root = Path(route["artifact_root"])
        record = route_plan.completed_cycle(route)
        if not record or record.get("state") != "sealed" or record.get("cycle_state") != "completed":
            return None
        document, note = completion_snapshot(root, record)
        completion = record.get("completion") or {}
        if note or completion.get("truncated"):
            return None
        directory = artifact_producer_store.cycle_dir(root, record["campaign_id"], record["cycle_id"], record)
        manifest = {row[0]: row for row in _manifest_facts(document)}
        replacements = set(route.get("replaces") or [])
        targets, unrequested = [], []
        for target in completion.get("targets") or []:
            if (not isinstance(target, dict) or target.get("applied") is not False
                    or not _target_belongs_to_result(route, target)):
                continue
            try:
                path = Path(target["path"]).relative_to(Path(route["cwd"])).as_posix()
            except (KeyError, TypeError, ValueError):
                continue
            if path not in replacements:
                unrequested.append(path)
                continue
            source = target.get("from")
            rel = source if isinstance(source, str) and source.startswith("artifacts/") else "artifacts/" + source if isinstance(source, str) else None
            fact = manifest.get(rel)
            copy = (directory / rel).relative_to(root).as_posix() if fact else None
            targets.append({"path": path, "copy": copy, "sha256": fact[1] if fact else None})
        if not targets and not unrequested:
            return None
        result = {"targets": targets, "unrequested": unrequested}
        if targets:
            names = [item["path"] for item in targets]
            prompt = (f"Apply the results of cycle {record['cycle_id']} to {', '.join(names)} byte for byte "
                      "from their cycle copies (check them first with hearting run deliverables apply-check).")
            argv = [sys.executable, entrypoint(Path(__file__).resolve().parents[1], "utilities/capability-route.py"),
                    "compose", "--start", "--shape", "solo", "--capability", "autopilot-code", "--cwd", route["cwd"],
                    "--artifact-root", str(root), "--parent-cycle", record["cycle_id"]]
            for name in names:
                argv.extend(["--apply", name])
            argv.extend(["--prompt-file", "-"])
            result.update(argv=argv, prompt=prompt, display="printf '%s\\n' " + shlex.quote(prompt) + " | " + shlex.join(argv))
        return result
    except (OSError, ValueError, KeyError, TypeError, AttributeError, artifact_journal.JournalError,
            artifact_producer_store.ProducerError):
        return None


def _same_repository_worktree(path, common, *, directory=False):
    """Recognize a sibling Git worktree without invoking Git."""
    if not common:
        return False
    current = Path(path) if directory else Path(path).parent
    for _ in range(40):
        marker = current / ".git"
        try:
            info = marker.lstat()
            if stat.S_ISDIR(info.st_mode):
                return str(marker.resolve()) == str(Path(common).resolve())
            if stat.S_ISREG(info.st_mode):
                text = _read_regular(marker, limit=4096).decode("utf-8").strip()
                if not text.startswith("gitdir: "):
                    return False
                gitdir = Path(text[len("gitdir: "):])
                if not gitdir.is_absolute():
                    gitdir = current / gitdir
                gitdir = gitdir.resolve()
                commondir = gitdir / "commondir"
                if commondir.is_file():
                    value = _read_regular(commondir, limit=4096).decode("utf-8").strip()
                    gitdir = (gitdir / value).resolve()
                return str(gitdir) == str(Path(common).resolve())
        except FileNotFoundError:
            pass
        except (OSError, ValueError, UnicodeError, artifact_journal.JournalError):
            return False
        if current.parent == current:
            break
        current = current.parent
    return False


def candidate_rows(route, written, unnamed, *, versions=None, eligible=None, truncated=None, root):
    """Make candidates from the Stop-bound native evidence, never rereading its bytes."""
    versions, eligible = versions or {}, eligible or {}
    cwd = Path(route.get("cwd") or "/")
    root_path = Path(root)
    common = ((route.get("source_repository") or {}).get("git_common_dir") or {}).get("path")
    rows = []
    candidates = []
    for raw in written:
        if not isinstance(raw, str) or not raw.startswith("/") or "\0" in raw:
            continue
        path = Path(raw)
        if any(part in (".agent_reports", ".claude_reports") for part in path.parts):
            continue
        if path == root_path or root_path in path.parents:
            continue
        if common and (path == cwd or cwd in path.parents or _same_repository_worktree(path, common)):
            continue
        if eligible.get(raw) in ("symlink", "other", "missing", "replaced"):
            continue
        if raw not in candidates:
            candidates.append(raw)
    coverage = {"dropped": max(0, len(candidates) - CANDIDATES_PER_TURN),
                "written_truncated": truncated, "written_unnamed": unnamed}
    for raw in candidates[:CANDIDATES_PER_TURN]:
        digest = hex_sha256(versions.get(raw))
        version = ({"kind": "sha256", "value": digest, "sha256": digest, "source": "record-time-read"}
                   if digest else {"kind": "unknown"})
        row = {"path": raw, "version": version, "role": "candidate", "unit": "file", "kind": "other",
               "artifact_id": artifact_identity.IdAllocator().allocate("artifact"), "observed": "native-write"}
        if not digest:
            row["note"] = "version-unbound"
        rows.append(row)
    if rows:
        rows[0]["coverage"] = coverage
    elif unnamed or truncated:
        rows.append({"path": str(cwd), "version": {"kind": "unknown"}, "role": "changed",
                     "unit": "folder", "observed": "native-write", "coverage": coverage})
    return rows


def _decision_pieces(root):
    folder = Path(root) / ".runtime/artifact-producer/v1"
    try:
        artifact_journal.safe_path(Path(root), folder, missing=True)
        entries = list(os.scandir(folder))
    except FileNotFoundError:
        return []
    pieces = []
    for entry in entries:
        match = re.fullmatch(r"deliverable-decisions(?:\.([2-9]|[1-9][0-9]+))?\.jsonl", entry.name)
        if match:
            pieces.append((int(match.group(1) or 1), Path(entry.path)))
    return [path for _, path in sorted(pieces)]


# What ``_project_result_path`` drops at the top of a work tree, said to git so it is never walked.
_OUTSIDE_ARTIFACTS = ("--", ".", ":(top,exclude).agent_reports", ":(top,exclude).claude_reports")


def _project_result_path(path, artifact_root):
    return (not path.is_relative_to(artifact_root)
            and not {".agent_reports", ".claude_reports"}.intersection(path.parts))


def _capture_inventory(cwd, artifact_root, *, git, deadline):
    """Return a bounded stable listing for a direct document task."""
    cwd, artifact_root = Path(cwd), Path(artifact_root)
    names, truncated = [], False
    if git:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("start-inventory-timeout")
        env = dict(os.environ)
        env.update(GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="")
        result = subprocess.run(["git", "--no-optional-locks", "-C", str(cwd), "status",
                                 "--porcelain=v1", "-z", "--untracked-files=all", *_OUTSIDE_ARTIFACTS],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=remaining, env=env, check=False)
        if result.returncode:
            raise ValueError("start-inventory-git-failed")
        names = sorted(os.fsdecode(item[3:]) for item in result.stdout.split(b"\0") if item.startswith(b"?? ")
                       and _project_result_path(cwd / os.fsdecode(item[3:]), artifact_root))
    else:
        pending = [(cwd, "", True)]
        while pending:
            if time.monotonic() >= deadline:
                raise TimeoutError("start-inventory-timeout")
            directory, prefix, descend = pending.pop()
            if not descend:
                names.append(prefix)
                if len(names) > 2000:
                    break
                continue
            fd = artifact_journal.directory_fd(directory)
            try:
                with os.scandir(fd) as entries:
                    children = sorted(list(entries), key=lambda row: row.name, reverse=True)
                for entry in children:
                    path = directory / entry.name
                    if not _project_result_path(path, artifact_root):
                        continue
                    mode = entry.stat(follow_symlinks=False).st_mode
                    relative = prefix + entry.name
                    if stat.S_ISDIR(mode) and not entry.name.startswith("."):
                        pending.append((path, relative + "/", True))
                    elif stat.S_ISREG(mode):
                        pending.append((path, relative, False))
            finally:
                os.close(fd)
    if len(names) > 2000:
        names, truncated = names[:2000], True
    rows = []
    for name in names:
        if time.monotonic() >= deadline:
            raise TimeoutError("start-inventory-timeout")
        try:
            path = declared_path(name, cwd)
            if path == artifact_root or artifact_root in path.parents:
                continue
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode):
                continue
            rows.append({"path": name, "size": info.st_size, "mtime_ns": info.st_mtime_ns, "sha256": None})
        except (OSError, ValueError, artifact_journal.JournalError):
            raise ValueError("start-inventory-unreadable")
    for row in rows:
        if time.monotonic() >= deadline:
            break
        if row["size"] <= HASH_FILE_BYTES:
            try:
                row["sha256"] = hashlib.sha256(_read_regular(cwd / row["path"], limit=HASH_FILE_BYTES)).hexdigest()
            except (OSError, ValueError, artifact_journal.JournalError):
                pass
    return rows, truncated


def capture_start_files(route):
    """Best-effort start list, created once and never overwritten on retry."""
    try:
        root = Path(route["artifact_root"])
        route_id = route["route_id"]
        if not isinstance(route_id, str) or not re.fullmatch(r"rt-[0-9a-f]+", route_id):
            return False
        target = root / ".runtime/inline-finish/v1" / route_id / "start-files.json"
        if target.exists() or target.is_symlink():
            return False
        repository = (route.get("source_repository") or {}).get("git_common_dir")
        top = (route.get("repository_paths") or {}).get("checkout_top") if repository else None
        cwd = Path(top or route["cwd"])
        rows, truncated = _capture_inventory(cwd, root, git=bool(repository), deadline=time.monotonic() + 2)
        payload = {"schema": "deliverable-start-files/v1", "cwd": str(cwd), "files": rows, "truncated": truncated}
        parent = artifact_journal.directory_fd(target.parent, create=True)
        try:
            fd = os.open(target.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
            with os.fdopen(fd, "wb") as stream:
                stream.write((json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n").encode())
                stream.flush()
                os.fsync(stream.fileno())
            artifact_journal.sync_directory(parent)
        finally:
            os.close(parent)
        return True
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, TimeoutError,
            artifact_journal.JournalError):
        return False


def _valid_decision(event):
    return (isinstance(event, dict) and event.get("schema") == "deliverable-decision/v1"
            and artifact_identity.is_well_formed(event.get("event_id"), "event")
            and artifact_identity.is_well_formed(event.get("deliverable_id"), "artifact")
            and event.get("action") in ("add", "confirm", "retire", "move")
            and isinstance(event.get("at"), str) and isinstance(event.get("actor"), dict)
            and event["actor"].get("kind") in ("session", "cli")
            and all(event.get(key) is None or isinstance(event[key], str) for key in ("path", "from", "reason"))
            and (event.get("result") is None or isinstance(event["result"], dict))
            and (event.get("action") not in ("add", "move") or
                 (isinstance(event.get("path"), str) and bool(event["path"]) and isinstance(event.get("result"), dict)))
            and (event.get("action") != "move" or isinstance(event.get("from"), str)))


def read_decisions(root, *, deadline=None):
    """Read every ledger piece in order, preserving invalid bytes as partial."""
    identity = artifact_lifecycle.read_root_identity(Path(root))
    if identity is None:
        raise ValueError("root-identity-missing")
    pieces = _decision_pieces(root)
    if not pieces:
        return {"header": None, "events": [], "positions": [], "offsets": {}, "pieces": {},
                "errors": 0, "coverage": "complete"}
    if pieces[0].name != "deliverable-decisions.jsonl":
        raise ValueError("decision-header-missing")
    header, events, positions, offsets, fingerprints, errors = None, [], [], {}, {}, 0
    for index, path in enumerate(pieces):
        if deadline is not None:
            _remaining(deadline)
        data = _read_regular(path, limit=DECISIONS_PIECE_BYTES)
        offsets[path.name] = len(data)
        fingerprints[path.name] = hashlib.sha256(data).hexdigest()
        offset = 0
        for line_number, line in enumerate(data.splitlines(keepends=True)):
            if deadline is not None and line_number % 256 == 0:
                _remaining(deadline)
            position = offset
            offset += len(line)
            try:
                if len(line) > LINE_BYTES or not line.endswith(b"\n"):
                    errors += 1
                    continue
                value = json.loads(line)
                if index == 0 and line_number == 0:
                    if (not isinstance(value, dict) or value.get("schema") != "deliverable-decisions-header/v1"
                            or not isinstance(value.get("started_at"), str)):
                        raise ValueError("decision-header-invalid")
                    if value.get("artifact_root_id") != identity.artifact_root_id:
                        raise ValueError("foreign-root")
                    header = value
                elif _valid_decision(value):
                    events.append(value)
                    positions.append((path.name, position, value))
                else:
                    errors += 1
            except (UnicodeError, json.JSONDecodeError):
                errors += 1
        if index == 0 and header is None:
            raise ValueError("decision-header-invalid")
    return {"header": header, "events": events, "positions": positions, "offsets": offsets,
            "pieces": fingerprints, "errors": errors,
            "coverage": "partial" if errors else "complete"}


@contextlib.contextmanager
def _decision_lock(root):
    path = Path(root) / DECISIONS_LOCK_REL
    parent = artifact_journal.directory_fd(path.parent, create=True)
    try:
        fd = os.open(path.name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=parent)
    finally:
        os.close(parent)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _location_occupant(root, path):
    """Read offsets, then summary, then post-snapshot ledger under its lock."""
    base = Path(root) / LIST_DIR
    try:
        state = json.loads(_read_regular(base / "state.json", limit=None))
    except FileNotFoundError:
        state = {}
    offsets = state.get("decision_offsets") or {}
    if not isinstance(offsets, dict):
        raise ValueError("decision-offsets-invalid")
    key = "location:" + path
    digest = hashlib.sha256(key.encode()).hexdigest()
    try:
        mapping = json.loads(_read_regular(base / "keys" / digest[:2] / (digest + ".json"), limit=LINE_BYTES))
    except (FileNotFoundError, ValueError, TypeError, artifact_journal.JournalError):
        mapping = None
    occupant = None
    group_ids, trusted = [], False
    if isinstance(mapping, dict) and mapping.get("key") == key and re.fullmatch(r"[0-9a-f]{32}", str(mapping.get("group") or "")):
        try:
            candidate = _read_projection(base / "groups" / mapping["group"] / "summary.json")
            trusted = isinstance(candidate, dict) and not candidate.get("obsolete") and key in (candidate.get("keys") or [])
        except (FileNotFoundError, ValueError, TypeError, artifact_journal.JournalError):
            trusted = False
        if trusted:
            group_ids.append(mapping["group"])
    if not trusted:
        try:
            groups_dir = base / "groups"
            artifact_journal.safe_path(Path(root), groups_dir, missing=False)
            with os.scandir(groups_dir) as entries:
                group_ids.extend(entry.name for entry in entries if entry.is_dir(follow_symlinks=False)
                                 and re.fullmatch(r"[0-9a-f]{32}", entry.name))
        except FileNotFoundError:
            pass
    for group_id in group_ids:
        try:
            summary = _read_projection(base / "groups" / group_id / "summary.json")
        except FileNotFoundError:
            continue
        if not isinstance(summary, dict) or summary.get("obsolete"):
            continue
        items = summary.get("items") if isinstance(summary.get("items"), list) else [summary]
        for item in items:
            if isinstance(item, dict) and item.get("path") == path and item.get("state") != "retired":
                if occupant and occupant != item.get("id"):
                    raise ValueError("location-conflict")
                occupant = item.get("id")
    ledger = read_decisions(root)
    for name, offset, event in ledger["positions"]:
        published = offsets.get(name, 0)
        if not isinstance(published, int) or isinstance(published, bool) or published < 0:
            raise ValueError("decision-offsets-invalid")
        if offset < published:
            continue
        action, identifier = event["action"], event["deliverable_id"]
        if action == "retire" and identifier == occupant:
            occupant = None
        elif action == "move":
            if identifier == occupant:
                occupant = None
            if event.get("path") == path:
                occupant = identifier
        elif action == "add" and event.get("path") == path:
            occupant = identifier
    return occupant, ledger


def append_decision(root, event):
    """Append one decision under the existing ledger lock; never alter old lines."""
    root = Path(root)
    row = dict(event)
    row.setdefault("schema", "deliverable-decision/v1")
    row.setdefault("event_id", artifact_identity.IdAllocator().allocate("event"))
    row.setdefault("at", datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"))
    if not _valid_decision(row):
        raise ValueError("decision-invalid")
    encoded = (json.dumps(row, sort_keys=True, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
    if len(encoded) > LINE_BYTES:
        raise ValueError("decision-too-large")
    with _decision_lock(root):
        if row["action"] in ("add", "move"):
            path = row.get("path")
            if not isinstance(path, str):
                raise ValueError("decision-path-missing")
            occupant, ledger = _location_occupant(root, path)
            if occupant and row["action"] == "add":
                return {"status": "already-listed", "deliverable_id": occupant}
            if occupant and occupant != row["deliverable_id"]:
                raise ValueError("location-occupied")
        else:
            ledger = read_decisions(root)
        pieces = _decision_pieces(root)
        if not pieces:
            identity = artifact_lifecycle.read_root_identity(root)
            header = {"schema": "deliverable-decisions-header/v1", "artifact_root_id": identity.artifact_root_id,
                      "started_at": row["at"]}
            target = root / DECISIONS_REL
            data = (json.dumps(header, sort_keys=True, separators=(",", ":")) + "\n").encode()
            number = 1
        else:
            target = pieces[-1]
            number = 1 if target.name == "deliverable-decisions.jsonl" else int(target.name.split(".")[1])
            data = _read_regular(target, limit=DECISIONS_PIECE_BYTES)
            if data and not data.endswith(b"\n"):
                data += b"\n"
        if len(data) + len(encoded) > DECISIONS_PIECE_BYTES:
            number += 1
            target = target.with_name(f"deliverable-decisions.{number}.jsonl")
            data = b""
        artifact_journal.safe_path(root, target, missing=True)
        artifact_journal.atomic(target, data + encoded)
    return {"status": "recorded", "deliverable_id": row["deliverable_id"], "event_id": row["event_id"]}


def _time_key(value):
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except (ValueError, TypeError, OverflowError):
        return 0.0


def _version_hash(version):
    if not isinstance(version, dict):
        return None
    return hex_sha256(version.get("sha256") or (version.get("value") if version.get("kind") == "sha256" else None))


def fold_group(facts, decisions):
    """Fold bound facts and decisions deterministically by time and source key."""
    timeline = [(fact.get("finished_at"), fact.get("source_key", ""), "fact", fact) for fact in facts]
    timeline += [(event.get("at"), "decision:" + event.get("event_id", ""), "decision", event) for event in decisions]
    timeline.sort(key=lambda row: (_time_key(row[0]), row[1]))
    items, by_id, active, deferred, by_source, deferred_choice = [], {}, {}, {}, {}, {}

    def remove_active(item):
        for key in [key for key, value in active.items() if value is item]:
            active.pop(key, None)

    def decide(item, event):
        action = event.get("action")
        if action == "confirm":
            if item["state"] == "retired":
                return
            item["role"] = "deliverable"
            if item["pending"]:
                chosen = item["pending"][-1]
                old_path = item["path"]
                item["version"] = chosen.get("version") or {"kind": "unknown"}
                item["source_ref"] = chosen.get("source_ref")
                item["current_source_key"] = chosen.get("source_key")
                item["path"] = chosen.get("path", item["path"])
                if item.get("unit") != "repository" and item["path"] != old_path:
                    remove_active(item)
                    active[item["path"]] = item
                item["pending"] = []
                item["note"] = chosen.get("note")
            item["state"] = "current"
            item["continuity"] = "confirmed"
        elif action == "retire":
            item["state"] = "retired"
            remove_active(item)
        elif action == "move":
            destination = event.get("path")
            if isinstance(destination, str):
                remove_active(item)
                item.setdefault("previous_paths", []).append(item["path"])
                item["path"] = destination
                result = event.get("result") or {}
                item["version"] = result.get("version", item["version"])
                item["source_ref"] = None
                item["current_source_key"] = None
                item["continuity"] = result.get("continuity", item["continuity"])
                item["works"].append({**result, "path": destination, "finished_at": event.get("at"),
                                      "title": item["works"][-1].get("title") if item["works"] else None,
                                      "continuity": item["continuity"]})
                if item.get("unit") == "repository":
                    item["note"] = result.get("note")
                    item["location_verified"] = not _has_note(result, "location-unverified")
                    active[item["repository"]] = item
                else:
                    active[destination] = item

    def choose(item, fact):
        identifier = fact.get("artifact_id")
        if identifier and identifier != item["id"] and identifier not in item["aliases"]:
            item["aliases"].append(identifier)
            by_id[identifier] = item
        match = fact.get("match")
        if match == "completed-copy":
            item["role"] = "deliverable"
            item["continuity"] = "chosen"
        else:
            item["pending"].append(fact)
            item["state"] = "pending"
            item["note"] = "chosen-changed" if match == "changed-after-completion" else "chosen-unverified"
        for event in deferred.pop(identifier, []):
            decide(item, event)
        evidence = next((row for row in item["works"] if row.get("source_key") == fact.get("target_source")), {})
        item["works"].append({**{key: evidence.get(key) for key in ("record_link", "material_link")}, **fact,
                              "continuity": "chosen" if match == "completed-copy" else "unverified"})

    def merge_items(left, right):
        first, second = (left, right) if items.index(left) < items.index(right) else (right, left)
        first["aliases"] = list(dict.fromkeys([*first["aliases"], second["id"], *second["aliases"]]))
        first["works"] = sorted([*first["works"], *second["works"]],
                                key=lambda work: (_time_key(work.get("finished_at")), work.get("source_key") or ""))
        first["pending"].extend(second["pending"])
        first.setdefault("previous_paths", []).extend([second["path"], *second.get("previous_paths", [])])
        for alias in first["aliases"]:
            by_id[alias] = first
        for source, candidate in list(by_source.items()):
            if candidate is second:
                by_source[source] = first
        remove_active(second)
        items.remove(second)
        return first

    def apply_fact(item, fact):
        if fact.get("continuity") == "applied":
            if not _has_note(fact, "location-unverified"):
                occupant = active.get(fact["path"])
                if occupant is not None and occupant is not item:
                    item = merge_items(item, occupant)
                remove_active(item)
                item.setdefault("previous_paths", []).append(item["path"])
                item["path"] = fact["path"]
            item["version"] = fact.get("version") or {"kind": "unknown"}
            item["source_ref"] = fact.get("source_ref")
            item["current_source_key"] = fact.get("source_key")
            item["continuity"] = "applied"
            item["note"] = fact.get("note")
            active[item["path"]] = item
        else:
            item["pending"].append(fact)
            item["state"] = "pending"
            item["note"] = fact.get("note")
        item["works"].append(fact)

    def attach(item, fact):
        if fact.get("observed") == "applied":
            apply_fact(item, fact)
        else:
            choose(item, fact)

    for _, _, kind, row in timeline:
        if kind == "decision":
            identifier = row.get("deliverable_id")
            if row.get("action") == "add" and isinstance(row.get("result"), dict):
                result = {**row["result"], "artifact_id": identifier, "role": "deliverable", "path": row.get("path"),
                          "source_key": "decision:" + row.get("event_id", ""), "finished_at": row.get("at")}
                timeline_fact = result
            else:
                item = by_id.get(identifier)
                if item is None:
                    deferred.setdefault(identifier, []).append(row)
                else:
                    decide(item, row)
                continue
        else:
            timeline_fact = row
        fact = timeline_fact
        if fact.get("observed") in ("chosen", "applied") and fact.get("target_source"):
            target = by_source.get(fact["target_source"])
            if target is None:
                deferred_choice.setdefault(fact["target_source"], []).append(fact)
            else:
                attach(target, fact)
            continue
        path, identifier = fact.get("path"), fact.get("artifact_id")
        if not isinstance(path, str) or not artifact_identity.is_well_formed(identifier, "artifact"):
            continue
        identity = fact.get("repository") if fact.get("unit") == "repository" else path
        item = active.get(identity)
        if item is None:
            item = {"id": identifier, "aliases": [], "path": path, "unit": fact.get("unit"),
                    "kind": fact.get("kind"), "role": fact.get("role"), "version": fact.get("version") or {"kind": "unknown"},
                    "state": "current", "continuity": "initial", "pending": [], "works": [],
                    "repository": fact.get("repository")}
            if fact.get("unit") == "repository":
                item["location_verified"] = not _has_note(fact, "location-unverified")
            items.append(item)
            active[identity] = item
            continuity = "initial"
        else:
            if identifier != item["id"] and identifier not in item["aliases"]:
                item["aliases"].append(identifier)
            if fact.get("unit") == "repository":
                item["version"] = fact.get("version") or {"kind": "unknown"}
                if not _has_note(fact, "location-unverified"):
                    item["path"] = path
                    item["location_verified"] = True
                continuity = "verified"
            elif fact.get("continuity") == "applied":
                item["version"], item["path"] = fact.get("version"), path
                continuity = "applied"
            elif (fact.get("match") == "outside-cycle" and item["role"] == "candidate"
                  and _version_hash(fact["version"]) and _version_hash(fact["version"]) == _version_hash(item["version"])):
                item["role"] = "deliverable"
                continuity = "chosen"
            else:
                prior = hex_sha256((fact.get("prior") or {}).get("sha256"))
                current = _version_hash(item.get("version"))
                if prior and current and prior == current:
                    item["version"], item["path"] = fact.get("version") or {"kind": "unknown"}, path
                    continuity = "verified"
                elif prior and current:
                    item["pending"].append(fact)
                    item["state"] = "undetermined"
                    continuity = "conflict"
                else:
                    item["pending"].append(fact)
                    item["state"] = "pending"
                    continuity = "unverified"
            item["continuity"] = continuity
        if continuity in ("initial", "verified", "applied"):
            item["note"] = fact.get("note")
            item["source_ref"] = fact.get("source_ref")
            item["current_source_key"] = fact.get("source_key")
        by_id[identifier] = item
        source = fact.get("source_key")
        if source:
            by_source[source] = item
        item["works"].append({**fact, "continuity": continuity})
        for event in deferred.pop(identifier, []):
            decide(item, event)
        for choice in deferred_choice.pop(source, []):
            attach(item, choice)
    return {"deliverables": items, "pending_decisions": [event for events in deferred.values() for event in events]}


def _group_facts(facts, decisions):
    """Group location, source and move chains before deterministic folding."""
    facts = list({row["source_key"]: row for row in facts
                  if isinstance(row, dict) and isinstance(row.get("source_key"), str)}.values())
    nodes = list(facts)
    for event in decisions:
        if event.get("action") == "add" and isinstance(event.get("result"), dict):
            nodes.append({**event["result"], "path": event.get("path"), "artifact_id": event.get("deliverable_id"),
                          "source_key": "decision:" + event.get("event_id", ""), "finished_at": event.get("at"),
                          "_decision_only": True})
    parent = list(range(len(nodes)))
    def find(index):
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index
    def union(left, right):
        left, right = find(left), find(right)
        if left != right:
            parent[right] = left
    locations, sources, identities = {}, {}, {}
    for index, row in enumerate(nodes):
        anchored_choice = row.get("observed") == "chosen" and row.get("target_source")
        location = ("repository:" + row["repository"] if row.get("unit") == "repository" and row.get("repository")
                    else "location:" + row["path"] if isinstance(row.get("path"), str) and not anchored_choice else None)
        if location:
            if location in locations:
                union(index, locations[location])
            else:
                locations[location] = index
        source = row.get("source_key")
        if source:
            sources[source] = index
        identity = row.get("artifact_id")
        if identity:
            if identity in identities:
                union(index, identities[identity])
            else:
                identities[identity] = index
    for index, row in enumerate(nodes):
        target = row.get("target_source")
        if target in sources:
            union(index, sources[target])
    for event in decisions:
        if event.get("action") != "move":
            continue
        owner = identities.get(event.get("deliverable_id"))
        for path in (event.get("from"), event.get("path")):
            location = "location:" + path if isinstance(path, str) else None
            target = locations.get(location)
            if owner is not None and target is not None:
                union(owner, target)
            elif owner is not None and location:
                locations[location] = owner
    buckets = {}
    for index, row in enumerate(nodes):
        buckets.setdefault(find(index), []).append(row)
    events = {index: [] for index in buckets}
    pending = []
    for event in decisions:
        owner = identities.get(event.get("deliverable_id"))
        if owner is None:
            pending.append(event)
        else:
            events.setdefault(find(owner), []).append(event)
    groups = {}
    for index, rows in buckets.items():
        real = sorted((row for row in rows if not row.get("_decision_only")),
                      key=lambda row: (_time_key(row.get("finished_at")), row["source_key"]))
        origins = [row for row in rows if row.get("observed") not in ("chosen", "applied")] or rows
        earliest = min(origins, key=lambda row: (_time_key(row.get("finished_at")), row["source_key"]))
        group_id = hashlib.sha256(earliest["source_key"].encode()).hexdigest()[:32]
        folded = fold_group(real, events.get(index, []))
        if real or folded["deliverables"]:
            groups[group_id] = {"facts": real, "decisions": events.get(index, []), "items": folded["deliverables"]}
    return groups, pending


def _lookup_key(raw):
    if not isinstance(raw, str) or not raw:
        raise ValueError("lookup-key-invalid")
    if raw.startswith(("id:", "location:", "source:")):
        return raw
    return "id:" + raw if artifact_identity.is_well_formed(raw, "artifact") else "location:" + raw


def _digest_key(key):
    return hashlib.sha256(key.encode()).hexdigest()


def _read_projection(path, default=None, *, limit=None):
    try:
        value = json.loads(_read_regular(path, limit=limit))
    except FileNotFoundError:
        return default
    if not isinstance(value, dict):
        raise ValueError("projection-not-object")
    return value


def _write_projection(path, value):
    data = artifact_journal.canonical(value) + b"\n"
    try:
        if _read_regular(path, limit=len(data)) == data:
            return
    except (FileNotFoundError, ValueError):
        pass
    artifact_journal.atomic(path, data)


def _projection_names(folder, pattern, *, directories=False):
    try:
        fd = artifact_journal.directory_fd(folder)
    except FileNotFoundError:
        return []
    try:
        with os.scandir(fd) as entries:
            return sorted(entry.name for entry in entries if pattern.fullmatch(entry.name)
                          and (not directories or entry.is_dir(follow_symlinks=False)))
    finally:
        os.close(fd)


def _unlink_projection(path):
    try:
        fd = artifact_journal.directory_fd(path.parent)
    except FileNotFoundError:
        return
    try:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(path.name, dir_fd=fd)
    finally:
        os.close(fd)


def _write_pieces(folder, stem, rows, *, start=0):
    """Write immutable pieces before publishing the summary that names them."""
    names, entries, size = [], [], 2

    def flush():
        data = b"[" + b",".join(entries) + b"]"
        name = f"{stem}-{start + len(names) + 1}-{hashlib.sha256(data).hexdigest()}.json"
        path = folder / name
        try:
            same = _read_regular(path, limit=FACT_PIECE_BYTES) == data
        except (FileNotFoundError, ValueError):
            same = False
        if not same:
            artifact_journal.atomic(path, data)
        names.append(name)

    for row in rows:
        entry = artifact_journal.canonical(row)
        if len(entry) + 2 > FACT_PIECE_BYTES:
            raise ValueError("fact-too-large")
        if entries and size + len(entry) + 1 > FACT_PIECE_BYTES:
            flush()
            entries, size = [], 2
        entries.append(entry)
        size += len(entry) + (len(entries) > 1)
    if entries:
        flush()
    return names


def _read_pieces(folder, names, stem):
    for name in names:
        if not isinstance(name, str) or not re.fullmatch(rf"{stem}-[1-9][0-9]*-[0-9a-f]{{64}}\.json", name):
            raise ValueError("fact-piece-invalid")
        raw = _read_regular(folder / name, limit=FACT_PIECE_BYTES)
        if not name.endswith(hashlib.sha256(raw).hexdigest() + ".json"):
            raise ValueError("fact-piece-changed")
        yield from json.loads(raw)


def _source_cache(base, root_id):
    folder = base / "sources"
    result = {}
    for name in _projection_names(folder, re.compile(r"[0-9a-f]{64}\.json")):
        row = _read_projection(folder / name)
        if row and row.get("artifact_root_id") == root_id:
            result[row["key"]] = row
    return result


def _cached_source(base, root_id, key):
    row = _read_projection(base / "sources" / (_digest_key(key) + ".json"))
    return row if row and (row.get("artifact_root_id"), row.get("key")) == (root_id, key) else None


def _stat_signature(path):
    try:
        checked = declared_path(path, "/")
        info = checked.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("source-not-regular")
    return [info.st_mtime_ns, info.st_size, info.st_ctime_ns, info.st_ino, info.st_dev]


def _source_retry(failures, source, reason, *, now):
    key = source["key"]
    prior = failures.get(key) or {}
    count = prior.get("count", 0) + 1
    needs_git = reason in ("needs-git", "git-budget", "object-unavailable") or reason.startswith("git-")
    failures[key] = {"key": key, "path": source["path"], "mtime_ns": source["mtime_ns"],
                     "size": source["size"], "reason": reason, "count": count, "needs_git": needs_git,
                     "next_try": now + (FAILURE_SLOW_SECONDS if count >= FAILURE_FAST_TRIES else 0)}


def _recheck_sources(cached, selected, failures, *, now):
    for key, row in cached.items():
        try:
            signature = _stat_signature(row["path"])
            changed = signature != row["signature"] or any(
                _stat_signature(path) != stamp for path, stamp in row["dependencies"].items())
        except (OSError, ValueError) as exc:
            _source_retry(failures, {**row, "mtime_ns": row["signature"][0], "size": row["signature"][1]},
                          str(exc) if isinstance(exc, ValueError) else type(exc).__name__, now=now)
            continue
        if changed:
            mtime, size = (signature or row["signature"])[:2]
            selected[key] = {"key": key, "path": row["path"], "mtime_ns": mtime, "size": size}


def _related_day(root, rid):
    target = _read_projection(artifact_journal._target_path(root, rid), limit=LINE_BYTES)
    if not target:
        return None
    day = declared_path(target.get("path"), root, missing=True)
    relative = day.relative_to(root).as_posix()
    if not re.fullmatch(r"campaigns/[^/]+/journals/\d{4}-\d{2}-\d{2}\.md", relative):
        raise ValueError("journal-target-invalid")
    return "day:" + relative


def _discover_sources(root, state, *, cycle_id, listing, cached, now):
    if isinstance(listing, Exception):
        raise listing
    if listing is None:
        import campaign_document
        listing = campaign_document._list_routes(root, strict=True)
    inventory = {row["key"]: row for row in _source_listing(root, listing)}
    cursor = state["cursor_ns"]
    failures = state["failures"]
    selected = dict(state.pop("recheck", {}))
    for key, row in inventory.items():
        signature = [row["mtime_ns"], row["size"]]
        if (row["mtime_ns"] > cursor - RESCAN_WINDOW_NS and (state["seen"].get(key) or [])[:2] != signature
                and (key not in failures or signature != [failures[key]["mtime_ns"], failures[key]["size"]])):
            selected[key] = row
    if cycle_id and "cycle:" + cycle_id in inventory:
        selected["cycle:" + cycle_id] = inventory["cycle:" + cycle_id]
    if now >= state.get("checked_absence_at", 0) + FAILURE_SLOW_SECONDS or not state.get("checked_absence_at"):
        reconsider = {}
        _recheck_sources(cached, reconsider, failures, now=now)
        selected.update({key: {**row, "forced": True} for key, row in reconsider.items()})
        state["checked_absence_at"] = now
    # An outcome can complete a journal entry without modifying the day file.
    # Requeue the dependent day even when the outcome itself has no apply facts.
    for key in list(selected):
        if key.startswith("close:"):
            try:
                day = _related_day(root, key[6:])
            except (OSError, ValueError):
                continue
            if day in inventory:
                selected[day] = {**inventory[day], "forced": True}
    return selected


def _save_source(base, root_id, source, signature, facts, dependencies):
    digest = _digest_key(source["key"])
    folder = base / "sources" / digest
    names = _write_pieces(folder, "facts", facts)
    value = {"artifact_root_id": root_id, "key": source["key"], "path": source["path"],
             "signature": signature, "fact_keys": [row["source_key"] for row in facts],
             "pieces": names, "dependencies": dependencies}
    _write_projection(base / "sources" / (digest + ".json"), value)
    for name in _projection_names(folder, re.compile(r"facts-[1-9][0-9]*-[0-9a-f]{64}\.json")):
        if name not in names:
            _unlink_projection(folder / name)
    return value


def _fact_keys(fact):
    keys = []
    if fact.get("path") and not (fact.get("observed") == "chosen" and fact.get("target_source")):
        keys.append("location:" + fact["path"])
    if fact.get("repository"):
        keys.append("repository:" + fact["repository"])
    if fact.get("source_key"):
        keys.append("source:" + fact["source_key"])
    if fact.get("target_source"):
        keys.append("source:" + fact["target_source"])
    if fact.get("artifact_id"):
        keys.append("id:" + fact["artifact_id"])
    return keys


def _summary_item(item, *, recent=False):
    works = item.get("works") or []
    pending = item.get("pending") or []
    latest = next((work for work in reversed(works) if work.get("path") == item["path"]), {})
    note = item.get("note") if "note" in item else latest.get("note")
    row = {**item, "note": note, "title": item.get("title") or latest.get("title"),
           "publication": latest.get("publication"),
           "history_total": len(works), "pending_total": len(pending),
           "works": works[-5:], "pending": pending[-1:]}
    if recent:
        row.pop("previous_paths", None)
        row.pop("pending", None)
    return row


def _group_keys(group):
    keys = {key for row in group["facts"] for key in _fact_keys(row)}
    for item in group["items"]:
        keys.update("id:" + identifier for identifier in [item["id"], *item["aliases"]])
        keys.update("location:" + path for path in [item["path"], *item.get("previous_paths", [])])
    return sorted(keys)


def _dropped_count(row):
    coverage = row.get("coverage") or {}
    return sum(value for name in ("dropped", "written_truncated", "written_unnamed")
               if isinstance(value := coverage.get(name), int) and not isinstance(value, bool) and value > 0)


def _decision_keys(event):
    yield "id:" + event["deliverable_id"]
    for field in ("from", "path"):
        if event.get(field):
            yield "location:" + event[field]


def _key_path(base, key):
    digest = _digest_key(key)
    return base / "keys" / digest[:2] / (digest + ".json")


def _write_key(base, key, group_id):
    _write_projection(_key_path(base, key), {"key": key, "group": group_id})


def _repair_keys(base, summaries):
    for name in _projection_names(base / "repair", re.compile(r"[0-9a-f]{64}\.json")):
        path = base / "repair" / name
        try:
            row = _read_projection(path, limit=LINE_BYTES)
            key = (row or {}).get("key")
            if isinstance(key, str) and name == _digest_key(key) + ".json":
                group_id = row.get("group")
                if isinstance(group_id, str) and key in (summaries.get(group_id) or {}).get("keys", []):
                    _write_key(base, key, group_id)
                else:
                    for group_id, summary in summaries.items():
                        if key in summary["keys"]:
                            _write_key(base, key, group_id)
                            break
        except (ValueError, TypeError):
            pass
        _unlink_projection(path)


def _repository_appends(new_facts, prior, by_key, previous_keys, events):
    """Find repository groups whose new facts only extend the existing history."""
    touched = {by_key.get("source:" + source) for source in previous_keys}
    touched.update(by_key.get(key) for event in events for key in _decision_keys(event))
    candidates, other = {}, set(touched)
    for fact in new_facts:
        groups = {by_key[key] for key in _fact_keys(fact) if key in by_key}
        if (len(groups) != 1 or fact.get("unit") != "repository" or not fact.get("repository")
                or fact.get("target_source")):
            other.update(groups)
            continue
        group_id = next(iter(groups))
        candidates.setdefault(group_id, []).append(fact)
    appends = {}
    for group_id, rows in candidates.items():
        if group_id in other:
            continue
        group = prior[group_id]
        items = group.get("items") or []
        if group.get("has_decisions") or len(items) != 1 or items[0].get("unit") != "repository":
            continue
        item = items[0]
        if not item["works"] or any(item["repository"] != row["repository"] for row in rows):
            continue
        last = item["works"][-1]
        rows.sort(key=lambda row: (_time_key(row.get("finished_at")), row["source_key"]))
        earliest = rows[0]
        if (_time_key(earliest.get("finished_at")), earliest["source_key"]) > (
                _time_key(last.get("finished_at")), last["source_key"]):
            appends[group_id] = rows
    return appends


def _append_repository(base, group_id, group, rows):
    """Publish extra facts and update the bounded summary without rereading history."""
    item = group["items"][0]
    latest = rows[-1]
    verified = next((row for row in reversed(rows) if not _has_note(row, "location-unverified")), None)
    was_verified = item.get("location_verified")
    if was_verified is None:
        # Older bounded summaries keep only five works. Recover the representative
        # location from the integrity-checked group history, not that short tail.
        history = _read_pieces(base / "groups" / group_id, group.get("pieces") or [], "facts")
        was_verified = any(isinstance(entry.get("fact"), dict)
                           and entry["fact"].get("path") == item.get("path")
                           and entry["fact"].get("repository") == item.get("repository")
                           and not _has_note(entry["fact"], "location-unverified") for entry in history)
    item = {**item, "aliases": list(dict.fromkeys([*item["aliases"],
              *(row["artifact_id"] for row in rows if row["artifact_id"] != item["id"])])),
            "path": verified["path"] if verified else item["path"],
            "location_verified": bool(verified or was_verified),
            "version": latest["version"], "note": latest.get("note"), "title": latest.get("title"),
            "source_ref": latest.get("source_ref"), "current_source_key": latest.get("source_key"),
            "continuity": "verified", "history_total": item["history_total"] + len(rows),
            "works": [*item["works"], *({**row, "continuity": "verified"} for row in rows)][-5:]}
    folder = base / "groups" / group_id
    pieces = group["pieces"] + _write_pieces(folder, "facts", ({"fact": row} for row in rows),
                                             start=len(group["pieces"]))
    added_keys = {key for row in rows for key in _fact_keys(row)} - set(group["keys"])
    summary = {**group, "pieces": pieces, "keys": sorted(set(group["keys"]) | added_keys), "items": [item],
               "content_digest": _digest_key("\n".join(pieces))}
    _write_projection(folder / "summary.json", summary)
    for key in added_keys:
        _write_key(base, key, group_id)
    return summary


def _publish_groups(base, root_id, sources, ledger, changes, *, rebuild, ledger_changed, repairs, deadline):
    """Fold the cached facts. Remove obsolete mappings only after replacements exist."""
    prior = {}
    for name in _projection_names(base / "groups", re.compile(r"[0-9a-f]{32}"), directories=True):
        _remaining(deadline)
        try:
            summary = _read_projection(base / "groups" / name / "summary.json")
        except ValueError:
            summary = None
        if summary:
            summary["group"] = name
            prior[name] = summary
    active_prior = {name: group for name, group in prior.items() if group.get("artifact_root_id") == root_id}
    new_facts = [fact for _, signature, rows, _ in changes.values() if signature for fact in rows]
    appends = {}
    if rebuild:
        facts = []
        replaced = set(active_prior)
        for key, row in sources.items():
            _remaining(deadline)
            if key not in changes:
                facts.extend(_read_pieces(base / "sources" / _digest_key(key), row["pieces"], "facts"))
        events = ledger["events"]
    else:
        # Re-evaluate connected groups when an input or a person decision changes.
        # Both old and new source keys are needed when a correction splits a group.
        by_key = {key: name for name, group in active_prior.items() for key in group["keys"]}
        previous_keys = {key for source in changes
                         for key in (sources.get(source) or _cached_source(base, root_id, source) or {}).get("fact_keys", [])}
        keys = {"source:" + key for key in previous_keys}
        keys.update(key for _, _, rows, _ in changes.values() for row in rows for key in _fact_keys(row))
        replaced = {by_key[key] for key in keys if key in by_key}
        if ledger_changed:
            replaced.update(name for name, group in active_prior.items() if group.get("has_decisions"))
        event_keys = [(event, set(_decision_keys(event))) for event in ledger["events"]]
        events = []
        while event_keys:
            deferred = []
            for event, matching in event_keys:
                if ledger_changed or keys.intersection(matching) or any(by_key.get(key) in replaced for key in matching):
                    keys.update(matching)
                    replaced.update(by_key[key] for key in matching if key in by_key)
                    events.append(event)
                else:
                    deferred.append((event, matching))
            if len(event_keys) == len(deferred):
                break
            event_keys = deferred
        appends = _repository_appends(new_facts, active_prior, by_key, previous_keys, events)
        facts = []
        for name in sorted(replaced - appends.keys()):
            _remaining(deadline)
            folder = base / "groups" / name
            facts.extend(row["fact"] for row in _read_pieces(folder, prior[name]["pieces"], "facts")
                         if "fact" in row and row["fact"]["source_key"] not in previous_keys)
    appended_keys = {fact["source_key"] for rows in appends.values() for fact in rows}
    facts.extend(fact for fact in new_facts if fact["source_key"] not in appended_keys)
    groups, pending = _group_facts(facts, events)
    _remaining(deadline)
    _write_projection(base / "publishing.json", {"artifact_root_id": root_id})
    for key, (source, signature, rows, dependencies) in changes.items():
        if signature is None or not (rows or dependencies):
            _unlink_projection(base / "sources" / (_digest_key(key) + ".json"))
        else:
            _save_source(base, root_id, source, signature, rows, dependencies)
    summaries = {name: group for name, group in active_prior.items() if name not in replaced}
    for name, rows in appends.items():
        summaries[name] = _append_repository(base, name, prior[name], rows)
    for group_id, group in groups.items():
        folder = base / "groups" / group_id
        rows = [{"fact": row} for row in group["facts"]] + [{"decision": row} for row in group["decisions"]]
        digest = _digest_key(json.dumps(rows, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
        old = prior.get(group_id) or {}
        if (old.get("content_digest") == digest and old.get("artifact_root_id") == root_id
                and all("current_source_key" in item for item in old.get("items", []))):
            summaries[group_id] = old
            continue
        keys = _group_keys(group)
        names = _write_pieces(folder, "facts", rows)
        summary = {"artifact_root_id": root_id, "group": group_id, "content_digest": digest, "keys": keys,
                   "has_decisions": bool(group["decisions"]), "pieces": names,
                   "dropped": sum(_dropped_count(fact) for fact in group["facts"]),
                   "items": [_summary_item(item) for item in group["items"]]}
        _write_projection(folder / "summary.json", summary)
        for key in keys:
            _write_key(base, key, group_id)
        summaries[group_id] = summary
    for group_id, old in prior.items():
        current = summaries.get(group_id) or {}
        for key in set(old.get("keys") or []) - set(current.get("keys") or []):
            path = _key_path(base, key)
            try:
                mapping = _read_projection(path, limit=LINE_BYTES)
            except ValueError:
                continue
            if mapping and mapping.get("group") == group_id:
                _unlink_projection(path)
        if group_id not in summaries:
            _unlink_projection(base / "groups" / group_id / "summary.json")
        for piece in set(old.get("pieces") or []) - set(current.get("pieces") or []):
            if re.fullmatch(r"facts-[1-9][0-9]*-[0-9a-f]{64}\.json", piece):
                _unlink_projection(base / "groups" / group_id / piece)
    if repairs:
        _repair_keys(base, summaries)
    ordered = sorted((item for group in summaries.values() for item in group["items"]),
                     key=lambda item: (_time_key((item["works"] or [{}])[-1].get("finished_at")), item["id"]),
                     reverse=True)
    recent = _recent_rows(ordered)
    recent["dropped"] = sum(group.get("dropped", 0) for group in summaries.values())
    return recent, len(summaries), len(pending)


def _recent_rows(items):
    recent = {"total": len(items), "deliverable_total": 0, "candidate_total": 0,
              "retired_total": 0, "pending_total": 0, "dropped": 0,
              "deliverables": [], "candidates": [], "retired": []}
    for index, item in enumerate(items):
        retired = item.get("state") == "retired"
        candidate = item.get("role") == "candidate"
        kind = "retired" if retired else "candidate" if candidate else "deliverable"
        recent[kind + "_total"] += 1
        recent["pending_total"] += bool(item.get("pending_total"))
        if index < RECENT_LIMIT:
            summary = _summary_item(item, recent=True)
            summary["history_total"] = item["history_total"]
            summary["pending_total"] = item["pending_total"]
            recent["retired" if retired else kind + "s"].append(summary)
    return recent


def _load_state(base, root_id):
    try:
        state = _read_projection(base / "state.json")
        recent = _read_projection(base / "recent.json")
    except (ValueError, TypeError):
        state, recent = None, None
    if (state and recent and state.get("artifact_root_id") == root_id == recent.get("artifact_root_id")
            and state.get("schema") == "deliverables-state/v1"
            and isinstance(state.get("cursor_ns"), int)
            and all(isinstance(state.get(key), dict) for key in ("seen", "failures", "decision_offsets"))):
        return state, recent
    return None, None


@contextlib.contextmanager
def _update_lock(base, *, worker):
    parent = artifact_journal.directory_fd(base, create=True)
    try:
        fd = os.open("update.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=parent)
    finally:
        os.close(parent)
    try:
        deadline = time.monotonic() + (30 if worker else 0)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)


def _ensure_decisions_header(root, root_id):
    with _decision_lock(root):
        if not _decision_pieces(root):
            _write_projection(root / DECISIONS_REL, {"schema": "deliverable-decisions-header/v1",
                              "artifact_root_id": root_id, "started_at": datetime.now(timezone.utc).isoformat()})


def _collect_facts(root, source, *, git, git_budget):
    before = _stat_signature(source["path"])
    if before is None:
        return None, [], {}
    token = _GIT_BUDGET.set(git_budget)
    reads = {}
    read_token = _READ_SIGNATURES.set(reads)
    try:
        facts, dependencies = _source_facts(root, source, git=git)
    finally:
        _READ_SIGNATURES.reset(read_token)
        _GIT_BUDGET.reset(token)
    if _stat_signature(source["path"]) != before:
        raise ValueError("source-changed-during-read")
    for path in dependencies:
        reads.setdefault(path, _stat_signature(path))
    if any(_stat_signature(path) != signature for path, signature in reads.items()):
        raise ValueError("dependency-changed-during-read")
    reads.pop(source["path"], None)
    return before, [{**fact, "source_ref": source["key"]} for fact in facts], reads


def _update_locked(root, root_id, base, *, worker, cycle_id, listing, git, budget):
    state, recent = _load_state(base, root_id)
    building = state is None
    interrupted = (base / "publishing.json").exists()
    if building and not worker:
        return {"status": "building", "coverage": "partial", "remaining": 0, "processed": 0, "wake": True}
    if building:
        state = {"schema": "deliverables-state/v1", "artifact_root_id": root_id, "cursor_ns": 0,
                 "seen": {}, "failures": {}, "decision_offsets": {}, "remaining": 0}
        recent = _recent_rows([])
    now = time.time()
    seconds = WORKER_SECONDS if worker else FOREGROUND_SECONDS
    options = budget if isinstance(budget, dict) else {}
    deadline = time.monotonic() + min(seconds, options.get("seconds", budget if isinstance(budget, (int, float)) else seconds))
    source_limit = min(WORKER_SOURCES, options.get("sources", WORKER_SOURCES))
    git_budget = [min(WORKER_GIT_SECONDS, options.get("git_seconds", WORKER_GIT_SECONDS)), deadline]
    cached = {}
    selected = {}
    listing_failed = False
    if worker:
        _write_projection(root / CLOCK_REL, {})
        started_ns = (root / CLOCK_REL).lstat().st_mtime_ns
        if (building or interrupted or now >= state.get("checked_absence_at", 0) + FAILURE_SLOW_SECONDS
                or not state.get("checked_absence_at")):
            cached = _source_cache(base, root_id)
        try:
            selected = _discover_sources(root, state, cycle_id=cycle_id, listing=listing, cached=cached, now=now)
        except (OSError, ValueError, TypeError):
            listing_failed = True
        if not _decision_pieces(root):
            _ensure_decisions_header(root, root_id)
    failures = state["failures"]
    for key, row in failures.items():
        if row["next_try"] <= now and (worker or not row.get("needs_git")):
            selected.setdefault(key, row)
    if not worker and not selected and not interrupted:
        # A foreground read on the common path should not parse the entire decision ledger.
        pieces = {path.name: _stat_signature(str(path)) for path in _decision_pieces(root)}
        if pieces == state.get("decision_signatures"):
            return {"status": "updated", "coverage": state["coverage"], "remaining": state["remaining"],
                    "processed": 0, "wake": bool(state["remaining"] or failures or state.get("listing_failed"))}
    try:
        pieces = {path.name: _stat_signature(str(path)) for path in _decision_pieces(root)}
        ledger = read_decisions(root, deadline=deadline)
    except (OSError, ValueError) as exc:
        # Keep any previously folded decisions if the ledger is inaccessible.
        state["coverage"] = "partial"
        _write_projection(base / "recent.json", {**recent, "artifact_root_id": root_id, "coverage": "partial"})
        return {"status": "partial", "coverage": "partial", "remaining": len(selected), "processed": 0,
                "wake": not worker, "reason": "decision-budget" if isinstance(exc, TimeoutError) else "decision-read-failed"}
    ledger_changed = state.get("decision_pieces") != ledger["pieces"]
    candidates = sorted(selected.values(), key=lambda source: (source["mtime_ns"], source["key"]))
    changes, count, processed = {}, 0, 0
    for source in candidates:
        if count >= source_limit or time.monotonic() >= deadline:
            break
        key = source["key"]
        count += 1
        try:
            signature, facts, dependencies = _collect_facts(root, source, git=git, git_budget=git_budget)
            deferred = {row["document_deferred_source_key"]: row
                        for row in facts if row.get("document_deferred_source_key")}
            if deferred and signature is not None:
                old = _cached_source(base, root_id, key)
                # Only reuse facts bound to the same unchanged source and
                # dependencies. A changed seal or removed source replaces them.
                if old and old.get("signature") == signature and old.get("dependencies") == dependencies:
                    prior_facts = _read_pieces(base / "sources" / _digest_key(key), old["pieces"], "facts")
                    for row in prior_facts:
                        marker = deferred.get(row.get("source_key"))
                        if marker is None:
                            continue
                        result = marker.get("document_deferred_result")
                        if result is not None:
                            row = {key: value for key, value in row.items()
                                   if key not in ("path", "declared_path", "role", "version", "note", "prior")}
                            row.update(result)
                        facts.append({**row, "document_evidence_verified": marker.get("document_evidence_verified", False)})
            no_objects = any("object-unavailable" in (row.get("note") or ()) for row in facts)
            changes[key] = (source, signature, facts, dependencies)
            if no_objects:
                _source_retry(failures, source, "object-unavailable", now=now)
                failures[key]["document_verified_keys"] = [row["source_key"] for row in facts
                    if row.get("kind") == "document" and row.get("document_evidence_verified") is True
                    and "object-unavailable" not in (row.get("note") or ())]
                continue
            if any(row.get("completion_targets_incomplete") for row in facts):
                reason = next((row["document_retry_reason"] for row in facts if row.get("document_retry_reason")),
                              "completion-targets-incomplete")
                _source_retry(failures, source, reason, now=now)
                if reason.startswith("git-"):
                    failures[key]["document_verified_keys"] = [row["source_key"] for row in facts
                        if row.get("kind") == "document" and row.get("document_evidence_verified") is True]
                continue
            processed += 1
            failures.pop(key, None)
            if signature is not None:
                state["seen"][key] = signature
            else:
                state["seen"].pop(key, None)
        except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
            reason = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
            _source_retry(failures, source, reason, now=now)
    remaining = len(candidates) - count if worker else state.get("remaining", 0)
    if worker:
        state["recheck"] = {source["key"]: source for source in candidates[count:] if source.get("forced")}
    state["remaining"] = remaining
    if worker and not listing_failed and candidates:
        bound = candidates[count]["mtime_ns"] - 1 if remaining else candidates[-1]["mtime_ns"]
        state["cursor_ns"] = max(state["cursor_ns"], min(started_ns - RESCAN_WINDOW_NS, bound))
        state["seen"] = {key: signature for key, signature in state["seen"].items()
                         if signature[0] > state["cursor_ns"] - RESCAN_WINDOW_NS}
    coverage = "partial" if failures or remaining or ledger["errors"] or listing_failed else "complete"
    repairs = worker and bool(_projection_names(base / "repair", re.compile(r"[0-9a-f]{64}\.json")))
    if changes or ledger_changed or interrupted or building or repairs:
        if interrupted and not worker:
            return {"status": "partial", "coverage": "partial", "remaining": remaining, "processed": 0, "wake": True}
        if (building or interrupted) and not cached:
            cached = _source_cache(base, root_id)
        # The next pass replays the same sources with the old cursor if publishing stops here.
        recent, state["groups_total"], state["pending_decisions"] = _publish_groups(
            base, root_id, cached, ledger, changes, repairs=repairs,
            rebuild=building or interrupted, ledger_changed=ledger_changed,
            deadline=deadline if not worker else max(deadline, time.monotonic() + FOREGROUND_SECONDS))
    state.update(decision_offsets=ledger["offsets"], decision_pieces=ledger["pieces"], coverage=coverage,
                 decision_signatures=pieces,
                 listing_failed=listing_failed if worker else state.get("listing_failed", False))
    if state["listing_failed"]:
        coverage = state["coverage"] = "partial"
    recent = {**recent, "artifact_root_id": root_id, "coverage": coverage, "remaining": remaining,
              "failures": len(failures) + ledger["errors"] + int(state["listing_failed"])}
    _write_projection(base / "recent.json", recent)
    _write_projection(base / "state.json", state)
    if interrupted or changes or ledger_changed or building or repairs:
        _unlink_projection(base / "publishing.json")
    return {"status": "updated", "coverage": coverage, "remaining": remaining, "processed": processed,
            "wake": bool(remaining or failures or state["listing_failed"])}


def update(root, cycle_id=None, *, mode="worker", listing=None, git=None, budget=None):
    """Refresh the reading copy without changing a source or blocking completion."""
    root = Path(root).absolute()
    base = root / LIST_DIR
    worker = mode == "worker"
    try:
        identity = artifact_lifecycle.read_root_identity(root)
        if identity is None:
            return {"status": "no-root", "coverage": "unknown", "remaining": 0, "processed": 0, "wake": False}
        if git is None:
            from artifact_entrance import in_test_process
            git = worker and not in_test_process()
        with _update_lock(base, worker=worker):
            result = _update_locked(root, identity.artifact_root_id, base, worker=worker, cycle_id=cycle_id,
                                    listing=listing, git=worker and git, budget=budget)
    except BlockingIOError:
        return {"status": "busy", "coverage": "partial", "remaining": 0, "processed": 0, "wake": True}
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError) as exc:
        if worker:
            print(f"deliverables skipped error={type(exc).__name__}", file=sys.stderr)
        return {"status": "partial", "coverage": "partial", "remaining": 0, "processed": 0,
                "wake": not worker, "reason": str(exc)}
    return result


def mark_interrupted_update(root):
    """Keep the existing interrupted-publication marker until a worker rebuilds."""
    root = Path(root).absolute()
    identity = artifact_lifecycle.read_root_identity(root)
    if identity is None:
        return
    base = root / LIST_DIR
    with _update_lock(base, worker=True):
        marker = base / "publishing.json"
        if not marker.exists():
            _write_projection(marker, {"artifact_root_id": identity.artifact_root_id})


def lookup(root, key):
    """Find a group; a missing or stale key requests, but does not perform, repair."""
    root, key = Path(root), _lookup_key(key)
    base = root / LIST_DIR
    try:
        identity = artifact_lifecycle.read_root_identity(root)
    except artifact_lifecycle.LifecycleError:
        return None
    digest = hashlib.sha256(key.encode()).hexdigest()
    key_path = base / "keys" / digest[:2] / (digest + ".json")
    def group(group_id):
        if not isinstance(group_id, str) or not re.fullmatch(r"[0-9a-f]{32}", group_id):
            return None
        path = base / "groups" / group_id / "summary.json"
        try:
            value = _read_projection(path)
            if (value and not value.get("obsolete") and key in (value.get("keys") or [])
                    and (identity is None or value.get("artifact_root_id") == identity.artifact_root_id)):
                return {**value, "group": group_id}
            return None
        except (OSError, ValueError, TypeError, artifact_journal.JournalError):
            return None
    try:
        mapping = json.loads(_read_regular(key_path, limit=LINE_BYTES))
        found = group(mapping.get("group")) if mapping.get("key") == key else None
        if found is not None:
            return found
    except (OSError, ValueError, TypeError, AttributeError, artifact_journal.JournalError):
        pass
    groups_dir = base / "groups"
    try:
        artifact_journal.safe_path(root, groups_dir, missing=False)
        with os.scandir(groups_dir) as entries:
            names = sorted(entry.name for entry in entries if entry.is_dir(follow_symlinks=False))
    except (OSError, ValueError):
        return None
    for name in names:
        found = group(name)
        if found is None:
            continue
        try:
            request = {"key": key, "group": name}
            artifact_journal.atomic(base / "repair" / (digest + ".json"),
                                    (json.dumps(request, ensure_ascii=False, sort_keys=True) + "\n").encode())
            import artifact_entrance
            artifact_entrance.request_refresh(root)
        except (OSError, ValueError, artifact_journal.JournalError):
            pass
        return found
    return None


def _evidence_state(root, item, failures=None):
    """Retain saved history and mark a current version whose source cannot be read."""
    if failures is None:
        try:
            state = _read_projection(Path(root) / LIST_DIR / "state.json") or {}
            failures = state.get("failures") or {}
        except (OSError, ValueError):
            failures = {}
    current = next((work for work in reversed(item.get("works") or [])
                    if work.get("path") == item.get("path") and work.get("version") == item.get("version")), {})
    has_current_key = "current_source_key" in item
    current_key = item.get("current_source_key") if has_current_key else current.get("source_key")
    current_ref = item.get("source_ref") if has_current_key else item.get("source_ref") or current.get("source_ref")
    failure = failures.get(current_ref)
    if not isinstance(failure, dict):
        return item
    reason = failure.get("reason")
    if (reason in ("git-diff-unavailable", "git-tree-unavailable", "git-budget", "git-read-unavailable", "object-unavailable")
            and current_key in (failure.get("document_verified_keys") or [])):
        return item
    if reason == "completion-targets-incomplete":
        # These rows were independently proved by the completed manifest or
        # commit; the source's partial status reports the missing declarations.
        return item
    if reason not in ("refreshed-after-seal", "completion-copy-missing", "unbound-completion", "object-unavailable"):
        reason = "source-unreadable"
    notes = item.get("note")
    return {**item, "version": {"kind": "unknown"}, "evidence_unavailable": True, "note": [
        *(notes if isinstance(notes, list) else [notes] if notes else []), reason]}


def open_target(root, identifier):
    """Return an inspected target; callers choose the existing viewer for inside paths."""
    group = lookup(root, identifier)
    if not group:
        return {"ok": False, "reason": "not-found"}
    items = group.get("items") or []
    item = next((row for row in items if isinstance(row, dict)
                 and (row.get("id") == identifier or identifier in (row.get("aliases") or []))), None)
    if item is None:
        return {"ok": False, "reason": "not-found"}
    item = _evidence_state(root, item)
    location_verified = item.get("location_verified")
    if location_verified is None:
        location_verified = not _has_note(item, "location-unverified") or any(
            work.get("path") == item.get("path") and not _has_note(work, "location-unverified")
            for work in item.get("works") or [])
    if item.get("unit") == "repository" and not location_verified:
        return {"ok": False, "reason": "location-unverified"}
    publication = item.get("publication")
    if publication and not item.get("evidence_unavailable"):
        path = _published_copy(publication)
        if path is not None:
            return {"ok": True, "path": str(path), "location_class": "bundle", "state": "current",
                    "version": item["version"], "publication": publication}
    path = item.get("path")
    try:
        checked = declared_path(path, "/")
        if not (stat.S_ISREG(checked.lstat().st_mode) or stat.S_ISDIR(checked.lstat().st_mode)):
            return {"ok": False, "reason": "unreadable"}
    except FileNotFoundError:
        return {"ok": False, "reason": "missing"}
    except (OSError, ValueError, artifact_journal.JournalError):
        return {"ok": False, "reason": "unreadable"}
    root_path = Path(root).absolute()
    location = ("artifact-root" if checked.is_relative_to(root_path) else
                "project" if root_path.name in (".agent_reports", ".claude_reports")
                and checked.is_relative_to(root_path.parent) else "other-location")
    version = item.get("version") or {"kind": "unknown"}
    if item.get("state") == "undetermined":
        version = {"kind": "unknown"}
    return {"ok": True, "path": str(checked), "location_class": location,
            "state": observe(item), "version": version,
            "note": item.get("note"), "publication": publication}


def _published_copy(publication):
    if not hex_sha256(publication.get("manifest_sha256")):
        return None
    tool = Path(__file__).resolve().parents[1] / "tools/report-bundle.py"
    try:
        components = publication["bundle_id"].split("/") + [publication["version"]]
        if (len(components) != 3 or any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", part)
                                       for part in components)
                or publication["entrypoint"] != "report/index.html"):
            return None
        bundle = subprocess.run([sys.executable, str(tool), "root", "--optional"], check=True,
                                capture_output=True, text=True, timeout=5).stdout.strip()
        if not bundle:
            return None
        relative = "/".join(publication[field] for field in ("bundle_id", "version", "entrypoint"))
        entrypoint = declared_path(relative, bundle)
        manifest = entrypoint.parent / "report_manifest.json"
        if hashlib.sha256(_read_regular(manifest, limit=HASH_FILE_BYTES)).hexdigest() != publication["manifest_sha256"]:
            return None
        check = subprocess.run([sys.executable, str(tool), "verify", str(manifest)], check=True,
                               capture_output=True, text=True, timeout=5)
        verified = json.loads(check.stdout)
        if ((verified.get("bundle_id"), verified.get("version")) == (publication["bundle_id"], publication["version"])
                and hashlib.sha256(_read_regular(manifest, limit=HASH_FILE_BYTES)).hexdigest() ==
                publication["manifest_sha256"]):
            return entrypoint
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        pass
    return None


def entrance_snapshot(root, *, git=False):
    """Read a bounded precomputed summary; never scan original sources."""
    root = Path(root).absolute()
    empty = {"kind": "deliverables", "coverage": "partial", "failures": 0, "remaining": 0,
             "total": 0, "deliverables": [], "candidates": [], "retired": [], "building": True}
    try:
        identity = artifact_lifecycle.read_root_identity(root)
        if identity is None:
            return {**empty, "coverage": "unknown"}
        recent = _read_projection(root / LIST_DIR / "recent.json")
        if not isinstance(recent, dict) or recent.get("artifact_root_id") != identity.artifact_root_id:
            return empty
        deadline = time.monotonic() + OBSERVE_SECONDS
        observed = 0
        state = _read_projection(root / LIST_DIR / "state.json") or {}
        failures = state.get("failures") or {}
        def display(item):
            nonlocal observed
            item = _evidence_state(root, item, failures)
            path = Path(item.get("path") or "/")
            inside = path.is_relative_to(root)
            project = root.name in (".agent_reports", ".claude_reports") and path.is_relative_to(root.parent)
            location = "artifact-root" if inside else "project" if project else "other-location"
            if not inside and "in-linked-worktree" in (item.get("note") or ()):
                location = "worktree"
            version = item.get("version") or {}
            raw_version = _version_hash(version) or version.get("value")
            state = item.get("state") or "current"
            if state == "undetermined":
                raw_version = None
            if observed < OBSERVE_LIMIT and time.monotonic() < deadline and (item.get("unit") != "repository" or git):
                state = observe(item, budget=deadline)
                observed += 1
            elif state == "current":
                state = "not-observed"
            link = None
            if inside and state not in ("missing", "unreadable") and time.monotonic() < deadline:
                try:
                    link = declared_path(item.get("path"), "/").relative_to(root).as_posix()
                except FileNotFoundError:
                    state = "missing"
                except (OSError, ValueError):
                    state = "unreadable"
            works = []
            for work in reversed((item.get("works") or [])[-5:]):
                links = {}
                for key in ("record_link", "material_link"):
                    candidate = work.get(key)
                    if isinstance(candidate, str):
                        try:
                            links[key] = Path(candidate).relative_to(root).as_posix()
                        except ValueError:
                            pass
                if work.get("completion_link"):
                    links["completion_link"] = work["completion_link"]
                if work.get("completion_file"):
                    links["completion_file"] = work["completion_file"]
                work_version = work.get("version") or {}
                work_digest = _version_hash(work_version) or work_version.get("value")
                works.append({"at": work.get("finished_at"), "title": work.get("title"),
                              "capability": work.get("capability"), "location_name": Path(work.get("path") or "/").name,
                              "version_short": str(work_digest)[:12] if work_digest else None,
                              "continuity": work.get("continuity"),
                              "completion_revision_id": work.get("completion_revision_id"),
                              "artifact_revision_id": work.get("artifact_revision_id"), **links})
            return {"id": item.get("id"), "aliases": item.get("aliases") or [], "title": item.get("title") or path.name,
                    "kind": item.get("kind"), "unit": item.get("unit"), "role": item.get("role"),
                    "name": path.name, "location_class": location, "note": item.get("note"),
                    "version_short": str(raw_version)[:12] if raw_version else None, "version_kind": version.get("kind"),
                    "state": state, "continuity": item.get("continuity"), "pending": item.get("pending_total", 0),
                    "date": (item.get("works") or [{}])[-1].get("finished_at"), "works": works,
                    "history_total": item.get("history_total", 0),
                    "link": link,
                    "target": str(path)}
        interrupted = (root / LIST_DIR / "publishing.json").exists()
        return {**empty, "coverage": "partial" if interrupted else recent.get("coverage", "unknown"),
                "failures": recent.get("failures", 0), "dropped": recent.get("dropped", 0),
                "remaining": recent.get("remaining", 0), "total": recent.get("total", 0), "building": False,
                **{k: recent.get(k, 0) for k in ("deliverable_total", "candidate_total", "retired_total", "pending_total")},
                "deliverables": [display(row) for row in recent.get("deliverables", []) if isinstance(row, dict)],
                "candidates": [display(row) for row in recent.get("candidates", []) if isinstance(row, dict)],
                "retired": [display(row) for row in recent.get("retired", []) if isinstance(row, dict)]}
    except FileNotFoundError:
        return empty
    except (OSError, ValueError, TypeError, AttributeError, artifact_journal.JournalError, artifact_lifecycle.LifecycleError):
        return {**empty, "coverage": "unknown"}


def foreground(root):
    """Apply person decisions now and let the existing worker handle original sources."""
    import artifact_entrance
    result = update(root, mode="foreground")
    if result["wake"] and not artifact_entrance.in_test_process():
        try:
            artifact_entrance.request_refresh(root)
        except (OSError, ValueError):
            pass
    return result


def _summaries(root):
    base = Path(root) / LIST_DIR / "groups"
    identity = artifact_lifecycle.read_root_identity(Path(root))
    if identity is not None:
        for name in _projection_names(base, re.compile(r"[0-9a-f]{32}"), directories=True):
            group = _read_projection(base / name / "summary.json")
            if group and group.get("artifact_root_id") == identity.artifact_root_id and not group.get("obsolete"):
                yield name, {**group, "group": name}


def _group_item(group, identifier):
    return next((row for row in (group or {}).get("items", [])
                 if identifier == row.get("id") or identifier in row.get("aliases", [])), None)


def _match_results(root, query):
    selector = " ".join(query)
    if len(query) == 1 and artifact_identity.is_well_formed(selector, "artifact"):
        group = lookup(root, selector)
        item = _group_item(group, selector)
        return [(group, item)] if item else []
    words = [word.casefold() for word in query if word.strip()]
    return [(group, item) for _, group in _summaries(root) for item in group["items"]
            if all(word in f"{item.get('title') or ''} {Path(item['path']).name}".casefold() for word in words)]


def resolve_confirm_path(root, path):
    """Resolve a registered result, or an exact result in an unread completed cycle."""
    root = Path(root).absolute()
    group = lookup(root, "location:" + str(path))
    items = [item for item in (group or {}).get("items", [])
             if item.get("path") == str(path) and item.get("state") != "retired"]
    if items or not path.is_relative_to(root):
        return items
    cycle, _ = _owning_cycle(root, path)
    if cycle is None:
        return []
    return [{"id": row["artifact_id"], **row} for row in cycle_results(root, cycle, git=True)
            if row["path"] == str(path)]


def _checked_result(raw, *, title=None, kind="other"):
    checked = declared_path(raw, Path.cwd())
    mode = checked.lstat().st_mode
    unit = "file" if stat.S_ISREG(mode) else "folder" if stat.S_ISDIR(mode) else None
    if unit is None:
        raise ValueError("path-not-file-or-folder")
    digest = _current_digest(checked)
    return {"path": str(checked), "unit": unit, "kind": kind, "title": title or checked.name,
            "role": "deliverable", "observed": "decision",
            "version": ({"kind": "sha256", "value": digest, "sha256": digest, "source": "decision"}
                        if digest else {"kind": "unknown"})}


def _decision_command(root, args, translate):
    from dispatch_parent_completion import interactive_parent_identity
    from dispatch_contract import DispatchContractError
    try:
        harness, sid = interactive_parent_identity(os.environ)
    except DispatchContractError:
        harness, sid = None, None
    actor = {"kind": "session", "harness": harness, "sid": sid} if harness and sid else {"kind": "cli"}
    event = {"action": args.command, "actor": actor, "reason": args.reason}
    if args.command == "add":
        result = _checked_result(args.path, title=args.title, kind=args.kind)
        event.update(path=result["path"], result=result, deliverable_id=artifact_identity.IdAllocator().allocate("artifact"))
    else:
        selector = args.selector
        if args.command == "confirm" and not artifact_identity.is_well_formed(selector, "artifact"):
            path = declared_path(selector, Path.cwd())
            items = resolve_confirm_path(root, path)
            event["path"] = str(path)
        else:
            item = _group_item(lookup(root, selector), selector) if artifact_identity.is_well_formed(selector, "artifact") else None
            items = [item] if item else []
        if len(items) != 1:
            for item in items:
                print(item["id"], item["path"], file=sys.stderr)
            key = "ambiguous" if items else "confirm_missing" if args.command == "confirm" else "not_found"
            print(translate("deliverables.cli_" + key, query=selector), file=sys.stderr)
            return 1
        item = items[0]
        event["deliverable_id"] = item["id"]
        if args.command == "move":
            if item.get("state") == "retired":
                raise ValueError("cannot-move-this-result")
            result = _checked_result(args.path, kind=item.get("kind", "other"))
            if result["path"] == item["path"]:
                raise ValueError("same-location")
            result["continuity"] = ("same-bytes" if _version_hash(result["version"]) and
                                     _version_hash(result["version"]) == _version_hash(item["version"]) else "changed")
            if item.get("unit") == "repository":
                if result["unit"] != "folder":
                    raise ValueError("repository-location-must-be-a-folder")
                result["version"] = item["version"]
                if not _same_repository_worktree(result["path"], item["repository"], directory=True):
                    result["note"] = "location-unverified"
            event.update(path=result["path"], result=result, **{"from": item["path"]})
    result = append_decision(root, event)
    if result["status"] == "already-listed":
        print(translate("deliverables.cli_already_listed", id=result["deliverable_id"]))
        return 0
    refreshed = foreground(root)
    key = "cli_recorded" if refreshed["status"] == "updated" else "cli_recorded_later"
    print(translate("deliverables." + key, id=result["deliverable_id"]))
    return 0


def _list_command(root, args, translate):
    from artifact_entrance import in_test_process

    snapshot = entrance_snapshot(root)
    if args.all:
        items = [row for _, group in _summaries(root) for row in group["items"]]
        items.sort(key=lambda row: (_time_key((row["works"] or [{}])[-1].get("finished_at")), row["id"]), reverse=True)
        state = _read_projection(Path(root) / LIST_DIR / "state.json") or {}
        failures = state.get("failures") or {}
        deadline = time.monotonic() + OBSERVE_SECONDS
        for index, row in enumerate(items):
            row = _evidence_state(root, row, failures)
            current = row["state"]
            if (index < OBSERVE_LIMIT and time.monotonic() < deadline
                    and (row["unit"] != "repository" or not in_test_process())):
                current = observe(row, budget=deadline)
            elif current == "current":
                current = "not-observed"
            version = {"kind": "unknown"} if current == "undetermined" else row["version"]
            items[index] = {**row, "state": current, "version": version}
        snapshot.update({
            "total": len(items),
            "deliverables": [row for row in items if row["state"] != "retired" and row["role"] == "deliverable"],
            "candidates": [row for row in items if row["state"] != "retired" and row["role"] == "candidate"],
            "retired": [row for row in items if row["state"] == "retired"],
        })
    if args.json:
        print(json.dumps(snapshot, ensure_ascii=False, sort_keys=True))
    else:
        if snapshot["coverage"] != "complete":
            print(translate("entrance.deliverables_partial", count=snapshot["remaining"], errors=snapshot["failures"]))
        for name, section in (("deliverables", "current"), ("candidates", "candidates"), ("retired", "retired")):
            print(translate("deliverables.section_" + section))
            for row in snapshot[name]:
                _print_result(row, translate)
    return 0


def _print_result(row, translate):
    path = row.get("target") or row["path"]
    version = row.get("version") or {}
    digest = row.get("version_short") or _version_hash(version) or version.get("value")
    print(f"{row['id']}  {row.get('title') or Path(path).name}")
    state = (row.get("state") or "not-observed").replace("changed-after-record", "changed").replace("-", "_")
    print("   " + translate("deliverables.cli_location", path=path, state=translate("deliverables.state_" + state),
                             version=digest or "?"))


def _completion_work_status(root, work):
    parts = (work.get("completion_link") or "").split("/")
    if (len(parts) != 3 or parts[0] != "__hearting_completion__"
            or not artifact_identity.is_well_formed(parts[1], "cycle")
            or not artifact_identity.is_well_formed(parts[2], "manifest_revision")
            or parts[2] != work.get("completion_revision_id")):
        return "unavailable"
    try:
        record = artifact_producer_store.read_cycle_record(Path(root), parts[1])
        if (record and (record.get("completion") or {}).get("revision_id") == parts[2]
                and completion_snapshot(Path(root), record)[1] is None):
            return "verified"
    except (OSError, ValueError, TypeError, artifact_producer_store.ProducerError):
        pass
    return "unavailable"


def _show_command(root, args, translate):
    matches = _match_results(root, args.query)
    if len(matches) != 1:
        for _, item in matches:
            _print_result(item, translate)
        key = "ambiguous" if matches else "not_found"
        print(translate("deliverables.cli_" + key, query=" ".join(args.query)), file=sys.stderr)
        return 1
    group, summary = matches[0]
    group_id = group.get("group")
    if group.get("pieces") and group_id:
        rows = list(_read_pieces(Path(root) / LIST_DIR / "groups" / group_id, group["pieces"], "facts"))
        items = fold_group([row["fact"] for row in rows if "fact" in row],
                           [row["decision"] for row in rows if "decision" in row])["deliverables"]
        item = _group_item({"items": items}, summary["id"])
        if item is None:
            raise ValueError("result-changed-during-read")
    else:
        item = summary
    item = _evidence_state(root, {**summary, **item})
    item = {**item, "state": observe(item)}
    if item["state"] == "undetermined":
        item["version"] = {"kind": "unknown"}
    if summary.get("publication"):
        item["publication"] = summary["publication"]
    works = []
    for work in item.get("works") or []:
        work = {key: value for key, value in work.items() if key != "completion_file"}
        if work.get("completion_revision_id"):
            work["completion_status"] = _completion_work_status(root, work)
        works.append(work)
    item["works"] = works
    if args.json:
        print(json.dumps(item, ensure_ascii=False, sort_keys=True))
    else:
        _print_result(item, translate)
        if summary.get("publication"):
            publication = summary["publication"]
            print(translate("deliverables.cli_publication", bundle=publication.get("bundle_id", "—"),
                            version=publication.get("version", "—"), entry=publication.get("entrypoint", "—")))
        print(translate("deliverables.made_by"))
        for row in item["works"]:
            version = row.get("version") or {}
            print("   " + " · ".join(str(value) for value in (row.get("finished_at"), row.get("title"), row.get("path"),
                  _version_hash(version) or version.get("value") or "?", row.get("continuity")) if value))
            for field, label in (("record_link", "record"), ("material_link", "material")):
                if row.get(field):
                    print(f"      {translate('deliverables.' + label)}  {row[field]}")
            if row.get("completion_revision_id"):
                status = translate("deliverables.completion_" + row["completion_status"])
                print(f"      completion revision {row['completion_revision_id']}  {status}")
                print("      " + translate("deliverables.completion_viewer_hint", revision=row["completion_revision_id"]))
                if row.get("artifact_revision_id"):
                    print(f"      artifact revision {row['artifact_revision_id']}")
        for pending in item.get("pending", []):
            print(translate("deliverables.continuity_pending", id=item["id"]), pending.get("version"), pending.get("path"))
        note = item.get("note") or []
        for value in note if isinstance(note, list) else [note] if note else []:
            print(translate("deliverables.note_" + value.replace("-", "_")))
        if "not-applied-tracked" in note and item["works"]:
            work = item["works"][-1]
            cycle = (work.get("source_key") or "").split(":")[1:2]
            if cycle and work.get("apply_path"):
                print(translate("deliverables.apply_hint", cycle=cycle[0], path=shlex.quote(work["apply_path"])))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="deliverables.py")
    parser.add_argument("--artifact-root", dest="global_root")
    sub = parser.add_subparsers(dest="command", required=True)
    listing = sub.add_parser("list", help="list results and candidates")
    listing.add_argument("--all", action="store_true")
    listing.add_argument("--json", action="store_true")
    show = sub.add_parser("show", help="show a result and its work history")
    show.add_argument("query", nargs="+")
    show.add_argument("--json", action="store_true")
    add = sub.add_parser("add", help="record a result at its existing location")
    add.add_argument("path")
    add.add_argument("--title")
    add.add_argument("--kind", default="other", choices=("code", "document", "design", "research", "experiment", "other"))
    for command in ("confirm", "move", "retire"):
        decision = sub.add_parser(command)
        decision.add_argument("selector")
        if command == "move":
            decision.add_argument("path")
        decision.add_argument("--reason", required=command == "retire")
    add.add_argument("--reason")
    for command_parser in sub.choices.values():
        command_parser.add_argument("--artifact-root")
    check = sub.add_parser("apply-check", help="check that approved cycle copies are unchanged")
    check.add_argument("--route", required=True)
    check.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "apply-check":
        try:
            route = json.loads(_read_regular(Path(args.route).absolute(), limit=4 * 1024 * 1024))
            if not isinstance(route, dict):
                raise ValueError("invalid-route")
            result = apply_check(route)
        except (OSError, ValueError, artifact_journal.JournalError):
            result = {"ok": False, "reason": "route-unreadable", "targets": []}
        if args.json:
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        else:
            import artifact_entrance
            translate = artifact_entrance._translator()
            if result.get("reason"):
                print(translate("deliverables.cli_check_route_unreadable", reason=result["reason"]))
            else:
                for row in result["targets"]:
                    print(translate("deliverables.cli_check_ok" if row["match"] else "deliverables.cli_check_mismatch",
                                    path=row["path"], copy=row["copy"], sealed=row["sha256"], current=row["current_sha256"]))
        return 0 if result["ok"] else 2
    import artifact_entrance
    root = artifact_entrance.resolve_root(args.artifact_root or args.global_root)
    translate = artifact_entrance._translator()
    foreground(root)
    try:
        if args.command == "list":
            return _list_command(root, args, translate)
        if args.command == "show":
            return _show_command(root, args, translate)
        return _decision_command(root, args, translate)
    except (OSError, ValueError, TypeError, KeyError, artifact_locator.LocatorError, artifact_lifecycle.LifecycleError) as exc:
        label = "occupied" if str(exc) == "location-occupied" else "refused"
        print(translate("deliverables.cli_" + label, reason=str(exc)), file=sys.stderr)
        return 2


def _git_read(git_dir, args, *, timeout, input=None, output=None):
    """Read only local Git objects/metadata, without replace refs or transports."""
    args = list(args)
    oid = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")
    valid = bool(args) and (
        args in (["rev-parse", "--show-object-format"], ["rev-parse", "HEAD"])
        or args[:2] == ["rev-parse", "--verify"] and len(args) == 3 and bool(oid.fullmatch(args[2]))
        or args[:2] == ["ls-tree", "-z"] and (
            len(args) >= 4 and args[3] == "--" and bool(oid.fullmatch(args[2]))
            or len(args) >= 5 and args[2] == "-l" and args[4] == "--" and bool(oid.fullmatch(args[3])))
        or args[:2] == ["cat-file", "blob"] and len(args) == 3 and bool(oid.fullmatch(args[2].split(":", 1)[0]))
        or args == ["cat-file", "--batch"]
        or args[:5] == ["diff", "--name-status", "-z", "--no-textconv", "--no-ext-diff"]
        and len(args) == 8 and args[5] == "--no-renames" and all(oid.fullmatch(x) for x in args[6:])
        or args[:2] == _REF_LIST and len(args) > 2 and all(x in _DEFAULT_BRANCH_REFS for x in args[2:])
        or args[:-1] == _LINE_COUNT and len(sides := args[-1].split("...")) == 2 and all(oid.fullmatch(x) for x in sides)
        or args[:2] == ["merge-base", "--is-ancestor"] and len(args) == 4
        and all(oid.fullmatch(x) for x in args[2:])
    )
    if not valid:
        raise ValueError("git-read-command-not-allowed")
    env = dict(os.environ)
    env.update(GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="",
               GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    command = ["git", "--no-replace-objects", "--literal-pathspecs", f"--git-dir={os.fspath(git_dir)}",
               "-c", "protocol.allow=never", *args]
    budget = _GIT_BUDGET.get()
    if budget is not None:
        timeout = min(timeout, budget[0], budget[1] - time.monotonic())
        if timeout <= 0:
            raise ValueError("git-budget")
    started = time.monotonic()
    try:
        return subprocess.run(command, input=input, stdout=output if output is not None else subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=timeout, env=env, check=False)
    except subprocess.TimeoutExpired:
        if budget is not None:
            raise ValueError("git-budget") from None
        raise
    finally:
        if budget is not None:
            budget[0] -= time.monotonic() - started


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("finish-evidence-timeout")
    return remaining


def _status_names(raw):
    entries = raw.split(b"\0")
    tracked, untracked, staged_different = set(), set(), set()
    index = 0
    while index < len(entries):
        item = entries[index]
        index += 1
        if len(item) < 4:
            continue
        status, path = item[:2], os.fsdecode(item[3:])
        if status == b"??":
            untracked.add(path)
            continue
        if b"R" in status or b"C" in status:
            index += 1  # porcelain -z lists the old path next
        if b"D" not in status:
            tracked.add(path)
            if status[0:1] not in (b" ", b"?") and status[1:2] != b" ":
                staged_different.add(path)
    return tracked, untracked, staged_different


def _tree_entries(raw):
    found = {}
    for entry in raw.split(b"\0"):
        if not entry:
            continue
        metadata, path = entry.split(b"\t", 1)
        mode, kind, oid, *tail = metadata.split()
        if mode in (b"100644", b"100755") and kind == b"blob":
            size = int(tail[0]) if tail and tail[0].isdigit() else None
            found[os.fsdecode(path)] = (oid.decode("ascii"), size)
    return found


def _batch_blob_hashes(common, objects, deadline):
    objects = list(dict.fromkeys(oid for oid, size in objects if size is not None and size <= HASH_FILE_BYTES))
    if not objects:
        return {}
    with tempfile.TemporaryFile() as output:
        result = _git_read(common, ["cat-file", "--batch"], timeout=_remaining(deadline),
                           input=("\n".join(objects) + "\n").encode(), output=output)
        if result.returncode:
            raise ValueError("finish-batch-git-failed")
        output.seek(0)
        hashes = {}
        for expected in objects:
            header = output.readline(LINE_BYTES)
            fields = header.rstrip(b"\n").split()
            if len(fields) != 3 or fields[0].decode("ascii", "replace") != expected or fields[1] != b"blob":
                continue
            size = int(fields[2])
            if size > HASH_FILE_BYTES:
                raise ValueError("finish-blob-size-invalid")
            payload = output.read(size)
            if len(payload) != size or output.read(1) != b"\n":
                raise ValueError("finish-batch-truncated")
            hashes[expected] = hashlib.sha256(payload).hexdigest()
        return hashes


def finish_rows(route, node, commit, cwd, observation, *, root):
    """Capture direct work's result rows under the shared finish deadline."""
    deadline = time.monotonic() + FINISH_DEADLINE
    moment = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    source = route.get("source_commit")
    common = ((route.get("source_repository") or {}).get("git_common_dir") or {}).get("path")
    locations = route.get("repository_paths") or {}
    canonical_top = locations.get("primary_top")
    checkout = locations.get("checkout_top") or route.get("cwd") or cwd
    base_row = {"path": str(cwd or route.get("cwd")), "version": {"kind": "unknown"},
                "observed_commit": commit, "source": "finish-result-selection", "finished_at": moment}
    scope = node.get("write_scope") or []
    if "target-artifact" not in scope:
        if not common or not commit:
            return [{**base_row, "role": "changed", "unit": "folder", "observed": "finish"}]
        committed = not observation.get("tracked_dirt") and "unchanged-starting-tree" not in observation.get("warnings", [])
        row = {**base_row, "path": canonical_top or checkout, "repository": os.path.realpath(common),
               "role": "deliverable", "unit": "repository", "kind": "code", "observed": "finish",
               "artifact_id": artifact_identity.IdAllocator().allocate("artifact"), "prior": {"commit": source}}
        if committed:
            row["version"] = {"kind": "commit", "value": commit, "source": "finish"}
        else:
            row["note"] = "dirty"
        if not canonical_top:
            row["note"] = [row["note"], "location-unverified"] if row.get("note") else "location-unverified"
        return [row]
    try:
        start_path = Path(root) / ".runtime/inline-finish/v1" / route["route_id"] / "start-files.json"
        try:
            start = json.loads(_read_regular(start_path, limit=4 * 1024 * 1024))
            start_rows = {row["path"]: row for row in start["files"] if isinstance(row, dict) and isinstance(row.get("path"), str)}
            sampled = bool(start.get("truncated"))
        except (OSError, ValueError, KeyError, TypeError, artifact_journal.JournalError):
            start_rows, sampled = None, True
        tracked, untracked, staged, changed = set(), set(), set(), set()
        head_tree, source_tree, blob_hashes = {}, {}, {}
        if common and commit and source:
            diff = _git_read(common, ["diff", "--name-status", "-z", "--no-textconv", "--no-ext-diff",
                                      "--no-renames", source, commit], timeout=_remaining(deadline))
            # Two questions: a rename may pair with an artifact, so only the untracked listing leaves those out.
            questions = (["ls-files", "-z", "--others", "--exclude-standard", *_OUTSIDE_ARTIFACTS],
                         ["status", "--porcelain=v1", "-z", "--untracked-files=no"])
            listed, status = [subprocess.run(
                ["git", "-C", str(checkout), *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=_remaining(deadline),
                env={**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""}, check=False)
                for args in questions]
            if diff.returncode or listed.returncode or status.returncode:
                raise ValueError("finish-git-failed")
            values = diff.stdout.split(b"\0")
            changed = {os.fsdecode(values[i + 1]) for i in range(0, len(values) - 1, 2)
                       if values[i] in (b"M", b"A", b"T")}
            tracked, _, staged = _status_names(status.stdout)
            untracked = {os.fsdecode(name) for name in listed.stdout.split(b"\0") if name}
            current_rows = []
            if start_rows is not None:
                for name in sorted(untracked):
                    path = Path(checkout) / name
                    if not _project_result_path(path, Path(root)):
                        continue
                    try:
                        info = path.lstat()
                        if not stat.S_ISREG(info.st_mode):
                            continue
                        digest = hashlib.sha256(_read_regular(path, limit=HASH_FILE_BYTES)).hexdigest() if info.st_size <= HASH_FILE_BYTES else None
                        current_rows.append({"path": name, "size": info.st_size, "mtime_ns": info.st_mtime_ns, "sha256": digest})
                    except (OSError, ValueError, artifact_journal.JournalError):
                        raise ValueError("finish-untracked-unreadable")
        else:
            current_rows, now_truncated = _capture_inventory(route["cwd"], root, git=False, deadline=deadline)
            sampled = bool(sampled or now_truncated)
        new_changed, unverified = set(), 0
        if start_rows is not None:
            for row in current_rows:
                before = start_rows.get(row["path"])
                if before is None:
                    if sampled is not True:
                        new_changed.add(row["path"])
                elif before.get("sha256") and row.get("sha256"):
                    if before["sha256"] != row["sha256"]:
                        new_changed.add(row["path"])
                elif (before.get("size"), before.get("mtime_ns")) != (row.get("size"), row.get("mtime_ns")):
                    new_changed.add(row["path"])
                else:
                    unverified += 1
        names = sorted(changed | tracked | new_changed)
        names = [name for name in names if _project_result_path(Path(checkout) / name, Path(root))]
        selected, dropped = names[:CANDIDATES_PER_TURN], max(0, len(names) - CANDIDATES_PER_TURN)
        if common and commit and source and selected:
            head = _git_read(common, ["ls-tree", "-z", "-l", commit, "--", *selected], timeout=_remaining(deadline))
            previous = _git_read(common, ["ls-tree", "-z", "-l", source, "--", *selected], timeout=_remaining(deadline))
            if head.returncode or previous.returncode:
                raise ValueError("finish-tree-git-failed")
            head_tree, source_tree = _tree_entries(head.stdout), _tree_entries(previous.stdout)
            blob_hashes = _batch_blob_hashes(common, [*head_tree.values(), *source_tree.values()], deadline)
        rows = []
        for name in selected:
            raw_path = Path(checkout if common else route["cwd"]) / name
            try:
                data = _read_regular(raw_path, limit=HASH_FILE_BYTES)
                digest = hashlib.sha256(data).hexdigest()
            except (OSError, ValueError, artifact_journal.JournalError):
                digest = None
            head_blob = head_tree.get(name)
            head_hash = blob_hashes.get(head_blob[0]) if head_blob else None
            version = ({"kind": "blob", "value": head_blob[0], "commit": commit, "sha256": digest, "source": "commit-tree"}
                       if digest and head_blob and digest == head_hash else
                       {"kind": "sha256", "value": digest, "sha256": digest, "source": "finish"} if digest
                       else {"kind": "unknown"})
            row = {**base_row, "path": str(Path(canonical_top) / name) if common and canonical_top else str(raw_path),
                   "version": version, "role": "candidate", "unit": "file", "kind": "document",
                   "observed": "finish", "artifact_id": artifact_identity.IdAllocator().allocate("artifact")}
            if common:
                row["declared_path"] = str(raw_path)
                notes = ([] if digest and head_hash == digest else ["dirty"]) + (["staged-differs"] if name in staged else [])
                if not canonical_top:
                    notes.append("location-unverified")
                if notes:
                    row["note"] = notes[0] if len(notes) == 1 else notes
            previous_blob = source_tree.get(name)
            prior = blob_hashes.get(previous_blob[0]) if previous_blob else None
            if prior:
                row["prior"] = {"sha256": prior}
            rows.append(row)
        rows.append({**base_row, "path": str(route["cwd"]), "role": "changed", "unit": "folder", "observed": "finish",
                     "coverage": {"unverified_existing": unverified, "sampled": sampled, "dropped": dropped, "failed": False}})
        _remaining(deadline)
        return rows
    except (OSError, ValueError, KeyError, TypeError, TimeoutError, subprocess.SubprocessError, artifact_journal.JournalError):
        return [{**base_row, "coverage": {"failed": True}}]


if __name__ == "__main__":
    raise SystemExit(main())
