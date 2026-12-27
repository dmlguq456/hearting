"""The documents a cycle published before its current one (§45 D-124), read one at a time.

Each copy is a whole manifest, and a cycle of 120,000 files keeps hundreds of 250 MB ones
(2026-12-24: 344 copies, 25 GB).  Readers here never hold more than one, and stop at the first
that answers them.  Nothing here writes, repairs or removes a copy.
"""
from __future__ import annotations

import gzip
import json
import zlib
from pathlib import Path
from typing import Any, Collection, Iterator, List, Mapping, Optional, Tuple

import artifact_manifest

PLAIN_SUFFIX = ".json"
PACKED_SUFFIX = ".json.gz"


def revision_of(path: Path) -> Optional[str]:
    """The manifest revision a copy's file name says it holds; None for any other file."""
    for suffix in (PACKED_SUFFIX, PLAIN_SUFFIX):
        if path.name.endswith(suffix):
            return path.name[:-len(suffix)]
    return None


def files(directory: Path) -> List[Path]:
    """The copies in `directory`, latest first: what a reader looks for is most often in a recent one.

    A revision kept both plain and packed is listed once, as the plain file."""
    found = {}
    try:
        entries = list(Path(directory).iterdir())
    except OSError:
        return []
    for entry in entries:
        revision = revision_of(entry)
        if revision is None or (revision in found and entry.name.endswith(PACKED_SUFFIX)):
            continue
        try:
            if entry.is_symlink() or not entry.is_file():
                continue
            found[revision] = (entry.stat().st_mtime_ns, entry.name, entry)
        except OSError:
            continue
    return [entry for _mtime, _name, entry in sorted(found.values(), reverse=True)]


def read_bytes(path: Path) -> bytes:
    """The published document's own bytes, whichever way the copy is stored."""
    raw = Path(path).read_bytes()
    return gzip.decompress(raw) if Path(path).name.endswith(PACKED_SUFFIX) else raw


def _document(path: Path, raw: bytes, cycle_id: Optional[str]) -> Optional[Mapping[str, Any]]:
    try:
        document = json.loads(raw.decode("utf-8"))
    except ValueError:
        return None
    if not isinstance(document, dict) or document.get("manifest_revision_id") != revision_of(Path(path)):
        return None
    if cycle_id is not None:
        cycle = document.get("cycle")
        if not isinstance(cycle, dict) or cycle.get("cycle_id") != cycle_id:
            return None
    return document


def read(path: Path, cycle_id: Optional[str] = None) -> Optional[Tuple[bytes, Mapping[str, Any]]]:
    """Read one copy and confirm its revision and, when given, its cycle."""
    try:
        raw = read_bytes(path)
    except (OSError, EOFError, zlib.error):
        return None
    document = _document(path, raw, cycle_id)
    return (raw, document) if document is not None else None


class Copies:
    """A cycle's kept documents except those of the revisions in `without`.

    Iterating reads them again each time, one in memory at a time, latest first or `by_name`; it is true when
    there is at least one."""

    def __init__(self, directory: Path, cycle_id: Optional[str] = None, *, without: Collection[Any] = (),
                 by_name: bool = False) -> None:
        self._directory, self._cycle_id, self._without = Path(directory), cycle_id, tuple(without)
        self._by_name = by_name

    def __iter__(self) -> Iterator[Mapping[str, Any]]:
        paths = files(self._directory)
        for path in (sorted(paths, key=lambda path: path.name) if self._by_name else paths):
            if revision_of(path) not in self._without:
                found = read(path, self._cycle_id)
                if found is not None:
                    yield found[1]

    def __bool__(self) -> bool:
        return any(True for _document in self)


def find(directory: Path, cycle_id: str, manifest_digest: str) -> Optional[Mapping[str, Any]]:
    """The copy whose document has `manifest_digest`, if any.

    A copy in the canonical form is found from the digest of its bytes, without parsing the others; only when
    none answers are they parsed, for a document that was published in another formatting."""
    copies = files(directory)
    for path in copies:
        try:
            raw = read_bytes(path)
        except (OSError, EOFError, zlib.error):
            continue
        if artifact_manifest.digest_bytes(raw) == manifest_digest:
            # A sync can replace the file after the read. Parse the bytes we checked.
            document = _document(path, raw, cycle_id)
            if document is not None:
                return document
        del raw  # Release this copy before loading the next one.
    for path in copies:
        found = read(path, cycle_id)
        if found is not None and artifact_manifest.manifest_digest(found[1]) == manifest_digest:
            return found[1]
    return None
