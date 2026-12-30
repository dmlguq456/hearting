#!/usr/bin/env python3
"""Read-only audit of raw data that piled up inside artifact folders.

Streams every audited root without following links, groups per-sample dumps
into one candidate per directory, hashes candidates, writes a move list, and
measures an allow-listed set of remote reads.  It never moves, deletes or
creates anything outside its two write roots (`--raw-out` for bulk lists,
`--report-out` for reports); both are checked against the audited roots first.

Stdlib only.  `classify` is also the cheap per-file check the checkpoint and
the seal use for the storage-time warning.
"""
from __future__ import annotations

import argparse
import ast
import datetime
import glob
import gzip
import hashlib
import importlib.util
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import time
import urllib.parse
import zlib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple

import artifact_directory_bundle
import artifact_nofollow

SCHEMA = "hearting-raw-audit/v1"
REPORT_FOLDERS = (".agent_reports", ".claude_reports")
CHUNK_BYTES = 1024 * 1024
REFERENCE_FILE_BYTES = 2 * 1024 * 1024
REFERENCE_MAX_FILES = 400
EVIDENCE_HEAD_BYTES = 4096

RAW_SUFFIXES = {
    ".wav": "audio", ".flac": "audio", ".mat": "array", ".npy": "array", ".npz": "array",
    ".h5": "array", ".hdf5": "array", ".pt": "weights", ".pth": "weights", ".ckpt": "weights",
    ".safetensors": "weights", ".bin": "binary", ".pkl": "binary",
}
KEEP_SUFFIXES = frozenset({".json", ".yaml", ".yml", ".csv", ".md", ".html", ".png", ".pdf", ".txt", ".tsv"})
EXAMPLE_DIRS = ("figures", "examples", "samples", "audio")
RAW_PATH_PARTS = ("ckpt", "checkpoints")

# Origin: agent-config integrations/onedrive-bisync/artifact-backup.sh (the
# `rclone sync` filter list and --max-size).  Copied so the audit can split NAS
# totals into "would be backed up" and "never uploaded".
BACKUP_EXCLUDED_DIRS = frozenset({"__pycache__", ".git", "node_modules", ".pytest_cache"})
BACKUP_OUTPUT_SUBDIRS = frozenset({"wav", "vad", "doa"})
BACKUP_MAX_SIZE = 2 * 1024 ** 3

# Remote reads this module may issue.  Anything else is refused before a
# command string exists.
ALLOWED_RCLONE_VERBS = frozenset({"lsf", "size", "about", "version"})
_LSF_LIST_FLAGS = "-R --files-only --format ps --separator $'\\t'"
_LSF_DIR_FLAGS = "-R --dirs-only --max-depth 2"
_VERB_FLAGS = {"lsf-files": ("lsf", _LSF_LIST_FLAGS), "lsf-dirs": ("lsf", _LSF_DIR_FLAGS),
               "size": ("size", "--json"), "about": ("about", "--json"), "version": ("version", "")}


class AuditError(RuntimeError):
    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class Thresholds:
    large_file_bytes: int = 32 * 1024 * 1024
    group_files: int = 2000
    group_bytes: int = 256 * 1024 * 1024
    recent_seconds: float = 3600.0

    @classmethod
    def defaults(cls) -> "Thresholds":
        """Start values come from the checkpoint limits so the two never drift."""
        try:
            import artifact_producer_interim as interim
            limits = interim.CheckpointLimits()
            return cls(large_file_bytes=limits.max_file_bytes, group_files=limits.max_files,
                       group_bytes=limits.max_total_bytes)
        except Exception:  # noqa: BLE001 - the audit must work without producer modules
            return cls()


# ---------------------------------------------------------------- classification

def _is_checkpoint_dir(name: str) -> bool:
    """A folder a run opens again as a whole to go on training."""
    return name == "ckpt" or name.startswith("checkpoints")


def classify(rel: str, size: int = 0) -> Optional[str]:
    """Raw-candidate kind of one relative path, "keep" for tables and reports, else None.

    `size` is accepted so callers pass what they already stat; the kind never
    depends on it.  A `.jsonl` is "jsonl": it counts only inside a grouped
    accumulation and is never a candidate on its own.
    """
    parts = rel.split("/")
    name = parts[-1].lower()
    suffix = os.path.splitext(name)[1]
    if suffix in RAW_SUFFIXES:
        return RAW_SUFFIXES[suffix]
    if suffix == ".jsonl":
        return "jsonl"
    dirs = parts[:-1]
    if any(map(_is_checkpoint_dir, dirs)):
        return "checkpoint"
    if suffix in KEEP_SUFFIXES:
        return "keep"
    if _per_sample_output(parts):
        return "per-sample"
    return None


def _per_sample_output(parts: Sequence[str]) -> bool:
    for index, part in enumerate(parts[:-1]):
        if part == "outputs" and index + 3 < len(parts) and parts[index + 3] in BACKUP_OUTPUT_SUBDIRS:
            return True
    return False


def is_candidate_kind(kind: Optional[str]) -> bool:
    return kind not in (None, "keep")


def in_example_dir(rel: str) -> bool:
    parts = rel.split("/")[:-1]
    return any(part in EXAMPLE_DIRS or part.startswith("report") for part in parts)


def warning_line(files: int, total_bytes: int, largest: Optional[str], largest_bytes: int = 0,
                 thresholds: Optional[Thresholds] = None) -> Optional[str]:
    """One short line when raw candidates in an artifact folder cross a threshold; else None."""
    th = thresholds or Thresholds.defaults()
    if files < th.group_files and total_bytes < th.group_bytes and largest_bytes < th.large_file_bytes:
        return None
    shown = f", largest {largest}" if largest else ""
    return (f"raw data in artifacts: {files} files, {total_bytes} bytes{shown}; "
            "use raw_data_dir (AGENT_RAW_DATA_DIR) for raw output")


def backup_eligible(rel: str, size: int, is_link: bool = False, max_size: int = BACKUP_MAX_SIZE) -> bool:
    """Whether artifact-backup.sh would upload this file (its exclude list, --max-size, --skip-links)."""
    if is_link or size > max_size:
        return False
    parts = rel.split("/")
    if parts[0] == ".runtime" or parts[-1].endswith(".lock"):
        return False
    dirs = parts[:-1]
    if any(part in BACKUP_EXCLUDED_DIRS for part in dirs):
        return False
    for index, part in enumerate(dirs[:-1]):
        if part == "scratch" and dirs[index + 1].startswith("pytest-"):
            return False
    for index, part in enumerate(parts[:-1]):
        if part == "artifacts" and index + 1 < len(parts) - 1 and parts[index + 1] == "experiments":
            for j in range(index + 2, len(parts)):
                if parts[j] == "outputs" and j + 3 < len(parts) and parts[j + 3] in BACKUP_OUTPUT_SUBDIRS:
                    return False
    return True


# ---------------------------------------------------------------- roots and aliases

def discover_roots(parent: Any) -> List[str]:
    """`<parent>/*/{.agent_reports,.claude_reports}` names that exist (links included)."""
    found = []
    base = os.fspath(parent)
    try:
        names = sorted(os.listdir(base))
    except OSError:
        return found
    for name in names:
        for folder in REPORT_FOLDERS:
            path = os.path.join(base, name, folder)
            if os.path.isdir(path):
                found.append(path)
    return found


def alias_map(roots: Iterable[Any]) -> List[Dict[str, Any]]:
    """Group root names by physical directory: `stat -L` identity -> physical root and its aliases."""
    groups: Dict[Tuple[int, int], Dict[str, Any]] = {}
    order: List[Tuple[int, int]] = []
    for root in roots:
        name = os.path.abspath(os.fspath(root))
        try:
            info = os.stat(name)
        except OSError:
            groups.setdefault((-1, hash(name)), {"physical": name, "aliases": [name], "project": project_of(name),
                                                  "error": "not-found"})
            order.append((-1, hash(name)))
            continue
        key = (info.st_dev, info.st_ino)
        physical = os.path.realpath(name)
        if key not in groups:
            groups[key] = {"physical": physical, "aliases": [], "project": project_of(physical), "device": info.st_dev}
            order.append(key)
        if name not in groups[key]["aliases"]:
            groups[key]["aliases"].append(name)
    return [groups[key] for key in dict.fromkeys(order)]


def project_of(physical_root: str) -> str:
    """The project is the directory holding the report folder (same rule as raw_data_dir)."""
    return os.path.basename(os.path.dirname(os.path.abspath(physical_root)))


def check_write_roots(raw_out: Any, report_out: Any, groups: Sequence[Mapping[str, Any]],
                      db_root: Optional[Any] = None) -> Tuple[str, str]:
    """Refuse a write root inside an audited root or an audited project's move destination."""
    forbidden = [os.path.realpath(g["physical"]) for g in groups]
    if db_root:
        forbidden += [os.path.join(os.path.realpath(g.get("db_root") or os.fspath(db_root)), g["project"])
                      for g in groups]
    resolved = []
    for label, value in (("raw-out", raw_out), ("report-out", report_out)):
        path = os.path.realpath(os.fspath(value))
        for prefix in forbidden:
            if path == prefix or path.startswith(prefix + os.sep):
                raise AuditError("write-root-refused", f"{label} {path} is inside {prefix}")
        resolved.append(path)
    return resolved[0], resolved[1]


# ---------------------------------------------------------------- streaming walk

def _scan_entries(root_fd: int, parts: Sequence[str]) -> Iterator[Tuple[str, Optional[os.stat_result], Optional[OSError]]]:
    """Entries of one directory opened without following links; the fd closes when the iterator ends."""
    fd = artifact_nofollow.open_relative(root_fd, list(parts)) if parts else os.dup(root_fd)
    try:
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            raise NotADirectoryError(os.sep.join(parts))
        with os.scandir(fd) as entries:
            for entry in entries:
                try:
                    yield entry.name, entry.stat(follow_symlinks=False), None
                except OSError as exc:
                    yield entry.name, None, exc
    finally:
        os.close(fd)


class _Frame:
    __slots__ = ("parts", "subdirs", "files", "bytes", "res_files", "res_bytes", "res_kinds", "res_recent",
                 "raw_files", "raw_bytes", "ext", "groups", "unreadable", "links", "recent_raw", "raw_results")

    def __init__(self, parts: Tuple[str, ...]):
        self.parts = parts
        self.subdirs: List[str] = []
        self.files = self.bytes = self.res_files = self.res_bytes = self.res_recent = 0
        self.raw_files = self.raw_bytes = self.links = self.unreadable = self.recent_raw = 0
        self.res_kinds: Dict[str, List[int]] = {}
        self.ext: Dict[str, List[int]] = {}
        self.groups: List[str] = []
        self.raw_results = False  # a `raw-results` directory sits below this frame, outside any child group


def _add(table: Dict[str, List[int]], key: str, size: int) -> None:
    row = table.setdefault(key, [0, 0])
    row[0] += 1
    row[1] += size


class _References:
    """Same-cycle report text (md/html/json, bounded) for 'is this raw file referenced' checks."""

    def __init__(self, root_fd: int):
        self.root_fd = root_fd
        self.cycle: Optional[Tuple[str, ...]] = None
        self.text = ""

    def text_for(self, cycle_parts: Tuple[str, ...]) -> str:
        if cycle_parts != self.cycle:
            self.cycle, self.text = cycle_parts, self._load(cycle_parts)
        return self.text

    def _load(self, cycle_parts: Tuple[str, ...]) -> str:
        chunks: List[str] = []
        stack: List[Tuple[str, ...]] = [cycle_parts]
        files = 0
        while stack and files < REFERENCE_MAX_FILES:
            parts = stack.pop()
            try:
                entries = list(_scan_entries(self.root_fd, parts))
            except OSError:
                continue
            for name, info, _error in entries:
                if info is None:
                    continue
                if stat.S_ISDIR(info.st_mode) and name != "_internal" and len(parts) - len(cycle_parts) < 4:
                    stack.append(parts + (name,))
                elif (stat.S_ISREG(info.st_mode) and os.path.splitext(name)[1].lower() in (".md", ".html", ".json")
                      and info.st_size <= REFERENCE_FILE_BYTES and files < REFERENCE_MAX_FILES):
                    files += 1
                    try:
                        fd = artifact_nofollow.open_relative(self.root_fd, list(parts) + [name])
                        with os.fdopen(fd, "rb") as stream:
                            chunks.append(stream.read(REFERENCE_FILE_BYTES).decode("utf-8", "replace"))
                    except OSError:
                        continue
        return "\n".join(chunks)


def cycle_parts_of(rel_parts: Sequence[str]) -> Optional[Tuple[Tuple[str, ...], Tuple[str, ...]]]:
    """(cycle dir parts, parts below its `artifacts/`) for a cycle-layout path, else None."""
    if len(rel_parts) >= 4 and rel_parts[0] == "campaigns":
        for width in (3, 4):  # campaigns/<camp>/<cycle>  and  campaigns/<camp>/cycles/<cycle>
            if width == 4 and rel_parts[2] != "cycles":
                continue
            if len(rel_parts) > width and rel_parts[width] == "artifacts":
                return tuple(rel_parts[:width]), tuple(rel_parts[width + 1:])
    return None


def is_protected_example(rel: str, kind: Optional[str], refs: "_References") -> bool:
    """A non-jsonl file in a report example folder that a same-cycle report names: it is not a candidate.

    One rule for the scanner, the group member lists and the move list, so a group never carries a member the
    scanner left out."""
    if kind == "jsonl" or not in_example_dir(rel):
        return False
    split = cycle_parts_of(rel.split("/"))
    if split is None:
        return False
    text = refs.text_for(split[0])
    below = "/".join(split[1])
    return bool(below) and (below in text or os.path.basename(rel) in text)


def walk(root: Any, thresholds: Thresholds, *, event_sink: Optional[Callable[[Dict[str, Any]], None]] = None,
         candidate_sink: Optional[Callable[[Dict[str, Any]], None]] = None,
         file_sink: Optional[Callable[[str, int], None]] = None, now: Optional[float] = None,
         before_directory: Optional[Callable[[str], None]] = None) -> Dict[str, Any]:
    """Stream one physical root: per-directory aggregates, candidates, totals.  Rows are never retained."""
    root_path = os.path.abspath(os.fspath(root))
    now = time.time() if now is None else now
    event = event_sink or (lambda row: None)
    emit = candidate_sink or (lambda row: None)
    totals: Dict[str, Any] = {"root": root_path, "dirs": 0, "files": 0, "bytes": 0, "links": 0, "unreadable": 0,
                              "hardlink_duplicates": 0, "recent_files": 0, "raw": {}, "ext": {},
                              "backup": {"files": 0, "bytes": 0}, "never_uploaded": {"files": 0, "bytes": 0},
                              "candidates": {"files": 0, "groups": 0, "bytes": 0}, "protected_examples": 0}
    root_fd = artifact_nofollow.open_root(root_path)
    seen: set = set()
    refs = _References(root_fd)
    try:
        stack = [_Frame(())]
        _fill(stack[0], root_fd, thresholds, now, totals, event, emit, file_sink, seen, refs, before_directory)
        while stack:
            frame = stack[-1]
            if frame.subdirs:
                child = _Frame(frame.parts + (frame.subdirs.pop(),))
                _fill(child, root_fd, thresholds, now, totals, event, emit, file_sink, seen, refs, before_directory)
                stack.append(child)
                continue
            stack.pop()
            rel = "/".join(frame.parts)
            if frame.res_files >= thresholds.group_files or frame.res_bytes >= thresholds.group_bytes:
                emit({"id": rel or ".", "type": "group", "root": root_path, "rel": rel, "files": frame.res_files,
                      "bytes": frame.res_bytes, "kinds": frame.res_kinds, "recent": frame.res_recent,
                      "exclude": sorted(frame.groups), "raw_results": frame.raw_results})
                totals["candidates"]["groups"] += 1
                frame.raw_results = False
                totals["candidates"]["bytes"] += frame.res_bytes
                frame.groups = [rel]
                frame.res_files = frame.res_bytes = frame.res_recent = 0
                frame.res_kinds = {}
            event({"t": "dir", "rel": rel, "files": frame.files, "bytes": frame.bytes, "raw_files": frame.raw_files,
                   "raw_bytes": frame.raw_bytes, "links": frame.links, "unreadable": frame.unreadable,
                   "ext": frame.ext})
            if stack:
                parent = stack[-1]
                parent.res_files += frame.res_files
                parent.res_bytes += frame.res_bytes
                parent.res_recent += frame.res_recent
                for kind, (count, size) in frame.res_kinds.items():
                    row = parent.res_kinds.setdefault(kind, [0, 0])
                    row[0] += count
                    row[1] += size
                parent.groups.extend(frame.groups)
                parent.raw_results = parent.raw_results or frame.raw_results
    finally:
        os.close(root_fd)
    return totals


def _fill(frame: _Frame, root_fd: int, th: Thresholds, now: float, totals: Dict[str, Any],
          event: Callable, emit: Callable, file_sink: Optional[Callable], seen: set, refs: _References,
          before_directory: Optional[Callable[[str], None]]) -> None:
    rel_dir = "/".join(frame.parts)
    totals["dirs"] += 1
    if before_directory:
        before_directory(rel_dir)
    try:
        for name, info, error in _scan_entries(root_fd, frame.parts):
            rel = f"{rel_dir}/{name}" if rel_dir else name
            if info is None:
                frame.unreadable += 1
                totals["unreadable"] += 1
                event({"t": "unreadable", "rel": rel, "errno": getattr(error, "errno", None)})
                continue
            mode = info.st_mode
            if stat.S_ISLNK(mode):
                frame.links += 1
                totals["links"] += 1
                try:
                    target = os.readlink(os.path.join(totals["root"], rel))
                except OSError:
                    target = None
                event({"t": "link", "rel": rel, "target": target})
                continue
            if stat.S_ISDIR(mode):
                frame.subdirs.append(name)
                if name == "raw-results":
                    frame.raw_results = True
                continue
            if not stat.S_ISREG(mode):
                continue
            if info.st_nlink > 1:
                key = (info.st_dev, info.st_ino)
                if key in seen:
                    totals["hardlink_duplicates"] += 1
                    continue
                seen.add(key)
            _count_file(frame, rel, info, th, now, totals, emit, file_sink, refs)
    except OSError as exc:
        frame.unreadable += 1
        totals["unreadable"] += 1
        event({"t": "unreadable", "rel": rel_dir or ".", "errno": exc.errno, "directory": True})


def _count_file(frame: _Frame, rel: str, info: os.stat_result, th: Thresholds, now: float,
                totals: Dict[str, Any], emit: Callable, file_sink: Optional[Callable], refs: _References) -> None:
    size = info.st_size
    frame.files += 1
    frame.bytes += size
    totals["files"] += 1
    totals["bytes"] += size
    suffix = os.path.splitext(rel)[1].lower() or "(none)"
    _add(frame.ext, suffix, size)
    _add(totals["ext"], suffix, size)
    recent = now - info.st_mtime <= th.recent_seconds
    if recent:
        totals["recent_files"] += 1
    if backup_eligible(rel, size):
        totals["backup"]["files"] += 1
        totals["backup"]["bytes"] += size
        if file_sink:
            file_sink(rel, size)
    else:
        totals["never_uploaded"]["files"] += 1
        totals["never_uploaded"]["bytes"] += size
    kind = classify(rel, size)
    if not is_candidate_kind(kind):
        return
    if is_protected_example(rel, kind, refs):
        totals["protected_examples"] += 1
        return
    frame.raw_files += 1
    frame.raw_bytes += size
    _add(totals["raw"], kind, size)
    if kind != "jsonl" and size >= th.large_file_bytes:
        emit({"id": rel, "type": "file", "root": totals["root"], "rel": rel, "bytes": size, "kind": kind,
              "recent": recent, "mtime_ns": info.st_mtime_ns})
        totals["candidates"]["files"] += 1
        totals["candidates"]["bytes"] += size
        return
    frame.res_files += 1
    frame.res_bytes += size
    frame.res_recent += 1 if recent else 0
    _add(frame.res_kinds, kind, size)


def iter_group_files(root: Any, rel: str, exclude: Sequence[str], th: Thresholds) -> Iterator[Tuple[str, int]]:
    """Candidate member files of a group directory: below `rel`, outside child groups, under the large-file size.

    Report examples that a same-cycle report names are left out, by the scanner's own rule."""
    root_path = os.path.abspath(os.fspath(root))
    skip = set(exclude)
    root_fd = artifact_nofollow.open_root(root_path)
    refs = _References(root_fd)
    try:
        stack: List[Tuple[str, ...]] = [tuple(p for p in rel.split("/") if p)]
        seen: set = set()
        while stack:
            parts = stack.pop()
            here = "/".join(parts)
            if here in skip:
                continue
            for name, info, _error in _scan_entries(root_fd, parts):
                child = f"{here}/{name}" if here else name
                if info is None or stat.S_ISLNK(info.st_mode):
                    continue
                if stat.S_ISDIR(info.st_mode):
                    stack.append(parts + (name,))
                elif stat.S_ISREG(info.st_mode):
                    if info.st_nlink > 1:
                        key = (info.st_dev, info.st_ino)
                        if key in seen:
                            continue
                        seen.add(key)
                    kind = classify(child, info.st_size)
                    if is_candidate_kind(kind) and not (kind != "jsonl" and info.st_size >= th.large_file_bytes):
                        if is_protected_example(child, kind, refs):
                            continue
                        yield child, info.st_size
    finally:
        os.close(root_fd)


