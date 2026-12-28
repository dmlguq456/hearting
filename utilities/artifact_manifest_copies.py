"""The documents a cycle published before its current one (§45 D-124), read one at a time.

Each copy is a whole manifest, and a cycle of 120,000 files keeps hundreds of 250 MB ones
(2026-12-24: 344 copies, 25 GB).  Readers here never hold more than one, and stop at the first
that answers them.  `pack` stores a superseded copy compressed (one of those 250 MB copies takes
43 MB); nothing here changes the document a copy holds, or drops one.
"""
from __future__ import annotations

from contextlib import contextmanager
import gzip
import hashlib
import json
import os
import shutil
import stat
import tempfile
import time
import zlib
from pathlib import Path
from typing import Any, Callable, Collection, Iterator, List, Mapping, Optional, Tuple, TypeVar

import artifact_manifest

PLAIN_SUFFIX = ".json"
PACKED_SUFFIX = ".json.gz"
PACK_MIN_BYTES = 1024 * 1024
PACK_LEVEL = 1  # 270 MB in 2 s to a sixth; level 6 takes twice as long for a seventh
_PACK_TEMP_PREFIX, _PACK_TEMP_MAX_AGE = ".pack-", 24 * 3600.0
_CHUNK = 1024 * 1024
_T = TypeVar("_T")


def revision_of(path: Path) -> Optional[str]:
    """The manifest revision a copy's file name says it holds; None for any other file."""
    for suffix in (PACKED_SUFFIX, PLAIN_SUFFIX):
        if path.name.endswith(suffix):
            return path.name[:-len(suffix)]
    return None


def is_packed(path: Path) -> bool:
    return path.name.endswith(PACKED_SUFFIX)


def plain_path(path: Path) -> Path:
    return path.with_suffix("") if is_packed(path) else path


def packed_path(path: Path) -> Path:
    """Where the packed form of a copy is kept, beside the plain one."""
    return Path(path).with_name(f"{revision_of(Path(path))}{PACKED_SUFFIX}")


def read_variant(path: Path, reader: Callable[[Path], _T]) -> _T:
    """Use the named copy, or the other form of the same revision if it is missing."""
    try:
        return reader(path)
    except FileNotFoundError:
        return reader(plain_path(path) if is_packed(path) else packed_path(path))


def _regular_entry(path: Path) -> Tuple[Path, os.stat_result]:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise OSError("not a regular manifest copy: " + str(path))
    return path, info


def existing_path(path: Path) -> Path:
    """The physical path of the named revision's copy."""
    return read_variant(path, _regular_entry)[0]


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
        if revision is None or (revision in found and is_packed(entry)):
            continue
        try:
            path, info = read_variant(entry, _regular_entry)
            found[revision] = (info.st_mtime_ns, path.name, path)
        except OSError:
            continue
    return [entry for _mtime, _name, entry in sorted(found.values(), reverse=True)]


def document_bytes(path: Path, stored: bytes) -> bytes:
    return gzip.decompress(stored) if is_packed(path) else stored


@contextmanager
def open_document(path: Path, stored):
    """Stream the published bytes from an already-open copy."""
    if is_packed(path):
        with gzip.GzipFile(fileobj=stored, mode="rb") as stream:
            yield stream
    else:
        yield stored


def _read_regular(path: Path) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise OSError("not a regular manifest copy: " + str(path))
        return stream.read()


def read_bytes(path: Path, *, read_stored: Callable[[Path], bytes] = _read_regular) -> bytes:
    """The published document's own bytes, whichever way the copy is stored."""
    return read_variant(Path(path), lambda entry: document_bytes(entry, read_stored(entry)))


def superseded(directory: Path) -> List[Path]:
    """The plain copies worth packing, oldest first; never the latest copy, which is the current document's."""
    found = []
    for path in files(directory)[1:]:
        try:
            if path.name.endswith(PLAIN_SUFFIX) and path.stat().st_size >= PACK_MIN_BYTES:
                found.append(path)
        except OSError:
            continue
    return found[::-1]


def _sha256(handle: Any) -> str:
    digest = hashlib.sha256()
    for chunk in iter(lambda: handle.read(_CHUNK), b""):
        digest.update(chunk)
    return digest.hexdigest()


def _packed_sha256(path: Path) -> Optional[str]:
    """The digest of the document inside a packed copy; None when it cannot be read back whole."""
    try:
        with gzip.open(path, "rb") as handle:
            return _sha256(handle)
    except (OSError, EOFError, zlib.error):
        return None


def _sync_directory(directory: Path) -> None:
    fd = os.open(str(directory), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _drop_old_temporaries(directory: Path) -> None:
    """Remove what a packing that was killed left behind; one still running is younger."""
    for entry in directory.iterdir():
        if entry.name.startswith(_PACK_TEMP_PREFIX) and time.time() - entry.lstat().st_mtime > _PACK_TEMP_MAX_AGE:
            entry.unlink()


def pack(path: Path) -> bool:
    """Replace one plain copy with its packed form; True when the plain file is gone.

    The plain file goes only after the packed one is on disk and was read back to the same bytes.  Stopped at any
    point, the revision still has a whole copy, and the next call finishes.  One chunk is in memory at a time."""
    path = Path(path)
    target, temporary = packed_path(path), None
    try:
        _drop_old_temporaries(path.parent)
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode):
            return False
        with path.open("rb") as source:
            wanted = _sha256(source)
            if target.is_symlink() or _packed_sha256(target) != wanted:
                source.seek(0)
                fd, name = tempfile.mkstemp(prefix=_PACK_TEMP_PREFIX, dir=str(path.parent))
                temporary = Path(name)
                with os.fdopen(fd, "wb") as handle:
                    with gzip.GzipFile(filename="", mode="wb", compresslevel=PACK_LEVEL, fileobj=handle, mtime=0) as out:
                        shutil.copyfileobj(source, out, _CHUNK)
                    handle.flush()
                    os.fchmod(handle.fileno(), stat.S_IMODE(before.st_mode))
                    os.fsync(handle.fileno())
                if _packed_sha256(temporary) != wanted:
                    return False
                os.utime(temporary, ns=(before.st_atime_ns, before.st_mtime_ns))  # `files` orders by this
                os.replace(temporary, target)
                temporary = None
                _sync_directory(path.parent)
        now = path.lstat()
        if (now.st_ino, now.st_size, now.st_mtime_ns) != (before.st_ino, before.st_size, before.st_mtime_ns):
            return False
        path.unlink()
        _sync_directory(path.parent)
        return True
    except OSError:
        return False
    finally:
        if temporary is not None:
            try:
                temporary.unlink()
            except OSError:
                pass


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
