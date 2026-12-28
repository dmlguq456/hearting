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
COPY_CONFLICT = "manifest-copy-conflict"


class CopyConflict(Exception):
    """Both forms of a revision are readable and their contents differ."""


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


def other_path(path: Path) -> Path:
    """The same revision's other storage form."""
    return plain_path(path) if is_packed(path) else packed_path(path)


def read_variant(path: Path, reader: Callable[[Path], _T]) -> _T:
    """Use the named copy, or the other form of the same revision if it is missing."""
    try:
        return reader(path)
    except FileNotFoundError:
        return reader(other_path(path))


def _other_matches(path: Path, value: _T, reader: Callable[[Path], _T]) -> bool:
    try:
        other = reader(other_path(path))
    except FileNotFoundError:
        return False
    if other != value:
        raise CopyConflict(str(path))
    return True


def read_consistent(path: Path, reader: Callable[[Path], _T]) -> _T:
    """Read the named copy or its substitute, refusing a disagreeing counterpart."""
    actual, value = read_variant(path, lambda entry: (entry, reader(entry)))
    _other_matches(actual, value, reader)
    return value


def _regular_entry(path: Path) -> Tuple[Path, os.stat_result]:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise OSError("not a regular manifest copy: " + str(path))
    return path, info


def existing_path(path: Path) -> Path:
    """The physical path of the named revision's copy."""
    return read_variant(path, _regular_entry)[0]


def files(directory: Path, *, both_forms: bool = False) -> List[Path]:
    """The copies in `directory`, latest first: what a reader looks for is most often in a recent one.

    By default a revision kept in both forms is listed once, as the plain file."""
    found = {}
    try:
        entries = list(Path(directory).iterdir())
    except OSError:
        return []
    for entry in entries:
        revision = revision_of(entry)
        if revision is None or (not both_forms and revision in found and is_packed(entry)):
            continue
        try:
            path, info = read_variant(entry, _regular_entry)
            found[path.name if both_forms else revision] = (info.st_mtime_ns, path.name, path)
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


@contextmanager
def _open_regular(path: Path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise OSError("not a regular manifest copy: " + str(path))
        yield stream


def _read_regular(path: Path) -> bytes:
    with _open_regular(path) as stream:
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


def _packed_sha256(path: Path) -> str:
    """The digest of a complete gzip document, including a staged copy."""
    with _open_regular(path) as stored:
        if not os.fstat(stored.fileno()).st_size:
            raise gzip.BadGzipFile("empty gzip copy")
        with gzip.GzipFile(fileobj=stored, mode="rb") as stream:
            return _sha256(stream)


def _reusable_pack(path: Path, wanted: str) -> bool:
    if packed_path(path).is_symlink():
        return False
    try:
        return _other_matches(path, wanted, _packed_sha256)
    except (gzip.BadGzipFile, EOFError, zlib.error):
        return False


def _signature(info: os.stat_result) -> Tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _path_signature(path: Path) -> Optional[Tuple[int, ...]]:
    try:
        return _signature(path.lstat())
    except FileNotFoundError:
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
    """Replace one plain copy with its packed form. True when the plain file is gone."""
    return pack_status(path) == "packed"


def pack_status(path: Path) -> str:
    """Pack a copy, reporting a conflict separately so a sweep can leave both forms in place."""
    path = Path(path)
    if not path.name.endswith(PLAIN_SUFFIX):
        return "skipped"
    target, temporary = packed_path(path), None
    try:
        _drop_old_temporaries(path.parent)
        with _open_regular(path) as source:
            before = os.fstat(source.fileno())
            wanted = _sha256(source)
            if not _reusable_pack(path, wanted):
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
                    return "skipped"
                os.utime(temporary, ns=(before.st_atime_ns, before.st_mtime_ns))  # `files` orders by this
                # Another sweep or sync may have published a copy while this one was staged.
                target_before = _path_signature(target)
                if not _reusable_pack(path, wanted):
                    if (_path_signature(target) != target_before
                            or _signature(path.lstat()) != _signature(before)):
                        return "skipped"
                    os.replace(temporary, target)
                    temporary = None

        # Validate the two names as they stand after publication. File stamps
        # only detect movement during this read, they cannot establish equality.
        _sync_directory(path.parent)
        packed_before = _signature(target.lstat())
        with _open_regular(path) as source:
            plain_before = _signature(os.fstat(source.fileno()))
            current = _sha256(source)
            if not _other_matches(path, current, _packed_sha256) or current != wanted:
                return "skipped"
            if _signature(target.lstat()) != packed_before or _signature(path.lstat()) != plain_before:
                return "skipped"
            path.unlink()
        _sync_directory(path.parent)
        return "packed"
    except CopyConflict:
        return COPY_CONFLICT
    except (OSError, EOFError, zlib.error):
        return "skipped"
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
    copies = files(directory, both_forms=True)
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