# ---------------------------------------------------------------- content evidence

def content_evidence(root: Any, rel: str, kind: str = "file", limit: int = 3) -> List[Dict[str, Any]]:
    """Header facts of up to `limit` sample files (4 KiB heads); jsonl keeps key names only."""
    root_path = os.path.abspath(os.fspath(root))
    samples: List[str] = []
    root_fd = artifact_nofollow.open_root(root_path)
    try:
        if kind == "file":
            samples = [rel]
        else:
            for child, _size in iter_group_files(root_path, rel, (), Thresholds(large_file_bytes=1 << 62)):
                samples.append(child)
                if len(samples) >= limit:
                    break
        found = []
        for child in sorted(samples)[:limit]:
            found.append({"file": child, **_head_facts(root_fd, child)})
        return found
    finally:
        os.close(root_fd)


def _head_facts(root_fd: int, rel: str) -> Dict[str, Any]:
    try:
        fd = artifact_nofollow.open_relative(root_fd, rel.split("/"))
        with os.fdopen(fd, "rb") as stream:
            head = stream.read(EVIDENCE_HEAD_BYTES)
    except OSError as exc:
        return {"format": "unreadable", "errno": exc.errno}
    suffix = os.path.splitext(rel)[1].lower()
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        facts: Dict[str, Any] = {"format": "wav"}
        index = head.find(b"fmt ", 12)
        if index >= 0 and len(head) >= index + 24:
            channels = int.from_bytes(head[index + 10:index + 12], "little")
            rate = int.from_bytes(head[index + 12:index + 16], "little")
            facts.update(channels=channels, sample_rate=rate)
        return facts
    if head.startswith(b"MATLAB 5.0"):
        return {"format": "mat-v5", "header": head[:20].decode("ascii", "replace").strip()}
    if head.startswith(b"\x89HDF\r\n\x1a\n"):
        return {"format": "hdf5-or-mat-v7.3"}
    if head.startswith(b"\x93NUMPY"):
        facts = {"format": "npy"}
        try:
            length = int.from_bytes(head[8:10], "little") if head[6] == 1 else int.from_bytes(head[8:12], "little")
            start = 10 if head[6] == 1 else 12
            header = ast.literal_eval(head[start:start + length].decode("latin-1").strip())
            facts.update(dtype=str(header.get("descr")), shape=list(header.get("shape", ())))
        except (ValueError, SyntaxError, IndexError, AttributeError):
            facts["header"] = "unparsed"
        return facts
    if head.startswith(b"PK\x03\x04"):
        return {"format": "zip"}
    if head[:1] == b"\x80":
        return {"format": "pickle"}
    if suffix == ".jsonl":
        line = head.split(b"\n", 1)[0]
        try:
            record = json.loads(line.decode("utf-8", "replace"))
            return {"format": "jsonl", "keys": sorted(record) if isinstance(record, dict) else type(record).__name__}
        except ValueError:
            return {"format": "jsonl", "keys": "unparsed"}
    return {"format": "unknown", "head_hex": head[:8].hex()}


# ---------------------------------------------------------------- hashing

def _identity(info: os.stat_result) -> Tuple[int, int, int, int, int]:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def hash_file(root_fd: int, rel: str, on_chunk: Optional[Callable[[str], None]] = None) -> Tuple[str, int]:
    """SHA256 and size of one file; raises AuditError('changing') when it changed while read."""
    fd = artifact_nofollow.open_relative(root_fd, rel.split("/"))
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            raise AuditError("non-regular", rel)
        digest = hashlib.sha256()
        size = 0
        with os.fdopen(os.dup(fd), "rb") as stream:
            while True:
                chunk = stream.read(CHUNK_BYTES)
                if not chunk:
                    break
                digest.update(chunk)
                size += len(chunk)
                if on_chunk:
                    on_chunk(rel)
        after = os.fstat(fd)
        if _identity(before) != _identity(after) or size != after.st_size:
            raise AuditError("changing", rel)
        return digest.hexdigest(), size
    finally:
        os.close(fd)


class _GzipWriter(gzip.GzipFile):
    """Deterministic gzip (no name or time in the header) that also closes the file it wrote to."""

    def __init__(self, path: Path, mode: str):
        self._raw = open(path, mode)
        super().__init__(filename="", mode=mode, fileobj=self._raw, mtime=0)

    def close(self) -> None:
        try:
            super().close()
        finally:
            self._raw.close()


def _open_gz_write(path: Path, mode: str = "wb") -> gzip.GzipFile:
    return _GzipWriter(path, mode)


def _read_jsonl_gz(path: Path, on_truncated: Optional[Callable[[], None]] = None) -> Iterator[Dict[str, Any]]:
    """Rows of a gzip jsonl file.  With `on_truncated`, a cut-off or corrupt tail (a killed writer) ends the
    iteration after the complete rows and calls it once; without it the error is raised."""
    if on_truncated is None:
        with gzip.open(path, "rt", encoding="utf-8") as stream:
            for line in stream:
                if line.strip():
                    yield json.loads(line)
        return
    try:
        with gzip.open(path, "rt", encoding="utf-8") as stream:
            for line in stream:
                if line.strip():
                    try:
                        row = json.loads(line)
                    except ValueError:
                        on_truncated()
                        return
                    yield row
    except (EOFError, zlib.error, gzip.BadGzipFile, UnicodeDecodeError):
        on_truncated()


def _file_sha256(path: Path) -> Tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(CHUNK_BYTES), b""):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def hash_candidates(list_gz: Any, out_gz: Any, *, thresholds: Optional[Thresholds] = None, resume: bool = True,
                    deadline: Optional[float] = None, on_chunk: Optional[Callable[[str], None]] = None,
                    retry_not_hashed: bool = False) -> Dict[str, int]:
    """Hash every candidate in `list_gz`, appending one result line each; a rerun skips finished ids.

    Group members are written to `<out dir>/group-lists/<id>.jsonl.gz`; the result row carries the list file's
    own SHA256.  A deadline marks the rest `not-hashed: deadline`; with `retry_not_hashed` a rerun hashes those
    again (the newest row of an id wins in `move_list`).
    """
    th = thresholds or Thresholds.defaults()
    out = Path(out_gz)
    out.parent.mkdir(parents=True, exist_ok=True)
    done: set = set()
    mode = "wb"
    if resume and out.exists():
        try:
            cut: List[bool] = []
            kept = list(_read_jsonl_gz(out, on_truncated=lambda: cut.append(True)))
            if cut:
                # A killed run left a cut-off tail: keep the complete rows, drop the rest, then append to them.
                partial = out.with_name(out.name + ".partial")
                with _open_gz_write(partial) as sink:
                    for row in kept:
                        sink.write((json.dumps(row, sort_keys=True) + "\n").encode("utf-8"))
                os.replace(partial, out)
            latest = {row["id"] + "\0" + row["root"]: row["status"] for row in kept}
            done = {key for key, status in latest.items()
                    if not (retry_not_hashed and str(status).startswith("not-hashed"))}
            mode = "ab"
        except (OSError, KeyError, TypeError):
            done, mode = set(), "wb"
    counts: Dict[str, int] = {}
    fds: Dict[str, int] = {}
    try:
        with _open_gz_write(out, mode) as sink:
            for row in _read_jsonl_gz(Path(list_gz)):
                key = row["id"] + "\0" + row["root"]
                if key in done:
                    continue
                result = {"id": row["id"], "root": row["root"], "type": row["type"]}
                if deadline is not None and time.monotonic() > deadline:
                    result["status"] = "not-hashed: deadline"
                else:
                    root_fd = fds.get(row["root"])
                    if root_fd is None:
                        try:
                            root_fd = fds[row["root"]] = artifact_nofollow.open_root(row["root"])
                        except OSError as exc:
                            root_fd = None
                            result["status"] = "unreadable"
                            result["errno"] = exc.errno
                    if root_fd is not None:
                        _hash_row(row, result, root_fd, out.parent, th, deadline, on_chunk)
                counts[result["status"]] = counts.get(result["status"], 0) + 1
                sink.write((json.dumps(result, sort_keys=True) + "\n").encode("utf-8"))
    finally:
        for fd in fds.values():
            os.close(fd)
    return counts


def _hash_row(row: Mapping[str, Any], result: Dict[str, Any], root_fd: int, out_dir: Path, th: Thresholds,
              deadline: Optional[float], on_chunk: Optional[Callable[[str], None]]) -> None:
    try:
        if row["type"] == "file":
            sha, size = hash_file(root_fd, row["rel"], on_chunk)
            result.update(status="ok", sha256=sha, bytes=size)
            return
        lists = out_dir / "group-lists"
        lists.mkdir(parents=True, exist_ok=True)
        name = hashlib.sha256((row["root"] + "\0" + row["id"]).encode("utf-8")).hexdigest()[:24]
        target = lists / f"{name}.jsonl.gz"
        temp = lists / f"{name}.jsonl.gz.partial"
        files = total = 0
        status = "ok"
        with _open_gz_write(temp) as sink:
            for rel, _size in iter_group_files(row["root"], row["rel"], row.get("exclude", ()), th):
                if deadline is not None and time.monotonic() > deadline:
                    status = "not-hashed: deadline"
                    break
                try:
                    sha, size = hash_file(root_fd, rel, on_chunk)
                except AuditError as exc:
                    sink.write((json.dumps({"rel": rel, "status": exc.code}) + "\n").encode("utf-8"))
                    status = "changing" if status == "ok" else status
                    continue
                except OSError as exc:
                    sink.write((json.dumps({"rel": rel, "status": "unreadable", "errno": exc.errno}) + "\n").encode("utf-8"))
                    status = "unreadable" if status == "ok" else status
                    continue
                files += 1
                total += size
                sink.write((json.dumps({"rel": rel, "sha256": sha, "bytes": size}, sort_keys=True) + "\n").encode("utf-8"))
        if status == "not-hashed: deadline":
            os.unlink(temp)
            result["status"] = status
            return
        os.replace(temp, target)
        list_sha, list_size = _file_sha256(target)
        result.update(status=status, sha256=list_sha, bytes=total, files=files, list_file=str(target),
                      list_bytes=list_size)
    except AuditError as exc:
        result["status"] = exc.code
    except OSError as exc:
        result["status"] = "unreadable"
        result["errno"] = exc.errno


# ---------------------------------------------------------------- bundles and the cycles that read them

READER_SUFFIXES = frozenset({".md", ".html", ".json", ".yaml", ".yml", ".toml", ".py", ".sh", ".txt"})
CONFIG_SUFFIXES = frozenset({".yaml", ".yml", ".toml"})
READER_FILE_BYTES = 8 * 1024 * 1024      # head read of one text file
READER_RAW_FILE_BYTES = 1024 * 1024      # the same inside raw data: a list there names its sources from the start
READER_THREADS = 8                       # waiting for the file server; more of them only raise the machine's load
HASH_NEAR_BYTES = 300                    # a SHA-256 this close to a path counts as written with it

_CYCLE_REF = re.compile(rb"/(artifacts|_internal)(?![A-Za-z0-9_.\-])([^\s\"'`<>|()\[\]{},;\\]*)")
_NAME_TAIL = re.compile(rb"[^/\s\"'`<>|()\[\]{},;\\=:]+$")
_HEX64 = re.compile(rb"(?<![0-9a-f])[0-9a-f]{64}(?![0-9a-f])")


def cycle_dir_of(rel_parts: Sequence[str], is_dir: bool = True) -> Optional[Tuple[str, ...]]:
    """Cycle dir parts of any path at or below a cycle (its `artifacts/` or `_internal/`), else None."""
    if len(rel_parts) < 3 or rel_parts[0] != "campaigns":
        return None
    width = 4 if rel_parts[2] == "cycles" else 3
    if len(rel_parts) > width or (is_dir and len(rel_parts) == width):
        return tuple(rel_parts[:width])
    return None


def _raw_tree_of(rel_parts: Sequence[str]) -> Optional[str]:
    """Outermost `raw-results` or checkpoint folder in a directory path, else None."""
    for index, part in enumerate(rel_parts):
        if part == "raw-results" or _is_checkpoint_dir(part):
            return "/".join(rel_parts[:index + 1])
    return None


def bundle_of(rel: str, is_dir: bool, described: Iterable[str] = ()) -> str:
    """Path of the bundle a candidate is asked about with: the described folder, else the outermost raw-results
    or checkpoint folder, else the group folder itself or the folder that holds the file."""
    folder = rel if is_dir else os.path.dirname(rel)
    for path in described:
        if rel == path or rel.startswith(path + "/"):
            return path
    return _raw_tree_of(folder.split("/")) or folder


def _scan_dir_rows(scan_dirs_gz: Path, roots: Sequence[str]) -> Iterator[Tuple[str, Dict[str, Any]]]:
    """(root, directory row) of a finished scan.  A root's rows end with the row of the root itself (`rel` "")."""
    index = 0
    for row in _read_jsonl_gz(scan_dirs_gz):
        if row.get("t") != "dir":
            continue
        if index >= len(roots):
            raise AuditError("scan-roots-mismatch", str(scan_dirs_gz))
        yield roots[index], row
        if row["rel"] == "":
            index += 1
    if index != len(roots):
        raise AuditError("scan-roots-mismatch", str(scan_dirs_gz))


class _Readers:
    """Which other cycles of one report root name a bundle, by path or by hash.

    Only the folders the scan found text in are opened, a few at a time, and only the head of each file is held.
    A bundle nobody names in text can still be read by code that leaves no trace: this is a lower bound."""

    def __init__(self, root: str, bundles: Iterable[str], hashes: Mapping[str, Iterable[str]]):
        self.root = root
        self.bundles = set(bundles)
        self.hashes = {sha.encode("ascii"): frozenset(owners) for sha, owners in hashes.items()}
        self.below: Dict[str, List[str]] = {}
        self.cycles: Dict[bytes, List[str]] = {}
        for bundle in sorted(self.bundles):
            parts = bundle.split("/")
            for end in range(1, len(parts)):
                self.below.setdefault("/".join(parts[:end]), []).append(bundle)
            cycle = cycle_dir_of(parts)
            if cycle and "/".join(cycle) not in self.cycles.setdefault(cycle[-1].encode("utf-8"), []):
                self.cycles[cycle[-1].encode("utf-8")].append("/".join(cycle))
        self.found: Dict[str, Dict[str, Dict[str, Any]]] = {}
        self.last_write: Dict[str, float] = {}
        self.cycle_only: Dict[str, set] = {}
        self.links: Dict[str, set] = {}     # bundle -> bundles whose own text names it
        self.coverage = {"files": 0, "bytes": 0, "head_only_files": 0, "sample_folders_skipped": 0, "unreadable": 0}

    def named(self, cycle: str, below: str) -> List[str]:
        """Bundles a path below `cycle` names: the one it is in, and the ones it is a parent folder of."""
        path = f"{cycle}/{below}"
        hits = list(self.below.get(path, ()))
        parts = path.split("/")
        for end in range(len(parts), 0, -1):
            owner = "/".join(parts[:end])
            if owner not in self.bundles:
                continue
            if end == len(parts) or _raw_tree_of(owner.split("/")):
                hits.append(owner)
            elif is_candidate_kind(classify(path)):
                hits.append(owner)
            elif not _is_whole_cycle(owner) and not os.path.splitext(parts[-1])[1]:
                hits.append(owner)          # a folder inside a group; a report or script there is not raw data
            break
        return hits

    def paths_in(self, data: bytes, own: str) -> Tuple[Dict[Tuple[str, str], List[int]], set, set]:
        """{(other cycle, path below it): [mentions, with a hash beside]}, hashes no path carries, cycles named whole."""
        counts: Dict[Tuple[str, str], List[int]] = {}
        beside: set = set()
        whole: set = set()
        for match in _CYCLE_REF.finditer(data):
            tail = _NAME_TAIL.search(data, max(0, match.start() - 255), match.start())
            cycles = self.cycles.get(tail.group()) if tail else None
            if not cycles:
                continue
            near = _HEX64.search(data, match.end(), match.end() + HASH_NEAR_BYTES) \
                or _HEX64.search(data, max(0, match.start() - HASH_NEAR_BYTES), match.start())
            if near:
                beside.add(near.group())
            below = _clean_ref(match.group(1) + match.group(2))
            for cycle in cycles:
                if cycle == own:
                    continue
                if below is None:
                    whole.add(cycle)
                    continue
                slot = counts.setdefault((cycle, below), [0, 0])
                slot[0] += 1
                slot[1] += 1 if near else 0
        lone = {sha for sha in _HEX64.findall(data) if sha in self.hashes} - beside if self.hashes else set()
        return counts, lone, whole

    def resolve(self, counts: Mapping[Tuple[str, str], Sequence[int]], lone: Iterable[bytes],
                own: str) -> Dict[str, List[int]]:
        """{bundle: [mentions, mentions with a hash]} of what `paths_in` found."""
        found: Dict[str, List[int]] = {}
        for (cycle, below), (count, hashed) in counts.items():
            for bundle in self.named(cycle, below):
                slot = found.setdefault(bundle, [0, 0])
                slot[0] += count
                slot[1] += hashed
        for sha in lone:
            owners = self.hashes[sha]
            if any(owner.startswith(own + "/") for owner in owners):
                continue                    # the reader has its own copy of that content
            for bundle in owners:
                slot = found.setdefault(bundle, [0, 0])
                slot[0] += 1
                slot[1] += 1
        return found

    def _read_folder(self, root_fd: int, rel: str, own: str):
        rows, stats = [], dict.fromkeys(self.coverage, 0)
        newest = 0.0
        limit = READER_RAW_FILE_BYTES if _raw_tree_of(rel.split("/")) else READER_FILE_BYTES
        try:
            fd = artifact_nofollow.open_relative(root_fd, rel.split("/"))
        except OSError:
            stats["unreadable"] += 1
            return own, rows, stats, newest
        try:
            with os.scandir(fd) as entries:
                names = [e.name for e in entries if os.path.splitext(e.name)[1].lower() in READER_SUFFIXES
                         and e.is_file(follow_symlinks=False)]
            for name in names:
                try:
                    with os.fdopen(artifact_nofollow.open_relative(fd, [name]), "rb") as stream:
                        info = os.fstat(stream.fileno())
                        newest = max(newest, info.st_mtime)
                        data = stream.read(limit)
                except OSError:
                    stats["unreadable"] += 1
                    continue
                stats["files"] += 1
                stats["bytes"] += len(data)
                stats["head_only_files"] += 1 if info.st_size > limit else 0
                counts, lone, whole = self.paths_in(data, own)
                found = self.resolve(counts, lone, own)
                if found or whole:
                    rows.append((name, os.path.splitext(name)[1].lower(), found, whole))
        except OSError:
            stats["unreadable"] += 1
        finally:
            os.close(fd)
        return own, rows, stats, newest

    def read(self, folders: Sequence[str]) -> None:
        root_fd = artifact_nofollow.open_root(self.root)
        try:
            with ThreadPoolExecutor(READER_THREADS) as pool:
                jobs = [(rel, "/".join(cycle_dir_of(rel.split("/")) or ())) for rel in folders]
                for (rel, _cycle), (own, rows, stats, newest) in zip(
                        jobs, pool.map(lambda job: self._read_folder(root_fd, *job), jobs)):
                    for key, value in stats.items():
                        self.coverage[key] += value
                    self.last_write[own] = max(self.last_write.get(own, 0.0), newest)
                    inside = bundle_of(rel, True)
                    for name, suffix, found, whole in rows:
                        for cycle in whole:
                            self.cycle_only.setdefault(cycle, set()).add(own)
                        for bundle, (count, hashed) in found.items():
                            entry = self.found.setdefault(bundle, {}).setdefault(
                                own, {"cycle": own, "count": 0, "with_hash": 0, "config": 0, "example": f"{rel}/{name}"})
                            if inside in self.bundles:
                                self.links.setdefault(bundle, set()).add(inside)
                            entry["count"] += count
                            entry["with_hash"] += hashed
                            entry["config"] += count if suffix in CONFIG_SUFFIXES else 0
        finally:
            os.close(root_fd)


def _is_whole_cycle(path: str) -> bool:
    """A folder that is a cycle, its `artifacts/`, or something above: too wide for a mere folder path to mean it."""
    parts = path.split("/")
    cycle = cycle_dir_of(parts)
    return cycle is None or len(parts) == len(cycle) or _clean_ref("/".join(parts[len(cycle):]).encode("utf-8")) is None


def _clean_ref(raw: bytes) -> Optional[str]:
    """A cycle-relative path as text wrote it, without link and sentence leftovers; None when it names no folder
    below the cycle's own `artifacts/`."""
    text = raw.decode("utf-8", "replace")
    text = re.split(r"[#?]", text, maxsplit=1)[0]
    if "%" in text:
        text = urllib.parse.unquote(text)
    text = re.sub(r"(:\d+)+(-\d+)?$", "", text).rstrip(".:")
    parts: List[str] = []
    for part in text.split("/"):
        if "*" in part or part == "..":
            break
        if part not in ("", "."):
            parts.append(part)
    if not parts or parts[-1] in ("artifacts", "_internal", "executions") or parts[-1].startswith("cyc_"):
        return None
    return "/".join(parts)


# ---------------------------------------------------------------- move list

def _declared_outputs(root: str, cycle_rel: Tuple[str, ...]) -> Tuple[List[str], int]:
    """Declared output prefixes of a cycle's routes, and how many routes could not be resolved."""
    cycle = Path(root, *cycle_rel)
    try:
        manifest = json.loads((cycle / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [], 0
    declared: List[str] = []
    unresolved = 0
    for route in manifest.get("routes") or []:
        route_id = route.get("route_id") if isinstance(route, dict) else None
        record = Path(root, ".runtime", "routes", f"{route_id}.json") if route_id else None
        try:
            data = json.loads(record.read_text(encoding="utf-8")) if record else None
        except (OSError, ValueError):
            data = None
        if not isinstance(data, dict):
            unresolved += 1
            continue
        for node in data.get("nodes") or []:
            for output in (node.get("outputs") or []) if isinstance(node, dict) else []:
                if isinstance(output, str) and output:
                    declared.append(output.strip("/"))
    return declared, unresolved


def _retirement(cycle: Path, locator: str, sealed: Mapping[str, Mapping[str, Any]]
                ) -> Tuple[Dict[str, Any], Optional[artifact_directory_bundle.Retired]]:
    """What a marker of a tree deleted after approval, or moved, says, with `problem` when it cannot be taken at its word,
    and the marker itself when something is sealed in the folder it names.  The kept files are looked for but not
    hashed, as nothing is hashed here."""
    said: Dict[str, Any] = {"marker": locator, "problem": None}
    try:
        retired = artifact_directory_bundle.read_retired(cycle, locator)
    except artifact_directory_bundle.DirectoryBundleError as exc:
        return {**said, "problem": f"표지를 믿을 수 없음({exc.detail})"}, None
    body = retired.body
    said.update({key: body.get(key) for key in ("reason", "deleted_on", "approval", "rebuild", "deleted_with")},
                kept=len(retired.kept), deleted_files=len(retired.files) - len(retired.kept),
                deleted_bytes=sum(size for path, (_sha, size) in retired.files.items() if path not in retired.kept),
                **({"moved_to": retired.moved_to} if retired.moved_to else {}))
    if retired.directory not in sealed and not artifact_directory_bundle.ever_recorded(
            retired, _read_json(cycle / "manifest.json") or {}):
        return {**said, "problem": f"표지가 가리키는 폴더에 봉인된 기록이 없음({retired.directory})"}, None
    key = artifact_directory_bundle.disagreement(retired, sealed[retired.directory]) if retired.directory in sealed else None
    missing = next((path for path in sorted(retired.kept) if not os.path.lexists(cycle / retired.directory / path)), None)
    if key:
        said["problem"] = f"표지가 묶음과 안 맞음({key})"
    elif missing:
        said["problem"] = f"남긴 파일이 없음({missing})"
    elif artifact_directory_bundle.retired_places(cycle, retired) is None:
        said["problem"] = f"표지는 있으나 {'옮길' if retired.moved_to else '지울'} 파일이 아직 남음"
    return said, retired


def _described_bundles(root: str, cycle_rel: Tuple[str, ...]) -> List[Dict[str, Any]]:
    """Folders of a cycle that a descriptor file seals as one bundle, or a marker says are deleted: path below the
    root, digest, files, bytes; `retirement` says what a marker says, `retired` is one that holds.  A marker that
    names no such folder is a line at its own path, so its reason is seen and no folder is judged by it."""
    cycle = Path(root, *cycle_rel)
    folder = cycle / artifact_directory_bundle.DESCRIPTOR_DIRECTORY
    found = []
    sealed: Dict[str, Mapping[str, Any]] = {}
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return found
    for name in names:
        if name.endswith(artifact_directory_bundle.RETIRED_SUFFIX):
            continue
        try:
            body = json.loads((folder / name).read_text(encoding="utf-8"))
            path = (body.get("directory") or {}).get("path")
        except (OSError, ValueError, AttributeError):
            continue
        if not isinstance(path, str):
            continue
        sealed[path] = {key: body.get(key) for key in ("directory", "file_count", "total_bytes", "tree_digest", "digest_algorithm")}
        found.append({"path": "/".join((*cycle_rel, path.strip("/"))), "hash": body.get("tree_digest"),
                      "files": body.get("file_count"), "bytes": body.get("total_bytes")})
    for locator in artifact_directory_bundle.retired_markers(cycle):
        said, retired = _retirement(cycle, locator, sealed)
        named = retired.directory if retired else artifact_directory_bundle.marked_directory(cycle, locator)
        place = "/".join((*cycle_rel, named if retired or named in sealed else locator))
        line = next((bundle for bundle in found if bundle["path"] == place), None)
        if line is None:
            whole = retired.body if retired and not said["problem"] else {}
            line = {"path": place, "hash": whole.get("tree_digest"), "files": whole.get("file_count"),
                    "bytes": whole.get("total_bytes")}
            found.append(line)
        line["retirement"], line["retired"] = said, None if said["problem"] else retired
    return found


def _gone_state(retirement: Mapping[str, Any]) -> str:
    return "moved" if retirement.get("moved_to") else "retired"


def _gone(cand: Mapping[str, Any], rel: str, described: Sequence[Mapping[str, Any]]) -> Optional[str]:
    """`retired` or `moved` when a scanned candidate is, or still counts, files a marker says have left; else None."""
    for bundle in described:
        retired = bundle.get("retired")
        if retired is None or not (rel + "/").startswith(bundle["path"] + "/"):
            continue
        inner = rel[len(bundle["path"]) + 1:]
        if cand["type"] == "file":
            left = inner in retired.files and inner not in retired.kept
        else:                           # a group scanned after they left holds kept files only
            left = int(cand.get("files") or 0) > sum(1 for path in retired.kept if not inner or path.startswith(inner + "/"))
        return _gone_state(bundle["retirement"]) if left else None
    return None


def _splits_checkpoint(rel: str, group: bool, list_file: Optional[str]) -> bool:
    """Whether a candidate row would move files of a checkpoint folder, in part or whole.

    Such a folder is never moved by a row, only asked about as a folder: a file or group inside it is
    held, and so are the whole folder as one group and a group above it whose member list reaches in."""
    if any(map(_is_checkpoint_dir, rel.split("/") if group else rel.split("/")[:-1])):
        return True
    return bool(list_file) and any(any(map(_is_checkpoint_dir, member.get("rel", "").split("/")[:-1]))
                                   for member in _read_jsonl_gz(Path(list_file)))


def destination_for(db_root: str, project: str, physical_name: str, rel: str) -> Tuple[str, str]:
    """(destination path, layout) for a source path relative to its report root."""
    parts = rel.split("/")
    base = os.path.join(db_root, project)
    split = cycle_parts_of(parts)
    if split is not None:
        cycle_dir, below = split
        campaign, cycle = (cycle_dir[1], cycle_dir[-1])
        return os.path.join(base, "campaigns", campaign, cycle, *below), "cycle"
    if len(parts) >= 5 and parts[0] == "experiments" and parts[2] == "runs" and "ckpt" in parts[4:]:
        return os.path.join(base, *parts), "checkpoint"
    return os.path.join(base, "legacy", physical_name, *parts), "legacy"


MOVE_LIST_RULES = 5   # 2: a group row's member list leaves out report examples a same-cycle report names
#                       3: whole path or hash for `referenced`, readers in other cycles, what lets each hold go
#                       4: files a marker says were deleted after approval have no row, their bundle says so
#                       5: `checkpoint-folder` holds what would split a checkpoint folder, a moved bundle says so


_HOLD_RELEASE = {
    "not-hashed": "해시를 마저 구하면 다시 판정",
    "changing": "쓰기가 멎은 뒤 다시 해시하면 다시 판정",
    "unreadable": "읽을 수 있게 된 뒤 다시 해시하면 다시 판정",
    "member-list-unreadable": "구성원 목록을 다시 만들면 다시 판정",
    "destination-conflict": "옮길 자리에 이미 있는 것과 견주면 풀림",
    "cross-filesystem": "같은 저장소에 옮길 자리가 생기면 풀림",
    "declared-output": "route가 선언한 출력이라 그 자리에서 묻는다",
    "checkpoint-folder": "이어 학습에 쓰는 폴더의 파일은 그 폴더째 묻는다",
}
_UNREAD_HOLDS = frozenset({"not-hashed", "changing", "unreadable", "member-list-unreadable"})
_BUNDLE_HOLDS = frozenset({"active-run", "unclosed", "raw-results-bundle", "referenced", "read-by-other-cycle"})
STATE_LABEL = {"has-readers": "읽는 쪽 있음", "no-readers": "읽는 쪽 없음", "unclosed": "닫히지 않음",
               "active": "쓰는 중", "unknown": "읽는 쪽 모름", "retired": "물러남", "moved": "옮김"}
_GONE_STATES = ("retired", "moved")
RELEASE_LABEL = {"approve": "읽는 쪽 없음(승인 후보)", "ask-together": "읽는 쪽과 함께 물음", "close-cycle": "사이클을 닫거나 버린 뒤",
                 "keep": "입력 · 배포본이라 남김", "wait": "쓰는 중이거나 해시가 빠짐", "unknown": "읽는 쪽 모름"}


def _scanned_text(scan_dirs_gz: Path, scan_roots: Sequence[str], wanted: Iterable[str],
                  th: Thresholds) -> Dict[str, Dict[str, Any]]:
    """Per wanted root: folders the scan found text in, and the size of each raw-results or checkpoint tree."""
    found = {root: {"folders": [], "trees": {}, "sample_folders": 0, "described": []} for root in wanted}
    for root, row in _scan_dir_rows(scan_dirs_gz, scan_roots):
        slot = found.get(root)
        if slot is None:
            continue
        parts = row["rel"].split("/")
        cycle = cycle_dir_of(parts)
        if cycle and "/".join(parts[len(cycle):]) == artifact_directory_bundle.DESCRIPTOR_DIRECTORY:
            slot["described"].append(cycle)
        tree = _raw_tree_of(parts)
        if tree and row["files"]:
            size = slot["trees"].setdefault(tree, {"files": 0, "bytes": 0, "releases": False})
            size["files"] += row["files"]
            size["bytes"] += row["bytes"]
            size["releases"] = size["releases"] or "releases" in parts
        texts = sum(row["ext"].get(suffix, (0, 0))[0] for suffix in READER_SUFFIXES)
        if texts and cycle:
            if texts > th.group_files:
                slot["sample_folders"] += 1     # that many files of one kind in one folder are samples, not records
            else:
                slot["folders"].append(row["rel"])
    return found


def _is_weights(path: str) -> bool:
    tree = _raw_tree_of(path.split("/"))
    return bool(tree) and not tree.endswith("raw-results")


def _chains(bundles: Mapping[str, Mapping[str, Any]], links: Mapping[str, Iterable[str]]) -> List[List[str]]:
    """Bundles whose own files name each other, as one set.

    A bundle that stays (an input) joins nothing, and naming the weights an output was made with does not make
    weights and outputs one question."""
    parent = {path: path for path in bundles}

    def top(path: str) -> str:
        while parent[path] != path:
            parent[path] = parent[parent[path]]
            path = parent[path]
        return path

    def joins(path: str) -> bool:
        return not bundles[path]["input"] and not _is_whole_cycle(path) and bundles[path]["state"] not in _GONE_STATES

    for path, namers in links.items():
        for namer in namers:
            if joins(path) and joins(namer) and _is_weights(path) == _is_weights(namer):
                parent[top(namer)] = top(path)
    sets: Dict[str, List[str]] = {}
    for path in sorted(bundles):
        sets.setdefault(top(path), []).append(path)
    return [members for members in sets.values() if len(members) > 1]


def _bundle_release(item: Mapping[str, Any], chain: Optional[Mapping[str, Any]]) -> Tuple[str, str]:
    """(kind, one line) of what lets go of a bundle."""
    marker = item["retirement"] or {}
    label = STATE_LABEL[_gone_state(marker)]
    if item["state"] in _GONE_STATES:
        did = f"원자료 자리로 옮김(새 자리 {marker['moved_to']['path']}, " if marker.get("moved_to") else "승인받아 지움("
        line = (f"{label}: {marker['deleted_on'] or '날짜 안 적힘'}에 {did}까닭 {marker['reason'] or '안 적힘'}), "
                f"파일 {marker['deleted_files']:,}개 {_fmt_bytes(marker['deleted_bytes'])}")
        return item["state"], line + (f", 남긴 파일 {marker['kept']:,}개" if marker["kept"] else "")
    if marker and item["path"] == marker["marker"]:
        return "unknown", f"{marker['problem']}, 맞추면 {label}으로 봄"
    if marker:
        kind, line = _bundle_release({**item, "retirement": None}, chain)
        return kind, f"{marker['problem']}, 맞추면 {label}으로 봄; {line}"
    readers = len(item["readers"] or ())
    scattered = not _is_weights(item["path"]) and _is_whole_cycle(f"{item['cycle'] or ''}/{item['path']}".strip("/"))
    if item["state"] == "active":
        return "wait", "쓰는 중: 쓰기가 멎은 뒤 다시 점검하면 다시 판정"
    if item["input"] and not scattered:
        return "keep", f"입력이라 남김: 다른 사이클 {item['input']}개의 설정 파일이 직접 가리킴"
    together = f"읽는 사이클 {readers}개를 보이고 함께 물음"
    if chain:
        together += f"(서로 읽는 묶음 {len(chain['bundles'])}개 {_fmt_bytes(chain['bytes'])}, 덩어리 {chain['id']})"
    if item["open_readers"]:
        together += f"; 그중 닫히지 않은 사이클 {item['open_readers']}개는 다 썼는지 먼저 확인"
    if item["input"]:
        together += "; 설정 파일이 가리키는 파일은 입력이라 남김"
    if item["state"] == "unclosed":
        return "close-cycle", (f"닫히지 않음({item['unclosed_days']}일째): 사이클을 닫거나 버리기로 정하면 "
                               + (together if readers else "묶음 승인 후보"))
    if item["state"] == "unknown":
        return "unknown", "읽는 쪽을 아직 찾지 못함: scan부터 다시 하면 다시 판정"
    line = together if readers or chain else "읽는 쪽 없음: 묶음 승인 후보"
    if scattered:
        line += "(폴더째가 아니라 구성원 목록에 적힌 파일만)"
    if item["cycle_mentions"] and not readers:
        line += f"(사이클 폴더째 부르는 사이클 {item['cycle_mentions']}개는 승인 전에 확인)"
    if item["releases"]:
        line += "; 배포본(releases/)은 남김"
    return ("ask-together" if readers or chain else "approve"), line


def _bundle_report(rows: List[Dict[str, Any]], places: Sequence[Tuple[str, str, Mapping[str, Any]]],
                   scan_dirs_gz: Path, scan_roots: Sequence[str], th: Thresholds, now: float,
                   described: Callable[[str, Tuple[str, ...]], List[Dict[str, Any]]],
                   deleted_in: Iterable[Tuple[str, Tuple[str, ...]]] = ()) -> Dict[str, Any]:
    """One line per bundle, and `bundle`, `readers` and `release` on every row; only the output says it.

    `places` holds (root, path below it, candidate) of each row.  Nothing is hashed; bundles are placed by cycle
    and the path below it, so a line stays right when the report folder moves.  `deleted_in` are the (root, cycle)
    of candidates that have no row because a marker says they were deleted after approval or moved."""
    wanted = list(dict.fromkeys([root for root, _rel, _cand in places] + [root for root, _cycle in deleted_in]
                                + list(scan_roots)))
    with_rows = {root for root, _rel, _cand in places}
    problem: Optional[str] = None
    try:
        scanned = _scanned_text(scan_dirs_gz, scan_roots, wanted, th)
    except (AuditError, OSError, EOFError, zlib.error, ValueError, KeyError) as exc:
        problem, scanned = f"{type(exc).__name__}: {exc}"[:200], {}
    items: List[Dict[str, Any]] = []
    chains: List[Dict[str, Any]] = []
    coverage: List[Dict[str, Any]] = []
    owner: Dict[int, Dict[str, Any]] = {}
    for root in wanted:
        label = "/".join(root.split("/")[-2:])
        text = scanned.get(root) or {"folders": [], "trees": {}, "sample_folders": 0, "described": []}
        marked = [bundle["path"] for cycle in dict.fromkeys(text["described"] + [c for r, c in deleted_in if r == root])
                  for bundle in described(root, cycle) if bundle.get("retirement")]
        if root not in with_rows and not marked:
            continue
        mine = [index for index, place in enumerate(places) if place[0] == root]
        bundles: Dict[str, Dict[str, Any]] = {}
        hashes: Dict[str, set] = {}
        wrote: Dict[str, float] = {}

        def bundle(path: str) -> Dict[str, Any]:
            if path not in bundles:
                cycle = cycle_dir_of(path.split("/"))
                known = {d["path"]: d for d in described(root, cycle)} if cycle else {}
                body, tree = known.get(path, {}), text["trees"].get(path) or {}
                bundles[path] = {
                    "root": label, "cycle": "/".join(cycle) if cycle else None,
                    "path": "/".join(path.split("/")[len(cycle or ()):]), "bundle_hash": body.get("hash"),
                    "files": body.get("files", tree.get("files")), "bytes": body.get("bytes", tree.get("bytes")),
                    "rows": 0, "row_bytes": 0, "releases": bool(tree.get("releases")), "active": False,
                    "retirement": body.get("retirement")}
            return bundles[path]

        for index in mine:
            _root, rel, cand = places[index]
            row, cycle = rows[index], cycle_dir_of(rel.split("/"), cand["type"] == "group")
            path = bundle_of(rel, cand["type"] == "group", [d["path"] for d in described(root, cycle)] if cycle else ())
            item = owner[index] = bundle(path)
            item["rows"] += 1
            item["row_bytes"] += row["bytes"] or 0
            item["row_files"] = item.get("row_files", 0) + int(row.get("files") or (1 if cand["type"] == "file" else 0))
            item["active"] = item["active"] or "active-run" in row["hold"]
            if cycle and cand.get("mtime_ns"):
                name = "/".join(cycle)
                wrote[name] = max(wrote.get(name, 0.0), cand["mtime_ns"] / 1e9)
            if cand["type"] == "file" and row["sha256"]:
                hashes.setdefault(row["sha256"], set()).add(path)
        for path in (*text["trees"], *marked):
            if path.endswith("raw-results") or path in marked:
                bundle(path)            # a small raw-results has no candidate row but may still be what others read
        for path, item in bundles.items():
            if item["bundle_hash"]:
                hashes.setdefault(item["bundle_hash"].split(":")[-1], set()).add(path)
        readers = _Readers(root, bundles, hashes)
        if not problem and root in with_rows:
            readers.coverage["sample_folders_skipped"] = text["sample_folders"]
            readers.read(text["folders"])
            coverage.append({"root": label, **readers.coverage})
        closed: Dict[str, bool] = {}

        def is_closed(cycle: str) -> bool:
            if cycle not in closed:
                closed[cycle] = os.path.isfile(os.path.join(root, cycle, "manifest.json"))
            return closed[cycle]

        for path, item in bundles.items():
            named = sorted(readers.found.get(path, {}).values(), key=lambda e: (-e["count"], e["cycle"]))
            item["readers"] = None if problem or root not in with_rows else named
            item["input"] = sum(1 for e in named if e["config"])
            item["open_readers"] = sum(1 for e in named if not is_closed(e["cycle"]))
            item["cycle_mentions"] = len(readers.cycle_only.get(item["cycle"] or "", ()))
            if item["files"] is None:
                item["files"], item["bytes"] = item.get("row_files", 0), item["row_bytes"]
            item.pop("row_files", None)
            item["unclosed_days"] = None
            item["state"] = "unknown" if problem else "has-readers" if named else "no-readers"
            if item["cycle"] and not is_closed(item["cycle"]):
                last = max([wrote.get(item["cycle"], 0.0), readers.last_write.get(item["cycle"], 0.0)]
                           + [_mtime(os.path.join(root, item["cycle"], *below)) for below in ((), ("artifacts",))])
                item["unclosed_days"] = max(0, int((now - last) // 86400))
                item["state"] = "unclosed"
                item["active"] = item["active"] or now - last <= th.recent_seconds
            if item.pop("active"):
                item["state"] = "active"
            if item["retirement"] and not item["retirement"]["problem"]:
                item["state"] = _gone_state(item["retirement"])
        for members in _chains(bundles, readers.links):
            chains.append({"root": label, "bundles": [f"{bundles[m]['cycle'] or ''}/{bundles[m]['path']}".strip("/") for m in members],
                           "bytes": sum(bundles[m]["bytes"] or 0 for m in members), "members": [bundles[m] for m in members]})
        items.extend(bundles.values())
    chains.sort(key=lambda c: -c["bytes"])
    for number, chain in enumerate(chains, 1):
        chain["id"] = f"c{number}"
        for item in chain.pop("members"):
            item["chain"] = chain["id"]
    by_id = {chain["id"]: chain for chain in chains}
    for item in items:
        item.setdefault("chain", None)
        item["release_kind"], item["release"] = _bundle_release(item, by_id.get(item["chain"]))
    for index, item in owner.items():
        _release_row(rows[index], places[index][1], item)
    items.sort(key=lambda i: (i["state"] in _GONE_STATES, -(i["bytes"] or 0), i["root"], i["cycle"] or "", i["path"]))
    return {"bundles": items, "chains": chains, "coverage": coverage, "problem": problem}


def _release_row(row: Dict[str, Any], rel: str, item: Mapping[str, Any]) -> None:
    """Who reads a row's bundle and, for a held row, the one line that says what lets it go."""
    if item["readers"]:
        row["hold"] = sorted(set(row["hold"]) | {"read-by-other-cycle"})
    if "unclosed" in row["hold"] and item["state"] == "active":
        row["hold"] = sorted(set(row["hold"]) - {"unclosed"} | {"active-run"})
    row["bundle"] = {"cycle": item["cycle"], "path": item["path"]}
    row["readers"] = (None if item["readers"] is None else
                      [{"cycle": e["cycle"], "count": e["count"], "with_hash": e["with_hash"]} for e in item["readers"]])
    row["release_kind"] = row["release"] = None
    if not row["hold"]:
        return
    kind, line = item["release_kind"], item["release"]
    if item["state"] in _GONE_STATES:
        kind, line = "keep", f"{'옮긴' if item['state'] == 'moved' else '물러난'} 묶음에서 남기기로 한 파일이라 그대로 둠"
    if "releases" in rel.split("/"):
        kind, line = "keep", "배포본(releases/)이라 남김"
    if kind in ("approve", "ask-together") and _UNREAD_HOLDS & set(row["hold"]):
        kind = "wait"
    first = [_HOLD_RELEASE.get(reason, "다시 해시하면 다시 판정") for reason in row["hold"] if reason not in _BUNDLE_HOLDS]
    row["release_kind"], row["release"] = kind, "; ".join(first + [line])


def _release_totals(rows: Iterable[Mapping[str, Any]]) -> Dict[str, Dict[str, int]]:
    """Held rows and bytes by what lets them go."""
    totals = {kind: {"rows": 0, "bytes": 0} for kind in RELEASE_LABEL}
    for row in rows:
        if row["hold"]:
            totals[row["release_kind"]]["rows"] += 1
            totals[row["release_kind"]]["bytes"] += row["bytes"] or 0
    return totals


def _mtime(path: str) -> float:
    try:
        return os.lstat(path).st_mtime
    except OSError:
        return 0.0


def _own_record_names(text: str, below: str, cycle: str, digests: Iterable[Optional[str]]) -> bool:
    """Whether the same cycle's records name a candidate by its whole path below `artifacts/`, or by its hash.

    The last name alone is not enough, nor is a folder's one-word name in a sentence, nor the same path under
    another cycle's `artifacts/`."""
    if any(digest and digest in text for digest in digests):
        return True
    word = "/" not in below and not os.path.splitext(below)[1]
    start = text.find(below) if below else -1
    while start >= 0:
        end = start + len(below)
        lead = _PATH_ENDS.split(text[max(0, start - 300):start])[-1]
        folders = lead.split("/")[:-1]
        whole = not lead and not (word and text[end:end + 1] != "/")
        if folders and lead.endswith("/"):
            whole = folders[-1] in (".", "..") or folders[-1] == "artifacts" and not (
                len(folders) > 1 and _DATED.match(folders[-2]) and folders[-2] != cycle)
        if whole and not _NAME_GOES_ON.match(text, end):
            return True
        start = text.find(below, start + 1)
    return False


_PATH_ENDS = re.compile(r"[\s\"'`<>|()\[\]{},;\\=:]")
_NAME_GOES_ON = re.compile(r"[\w\-]|\.\w")
_DATED = re.compile(r"\d{4}-\d{2}-\d{2}_")


def _exclude_protected_members(result: Mapping[str, Any], refs: _References,
                               lists_dir: Optional[Path]) -> Optional[Dict[str, Any]]:
    """Member list of a group row without the report examples the scanner protects, or None when none is in it.

    The members keep the path, size and SHA256 they were hashed with; nothing is hashed again.  The old list file
    is left as it is; the filtered list is a second file beside it (`<id>.protected-excluded.jsonl.gz`)."""
    old = Path(result["list_file"])
    kept: List[Dict[str, Any]] = []
    gone_files = gone_bytes = 0
    for member in _read_jsonl_gz(old):
        rel = member.get("rel", "")
        if is_protected_example(rel, classify(rel, member.get("bytes", 0)), refs):
            gone_files += 1
            gone_bytes += int(member.get("bytes") or 0)
        else:
            kept.append(member)
    if not gone_files:
        return None
    folder = Path(lists_dir) if lists_dir else old.parent
    folder.mkdir(parents=True, exist_ok=True)
    stem = old.name[:-len(".jsonl.gz")] if old.name.endswith(".jsonl.gz") else old.name
    target = folder / f"{stem}.protected-excluded.jsonl.gz"
    temp = folder / (target.name + ".partial")
    with _open_gz_write(temp) as sink:
        for member in kept:
            sink.write((json.dumps(member, sort_keys=True) + "\n").encode("utf-8"))
    os.replace(temp, target)
    list_sha, list_size = _file_sha256(target)
    hashed = [m for m in kept if "sha256" in m]
    return {"list_file": str(target), "list_bytes": list_size, "sha256": list_sha, "members": len(kept),
            "files": len(hashed), "bytes": sum(int(m.get("bytes") or 0) for m in hashed),
            "protected_excluded": {"files": gone_files, "bytes": gone_bytes}}


def move_list(candidates_gz: Any, hashes_gz: Any, groups: Sequence[Mapping[str, Any]], db_root: Any,
              thresholds: Optional[Thresholds] = None, lists_dir: Optional[Any] = None,
              scan_roots: Optional[Sequence[str]] = None, now: Optional[float] = None) -> Dict[str, Any]:
    """Rows `{source, destination, sha256, bytes, kind, evidence, hold, group_id}`; nothing is moved.

    Every row also names its `bundle`, the other cycles that read it (`readers`) and, when held, the one line that
    says what lets it go (`release`); `bundles` lists each bundle once.  Readers are looked for in the folders the
    scan found text in (`scan-dirs.jsonl.gz` beside the candidates, roots in `scan_roots` order).

    A group row's members never include a report example a same-cycle report names (the scanner's own rule); the
    members taken out are counted in the row's `protected_excluded`, and a group left with no member has no row
    and is only counted in `summary.protected_excluded`.  `lists_dir` is where a filtered member list is written
    (default: beside the list it was made from).

    A candidate of an older scan that was deleted after approval, or moved, has no row: its bundle's line says
    `retired` or `moved`, and the summary counts it under that name."""
    th = thresholds or Thresholds.defaults()
    db = os.path.abspath(os.fspath(db_root))
    by_root = {os.path.abspath(g["physical"]): g for g in groups}
    hashed = ({row["id"] + "\0" + row["root"]: row
               for row in _read_jsonl_gz(Path(hashes_gz), on_truncated=lambda: None)} if hashes_gz else {})
    rows: List[Dict[str, Any]] = []
    declared_cache: Dict[Tuple[str, Tuple[str, ...]], Tuple[List[str], int]] = {}
    bundle_cache: Dict[Tuple[str, Tuple[str, ...]], List[Dict[str, Any]]] = {}
    places: List[Tuple[str, str, Mapping[str, Any]]] = []
    unresolved_routes = 0
    refs: Dict[str, _References] = {}
    fds: Dict[str, int] = {}
    excluded_groups: List[Dict[str, Any]] = []
    gone = {state: {"rows": 0, "bytes": 0} for state in _GONE_STATES}
    deleted_in: Dict[Tuple[str, Tuple[str, ...]], bool] = {}

    def refs_for(root_path: str) -> _References:
        if root_path not in fds:
            fds[root_path] = artifact_nofollow.open_root(root_path)
            refs[root_path] = _References(fds[root_path])
        return refs[root_path]

    def described(root_path: str, cycle_rel: Tuple[str, ...]) -> List[Dict[str, Any]]:
        if (root_path, cycle_rel) not in bundle_cache:
            bundle_cache[(root_path, cycle_rel)] = _described_bundles(root_path, cycle_rel)
        return bundle_cache[(root_path, cycle_rel)]

    try:
        for cand in _read_jsonl_gz(Path(candidates_gz)):
            root = cand["root"]
            group = by_root.get(root, {"project": project_of(root)})
            rel = cand["rel"]
            parts = tuple(p for p in rel.split("/") if p)
            cycle_rel = cycle_dir_of(parts, cand["type"] == "group")
            left = _gone(cand, rel, described(root, cycle_rel)) if cycle_rel else None
            if left:
                gone[left]["rows"] += 1
                gone[left]["bytes"] += int(cand.get("bytes") or 0)
                deleted_in[(root, cycle_rel)] = True
                continue
            dest, layout = destination_for(group.get("db_root") or db, group["project"], os.path.basename(root), rel)
            hold: List[str] = []
            result = hashed.get(cand["id"] + "\0" + root)
            sha, size = None, cand.get("bytes")
            if result is None:
                hold.append("not-hashed")
            elif result["status"] == "ok":
                sha, size = result["sha256"], result.get("bytes", size)
            elif result["status"].startswith("not-hashed"):
                hold.append("not-hashed")
            else:
                hold.append(result["status"])  # changing / unreadable
            filtered: Optional[Dict[str, Any]] = None
            if cand["type"] == "group" and result is not None and result.get("list_file"):
                try:
                    filtered = _exclude_protected_members(result, refs_for(root), lists_dir)
                except (OSError, ValueError):
                    hold.append("member-list-unreadable")
                if filtered is not None:
                    excluded_groups.append({"source": os.path.join(root, rel), "group_id": cand["id"],
                                            "row_dropped": filtered["members"] == 0, **filtered["protected_excluded"]})
                    if filtered["members"] == 0:
                        continue
                    if result["status"] == "ok":
                        sha, size = filtered["sha256"], filtered["bytes"]
            try:
                if _splits_checkpoint(rel, cand["type"] == "group", (filtered or result or {}).get("list_file")):
                    hold.append("checkpoint-folder")
            except (OSError, ValueError):
                hold.append("member-list-unreadable")
            if cand.get("recent"):
                hold.append("active-run")
            split = cycle_parts_of(parts)
            if "raw-results" in parts or cand.get("raw_results"):
                # D-123: raw-results and its ancestors stay; a group row that holds one is not movable either.
                hold.append("raw-results-bundle")
            if split is not None:
                cycle_dir, below = split
                key = (root, cycle_dir)
                if key not in declared_cache:
                    declared_cache[key] = _declared_outputs(root, cycle_dir)
                    unresolved_routes += declared_cache[key][1]
                below_path = "/".join(below)
                for output in declared_cache[key][0]:
                    if below_path == output or below_path.startswith(output + "/") or output.startswith(below_path + "/"):
                        hold.append("declared-output")
                        break
                digests = [result.get("sha256") if result and cand["type"] == "file" else None]
                for bundle in described(root, cycle_dir):
                    if rel == bundle["path"] or rel.startswith(bundle["path"] + "/") or bundle["path"].startswith(rel + "/"):
                        hold.append("raw-results-bundle")
                        digests.append(str(bundle["hash"] or "").split(":")[-1])
                        break
                if not os.path.isfile(os.path.join(root, *cycle_dir, "manifest.json")):
                    hold.append("unclosed")     # nobody closed it; only a recent write makes it an active run
                if _own_record_names(refs_for(root).text_for(cycle_dir), below_path, cycle_dir[-1], digests):
                    hold.append("referenced")
            if os.path.lexists(dest):
                hold.append("destination-conflict")
            if _device_of_existing(dest) not in (None, _device_of_existing(os.path.join(root, rel))):
                hold.append("cross-filesystem")
            try:
                evidence = content_evidence(root, rel, "file" if cand["type"] == "file" else "group")
            except OSError:
                evidence = []
            row = {"source": os.path.join(root, rel), "destination": dest, "sha256": sha, "bytes": size,
                   "kind": cand.get("kind") or sorted((cand.get("kinds") or {"mixed": 0}))[0],
                   "type": cand["type"], "layout": layout, "project": group["project"], "evidence": evidence,
                   "hold": sorted(set(hold)), "group_id": cand["id"] if cand["type"] == "group" else None}
            if cand["type"] == "group" and result:
                row.update(files=result.get("files"), list_file=result.get("list_file"),
                           list_bytes=result.get("list_bytes"))
                if filtered is not None:
                    row.update(files=filtered["files"], list_file=filtered["list_file"],
                               list_bytes=filtered["list_bytes"], protected_excluded=filtered["protected_excluded"])
            rows.append(row)
            places.append((root, rel, cand))
    finally:
        for fd in fds.values():
            os.close(fd)
    report = _bundle_report(rows, places, Path(candidates_gz).with_name("scan-dirs.jsonl.gz"),
                            scan_roots if scan_roots is not None else [os.path.abspath(g["physical"]) for g in groups
                                                                       if not g.get("error")],
                            th, time.time() if now is None else now, described, list(deleted_in))
    movable = [r for r in rows if not r["hold"]]
    return {"schema": SCHEMA, "rows": rows, "bundles": report["bundles"], "chains": report["chains"],
            "readers_read": {"coverage": report["coverage"], "problem": report["problem"]},
            "summary": {"rows": len(rows), "movable": len(movable), "held": len(rows) - len(movable),
                        "held_by_release": _release_totals(rows),
                        "movable_bytes": sum(r["bytes"] or 0 for r in movable),
                        "held_bytes": sum(r["bytes"] or 0 for r in rows if r["hold"]),
                        "unresolved_routes": unresolved_routes, **gone,
                        "protected_excluded": {"groups": len(excluded_groups),
                                              "files": sum(g["files"] for g in excluded_groups),
                                              "bytes": sum(g["bytes"] for g in excluded_groups),
                                              "dropped_rows": sum(1 for g in excluded_groups if g["row_dropped"]),
                                              "items": excluded_groups}}}


def _device_of_existing(path: str) -> Optional[int]:
    current = os.path.abspath(path)
    while True:
        try:
            return os.lstat(current).st_dev
        except OSError:
            parent = os.path.dirname(current)
            if parent == current:
                return None
            current = parent


# ---------------------------------------------------------------- remote (allow-listed reads)

def _compute_hosts():
    spec = importlib.util.spec_from_file_location("_audit_compute_hosts", Path(__file__).with_name("compute-hosts.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def build_remote_script(action: str, target: str = "") -> str:
    """Fixed template for one allowed rclone read; the remote path is quoted as one word."""
    if action not in _VERB_FLAGS:
        verb = action.split("-")[0]
        raise AuditError("verb-not-allowed", verb)
    verb, flags = _VERB_FLAGS[action]
    if verb not in ALLOWED_RCLONE_VERBS:
        raise AuditError("verb-not-allowed", verb)
    parts = ["rclone", verb] + ([flags] if flags else []) + ([shlex.quote(target)] if target else [])
    return " ".join(parts)


def remote_verb_allowed(verb: str) -> bool:
    return verb in ALLOWED_RCLONE_VERBS


def _remote_argv(hosts_module, host: Mapping[str, Any], script: str) -> List[str]:
    prefix = hosts_module.ssh_prefix(host)
    return prefix + [f"bash -lc {shlex.quote(script)}"] if prefix else ["bash", "-lc", script]


def _resolve_host(name: str) -> Tuple[Any, Mapping[str, Any]]:
    hosts = _compute_hosts()
    try:
        config = hosts.load_config()
    except Exception as exc:  # noqa: BLE001
        raise AuditError("host-config", str(exc)) from exc
    host = config["hosts"].get(name)
    if host is None:
        raise AuditError("unknown-host", name)
    return hosts, host


def _classify_failure(returncode: int, stderr: str) -> str:
    text = stderr.lower()
    if "timed out" in text and returncode == 255:
        return "timeout"
    if returncode == 255 or "connection" in text or "ssh:" in text:
        return "ssh-unreachable"
    if "command not found" in text or returncode == 127 or "rclone: not found" in text:
        return "rclone-missing"
    if any(word in text for word in ("unauthorized", "token", "oauth", "auth")):
        return "auth-failed"
    return f"rclone-failed rc={returncode}"


def remote_probe(host_name: str, remote_root: str = "onedrive:") -> Dict[str, Any]:
    """First step: rclone present and the account answers `about`.  Failure names its reason."""
    hosts, host = _resolve_host(host_name)
    script = (f"command -v rclone >/dev/null || {{ echo 'rclone: command not found' >&2; exit 127; }}; "
              f"{build_remote_script('version')} | head -1 && {build_remote_script('about', remote_root)}")
    try:
        done = hosts.remote(host, script, timeout=120)
    except subprocess.TimeoutExpired:
        return {"ok": False, "reason": "timeout"}
    if done.returncode != 0:
        return {"ok": False, "reason": _classify_failure(done.returncode, (done.stderr or "") + (done.stdout or ""))}
    about = None
    for line in reversed((done.stdout or "").splitlines()):
        if line.startswith("{"):
            try:
                about = json.loads(line)
            except ValueError:
                pass
            break
    if about is None:
        text = (done.stdout or "")
        try:
            about = json.loads(text[text.index("{"):])
        except ValueError:
            about = None
    return {"ok": True, "about": about}


def _gz_listing_stats(path: Path) -> Tuple[int, int, bool]:
    files = total = 0
    try:
        with gzip.open(path, "rb") as stream:
            for line in stream:
                text = line.rstrip(b"\n")
                if not text:
                    continue
                _name, _sep, size = text.rpartition(b"\t")
                files += 1
                total += int(size) if size.isdigit() else 0
        return files, total, True
    except (OSError, EOFError):
        return files, total, False


def remote_list(host_name: str, remote_path: str, out_gz: Any, *, timeout: float = 3600.0) -> Dict[str, Any]:
    """Stream `rclone lsf` of one prefix, gzip-compressed on the remote side, into a local file."""
    hosts, host = _resolve_host(host_name)
    script = "set -o pipefail; " + build_remote_script("lsf-files", remote_path) + " | gzip -c"
    argv = _remote_argv(hosts, host, script)
    out = Path(out_gz)
    out.parent.mkdir(parents=True, exist_ok=True)
    err = out.with_suffix(out.suffix + ".err")
    status: Dict[str, Any] = {"prefix": remote_path, "list_file": str(out)}
    with open(out, "wb") as sink, open(err, "wb") as errsink:
        proc = subprocess.Popen(argv, stdout=sink, stderr=errsink, start_new_session=True)
        try:
            proc.wait(timeout=timeout)
            timed_out = False
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, 9)
            except OSError:
                proc.kill()
            proc.wait()
            timed_out = True
    stderr = err.read_text(encoding="utf-8", errors="replace")
    os.unlink(err)
    files, total, intact = _gz_listing_stats(out)
    if timed_out:
        status.update(status="partial", reason="timeout", files=files, bytes=total)
    elif proc.returncode != 0:
        status.update(status="unmeasured", reason=_classify_failure(proc.returncode, stderr))
    elif not intact:
        status.update(status="partial", reason="truncated-listing", files=files, bytes=total)
    else:
        status.update(status="measured", files=files, bytes=total)
    return status


def remote_dirs(host_name: str, remote_root: str, timeout: float = 600.0) -> List[str]:
    hosts, host = _resolve_host(host_name)
    try:
        done = hosts.remote(host, build_remote_script("lsf-dirs", remote_root), timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise AuditError("remote-dirs", "timeout") from exc
    if done.returncode != 0:
        raise AuditError("remote-dirs", _classify_failure(done.returncode, done.stderr or ""))
    names = [line.strip("/") for line in (done.stdout or "").splitlines() if line.strip()]
    top = {n for n in names if "/" not in n}
    deep = {n for n in names if n.count("/") == 1}
    with_children = {n.split("/")[0] for n in deep}
    return sorted(deep | (top - with_children))


def remote_json(host_name: str, action: str, target: str, timeout: float = 3600.0) -> Dict[str, Any]:
    hosts, host = _resolve_host(host_name)
    try:
        done = hosts.remote(host, build_remote_script(action, target), timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"status": "unmeasured", "reason": "timeout"}
    if done.returncode != 0:
        return {"status": "unmeasured", "reason": _classify_failure(done.returncode, done.stderr or "")}
    try:
        return {"status": "measured", "value": json.loads(done.stdout)}
    except ValueError:
        return {"status": "unmeasured", "reason": "unparsable-output"}


def remote_measure(host_name: str, raw_out: Any, *, remote_root: str = "onedrive:artifact_backup",
                   trash_root: str = "onedrive:artifact_backup_trash", prefixes: Optional[Sequence[str]] = None,
                   prefix_timeout: float = 3600.0, total_deadline: float = 14400.0) -> Dict[str, Any]:
    """Measure the remote tree; unmeasured parts say why and never count as zero.

    The result carries `started_at` and `finished_at` (UTC) so a report can say when it was measured."""
    started_at = _utc_now()
    result = _remote_measure(host_name, raw_out, remote_root=remote_root, trash_root=trash_root, prefixes=prefixes,
                             prefix_timeout=prefix_timeout, total_deadline=total_deadline)
    result["started_at"] = started_at
    result["finished_at"] = _utc_now()
    return result


def _remote_measure(host_name: str, raw_out: Any, *, remote_root: str, trash_root: str,
                    prefixes: Optional[Sequence[str]], prefix_timeout: float, total_deadline: float) -> Dict[str, Any]:
    result: Dict[str, Any] = {"schema": SCHEMA, "host": host_name, "remote_root": remote_root, "prefixes": []}
    probe = remote_probe(host_name)
    if not probe["ok"]:
        result.update(status="unmeasured", reason=probe["reason"])
        return result
    result["account"] = probe.get("about")
    started = time.monotonic()
    try:
        names = list(prefixes) if prefixes else remote_dirs(host_name, remote_root)
    except AuditError as exc:
        result.update(status="unmeasured", reason=exc.detail or exc.code)
        return result
    folder = Path(raw_out) / "remote"
    for name in names:
        remaining = total_deadline - (time.monotonic() - started)
        safe = name.replace("/", "__") or "root"
        if remaining <= 0:
            result["prefixes"].append({"prefix": name, "status": "unmeasured", "reason": "deadline"})
            continue
        try:
            row = remote_list(host_name, f"{remote_root}/{name}", folder / f"{safe}.lsf.gz",
                              timeout=min(prefix_timeout, remaining))
        except subprocess.TimeoutExpired:
            row = {"prefix": f"{remote_root}/{name}", "status": "unmeasured", "reason": "timeout"}
        row["name"] = name
        result["prefixes"].append(row)
    result["trash"] = remote_json(host_name, "size", trash_root)
    measured = [p for p in result["prefixes"] if p["status"] == "measured"]
    result["totals"] = {"files": sum(p["files"] for p in measured), "bytes": sum(p["bytes"] for p in measured),
                        "measured_prefixes": len(measured),
                        "incomplete_prefixes": len(result["prefixes"]) - len(measured)}
    result["status"] = "measured" if len(measured) == len(result["prefixes"]) else "partial"
    return result


def _sorted_listing(source: Path, target: Path) -> None:
    """LC_ALL=C external sort of a `path<TAB>size` gz listing (bounded memory)."""
    env = dict(os.environ, LC_ALL="C")
    with gzip.open(source, "rb") as stream, open(target, "wb") as sink:
        proc = subprocess.Popen(["sort", "-S", "256M"], stdin=subprocess.PIPE, stdout=sink, env=env)
        for chunk in iter(lambda: stream.read(CHUNK_BYTES), b""):
            proc.stdin.write(chunk)
        proc.stdin.close()
        if proc.wait() != 0:
            raise AuditError("sort-failed")


def _iter_sorted(path: Path) -> Iterator[Tuple[bytes, int]]:
    with open(path, "rb") as stream:
        for line in stream:
            text = line.rstrip(b"\n")
            name, _sep, size = text.rpartition(b"\t")
            yield name, int(size) if size.isdigit() else -1


def compare_lists(nas_gz: Any, remote_gz_files: Sequence[Any], work_dir: Any) -> Dict[str, Any]:
    """Merge-compare sorted NAS and remote listings by path and size: nas-only, remote-only, size-diff."""
    work = Path(work_dir)
    work.mkdir(parents=True, exist_ok=True)
    nas_sorted = work / "nas.sorted"
    remote_joined = work / "remote.joined.gz"
    remote_sorted = work / "remote.sorted"
    _sorted_listing(Path(nas_gz), nas_sorted)
    with gzip.open(remote_joined, "wb") as out:
        for part in remote_gz_files:
            with gzip.open(part, "rb") as stream:
                for chunk in iter(lambda: stream.read(CHUNK_BYTES), b""):
                    out.write(chunk)
    _sorted_listing(remote_joined, remote_sorted)
    counts = {"nas_only": 0, "remote_only": 0, "size_diff": 0, "same": 0, "nas_only_bytes": 0,
              "remote_only_bytes": 0, "samples": {"nas_only": [], "remote_only": [], "size_diff": []}}
    left, right = _iter_sorted(nas_sorted), _iter_sorted(remote_sorted)
    a, b = next(left, None), next(right, None)

    def sample(kind: str, name: bytes) -> None:
        if len(counts["samples"][kind]) < 20:
            counts["samples"][kind].append(name.decode("utf-8", "replace"))

    while a is not None or b is not None:
        ka = a[0] + b"\t" if a else None
        kb = b[0] + b"\t" if b else None
        if b is None or (a is not None and ka < kb):
            counts["nas_only"] += 1
            counts["nas_only_bytes"] += max(a[1], 0)
            sample("nas_only", a[0])
            a = next(left, None)
        elif a is None or kb < ka:
            counts["remote_only"] += 1
            counts["remote_only_bytes"] += max(b[1], 0)
            sample("remote_only", b[0])
            b = next(right, None)
        else:
            if a[1] != b[1]:
                counts["size_diff"] += 1
                sample("size_diff", a[0])
            else:
                counts["same"] += 1
            a, b = next(left, None), next(right, None)
    for temp in (nas_sorted, remote_joined, remote_sorted):
        temp.unlink(missing_ok=True)
    return counts


# ---------------------------------------------------------------- scan driver and CLI

def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temp, path)


def scan(roots: Sequence[Any], raw_out: Any, report_out: Any, thresholds: Optional[Thresholds] = None, *,
         db_root: Optional[Any] = None, nas_list: bool = False, now: Optional[float] = None) -> Dict[str, Any]:
    """Walk each physical root once; aliases are reported once.  Writes only under raw_out and report_out."""
    th = thresholds or Thresholds.defaults()
    groups = alias_map(roots)
    raw, report = check_write_roots(raw_out, report_out, groups, db_root)
    Path(raw).mkdir(parents=True, exist_ok=True)
    Path(report).mkdir(parents=True, exist_ok=True)
    summary: Dict[str, Any] = {"schema": SCHEMA, "thresholds": th.__dict__, "roots": [], "alias_groups": 0,
                               "aliases": []}
    with _open_gz_write(Path(raw) / "scan-dirs.jsonl.gz") as dirs, \
            _open_gz_write(Path(raw) / "candidates.jsonl.gz") as cands, \
            _open_gz_write(Path(raw) / "nas-backup-list.tsv.gz") as listing:
        def write(sink):
            return lambda row: sink.write((json.dumps(row, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8"))
        for group in groups:
            if group.get("error"):
                summary["roots"].append({"root": group["physical"], "error": group["error"]})
                continue
            names = [n for n in group["aliases"]]
            summary["alias_groups"] += 1
            if len(names) > 1:
                summary["aliases"].append({"physical": group["physical"], "names": names})
            fan = [name for name in names] or [group["physical"]]

            def file_sink(rel: str, size: int, fan=fan) -> None:
                if nas_list:
                    for name in fan:
                        listing.write(f"{_backup_key(name)}/{rel}\t{size}\n".encode("utf-8"))
            totals = walk(group["physical"], th, event_sink=write(dirs), candidate_sink=write(cands),
                          file_sink=file_sink, now=now)
            totals.update(project=group["project"], names=names)
            summary["roots"].append(totals)
    summary["totals"] = {key: sum(r.get(key, 0) for r in summary["roots"] if isinstance(r.get(key), int))
                         for key in ("dirs", "files", "bytes", "links", "unreadable", "hardlink_duplicates",
                                     "recent_files")}
    _write_json(Path(report) / "scan-summary.json", summary)
    return summary


def _backup_key(name: str) -> str:
    """`<parent>/<project>/<folder>` of a root name, the layout artifact-backup.sh uses remotely."""
    parts = os.path.abspath(name).split("/")
    return "/".join(parts[-3:])


# ---------------------------------------------------------------- inventory (five stages, resumable)

SPEC_SCHEMA = "hearting-raw-audit-spec/v1"
# 2026-11 records, kept only as a comparison baseline; never used as a current value.
BASELINE_2026_11 = {"nas_files": 2911680, "nas_gb": 258.3, "remote_baseline_project_gb": 98.5,
                    "artifact_backup_gb": 395.4}
INVENTORY_FILES = ("inventory-report.md", "inventory-summary.json", "move-list.md", "move-list.jsonl",
                   "holds.jsonl", "raw-index.json")
_REMOTE_WAIT_SLACK = 5400.0   # probe + directory discovery + trash size can run past the prefix deadline


def load_spec(path: Any) -> Dict[str, Any]:
    try:
        spec = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AuditError("spec-unreadable", f"{path}: {exc}") from exc
    missing = [key for key in ("nas_parent", "root_globs", "raw_out", "report_out", "db_root") if not spec.get(key)]
    if missing:
        raise AuditError("spec-invalid", "missing " + ", ".join(missing))
    return spec


def _expand_globs(parent: str, patterns: Sequence[str]) -> List[str]:
    found: List[str] = []
    for pattern in patterns:
        for path in sorted(glob.glob(os.path.join(parent, pattern))):
            if os.path.isdir(path) and path not in found:
                found.append(path)
    return found


def _utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read_json(path: Path) -> Optional[Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


class _Stages:
    """Per-stage completion marks under `<raw_out>/stages`; a rerun skips a stage that has one."""

    def __init__(self, raw: Path):
        self.dir = raw / "stages"

    def get(self, name: str) -> Optional[Any]:
        return _read_json(self.dir / f"{name}.done.json")

    def mark(self, name: str, payload: Any) -> None:
        _write_json(self.dir / f"{name}.done.json", payload)


def _start_remote(remote: Mapping[str, Any], work: Path) -> Optional[subprocess.Popen]:
    """Separate process, so the remote listing never shares the NAS walk's time or memory."""
    work.mkdir(parents=True, exist_ok=True)
    (work / "status").mkdir(exist_ok=True)
    (work / "status" / "remote-measure.json").unlink(missing_ok=True)
    reader = Path(__file__).resolve().with_name("artifact_reader.py")
    argv = [sys.executable, "-I", str(reader), "audit", "remote-measure", "--raw-out", str(work),
            "--report-out", str(work / "status"), "--host", str(remote["host"]),
            "--remote-root", str(remote.get("root", "onedrive:artifact_backup")),
            "--trash-root", str(remote.get("trash_root", "onedrive:artifact_backup_trash")),
            "--prefix-timeout", str(remote.get("prefix_timeout", 3600)),
            "--total-deadline", str(remote.get("total_deadline", 14400))]
    with open(work / "stdout.log", "wb") as out, open(work / "stderr.log", "wb") as err:
        return subprocess.Popen(argv, stdout=out, stderr=err, start_new_session=True)


def _finish_remote(proc: subprocess.Popen, remote: Mapping[str, Any], work: Path) -> Dict[str, Any]:
    wait = float(remote.get("total_deadline", 14400)) + _REMOTE_WAIT_SLACK
    try:
        proc.wait(timeout=wait)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, 9)
        except OSError:
            proc.kill()
        proc.wait()
        return {"status": "unmeasured", "reason": "timeout", "host": remote["host"], "prefixes": []}
    result = _read_json(work / "status" / "remote-measure.json")
    if not isinstance(result, dict):
        return {"status": "unmeasured", "reason": f"remote-process-failed rc={proc.returncode}",
                "host": remote["host"], "prefixes": []}
    return result


def _prefixed_listing(source: Path, prefix: str, target: Path) -> None:
    lead = prefix.encode("utf-8") + b"/"
    with gzip.open(source, "rb") as stream, gzip.open(target, "wb") as out:
        for line in stream:
            if line.strip():
                out.write(lead + line)


def _hash_tally(hashes_gz: Path) -> Dict[str, int]:
    latest: Dict[str, str] = {}
    if hashes_gz.exists():
        for row in _read_jsonl_gz(hashes_gz, on_truncated=lambda: None):
            latest[row["id"] + "\0" + row["root"]] = row["status"]
    counts: Dict[str, int] = {}
    for status in latest.values():
        counts[status] = counts.get(status, 0) + 1
    return counts


def _root_summary(totals: Mapping[str, Any]) -> Dict[str, Any]:
    ext = sorted(totals.get("ext", {}).items(), key=lambda item: -item[1][1])[:5]
    return {"root": totals.get("root"), "error": totals.get("error"), "project": totals.get("project"),
            "names": totals.get("names", []), "dirs": totals.get("dirs", 0), "files": totals.get("files", 0),
            "bytes": totals.get("bytes", 0), "links": totals.get("links", 0),
            "unreadable_paths": totals.get("unreadable", 0), "unknown_bytes": None,
            "hardlink_duplicates": totals.get("hardlink_duplicates", 0), "recent_files": totals.get("recent_files", 0),
            "raw_by_kind": {k: {"files": v[0], "bytes": v[1]} for k, v in sorted(totals.get("raw", {}).items())},
            "backup_rule": totals.get("backup", {"files": 0, "bytes": 0}),
            "never_uploaded": totals.get("never_uploaded", {"files": 0, "bytes": 0}),
            "candidates": totals.get("candidates", {}), "protected_examples": totals.get("protected_examples", 0),
            "top_extensions": [{"ext": k, "files": v[0], "bytes": v[1]} for k, v in ext]}


def _sum(rows: Iterable[Mapping[str, Any]], key: str) -> int:
    return sum(int(row.get(key) or 0) for row in rows)


def _remote_section(remote: Optional[Mapping[str, Any]], nas_groups: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    if remote is None:
        return {"status": "not-requested", "reason": "spec has no remote section", "prefixes": []}
    physical = {f"{_backup_key(g['physical']).rsplit('/', 1)[0]}" for g in nas_groups if not g.get("error")}
    alias_copies = set()
    known = set(physical)
    for group in nas_groups:
        for name in group.get("aliases", []):
            prefix = _backup_key(name).rsplit("/", 1)[0]
            known.add(prefix)
            if prefix not in physical:
                alias_copies.add(prefix)
    prefixes = []
    for row in remote.get("prefixes", []):
        name = row.get("name") or row.get("prefix")
        kind = "alias-copy" if name in alias_copies else ("nas-physical" if name in known else "remote-only")
        item = {"prefix": name, "kind": kind, "status": row.get("status")}
        for key in ("files", "bytes", "reason"):
            if key in row:
                item[key] = row[key]
        prefixes.append(item)
    trash = remote.get("trash") or {}
    trash_value = trash.get("value") if trash.get("status") == "measured" else None
    measured_n = sum(1 for p in prefixes if p["status"] == "measured")
    return {"status": remote.get("status"), "reason": remote.get("reason"), "host": remote.get("host"),
            "remote_root": remote.get("remote_root"), "prefixes": prefixes, "totals": remote.get("totals"),
            "measured_prefixes": measured_n, "total_prefixes": len(prefixes),
            "unfinished_prefixes": [{"prefix": p["prefix"], "status": p["status"], "reason": p.get("reason")}
                                    for p in prefixes if p["status"] != "measured"],
            "trash": ({"status": "measured", "files": trash_value.get("count"), "bytes": trash_value.get("bytes")}
                      if isinstance(trash_value, dict) else
                      {"status": trash.get("status") or "unmeasured", "reason": trash.get("reason", "not measured")}),
            "account_usage": remote.get("account")}


def _group_member_stats(list_file: Optional[str]) -> Optional[Dict[str, int]]:
    """Member count and the members hashing could not read or saw change (their size is unknown)."""
    if not list_file:
        return None
    members = unread = 0
    try:
        for member in _read_jsonl_gz(Path(list_file), on_truncated=lambda: None):
            members += 1
            if "sha256" not in member:
                unread += 1
    except OSError:
        return None
    return {"members": members, "unread_members": unread}


def _byte_reconcile(candidates_gz: Path, moved: Mapping[str, Any]) -> Dict[str, Any]:
    """Scan-time candidate bytes against hash-time move-list row bytes, itemized per candidate.

    Every candidate is paired with its row by source path.  A pair whose bytes differ is a change after the scan
    (or a hashed size that differs); the item is that pair's exact byte difference, never an estimate.  Candidates
    with no row and rows with no candidate are items of their own.  What the items do not sum to is reported as
    `unexplained_bytes`, not filled in."""
    cand_list = list(_read_jsonl_gz(candidates_gz, on_truncated=lambda: None))
    cands: Dict[str, Mapping[str, Any]] = {os.path.join(c["root"], c["rel"]): c for c in cand_list}
    rows = {r["source"]: r for r in moved["rows"]}
    # the two totals are summed from the lists themselves, not from the pairing, so a duplicate key shows up
    cand_bytes = sum(int(c.get("bytes") or 0) for c in cand_list)
    row_bytes = sum(int(r.get("bytes") or 0) for r in moved["rows"])
    changed: List[Dict[str, Any]] = []
    for source, row in rows.items():
        cand = cands.get(source)
        if cand is None:
            continue
        delta = int(row.get("bytes") or 0) - int(cand.get("bytes") or 0)
        if delta == 0 and (row.get("files") is None or int(row.get("files") or 0) == int(cand.get("files") or 0)):
            continue
        item: Dict[str, Any] = {"source": source, "type": row["type"], "delta_bytes": delta,
                                "candidate_bytes": int(cand.get("bytes") or 0), "row_bytes": int(row.get("bytes") or 0),
                                "active_run": "active-run" in row.get("hold", [])}
        if row["type"] == "group":
            files_delta = int(row.get("files") or 0) - int(cand.get("files") or 0)
            item.update(candidate_files=int(cand.get("files") or 0), row_files=int(row.get("files") or 0),
                        files_delta=files_delta)
            item["change"] = ("members-added" if files_delta > 0 else "members-removed" if files_delta < 0
                              else "member-sizes-changed")
            stats = _group_member_stats(row.get("list_file"))
            if stats:
                item["unread_members"] = stats["unread_members"]
        else:
            item["change"] = "file-size-changed"
        changed.append(item)
    no_row = [{"source": src, "type": c["type"], "candidate_bytes": int(c.get("bytes") or 0)}
              for src, c in cands.items() if src not in rows]
    no_candidate = [{"source": src, "type": r["type"], "row_bytes": int(r.get("bytes") or 0)}
                    for src, r in rows.items() if src not in cands]
    by_change: Dict[str, Dict[str, int]] = {}
    for item in changed:
        slot = by_change.setdefault(item["change"], {"items": 0, "bytes": 0, "active_run_items": 0, "active_run_bytes": 0})
        slot["items"] += 1
        slot["bytes"] += item["delta_bytes"]
        if item["active_run"]:
            slot["active_run_items"] += 1
            slot["active_run_bytes"] += item["delta_bytes"]
    no_row_bytes = -sum(i["candidate_bytes"] for i in no_row)
    no_candidate_bytes = sum(i["row_bytes"] for i in no_candidate)
    explained = sum(v["bytes"] for v in by_change.values()) + no_row_bytes + no_candidate_bytes
    diff = row_bytes - cand_bytes
    excluded = moved["summary"].get("protected_excluded") or {"groups": 0, "files": 0, "bytes": 0, "dropped_rows": 0, "items": []}
    return {"candidate_bytes": cand_bytes, "candidate_count": len(cand_list), "row_bytes": row_bytes, "row_count": len(moved["rows"]),
            "difference_bytes": diff, "by_change": by_change, "changed": sorted(changed, key=lambda i: -abs(i["delta_bytes"])),
            "candidates_without_row": {"count": len(no_row), "bytes": no_row_bytes, "items": no_row},
            "rows_without_candidate": {"count": len(no_candidate), "bytes": no_candidate_bytes, "items": no_candidate},
            "explained_bytes": explained, "unexplained_bytes": diff - explained, "all_explained": diff == explained,
            "protected_members_left_out": {k: excluded.get(k, 0) for k in ("groups", "files", "bytes", "dropped_rows")},
            "protected_members_note": "보호 구성원은 이동 목록 행에서 이미 빼서 행 합에 들어가지 않으므로 차이의 항목이 아니다(참고).",
            "limit": "스캔 때는 묶음의 구성원 목록을 남기지 않아 추가·삭제·크기 변화가 섞인 묶음은 순증감(파일 수 차이의 부호)으로만 "
                     "가른다. 해시 때 읽지 못한 구성원은 크기를 몰라 개수만 적는다."}


def _hold_depth(held: Sequence[Mapping[str, Any]]) -> Dict[str, int]:
    """Held rows by how many reasons each has (a row can have several), at least 1 to 3 shown."""
    depth = max([3] + [len(r["hold"]) for r in held])
    counts = {str(n): 0 for n in range(1, depth + 1)}
    for row in held:
        counts[str(len(row["hold"]))] += 1
    return counts


def _hold_summary_line(ml: Mapping[str, Any]) -> str:
    depth = ", ".join(f"{n}사유 행 {c}개" for n, c in ml["held_rows_by_reason_count"].items())
    return (f"보류 행 {ml['held_rows']}개, 보류 사유 합 {ml['hold_reason_total']}건"
            f"(한 행이 사유를 여러 개 가질 수 있음; {depth})")


def _compare_section(compare: Optional[Mapping[str, Any]], remote_result: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    if compare is None:
        if remote_result is None:
            return {"status": "incomplete", "reason": "원격 측정이 없어 비교하지 않았다"}
        return {"status": "incomplete", "reason": "측정을 끝낸 원격 접두가 없어 비교하지 않았다"}
    status = "measured" if compare.get("basis") == "all-prefixes" else "partial"
    return {"status": status, **compare}


def _hold_counts(rows: Sequence[Mapping[str, Any]]) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for row in rows:
        for reason in row.get("hold", []):
            counts[reason] = counts.get(reason, 0) + 1
    return dict(sorted(counts.items()))


RUN_LOG = "runs.jsonl"
STAGE_ORDER = ("scan-targets", "scan-archives", "hash", "move-list", "remote", "compare", "render")


def _append_run(path: Path, row: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as stream:
        stream.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")


def _read_runs(path: Path) -> List[Dict[str, Any]]:
    """One merged row per run: a run's later line (its end) replaces its first (`running`)."""
    merged: Dict[str, Dict[str, Any]] = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("run_id"):
            merged[row["run_id"]] = row
    return list(merged.values())


def _prefix_name(row: Mapping[str, Any]) -> str:
    return str(row.get("name") or row.get("prefix") or "?")


def _split_prefixes(remote_result: Optional[Mapping[str, Any]]) -> Tuple[List[Mapping[str, Any]], List[Mapping[str, Any]]]:
    """(measured through to the end with a listing on disk, everything else)."""
    measured: List[Mapping[str, Any]] = []
    unfinished: List[Mapping[str, Any]] = []
    for row in (remote_result or {}).get("prefixes", []):
        listing = row.get("list_file")
        if row.get("status") == "measured" and listing and Path(listing).is_file():
            measured.append(row)
        else:
            unfinished.append(row)
    return measured, unfinished


def _compare_measured(raw_dir: Path, targets_dir: Path, remote_result: Optional[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    """Compare the NAS backup list with the remote prefixes that were measured to the end.

    NAS lines of a partial or unmeasured prefix are left out, never matched against 0 or an older value."""
    measured, unfinished = _split_prefixes(remote_result)
    if not measured:
        return None
    folder = raw_dir / "compare"
    folder.mkdir(parents=True, exist_ok=True)
    pieces: List[Path] = []
    nas_list = targets_dir / "nas-backup-list.tsv.gz"
    filtered: Optional[Path] = None
    try:
        for index, row in enumerate(measured):
            target = folder / f"remote-prefixed-{index}.tsv.gz"
            _prefixed_listing(Path(row["list_file"]), _prefix_name(row), target)
            pieces.append(target)
        if unfinished:
            drop = tuple((_prefix_name(row) + "/").encode("utf-8") for row in unfinished)
            filtered = folder / "nas-measured-prefixes.tsv.gz"
            with gzip.open(nas_list, "rb") as source, gzip.open(filtered, "wb") as sink:
                for line in source:
                    if not line.startswith(drop):
                        sink.write(line)
            nas_list = filtered
        counts = compare_lists(nas_list, pieces, folder / "work")
    finally:
        for piece in pieces + ([filtered] if filtered else []):
            piece.unlink(missing_ok=True)
    counts["basis"] = "measured-prefixes" if unfinished else "all-prefixes"
    counts["compared_prefixes"] = [_prefix_name(row) for row in measured]
    counts["excluded_prefixes"] = [{"prefix": _prefix_name(row), "status": row.get("status"),
                                    "reason": row.get("reason") or ("list-file-missing" if row.get("status") == "measured" else None)}
                                   for row in unfinished]
    return counts


def _render_only_missing(stages: "_Stages", raw_dir: Path) -> List[str]:
    missing = [f"{name} 단계 표지" for name in ("scan-targets", "hash", "move-list") if stages.get(name) is None]
    for label, path in (("scan 요약", raw_dir / "targets" / "summary" / "scan-summary.json"),
                        ("이동 목록 행", raw_dir / "targets" / "move-list-rows.json"),
                        ("후보 목록", raw_dir / "targets" / "candidates.jsonl.gz")):
        if not path.is_file():
            missing.append(f"{label}({path})")
    return missing


def inventory(spec: Mapping[str, Any], *, deadline_seconds: Optional[float] = None,
              now: Optional[float] = None, render_only: bool = False) -> Dict[str, Any]:
    """Five resumable stages (scan, size-only scan, hash, move list, remote), then the six report files.

    With `render_only` nothing is walked, hashed or measured: finished stage results are read and the six
    report files are written again (the comparison of measured remote prefixes is local and is redone)."""
    started_at = _utc_now()
    clock = time.monotonic()
    budget = deadline_seconds if deadline_seconds else spec.get("hash_deadline_seconds")
    deadline = clock + float(budget) if budget else None
    th = replace(Thresholds.defaults(), **dict(spec.get("thresholds") or {}))
    parent = os.path.abspath(spec["nas_parent"])
    targets = _expand_globs(parent, spec["root_globs"])
    archives = _expand_globs(parent, spec.get("size_only_globs") or [])
    if not targets:
        raise AuditError("no-roots", f"{parent} has no folder matching {spec['root_globs']}")
    groups = alias_map(targets)
    archive_groups = alias_map(archives) if archives else []
    db_root = os.path.abspath(spec["db_root"])
    raw, report = check_write_roots(spec["raw_out"], spec["report_out"], groups, db_root)
    check_write_roots(raw, report, archive_groups, None)
    raw_dir, report_dir = Path(raw), Path(report)
    stages = _Stages(raw_dir)
    if render_only:
        missing = _render_only_missing(stages, raw_dir)
        if missing:
            raise AuditError("render-only-missing-stages", "먼저 inventory를 끝까지 한 번 돌려야 한다: " + ", ".join(missing))
    raw_dir.mkdir(parents=True, exist_ok=True)
    report_dir.mkdir(parents=True, exist_ok=True)
    run_id = f"{started_at}-{os.getpid()}-{time.monotonic_ns()}"
    runs_file = stages.dir / RUN_LOG
    _append_run(runs_file, {"run_id": run_id, "started_at": started_at, "ended_at": None, "status": "running",
                            "nas_complete": None, "skipped_stages": [], "render_only": render_only})
    try:
        runner = _render_only_stages if render_only else _run_stages
        state = runner(spec, th, now, deadline, targets, archives, groups, db_root, raw_dir, stages)
        incomplete: List[str] = state["incomplete"]
        remote_result = state["remote_result"]
        finished_at = _utc_now()
        nas_incomplete = [item for item in incomplete if not item.startswith("원격")]
        current = {"run_id": run_id, "started_at": started_at, "ended_at": finished_at,
                   "status": "incomplete" if incomplete else "complete", "nas_complete": not nas_incomplete,
                   "skipped_stages": state["skipped"], "render_only": render_only}
        runs = [row for row in _read_runs(runs_file) if row.get("run_id") != run_id] + [current]
        measurement = _measurement(spec, stages, state, remote_result, raw_dir, bool(archives), started_at,
                                   finished_at, render_only, run_id, runs)
        summary = _build_summary(spec, th, started_at, finished_at, parent, targets, archives, groups,
                                 state["scan_summary"], state["archive_summary"], remote_result, state["compare"],
                                 state["moved"], state["hash_counts"], state["skipped"], incomplete, db_root,
                                 measurement, render_only)
        reconcile = _byte_reconcile(raw_dir / "targets" / "candidates.jsonl.gz", state["moved"])
        reconcile.update(scan_finished_at=measurement["nas_listing_at"]["finished_at"],
                         hash_finished_at=measurement["hash_finished_at"])
        summary["byte_reconcile"] = reconcile
        summary["move_list"]["protected_excluded"] = state["moved"]["summary"].get("protected_excluded")
        _write_json(report_dir / "inventory-summary.json", summary)
        _render_outputs(report_dir, summary, state["moved"])
        _append_run(runs_file, current)
        _write_json(report_dir / "raw-index.json", _raw_index(raw_dir))
    except BaseException as exc:
        _append_run(runs_file, {"run_id": run_id, "started_at": started_at, "ended_at": _utc_now(), "status": "failed",
                                "nas_complete": False, "skipped_stages": [], "render_only": render_only,
                                "error": f"{type(exc).__name__}: {exc}"[:300]})
        raise
    return {"status": current["status"], "nas_complete": current["nas_complete"], "run_id": run_id,
            "render_only": render_only, "incomplete": incomplete, "skipped_stages": state["skipped"],
            "files": [str(report_dir / name) for name in INVENTORY_FILES]}


def _run_stages(spec, th, now, deadline, targets, archives, groups, db_root, raw_dir, stages) -> Dict[str, Any]:
    skipped: List[str] = []
    incomplete: List[str] = []
    ran: List[str] = []
    call: Dict[str, Dict[str, Any]] = {}
    remote_cfg = spec.get("remote")
    remote_proc: Optional[subprocess.Popen] = None
    remote_work = raw_dir / "remote-run"
    remote_result: Optional[Dict[str, Any]] = None
    try:
        if remote_cfg:
            previous = stages.get("remote")
            if previous and previous.get("status") == "measured":
                remote_result = previous
                skipped.append("remote")
            else:
                call["remote"] = {"started_at": _utc_now()}
                ran.append("remote")
                remote_proc = _start_remote(remote_cfg, remote_work)
        targets_dir, archives_dir = raw_dir / "targets", raw_dir / "archives"

        def scan_stage(name: str, roots: List[str], folder: Path, **options: Any) -> Dict[str, Any]:
            mark = stages.get(name)
            summary_file = folder / "summary" / "scan-summary.json"
            if mark is not None and summary_file.exists():
                skipped.append(name)
                return _read_json(summary_file)
            began = _utc_now()
            call[name] = {"started_at": began}
            ran.append(name)
            result = scan(roots, folder, folder / "summary", th, now=now, **options)
            stages.mark(name, {"roots": len(roots), "started_at": began, "finished_at": _utc_now()})
            return result

        scan_summary = scan_stage("scan-targets", targets, targets_dir, db_root=db_root, nas_list=True)
        archive_summary: Optional[Dict[str, Any]] = None
        if archives:
            try:
                archive_summary = scan_stage("scan-archives", archives, archives_dir)
            except (AuditError, OSError) as exc:
                incomplete.append(f"크기만 재는 보관처 순회 실패: {exc}")
        candidates, hashes = targets_dir / "candidates.jsonl.gz", targets_dir / "hashes.jsonl.gz"
        hash_mark = stages.get("hash")
        if hash_mark is not None:
            skipped.append("hash")
            hash_counts = hash_mark["counts"]
        else:
            began = _utc_now()
            call["hash"] = {"started_at": began}
            ran.append("hash")
            hash_candidates(candidates, hashes, thresholds=th, resume=True, retry_not_hashed=True, deadline=deadline)
            hash_counts = _hash_tally(hashes)
            if not any(str(status).startswith("not-hashed") for status in hash_counts):
                stages.mark("hash", {"counts": hash_counts, "started_at": began, "finished_at": _utc_now()})
            else:
                incomplete.append("해시 마감에 걸려 일부 항목이 not-hashed 상태다(다시 실행하면 이어서 한다)")
        moved = _move_list_stage(stages, th, db_root, groups, targets_dir, skipped, ran, call)
        if remote_proc is not None:
            remote_result = _finish_remote(remote_proc, remote_cfg, remote_work)
            remote_proc = None
            call["remote"]["finished_at"] = _utc_now()
            if remote_result.get("status") == "measured":
                stages.mark("remote", remote_result)
        compare = _compare_stage(stages, raw_dir, targets_dir, remote_result, skipped, ran, call)
    finally:
        if remote_proc is not None:
            try:
                os.killpg(remote_proc.pid, 9)
            except OSError:
                pass
            remote_proc.wait()
    _remote_incomplete(remote_cfg, remote_result, incomplete)
    return {"scan_summary": scan_summary, "archive_summary": archive_summary, "remote_result": remote_result,
            "compare": compare, "moved": moved, "hash_counts": hash_counts, "skipped": skipped,
            "incomplete": incomplete, "ran": ran, "call": call}


def _move_list_current(stages: "_Stages") -> bool:
    """A move list is reused only when its mark is of the present rule version (a mark with none is version 1)."""
    mark = stages.get("move-list")
    if not isinstance(mark, dict):
        return False
    try:
        return int(mark.get("rules", 1)) >= MOVE_LIST_RULES
    except (TypeError, ValueError):
        return False


def _scanned_roots(summary_file: Path) -> Optional[List[str]]:
    """Roots a finished scan walked, in its order (projects can have been added since)."""
    summary = _read_json(summary_file)
    if not isinstance(summary, dict) or not isinstance(summary.get("roots"), list):
        return None
    return [row["root"] for row in summary["roots"] if not row.get("error")]


def _move_list_stage(stages, th, db_root, groups, targets_dir, skipped, ran, call) -> Dict[str, Any]:
    """Reuse a finished move list of the present rule version, else compute it from the local results (candidates,
    hashes, member lists and the same-cycle reports).  It never walks the whole tree, hashes or calls the remote."""
    rows_file = targets_dir / "move-list-rows.json"
    moved = _read_json(rows_file) if _move_list_current(stages) else None
    if moved is not None:
        skipped.append("move-list")
        return moved
    began = _utc_now()
    call["move-list"] = {"started_at": began}
    ran.append("move-list")
    moved = move_list(targets_dir / "candidates.jsonl.gz", targets_dir / "hashes.jsonl.gz", groups, db_root, th,
                      lists_dir=targets_dir / "group-lists",
                      scan_roots=_scanned_roots(targets_dir / "summary" / "scan-summary.json"))
    _write_json(rows_file, moved)
    if stages.get("hash") is not None:
        stages.mark("move-list", {"rows": len(moved["rows"]), "rules": MOVE_LIST_RULES, "started_at": began,
                                  "finished_at": _utc_now()})
    call["move-list"]["finished_at"] = _utc_now()
    return moved


def _compare_stage(stages, raw_dir, targets_dir, remote_result, skipped, ran, call) -> Optional[Dict[str, Any]]:
    """Compare against the prefixes measured to the end. A finished full comparison is reused; a partial one
    is local work and is redone each call (it is never marked, so a later full measure cannot inherit it)."""
    if remote_result is None or not _split_prefixes(remote_result)[0]:
        return None
    compare_file = raw_dir / "compare" / "compare.json"
    if remote_result.get("status") == "measured" and stages.get("compare") is not None and compare_file.exists():
        skipped.append("compare")
        return _read_json(compare_file)
    began = _utc_now()
    call["compare"] = {"started_at": began}
    ran.append("compare")
    compare = _compare_measured(raw_dir, targets_dir, remote_result)
    call["compare"]["finished_at"] = _utc_now()
    if compare is not None:
        _write_json(compare_file, compare)
        if compare["basis"] == "all-prefixes" and remote_result.get("status") == "measured":
            stages.mark("compare", {"started_at": began, "finished_at": call["compare"]["finished_at"]})
    return compare


def _remote_incomplete(remote_cfg, remote_result, incomplete: List[str]) -> None:
    if not remote_cfg:
        incomplete.append("원격(OneDrive) 측정이 spec에 없다: 미완료")
        return
    status = (remote_result or {}).get("status")
    if status == "measured":
        return
    if status == "partial":
        measured, unfinished = _split_prefixes(remote_result)
        total = len(remote_result.get("prefixes", []))
        names = ", ".join(_prefix_name(row) for row in unfinished) or "없음"
        incomplete.append(f"원격(OneDrive) 일부 접두({len(measured)}/{total}) 측정, 미완료 접두: {names}")
    else:
        incomplete.append("원격(OneDrive) 측정 미완료: "
                          + str((remote_result or {}).get("reason") or "사유 미기록(상태 " + str(status or "없음") + ")"))


def _render_only_stages(spec, th, now, deadline, targets, archives, groups, db_root, raw_dir, stages) -> Dict[str, Any]:
    """Read what the finished stages left; never walk, hash or start the remote.  A move list of an older rule
    version is computed again from local results (see `_move_list_stage`)."""
    skipped = ["scan-targets", "hash"]
    incomplete: List[str] = []
    ran: List[str] = []
    call: Dict[str, Dict[str, Any]] = {}
    targets_dir, archives_dir = raw_dir / "targets", raw_dir / "archives"
    scan_summary = _read_json(targets_dir / "summary" / "scan-summary.json")
    archive_summary: Optional[Dict[str, Any]] = None
    if archives:
        archive_file = archives_dir / "summary" / "scan-summary.json"
        if stages.get("scan-archives") is not None and archive_file.exists():
            archive_summary = _read_json(archive_file)
            skipped.append("scan-archives")
        else:
            incomplete.append("크기만 재는 보관처 순회 결과가 없다(render-only는 순회하지 않는다)")
    moved = _move_list_stage(stages, th, db_root, groups, targets_dir, skipped, ran, call)
    hash_counts = stages.get("hash")["counts"]
    remote_cfg = spec.get("remote")
    remote_result: Optional[Dict[str, Any]] = None
    if remote_cfg:
        previous = stages.get("remote")
        recorded = _read_json(raw_dir / "remote-run" / "status" / "remote-measure.json")
        if isinstance(previous, dict) and previous.get("status") == "measured":
            remote_result = previous
        elif isinstance(recorded, dict):
            remote_result = recorded
        else:
            remote_result = {"status": "unmeasured", "reason": "측정 결과 파일이 없다(render-only는 원격을 다시 재지 않는다)",
                             "host": remote_cfg.get("host"), "prefixes": []}
        if recorded is not None or previous is not None:
            skipped.append("remote")
    compare = _compare_stage(stages, raw_dir, targets_dir, remote_result, skipped, ran, call)
    _remote_incomplete(remote_cfg, remote_result, incomplete)
    return {"scan_summary": scan_summary, "archive_summary": archive_summary, "remote_result": remote_result,
            "compare": compare, "moved": moved, "hash_counts": hash_counts, "skipped": skipped,
            "incomplete": incomplete, "ran": ran, "call": call}


def _mtime_utc(path: Path) -> Optional[str]:
    try:
        return datetime.datetime.fromtimestamp(path.stat().st_mtime, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except OSError:
        return None


def _measurement(spec, stages, state, remote_result, raw_dir, has_archives, started_at, finished_at, render_only,
                 run_id, runs) -> Dict[str, Any]:
    """When each stage was measured and which calls produced it (this call only shows its own window)."""
    skipped, ran, call = state["skipped"], state["ran"], state["call"]
    rows: List[Dict[str, Any]] = []
    remote_file = raw_dir / "remote-run" / "status" / "remote-measure.json"
    for name in STAGE_ORDER:
        row: Dict[str, Any] = {"stage": name, "started_at": None, "finished_at": None, "recorded_at": None,
                               "this_call": name in ran, "reused": name in skipped, "status": "not-run", "note": ""}
        mark = stages.get(name) if name not in ("render", "remote", "compare") else None
        if name == "render":
            row.update(started_at=finished_at, finished_at=finished_at, this_call=True, reused=False, status="done",
                       note="보고서 여섯 파일을 이번 호출에서 썼다(시작=끝: 계산을 마친 시각)")
        elif name == "scan-archives" and not has_archives:
            row.update(status="not-requested", note="spec에 크기만 재는 보관처가 없다")
        elif name == "remote":
            if not spec.get("remote"):
                row.update(status="not-requested", note="spec에 원격 측정이 없다")
            else:
                data = remote_result or {}
                times = call.get("remote", {})
                row["started_at"] = data.get("started_at") or times.get("started_at")
                row["finished_at"] = data.get("finished_at") or times.get("finished_at")
                row["recorded_at"] = _mtime_utc(remote_file)
                status = data.get("status")
                row["status"] = {"measured": "done", "partial": "partial"}.get(status, "incomplete" if remote_result else "not-run")
                row["reused"] = "remote" in skipped
                if not row["started_at"] and row["recorded_at"]:
                    row["note"] = "측정 시각이 파일에 없어 결과 파일의 기록 시각을 적었다"
                if render_only:
                    row["note"] = (row["note"] + "; " if row["note"] else "") + "render-only: 원격을 다시 재지 않았다"
        elif name == "compare":
            compare = state["compare"]
            data = stages.get("compare") or {}
            times = call.get("compare") or data
            row["started_at"], row["finished_at"] = times.get("started_at"), times.get("finished_at")
            if compare is not None:
                row["status"] = "done" if compare.get("basis") == "all-prefixes" else "partial"
                if compare.get("basis") != "all-prefixes":
                    row["note"] = "측정된 접두만 비교(표지 없음, 호출마다 다시 계산)"
            else:
                row["status"] = "not-run"
                row["note"] = "측정을 끝낸 원격 접두가 없어 비교하지 않았다"
        else:
            data = mark or {}
            times = data if data else call.get(name, {})
            row["started_at"], row["finished_at"] = times.get("started_at"), times.get("finished_at")
            if mark is not None:
                row["status"] = "done"
            elif name in call:
                row["status"] = "incomplete"
                row["note"] = "이번 호출에서 끝내지 못했다(표지 없음)"
            if mark is not None and not row["started_at"]:
                row["note"] = "이전 기록에 시작 시각이 없다(미상)"
        rows.append(row)
    by_stage = {row["stage"]: row for row in rows}
    return {"this_call": {"run_id": run_id, "started_at": started_at, "finished_at": finished_at,
                          "render_only": render_only,
                          "note": "이 창은 이번 호출만이다. 재사용한 단계의 측정 시각은 단계 표를 본다"},
            "nas_listing_at": {"started_at": by_stage["scan-targets"]["started_at"],
                               "finished_at": by_stage["scan-targets"]["finished_at"]},
            "hash_finished_at": by_stage["hash"]["finished_at"],
            "stages": rows, "runs": runs,
            "runs_note": "각 호출은 시작 줄과 끝 줄이 있고 한 행으로 합쳤다. 끝 줄이 없으면 running으로 남은 중간 종료다. "
                         "이력은 runs.jsonl이 생긴 호출부터이며 그 이전 호출은 단계 표의 시각으로만 알 수 있다"}


def _build_summary(spec, th, started_at, finished_at, parent, targets, archives, groups, scan_summary,
                   archive_summary, remote_result, compare, moved, hash_counts, skipped, incomplete,
                   db_root, measurement, render_only=False) -> Dict[str, Any]:
    roots = [_root_summary(row) for row in scan_summary["roots"]]
    by_name = []
    for row in roots:
        for name in row["names"]:
            by_name.append({"name": name, "physical": row["root"], "files": row["files"], "bytes": row["bytes"]})
    uploads = sum(r["backup_rule"]["bytes"] * max(len(r["names"]), 1) for r in roots)
    upload_files = sum(r["backup_rule"]["files"] * max(len(r["names"]), 1) for r in roots)
    rows = moved["rows"]
    movable = [r for r in rows if not r["hold"]]
    held = [r for r in rows if r["hold"]]
    cross = [r for r in rows if "cross-filesystem" in r["hold"]]
    archive_rows = [_root_summary(row) for row in (archive_summary or {}).get("roots", [])]
    return {
        "schema": SCHEMA,
        "measured": {"started_at": started_at, "finished_at": finished_at, "host": (spec.get("remote") or {}).get("host"),
                     "window": "이번 호출", "render_only": render_only},
        "measurement": measurement,
        "scope": {"nas_parent": parent, "root_globs": list(spec["root_globs"]),
                  "size_only_globs": list(spec.get("size_only_globs") or []), "target_roots": targets,
                  "size_only_roots": archives, "thresholds": dict(th.__dict__),
                  "remote_root": (spec.get("remote") or {}).get("root"),
                  "trash_root": (spec.get("remote") or {}).get("trash_root")},
        "aliases": scan_summary.get("aliases", []),
        "nas": {"physical_roots": roots, "by_name": by_name,
                "totals": {"files": _sum(roots, "files"), "bytes": _sum(roots, "bytes"), "dirs": _sum(roots, "dirs"),
                           "links": _sum(roots, "links"),
                           "backup_rule": {"files": sum(r["backup_rule"]["files"] for r in roots),
                                           "bytes": sum(r["backup_rule"]["bytes"] for r in roots)},
                           "backup_rule_with_alias_copies": {"files": upload_files, "bytes": uploads},
                           "never_uploaded": {"files": sum(r["never_uploaded"]["files"] for r in roots),
                                              "bytes": sum(r["never_uploaded"]["bytes"] for r in roots)},
                           "hardlink_duplicates": _sum(roots, "hardlink_duplicates"),
                           "unreadable_paths": _sum(roots, "unreadable_paths"), "unknown_bytes": None,
                           "candidates": {"files": sum((r["candidates"] or {}).get("files", 0) for r in roots),
                                          "groups": sum((r["candidates"] or {}).get("groups", 0) for r in roots),
                                          "bytes": sum((r["candidates"] or {}).get("bytes", 0) for r in roots)}}},
        "size_only": {"roots": archive_rows,
                      "totals": {"files": _sum(archive_rows, "files"), "bytes": _sum(archive_rows, "bytes"),
                                 "unreadable_paths": _sum(archive_rows, "unreadable_paths")},
                      "status": "measured" if archive_summary else ("not-requested" if not archives else "unmeasured")},
        "remote": _remote_section(remote_result, groups),
        "compare": _compare_section(compare, remote_result),
        "baseline_2026_11": dict(BASELINE_2026_11, note="비교 기준일 뿐 현재 값이 아니다"),
        "move_list": {"rows": len(rows), "movable_rows": len(movable), "held_rows": len(held),
                      "movable_bytes": sum(r["bytes"] or 0 for r in movable),
                      "held_bytes": sum(r["bytes"] or 0 for r in held),
                      "hold_reasons": _hold_counts(rows), "hold_reason_total": sum(len(r["hold"]) for r in held),
                      "held_rows_by_reason_count": _hold_depth(held), "cross_filesystem_rows": len(cross),
                      "same_filesystem_rows": len(rows) - len(cross), "db_root": db_root,
                      "db_root_exists": os.path.exists(db_root), "unresolved_routes": moved["summary"]["unresolved_routes"],
                      "hash_status": hash_counts,
                      "held_by_release": moved["summary"].get("held_by_release") or _release_totals(rows)},
        "bundles": moved.get("bundles") or [], "chains": moved.get("chains") or [],
        "readers_read": moved.get("readers_read") or {"coverage": [], "problem": "not-read"},
        "stages": {"skipped_on_rerun": skipped},
        "incomplete": incomplete,
    }


def _fmt_bytes(value: Any) -> str:
    if value is None:
        return "미상"
    number = float(value)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(number) < 1000 or unit == "TB":
            return f"{int(number)} B" if unit == "B" else f"{number:.1f} {unit}"
        number /= 1000
    return str(value)


def _cell(value: Any) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ")


def _table(headers: Sequence[str], rows: Iterable[Sequence[Any]]) -> List[str]:
    lines = ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"]
    lines += ["| " + " | ".join(_cell(c) for c in row) + " |" for row in rows]
    return lines


def _when(value: Any) -> str:
    return str(value) if value else "미상"


def _measurement_head(summary: Mapping[str, Any]) -> List[str]:
    m = summary["measurement"]
    call, remote = m["this_call"], next(r for r in m["stages"] if r["stage"] == "remote")
    remote_when = (f"{_when(remote['started_at'])} ~ {_when(remote['finished_at'])}" if remote["started_at"] or remote["finished_at"]
                   else (f"기록 시각 {remote['recorded_at']}(측정 시각 미기록)" if remote["recorded_at"] else "측정 기록 없음"))
    return [f"- 이번 호출(이 보고서를 쓴 호출의 창): {call['started_at']} ~ {call['finished_at']} (UTC)"
            + (" — 보고서만 다시 만듦(--render-only), 순회·해시·원격 측정 없음" if call["render_only"] else ""),
            f"- NAS 목록 시각(scan-targets): {_when(m['nas_listing_at']['started_at'])} ~ {_when(m['nas_listing_at']['finished_at'])} (UTC)",
            f"- 해시 종료 시각: {_when(m['hash_finished_at'])} (UTC)",
            f"- 원격 측정 시각: {remote_when} (UTC)"]


def _measurement_section(m: Mapping[str, Any]) -> List[str]:
    out = ["## 측정 시각", "", "단계마다 언제 측정했고 이번 호출에서 했는지 이전 호출 결과를 재사용했는지 적는다. "
           "머리의 \"이번 호출\" 창은 이번 호출만이다.", ""]
    names = {"done": "완료", "partial": "일부만", "incomplete": "미완료", "not-run": "안 함", "not-requested": "요청 없음"}
    table = []
    for r in m["stages"]:
        when_start = _when(r["started_at"]) if r["started_at"] or not r["recorded_at"] else f"(기록 시각 {r['recorded_at']})"
        table.append((r["stage"], when_start, _when(r["finished_at"]) if r["finished_at"] or not r["recorded_at"] else "미상",
                      "예" if r["this_call"] else "아니오",
                      "예(이전 호출)" if r["reused"] else "아니오", names.get(r["status"], r["status"]), r["note"]))
    out += _table(["단계", "시작(UTC)", "끝(UTC)", "이번 호출에서 함", "이전 호출 재사용", "상태", "비고"], table)
    out += ["", "### 실행 이력(`stages/runs.jsonl`)", ""]
    rows = []
    for r in m["runs"]:
        status = {"running": "running(끝 기록 없음, 중간 종료)"}.get(r.get("status"), r.get("status"))
        rows.append((r["run_id"], r.get("started_at"), _when(r.get("ended_at")), status,
                     {True: "예", False: "아니오"}.get(r.get("nas_complete"), "미상"),
                     ", ".join(r.get("skipped_stages") or []) or "없음", "예" if r.get("render_only") else "아니오"))
    out += _table(["실행", "시작", "끝", "상태", "NAS 완료", "재사용 단계", "render-only"], rows)
    out += ["", f"- {m['runs_note']}", ""]
    return out


def _render_report(summary: Mapping[str, Any]) -> str:
    nas, remote = summary["nas"], summary["remote"]
    totals = nas["totals"]
    out = ["# NAS·OneDrive 산출물 인벤토리", ""] + _measurement_head(summary)
    out += [f"- 원격 측정 host: {summary['measured']['host'] or '없음'}",
            f"- 상태: {'완료' if not summary['incomplete'] else '미완료 항목 있음'}", ""]
    out += _measurement_section(summary["measurement"])
    if summary["incomplete"]:
        out += ["## 미완료 항목", ""] + [f"- {item}" for item in summary["incomplete"]] + [""]
    scope = summary["scope"]
    out += ["## 1. 실측 범위", "", f"- NAS 상위 폴더: `{scope['nas_parent']}`",
            f"- 이동 목록 대상 규칙: {', '.join(scope['root_globs'])}(실행 시점 glob 결과 {len(scope['target_roots'])}개 이름)",
            f"- 크기만 재는 보관처 규칙: {', '.join(scope['size_only_globs']) or '없음'}(결과 {len(scope['size_only_roots'])}개)",
            f"- 임계값: 낱개 대형 {_fmt_bytes(scope['thresholds']['large_file_bytes'])}, 묶음 파일 수 "
            f"{scope['thresholds']['group_files']}, 묶음 크기 {_fmt_bytes(scope['thresholds']['group_bytes'])}", ""]
    out += ["### 별칭 표", ""]
    out += (_table(["물리 루트", "이름(별칭 포함)"], [(a["physical"], ", ".join(a["names"])) for a in summary["aliases"]])
            if summary["aliases"] else ["별칭 없음(모든 이름이 서로 다른 물리 루트다)."])
    out += ["", "## 2. NAS 실측(물리 루트별)", ""]
    out += _table(["물리 루트", "프로젝트", "이름 수", "파일", "바이트", "링크", "읽지 못한 경로", "하드링크 중복"],
                  [(r["root"], r["project"], len(r["names"]), r["files"], f"{r['bytes']} ({_fmt_bytes(r['bytes'])})",
                    r["links"], r["unreadable_paths"], r["hardlink_duplicates"]) for r in nas["physical_roots"]])
    out += ["", "### 이름별", ""]
    out += _table(["이름", "물리 루트", "파일", "바이트"],
                  [(n["name"], n["physical"], n["files"], _fmt_bytes(n["bytes"])) for n in nas["by_name"]])
    out += ["", "### 합계", "",
            f"- NAS 전체(물리, 중복 제외): {totals['files']:,}개, {totals['bytes']} B ({_fmt_bytes(totals['bytes'])})",
            f"- 백업 규칙 적용분(물리): {totals['backup_rule']['files']:,}개, {_fmt_bytes(totals['backup_rule']['bytes'])}",
            f"- 백업 규칙 적용분(이름별 사본 포함): {totals['backup_rule_with_alias_copies']['files']:,}개, "
            f"{_fmt_bytes(totals['backup_rule_with_alias_copies']['bytes'])}",
            f"- 백업 규칙 밖(올리지 않는 파일): {totals['never_uploaded']['files']:,}개, "
            f"{_fmt_bytes(totals['never_uploaded']['bytes'])}",
            f"- 하드링크 중복(한 번만 센 건수): {totals['hardlink_duplicates']}",
            f"- 읽지 못한 경로: {totals['unreadable_paths']}곳(바이트는 미상)",
            f"- 원시 후보: 낱개 {totals['candidates']['files']:,}개 + 묶음 {totals['candidates']['groups']:,}개, "
            f"{_fmt_bytes(totals['candidates']['bytes'])}", ""]
    kinds: Dict[str, List[int]] = {}
    for root in nas["physical_roots"]:
        for kind, row in root["raw_by_kind"].items():
            slot = kinds.setdefault(kind, [0, 0])
            slot[0] += row["files"]
            slot[1] += row["bytes"]
    if kinds:
        cand = totals["candidates"]
        out += ["### 원시 종류별(전체 원시 파일)", ""] + _table(["종류", "파일", "바이트"],
                                                           [(k, v[0], _fmt_bytes(v[1])) for k, v in sorted(kinds.items())])
        out += ["", f"- 원시 종류 전체 합계: {sum(v[0] for v in kinds.values()):,}개, "
                    f"{_fmt_bytes(sum(v[1] for v in kinds.values()))}(위 표는 후보로 묶이지 않은 원시 파일도 센다)",
                f"- 이동 후보 집합(낱개 {cand['files']:,}개 + 묶음 {cand['groups']:,}개) 합계: {_fmt_bytes(cand['bytes'])}", ""]
    size_only = summary["size_only"]
    out += ["## 3. 크기만 잰 보관처(이동 목록·해시 제외)", ""]
    out += (_table(["폴더", "파일", "바이트", "읽지 못한 경로"],
                   [(r["root"], r["files"], _fmt_bytes(r["bytes"]), r["unreadable_paths"]) for r in size_only["roots"]])
            if size_only["roots"] else [f"측정 없음({size_only['status']})."])
    out += ["", "## 4. 원격(OneDrive artifact_backup)", ""]
    if remote["status"] == "partial":
        names = ", ".join(f"{p['prefix']}({p['status']}{': ' + str(p['reason']) if p.get('reason') else ''})"
                          for p in remote["unfinished_prefixes"]) or "없음"
        out += [f"**미완료** — 일부 접두({remote['measured_prefixes']}/{remote['total_prefixes']}) 측정, 미완료 접두: {names}", ""]
    elif remote["status"] != "measured":
        out += [f"**미완료** — 원격 상태: {remote['status']}, 이유: {remote.get('reason') or '사유 미기록'}", ""]
    if remote["prefixes"]:
        out += _table(["접두", "종류", "상태", "파일", "바이트", "이유"],
                      [(p["prefix"], p["kind"], p["status"], p.get("files", "미측정"),
                        _fmt_bytes(p["bytes"]) if "bytes" in p else "미측정", p.get("reason", "")) for p in remote["prefixes"]])
        rt = remote.get("totals") or {}
        out += ["", f"- 완료한 접두 합계: {rt.get('files', 0):,}개, {_fmt_bytes(rt.get('bytes', 0))} "
                    f"(미완료 접두 {rt.get('incomplete_prefixes', 0)}개는 합계에 넣지 않았다)"]
    trash = remote.get("trash") or {}
    out += ["", "### 휴지통(별도)", ""]
    out += ([f"- artifact_backup_trash: {trash.get('files')}개, {_fmt_bytes(trash.get('bytes'))}"]
            if trash.get("status") == "measured" else [f"- 미완료: {trash.get('reason', '미측정')}"])
    account = remote.get("account_usage")
    out += ["", "### 계정 사용량(별도)", ""]
    out += ([f"- {json.dumps(account, sort_keys=True)}"] if account else ["- 미완료: 측정하지 못했다"])
    out += ["", "## 5. 비교(NAS 백업 대상 ↔ 원격)", ""]
    compare = summary["compare"]
    if compare["status"] in ("measured", "partial"):
        if compare["status"] == "partial":
            out += [f"**미완료(일부 비교)** — 측정된 접두 {len(compare['compared_prefixes'])}개만 비교, "
                    f"미완료 접두 {len(compare['excluded_prefixes'])}개 제외. 제외한 접두는 0이나 과거 값으로 채우지 않았다.",
                    "- 비교한 접두: " + (", ".join(compare["compared_prefixes"]) or "없음"),
                    "- 제외한 접두(미완료): " + ", ".join(
                        f"{e['prefix']}({e['status']}{': ' + str(e['reason']) if e.get('reason') else ''})"
                        for e in compare["excluded_prefixes"]), ""]
        out += [f"- NAS에만 있음(nas-only, 누락): {compare['nas_only']:,}개, {_fmt_bytes(compare['nas_only_bytes'])}",
                f"- 원격에만 있음(remote-only): {compare['remote_only']:,}개, {_fmt_bytes(compare['remote_only_bytes'])}",
                f"- 크기 다름(size-diff): {compare['size_diff']:,}개", f"- 같음: {compare['same']:,}개",
                "- 규칙 재현은 근사다. 차이는 위 숫자로 드러난다."]
        if compare["status"] == "partial":
            out += ["- 위 숫자는 비교한 접두만의 값이다. 제외한 접두의 누락·중복은 이 보고서로 알 수 없다."]
    else:
        out += [f"**미완료** — {compare['reason']}"]
    base = summary["baseline_2026_11"]
    out += ["", "## 6. 11월 기록(비교 기준, 현재 값 아님)", "",
            f"- NAS {base['nas_gb']} GB, {base['nas_files']:,}개 / 원격의 기준 프로젝트 {base['remote_baseline_project_gb']} GB / "
            f"artifact_backup {base['artifact_backup_gb']} GB", "",
            "## 7. 이동 목록 요약", ""]
    ml = summary["move_list"]
    out += [f"- 행 {ml['rows']}개: 이동 후보 {ml['movable_rows']}개({_fmt_bytes(ml['movable_bytes'])}), "
            f"보류 {ml['held_rows']}개({_fmt_bytes(ml['held_bytes'])})",
            f"- {_hold_summary_line(ml)}",
            f"- 보류 사유별 행 수: {json.dumps(ml['hold_reasons'], ensure_ascii=False, sort_keys=True)}",
            f"- {_release_line(ml)}",
            f"- 이동 목록 규칙 버전: {MOVE_LIST_RULES}(묶음 행의 구성원에서 보고서 예시를 뺀다)"]
    pe = ml.get("protected_excluded") or {}
    out += [f"- 묶음 구성원에서 뺀 보호 구성원(보고서 예시): 묶음 {pe.get('groups', 0)}개, {pe.get('files', 0):,}개, "
            f"{pe.get('bytes', 0)} B ({_fmt_bytes(pe.get('bytes', 0))}); 구성원이 없어져 행을 만들지 않은 묶음 "
            f"{pe.get('dropped_rows', 0)}개"]
    for item in sorted(pe.get("items") or [], key=lambda i: -i["bytes"])[:20]:
        out.append(f"  - `{item['source']}`: {item['files']:,}개, {_fmt_bytes(item['bytes'])}"
                   + (" (행 없음)" if item["row_dropped"] else ""))
    out += ["- 이번 작업은 읽기와 해시만 했다. 실제 이동·삭제는 없다. 자세한 행은 `move-list.md`.", ""]
    out += _render_byte_reconcile(summary["byte_reconcile"])
    return "\n".join(out) + "\n"


_CHANGE_LABEL = {"members-added": "구성원 추가(순증가)", "members-removed": "구성원 삭제(순감소)",
                 "member-sizes-changed": "구성원 크기 변화(파일 수 같음)", "file-size-changed": "낱개 파일 크기 변화"}


def _signed(value: int) -> str:
    return f"{value:+,} B"


def _render_byte_reconcile(rec: Mapping[str, Any]) -> List[str]:
    out = ["## 8. 바이트 대조(스캔 시점 후보 합 ↔ 해시 시점 이동 목록 행 합)", "",
           f"- 스캔 시점 후보 합: {rec['candidate_bytes']:,} B ({_fmt_bytes(rec['candidate_bytes'])}), 후보 {rec['candidate_count']:,}개 "
           f"(스캔 끝 {_when(rec.get('scan_finished_at'))} UTC)",
           f"- 해시 시점 이동 목록 행 합(이동 후보+보류): {rec['row_bytes']:,} B ({_fmt_bytes(rec['row_bytes'])}), 행 {rec['row_count']:,}개 "
           f"(해시 끝 {_when(rec.get('hash_finished_at'))} UTC)",
           f"- 차이(행 합 − 후보 합): {_signed(rec['difference_bytes'])}", "", "차이의 항목(후보와 행을 원본 경로로 짝지어 각 짝의 바이트 차이를 센다):", ""]
    table = []
    for change, label in _CHANGE_LABEL.items():
        slot = rec["by_change"].get(change)
        if slot:
            table.append((label, slot["items"], _signed(slot["bytes"]),
                          f"활성 실행 보류 {slot['active_run_items']}개, {_signed(slot['active_run_bytes'])}"))
    cw, rw = rec["candidates_without_row"], rec["rows_without_candidate"]
    table.append(("후보는 있으나 행 없음", cw["count"], _signed(cw["bytes"]), "묶음의 구성원이 모두 보호 구성원이거나 물러나거나 옮긴 묶음에 든 경우 등"))
    table.append(("행은 있으나 후보 없음", rw["count"], _signed(rw["bytes"]), ""))
    out += _table(["항목", "개수", "바이트", "비고"], table)
    out += ["", f"- 항목 합: {_signed(rec['explained_bytes'])}"]
    out += (["- **모두 설명됨**: 항목 합이 차이와 같다."] if rec["all_explained"] else
            [f"- **설명되지 않음**: {_signed(rec['unexplained_bytes'])}(0이나 추정으로 채우지 않았다)"])
    left = rec["protected_members_left_out"]
    out += [f"- (참고) 묶음에서 뺀 보호 구성원: 묶음 {left['groups']}개, {left['files']:,}개, {left['bytes']:,} B — "
            f"{rec['protected_members_note']}"]
    if rec["changed"]:
        out += ["", "### 바뀐 짝(바이트 차이 큰 순, 최대 20개)", ""]
        out += _table(["원본", "변화", "후보 바이트", "행 바이트", "차이", "파일 수(후보→행)", "활성 실행", "읽지 못한 구성원"],
                      [(i["source"], _CHANGE_LABEL.get(i["change"], i["change"]), i["candidate_bytes"], i["row_bytes"],
                        _signed(i["delta_bytes"]),
                        f"{i['candidate_files']}→{i['row_files']}" if "candidate_files" in i else "-",
                        "예" if i["active_run"] else "아니오", i.get("unread_members", "-"))
                       for i in rec["changed"][:20]])
    out += ["", f"- 한계: {rec['limit']}"]
    return out


def _evidence_text(row: Mapping[str, Any]) -> str:
    text = json.dumps(row.get("evidence") or [], ensure_ascii=False, sort_keys=True)
    return text if len(text) <= 400 else text[:397] + "..."


_MD_ROW_LIMIT = 300


_BUNDLE_LIMIT = 60
_READER_LIMIT = 4


def _readers_text(readers: Optional[Sequence[Mapping[str, Any]]]) -> str:
    """`cycle count(with hash)` of the readers, most mentions first."""
    if readers is None:
        return "모름"
    shown = [f"{e['cycle'].split('/')[-1]} {e['count']:,}건(해시 {e['with_hash']:,})" for e in readers[:_READER_LIMIT]]
    return (", ".join(shown) + (f" 외 {len(readers) - _READER_LIMIT}개" if len(readers) > _READER_LIMIT else "")) or "없음"


def _release_line(ml: Mapping[str, Any]) -> str:
    parts = [f"{RELEASE_LABEL[kind]} {slot['rows']}행 {_fmt_bytes(slot['bytes'])}"
             for kind, slot in ml["held_by_release"].items() if slot["rows"]]
    return "보류가 풀리는 조건별: " + (", ".join(parts) or "보류 없음")


def _render_bundles(summary: Mapping[str, Any]) -> List[str]:
    bundles, chains, read = summary["bundles"], summary["chains"], summary["readers_read"]
    out = ["## 묶음마다 누가 읽고 무엇이 되면 풀리나", "",
           "있는 곳은 사이클과 그 아래 경로다(기록 폴더를 통째로 옮겨도 같다). 읽는 쪽은 같은 기록 폴더의 다른 사이클 글이 "
           "경로나 해시로 부른 것이고, 글에 흔적이 없는 읽기는 나오지 않는다. 지울지는 묶음을 보고 사람이 정한다. "
           f"승인받아 지운 묶음은 그 사이클의 `{artifact_directory_bundle.DESCRIPTOR_DIRECTORY}/raw-results"
           f"{artifact_directory_bundle.RETIRED_SUFFIX}` 표지로 알아보고 「물러남」으로, 표지에 옮긴 자리가 있으면 「옮김」으로 적는다(파일과 크기는 그 전 값).", ""]
    if read["problem"]:
        out += [f"- **읽는 쪽을 찾지 못함**: {read['problem']}", ""]
    for row in read["coverage"]:
        out.append(f"- {row['root']}: 글 {row['files']:,}개({_fmt_bytes(row['bytes'])})를 읽음. 앞부분만 읽은 큰 글 "
                   f"{row['head_only_files']}개, 건너뛴 표본 폴더 {row['sample_folders_skipped']}개, 못 읽음 {row['unreadable']}개")
    for state, words in (("retired", ("물러난", "승인받아 지운")), ("moved", ("옮긴", "원자료 자리로 옮긴"))):
        gone = [b["retirement"] for b in bundles if b["state"] == state]
        if gone:
            out.append(f"- {words[0]} 묶음 {len(gone)}개: {words[1]} 파일 {sum(g['deleted_files'] for g in gone):,}개, "
                       f"{_fmt_bytes(sum(g['deleted_bytes'] for g in gone))}")
    if chains:
        out += ["", "### 서로 읽는 덩어리", ""]
        out += _table(["덩어리", "크기", "묶음 수", "묶음"],
                      [(c["id"], _fmt_bytes(c["bytes"]), len(c["bundles"]), ", ".join(b.split("/", 2)[-1] for b in c["bundles"][:8])
                        + (f" 외 {len(c['bundles']) - 8}개" if len(c["bundles"]) > 8 else "")) for c in chains])
    out += ["", f"### 묶음({len(bundles)}개, 큰 순 {min(len(bundles), _BUNDLE_LIMIT)}개. 전체는 `inventory-summary.json`의 `bundles`)", ""]
    out += _table(["사이클", "경로", "묶음 해시", "파일", "크기", "상태", "덩어리", "읽는 쪽", "풀리는 조건"],
                  [(b["cycle"] or f"({b['root']})", b["path"] or ".", (b["bundle_hash"] or "")[:19], f"{b['files']:,}",
                    _fmt_bytes(b["bytes"]), STATE_LABEL[b["state"]] + (f"({b['unclosed_days']}일째)" if b["state"] == "unclosed" else ""),
                    b["chain"] or "", _readers_text(b["readers"]), b["release"]) for b in bundles[:_BUNDLE_LIMIT]])
    return out + [""]


def _render_move_list_md(summary: Mapping[str, Any], moved: Mapping[str, Any]) -> str:
    ml = summary["move_list"]
    rows = moved["rows"]
    out = ["# 소급 이동 목록", "",
           "> **실행 전 확인(원격 보존 위험)**: 원본을 옮긴 뒤 다음 `sync --backup-dir`가 돌면 원격 `artifact_backup`의 "
           "사본이 휴지통(`artifact_backup_trash`)으로 가고 90일 뒤 비워진다. 사용자 확인이 먼저다.",
           "> **이번에는 아무것도 이동·삭제하지 않았다.** 이 문서는 읽기와 해시 결과만 담는다.", "",
           f"- 이번 호출 측정 끝: {summary['measured']['finished_at']} (UTC)"
           f"{' (보고서만 다시 만듦: --render-only)' if summary['measured'].get('render_only') else ''}"
           f" / NAS 목록 {summary['measurement']['nas_listing_at']['finished_at'] or '미상'}"
           f" / 해시 종료 {summary['measurement']['hash_finished_at'] or '미상'} (UTC)",
           f"- 목적지 루트: `{ml['db_root']}`(존재: {'예' if ml['db_root_exists'] else '아니오 — 가장 가까운 상위 폴더의 장치로 비교'})",
           f"- 같은 파일시스템 행: {ml['same_filesystem_rows']}개, 다른 장치(보류) 행: {ml['cross_filesystem_rows']}개",
           f"- 행 {ml['rows']}개: 이동 후보 {ml['movable_rows']}개({_fmt_bytes(ml['movable_bytes'])}), "
           f"보류 {ml['held_rows']}개({_fmt_bytes(ml['held_bytes'])})",
           f"- {_hold_summary_line(ml)}",
           f"- 보류 사유별 행 수: {json.dumps(ml['hold_reasons'], ensure_ascii=False, sort_keys=True)}",
           f"- 해석하지 못한 route 기록: {ml['unresolved_routes']}개(선언 출력 보류의 한계)",
           f"- 묶음 행의 구성원에서 뺀 보호 구성원(보고서 예시): {(ml.get('protected_excluded') or {}).get('files', 0):,}개, "
           f"{_fmt_bytes((ml.get('protected_excluded') or {}).get('bytes', 0))}(규칙 버전 {MOVE_LIST_RULES})",
           "- `not-hashed`는 해시 마감에 걸려 SHA256을 아직 못 구한 행이다. 다시 실행하면 이어서 한다.",
           f"- {_release_line(ml)}", ""]
    out += _render_bundles(summary)
    for title, selected in (("이동 후보", [r for r in rows if not r["hold"]]), ("보류", [r for r in rows if r["hold"]])):
        selected = sorted(selected, key=lambda r: -(r["bytes"] or 0))
        out += [f"## {title} ({len(selected)}개)", ""]
        for index, row in enumerate(selected[:_MD_ROW_LIMIT], 1):
            out += [f"### {index}. {row['source']}",
                    f"- 종류: {row['type']} / {row['kind']} / layout {row['layout']} / 프로젝트 {row['project']}",
                    f"- 원본: `{row['source']}`", f"- 목적지: `{row['destination']}`",
                    f"- SHA256: {row['sha256'] or 'not-hashed'}"
                    + (" (묶음은 파일별 목록 파일의 SHA256)" if row["type"] == "group" and row["sha256"] else ""),
                    f"- 바이트: {row['bytes'] if row['bytes'] is not None else '미상'}"
                    + (f" ({_fmt_bytes(row['bytes'])})" if row["bytes"] is not None else ""),
                    f"- 내용 확인 근거: `{_evidence_text(row)}`"]
            if row["type"] == "group":
                out.append(f"- 파일 수: {row.get('files')}, 파일별 목록: `{row.get('list_file')}`")
                if row.get("protected_excluded"):
                    out.append(f"- 뺀 보호 구성원(보고서 예시): {row['protected_excluded']['files']}개, "
                               f"{row['protected_excluded']['bytes']} B(원래 목록은 같은 폴더의 옛 파일에 그대로 있다)")
            out.append(f"- 보류 사유: {', '.join(row['hold']) if row['hold'] else '없음'}")
            if row["hold"]:
                out += [f"- 읽는 쪽: {_readers_text(row['readers'])}", f"- 풀리는 조건: {row['release']}"]
            out.append("")
        if len(selected) > _MD_ROW_LIMIT:
            out += [f"(바이트 큰 순으로 {_MD_ROW_LIMIT}개만 표시. 나머지 {len(selected) - _MD_ROW_LIMIT}개는 "
                    f"`{'move-list.jsonl' if title == '이동 후보' else 'holds.jsonl'}`에 모두 있다.)", ""]
    return "\n".join(out) + "\n"


def _write_text(path: Path, text: str) -> None:
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(text, encoding="utf-8")
    os.replace(temp, path)


def _render_outputs(report_dir: Path, summary: Mapping[str, Any], moved: Mapping[str, Any]) -> None:
    _write_text(report_dir / "inventory-report.md", _render_report(summary))
    _write_text(report_dir / "move-list.md", _render_move_list_md(summary, moved))
    for name, selected in (("move-list.jsonl", [r for r in moved["rows"] if not r["hold"]]),
                           ("holds.jsonl", [r for r in moved["rows"] if r["hold"]])):
        _write_text(report_dir / name, "".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n"
                                                for r in selected))


def _raw_index(raw: Path) -> Dict[str, Any]:
    files = []
    for current, dirs, names in os.walk(raw, followlinks=False):
        dirs.sort()
        for name in sorted(names):
            path = Path(current, name)
            if path.is_symlink():
                continue
            sha, size = _file_sha256(path)
            files.append({"path": str(path), "sha256": sha, "bytes": size})
    return {"schema": SCHEMA, "raw_out": str(raw), "files": files,
            "total_bytes": sum(f["bytes"] for f in files)}


def _resolve_db_root(value: Optional[str]) -> str:
    if value:
        return value
    try:
        import worker_bootstrap
        setting = worker_bootstrap.raw_data_root_setting()
    except Exception:  # noqa: BLE001
        setting = ""
    if not setting:
        raise AuditError("db-root-missing", "pass --db-root or set raw_data_root in compute-hosts.yaml")
    return setting


def _thresholds(args: argparse.Namespace) -> Thresholds:
    base = Thresholds.defaults()
    return Thresholds(
        large_file_bytes=args.large_file_bytes if args.large_file_bytes is not None else base.large_file_bytes,
        group_files=args.group_files if args.group_files is not None else base.group_files,
        group_bytes=args.group_bytes if args.group_bytes is not None else base.group_bytes,
        recent_seconds=args.recent_seconds if args.recent_seconds is not None else base.recent_seconds)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="audit", description="read-only raw data audit of artifact folders")
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p: argparse.ArgumentParser, *, roots: bool = True) -> None:
        if roots:
            p.add_argument("--root", action="append", default=[], help="report folder (repeatable)")
            p.add_argument("--nas-parent", help="directory whose */{.agent_reports,.claude_reports} are audited")
        p.add_argument("--raw-out", required=True)
        p.add_argument("--report-out", required=True)
        p.add_argument("--db-root")
        p.add_argument("--large-file-bytes", type=int)
        p.add_argument("--group-files", type=int)
        p.add_argument("--group-bytes", type=int)
        p.add_argument("--recent-seconds", type=float)

    p = sub.add_parser("scan")
    common(p)
    p.add_argument("--nas-list", action="store_true")
    p = sub.add_parser("hash")
    common(p, roots=False)
    p.add_argument("--deadline-seconds", type=float)
    p = sub.add_parser("move-list")
    common(p)
    p = sub.add_parser("remote-measure")
    common(p, roots=False)
    p.add_argument("--host", required=True)
    p.add_argument("--remote-root", default="onedrive:artifact_backup")
    p.add_argument("--trash-root", default="onedrive:artifact_backup_trash")
    p.add_argument("--prefix", action="append")
    p.add_argument("--prefix-timeout", type=float, default=3600.0)
    p.add_argument("--total-deadline", type=float, default=14400.0)
    p = sub.add_parser("remote-compare", help="compare a NAS backup listing with remote `path<TAB>size` listings; "
                       "remote paths must start at the same level as the NAS list (NN/project/...), "
                       "or pass one --remote-prefix per --remote-list to add it")
    common(p, roots=False)
    p.add_argument("--nas-list", required=True, help="gzip `path<TAB>size` listing of what the NAS side would back up")
    p.add_argument("--remote-list", action="append", required=True,
                   help="gzip `path<TAB>size` listing of one remote prefix (repeatable)")
    p.add_argument("--remote-prefix", action="append",
                   help="path prefix to put before every line of the matching --remote-list, e.g. NN_Archive/ProjA; "
                        "give one per --remote-list, in the same order (the inventory command does this itself)")
    p = sub.add_parser("inventory", help="scan, hash, move list and remote measure from a spec file; resumable")
    p.add_argument("--spec", required=True)
    p.add_argument("--deadline-seconds", type=float)
    p.add_argument("--render-only", action="store_true",
                   help="write the six report files again from finished stage results; no walk, hash or remote call")
    args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))
    try:
        return _run(args)
    except AuditError as exc:
        print(json.dumps({"error": exc.code, "detail": exc.detail}), file=sys.stderr)
        return 2


def _roots(args: argparse.Namespace) -> List[str]:
    roots = list(args.root)
    if args.nas_parent:
        roots += discover_roots(args.nas_parent)
    if not roots:
        raise AuditError("no-roots", "pass --root or --nas-parent")
    return roots


def _run(args: argparse.Namespace) -> int:
    if args.command == "inventory":
        result = inventory(load_spec(args.spec), deadline_seconds=args.deadline_seconds, render_only=args.render_only)
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0 if result["nas_complete"] else 3
    th = _thresholds(args)
    raw, report = Path(args.raw_out), Path(args.report_out)
    if args.command == "scan":
        summary = scan(_roots(args), raw, report, th, db_root=args.db_root, nas_list=args.nas_list)
        print(json.dumps(summary["totals"], sort_keys=True))
        return 0
    if args.command == "move-list":
        groups = alias_map(_roots(args))
        db_root = _resolve_db_root(args.db_root)
        if not args.db_root:
            import worker_bootstrap
            for group in groups:                # a project with its own `assets/raw` moves there
                place, *others = worker_bootstrap.raw_data_project_dirs(group["physical"], db_root)
                if others:
                    group["db_root"] = str(place.parent)
        check_write_roots(raw, report, groups, db_root)
        result = move_list(raw / "candidates.jsonl.gz", raw / "hashes.jsonl.gz", groups, db_root, th,
                           scan_roots=_scanned_roots(report / "scan-summary.json"))
        _write_json(report / "move-list.json", result)
        print(json.dumps(result["summary"], sort_keys=True))
        return 0
    check_write_roots(raw, report, [], args.db_root)
    if args.command == "hash":
        deadline = time.monotonic() + args.deadline_seconds if args.deadline_seconds else None
        counts = hash_candidates(raw / "candidates.jsonl.gz", raw / "hashes.jsonl.gz", thresholds=th, deadline=deadline)
        print(json.dumps(counts, sort_keys=True))
        return 0
    if args.command == "remote-measure":
        result = remote_measure(args.host, raw, remote_root=args.remote_root, trash_root=args.trash_root,
                                prefixes=args.prefix, prefix_timeout=args.prefix_timeout,
                                total_deadline=args.total_deadline)
        _write_json(report / "remote-measure.json", result)
        print(json.dumps({k: result.get(k) for k in ("status", "reason", "totals")}, sort_keys=True))
        return 0
    remote_lists: List[Any] = list(args.remote_list)
    if args.remote_prefix:
        if len(args.remote_prefix) != len(remote_lists):
            raise AuditError("remote-prefix-count", "pass one --remote-prefix per --remote-list, in the same order")
        folder = raw / "compare"
        folder.mkdir(parents=True, exist_ok=True)
        remote_lists = []
        for index, (source, prefix) in enumerate(zip(args.remote_list, args.remote_prefix)):
            target = folder / f"remote-prefixed-cli-{index}.tsv.gz"
            _prefixed_listing(Path(source), prefix.strip("/"), target)
            remote_lists.append(target)
    counts = compare_lists(args.nas_list, remote_lists, raw / "compare")
    _write_json(report / "remote-compare.json", counts)
    print(json.dumps({k: counts[k] for k in ("nas_only", "remote_only", "size_diff", "same")}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
