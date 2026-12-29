"""Backfill shared-spec revisions from full copies (schema v1) to delta storage (schema v2).

Operator tool; never runs from a hook. The default mode is a read-only
dry-run: per revision it prints how many files/bytes would be dropped and
which earlier revision would provide each dropped file, and writes nothing.

``--apply`` performs the migration one revision at a time under the
producer-admission lock, following the ``stored_in`` rules of
``artifact_producer_shared`` admission exactly (same path + same hash/size as
the immediate predecessor, flattened to the revision that physically holds
the bytes; cross-path reuse only for ``_internal/versions/v<N>/prd.md``
preimages):

1. hash every physical source (local copies and providers) against the
   revision manifest; any mismatch aborts before that revision is touched;
2. build the converted revision in a staging directory next to it (kept
   physical files linked/copied in, new header written, roster verified)
   while the live directory still holds the untouched original;
3. swap staging and live directories (``renameat2`` exchange where the
   filesystem supports it), then verify with the deployed reader
   (``artifact_spec_storage.read_revision``) the converted revision, every
   revision that already references it, and the latest revision;
4. only then discard the old directory (kept in quarantine until this
   point, together with the original header bytes).

Planning is two-pass: before any dedup decision, every revision's
``stored_in`` is collected into a ``(provider_rev, source_path)`` reference
set, and a physical file in that set is never moved — a later revision that
already reads through this revision keeps its provider. Dry-run savings
therefore exclude protected files.

A verification failure rolls the revision back and stops the run. A crash
mid-revision is recovered on the next ``--apply`` run from the quarantine
manifest; a quarantine whose ``meta.json`` was never written or was deleted
by an interrupted cleanup is recovered from the backup header, the live
header, and the directories actually present. Re-running is idempotent:
schema-2 revisions, the latest revision, ``current/`` and headerless
adopted revisions are never modified, and a provider's physical files are
never moved or deleted.

``--restore <revision_id>`` with ``--apply`` materializes one delta revision
back into a full physical copy (schema 1, no ``stored_in``); without
``--apply`` it only prints the plan.

Reader window, stated plainly: the admission lock excludes only publishers
that take it; lock-free readers (``read_revision``/``read_files``) do not.
The directory swap is atomic where the filesystem supports exchange, so
the on-disk revision is never a mixture of old and new; a reader snapshot
that spans the swap can still mix the old header with the new roster (or
vice versa) and fail transiently — retrying the read succeeds. Where
exchange is unavailable (for example some NFS servers) the swap is two
renames and a reader starting in the brief gap may instead see a missing
revision directory; the same retry applies. Run ``--apply`` in a
maintenance window whenever possible; the converted revision's bytes are
never lost either way.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import artifact_spec_storage as storage
from artifact_identity import is_well_formed
from artifact_spec_storage import StorageError, _parts

PREIMAGE_RE = re.compile(r'(?:^|/)_internal/versions/v[0-9]+/prd\.md$')
QUARANTINE_PREFIX = '.backfill-quarantine-'
QUARANTINE_RE = re.compile(r'^\.backfill-quarantine-rrev_[0-9a-f]{32}-[0-9a-f]+$')
STAGING_PREFIX = '.backfill-staging-'
OLD_PREFIX = '.backfill-old-'
TRASH_PREFIX = '.backfill-trash-'
SWAP_PREFIX = '.backfill-swap-'
META_TMP_PREFIX = '.backfill-meta-'
_RID = r'(rrev_[0-9a-f]{32})-([0-9a-f]+)'
STAGING_RE = re.compile(r'^\.backfill-staging-' + _RID + r'$')
OLD_RE = re.compile(r'^\.backfill-old-' + _RID + r'$')
META_NAME = 'meta.json'
HEADER_BAK_NAME = 'revision.json.bak'
META_LIMIT = 32 * 1024 * 1024
CHUNK = 1024 * 1024

PhysSrc = Tuple[str, str]  # (provider revision_id, source_path)


class BackfillError(ValueError):
    pass


# --------------------------------------------------------------------------
# small helpers

def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _fsync_tree_dirs(path: Path) -> None:
    for current, _dirs, _files in os.walk(str(path)):
        _fsync_dir(Path(current))


def _sha256_file(path: Path) -> Tuple[str, int]:
    fd = os.open(str(path), os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            raise BackfillError(f'not a regular file: {path}')
        digest = hashlib.sha256()
        total = 0
        while True:
            chunk = os.read(fd, CHUNK)
            if not chunk:
                break
            digest.update(chunk)
            total += len(chunk)
        after = os.fstat(fd)
        if before.st_size != after.st_size or total != after.st_size:
            raise BackfillError(f'file changed while hashing: {path}')
        return 'sha256:' + digest.hexdigest(), total
    finally:
        os.close(fd)


def _parts_or_error(value) -> List[str]:
    try:
        return _parts(value)
    except StorageError as error:
        raise BackfillError(f'unsafe path {value!r}: {error}') from error


def _refuse_symlink_prefix(base: Path, rel: str) -> None:
    current = base
    for part in _parts_or_error(rel):
        current = current / part
        if current.is_symlink():
            raise BackfillError(f'symlink in path: {current}')


def _existing_file(base: Path, rel: str) -> Path:
    _refuse_symlink_prefix(base, rel)
    target = base.joinpath(*_parts_or_error(rel))
    try:
        mode = target.lstat().st_mode
    except FileNotFoundError:
        raise BackfillError(f'missing file: {target}') from None
    if not stat.S_ISREG(mode):
        raise BackfillError(f'not a regular file: {target}')
    return target


def _load_json(path: Path, *, what: str) -> dict:
    try:
        with open(str(path), 'rb') as handle:
            raw = handle.read(META_LIMIT + 1)
    except OSError as error:
        raise BackfillError(f'cannot read {what} {path}: {error}') from error
    if len(raw) > META_LIMIT:
        raise BackfillError(f'{what} exceeds read bound: {path}')
    try:
        value = json.loads(raw)
    except ValueError as error:
        raise BackfillError(f'invalid {what} JSON {path}: {error}') from error
    if not isinstance(value, dict):
        raise BackfillError(f'{what} is not an object: {path}')
    return value


def _header_bytes(record: dict) -> bytes:
    return (json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True) + '\n').encode()


def _write_file_exclusive(path: Path, raw: bytes) -> None:
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    with os.fdopen(fd, 'wb') as handle:
        handle.write(raw)
        handle.flush()
        os.fsync(handle.fileno())


def _swap_header(rev_dir: Path, raw: bytes, scratch_dir: Path) -> None:
    """Atomically replace rev_dir/revision.json; scratch lives outside the revision dir."""
    tmp = scratch_dir / ('revision.json.tmp-' + os.urandom(8).hex())
    _write_file_exclusive(tmp, raw)
    os.replace(str(tmp), str(rev_dir / 'revision.json'))
    _fsync_dir(rev_dir)
    _fsync_dir(scratch_dir)


def _human(size: int) -> str:
    value = float(size)
    for unit in ('B', 'KiB', 'MiB', 'GiB'):
        if value < 1024 or unit == 'GiB':
            return f'{value:.0f}{unit}' if unit == 'B' else f'{value:.1f}{unit}'
        value /= 1024
    return f'{value:.1f}GiB'


def _short(revision_id: str) -> str:
    return revision_id[:14]


# --------------------------------------------------------------------------
# planning

@dataclass
class RevPlan:
    reference_id: str
    revision_id: str
    index: int
    sequence: Optional[int]
    schema_before: Optional[int]
    status: str  # convert | skip-v2 | skip-latest | skip-no-header | skip-noop
    record: Optional[dict] = None
    entries: Dict[str, dict] = field(default_factory=dict)
    sources_before: Dict[str, PhysSrc] = field(default_factory=dict)
    plan_sources: Dict[str, PhysSrc] = field(default_factory=dict)
    new_stored: Dict[str, PhysSrc] = field(default_factory=dict)
    before_files: int = 0
    before_bytes: int = 0
    after_files: int = 0
    after_bytes: int = 0
    providers: Dict[str, int] = field(default_factory=dict)
    # Dedup candidates kept physical because a later revision already
    # references this revision's file (see _plan_reference pass 1).
    kept_protected: int = 0

    @property
    def saved_files(self) -> int:
        return self.before_files - self.after_files

    @property
    def saved_bytes(self) -> int:
        return self.before_bytes - self.after_bytes


@dataclass
class RefPlan:
    reference_id: str
    latest_revision_id: Optional[str]
    rows: List[RevPlan] = field(default_factory=list)
    # provider revision_id -> consumer revision_ids (roster order, deduped),
    # from the pre-conversion stored_in of every revision in this reference.
    consumers: Dict[str, List[str]] = field(default_factory=dict)

    def totals(self) -> dict:
        return {
            'saved_files': sum(r.saved_files for r in self.rows),
            'saved_bytes': sum(r.saved_bytes for r in self.rows),
            'converted': sum(1 for r in self.rows if r.status == 'convert'),
            'revisions': len(self.rows),
        }


def _normalize_sources(record: dict, entries: Dict[str, dict]) -> Dict[str, PhysSrc]:
    """Mirror artifact_spec_storage._Snapshot.header stored_in handling (strict)."""
    version = record.get('schema_version', 1)
    if type(version) is not int or version not in (1, 2):
        raise BackfillError(f'unsupported revision storage schema: {version!r}')
    stored = record.get('stored_in', {})
    if not isinstance(stored, dict):
        raise BackfillError('stored_in is not an object')
    sources: Dict[str, PhysSrc] = {}
    for name, value in stored.items():
        if name not in entries:
            raise BackfillError(f'stored_in names undeclared file: {name}')
        if version == 1:
            if not is_well_formed(value, 'shared_reference_revision'):
                raise BackfillError(f'invalid v1 storage provider for {name}: {value!r}')
            sources[name] = (value, name)
        else:
            if not isinstance(value, dict) or set(value) != {'revision_id', 'source_path'}:
                raise BackfillError(f'invalid v2 storage source for {name}: {value!r}')
            if not is_well_formed(value['revision_id'], 'shared_reference_revision'):
                raise BackfillError(f'invalid storage provider for {name}')
            _parts_or_error(value['source_path'])
            sources[name] = (value['revision_id'], value['source_path'])
    return sources


def _dedup_vs_prev(prev, entries: Dict[str, dict], sources: Dict[str, PhysSrc],
                   own_revision: str,
                   protected=frozenset()) -> Tuple[Dict[str, PhysSrc], int]:
    """artifact_producer_shared admission rule replayed against the predecessor.

    ``protected`` is the reference set collected from every revision's
    pre-conversion ``stored_in``: a candidate whose own physical file
    ``(own_revision, path)`` is already referenced by a later revision is
    kept physical (counted), never moved. Returns ``(new_stored, kept)``.
    """
    if not prev:
        return {}, 0
    by_content: Dict[Tuple[str, int], PhysSrc] = {}
    for path in sorted(prev):
        sha, size, phys = prev[path]
        by_content.setdefault((sha, size), phys)
    out: Dict[str, PhysSrc] = {}
    kept = 0
    for path in sorted(entries):
        if path in sources:
            continue
        row = entries[path]
        key = (row['sha256'], row['byte_size'])
        candidate: Optional[PhysSrc] = None
        hit = prev.get(path)
        if hit is not None and (hit[0], hit[1]) == key:
            candidate = hit[2]
        elif PREIMAGE_RE.search(path):
            candidate = by_content.get(key)
        if candidate is not None and candidate[0] != own_revision:
            if (own_revision, path) in protected:
                kept += 1
                continue
            out[path] = candidate
    return out, kept


def _plan_reference(root: Path, reference_id: str) -> RefPlan:
    ref_dir = root / 'shared' / 'spec' / reference_id
    if ref_dir.is_symlink() or not ref_dir.is_dir():
        raise BackfillError(f'reference directory missing: {ref_dir}')
    reference = _load_json(ref_dir / 'reference.json', what='reference')
    if reference.get('shared_reference_id') != reference_id:
        raise BackfillError(f'reference identity mismatch in {ref_dir}')
    revisions = reference.get('revisions')
    if (not isinstance(revisions, list)
            or any(not is_well_formed(v, 'shared_reference_revision') for v in revisions)
            or len(set(revisions)) != len(revisions)):
        raise BackfillError(f'invalid revisions roster in {ref_dir}/reference.json')
    latest = reference.get('latest_revision_id')
    plan = RefPlan(reference_id=reference_id,
                   latest_revision_id=latest if isinstance(latest, str) else None)
    # Pass 1: load every header and collect the pre-conversion reference set
    # {(provider_rev, source_path)} plus provider -> consumers, from all
    # revisions' stored_in (v1 legacy and v2 alike). A physical file in this
    # set is never moved by pass 2, whoever references it.
    protected = set()
    consumers: Dict[str, List[str]] = {}
    for index, revision_id in enumerate(revisions):
        rev_dir = ref_dir / 'revisions' / revision_id
        header_path = rev_dir / 'revision.json'
        if not os.path.lexists(str(rev_dir)):
            raise BackfillError(f'revision directory missing: {rev_dir}')
        if not os.path.lexists(str(header_path)):
            # Adopted base (no manifest): never a provider, next revision starts fresh.
            plan.rows.append(RevPlan(reference_id, revision_id, index, index + 1, None,
                                     'skip-no-header'))
            continue
        try:
            record = storage.read_inventory(root, reference_id, revision_id)
        except StorageError as error:
            raise BackfillError(
                f'inventory check failed for {reference_id}/{revision_id}: {error}') from error
        entries = {row['path']: row for row in record['files']}
        schema = record.get('schema_version', 1)
        sources = _normalize_sources(record, entries)
        plan.rows.append(RevPlan(
            reference_id, revision_id, index,
            record.get('sequence') if type(record.get('sequence')) is int else index + 1,
            schema, 'skip-noop', record=record, entries=entries, sources_before=sources))
        for phys in sources.values():
            protected.add(phys)
            bucket = consumers.setdefault(phys[0], [])
            if revision_id not in bucket:
                bucket.append(revision_id)
    plan.consumers = consumers
    # Pass 2: dedup decisions in roster order against the predecessor's
    # planned physical sources, honoring the protected set.
    # path -> (sha256, byte_size, physical source) of the predecessor after its plan
    prev: Optional[Dict[str, Tuple[str, int, PhysSrc]]] = None
    for row in plan.rows:
        if row.status == 'skip-no-header':
            prev = None
            continue
        revision_id, entries, sources = row.revision_id, row.entries, row.sources_before
        new_stored: Dict[str, PhysSrc] = {}
        if row.schema_before == 2:
            row.status = 'skip-v2'
        elif revision_id == latest:
            row.status = 'skip-latest'
        else:
            new_stored, row.kept_protected = _dedup_vs_prev(
                prev, entries, sources, revision_id, protected)
            if new_stored:
                row.status = 'convert'
        plan_sources = dict(sources)
        plan_sources.update(new_stored)
        row.plan_sources = plan_sources
        row.new_stored = new_stored
        row.before_files = len(entries) - len(sources)
        row.before_bytes = sum(entries[p]['byte_size'] for p in entries if p not in sources)
        row.after_files = len(entries) - len(plan_sources)
        row.after_bytes = sum(entries[p]['byte_size'] for p in entries if p not in plan_sources)
        row.providers = dict(Counter(phys[0] for phys in new_stored.values()))
        prev = {p: (entries[p]['sha256'], entries[p]['byte_size'],
                    plan_sources.get(p, (revision_id, p))) for p in entries}
    return plan


def _discover_references(root: Path, only: Optional[str]) -> List[str]:
    spec_dir = root / 'shared' / 'spec'
    if spec_dir.is_symlink() or not spec_dir.is_dir():
        raise BackfillError(f'shared spec directory missing: {spec_dir}')
    if only is not None:
        if not is_well_formed(only, 'shared_reference'):
            raise BackfillError(f'invalid reference id: {only}')
        if not (spec_dir / only).is_dir():
            raise BackfillError(f'reference not found: {only}')
        return [only]
    refs = []
    for name in sorted(os.listdir(str(spec_dir))):
        if name.startswith('.'):
            continue
        path = spec_dir / name
        if path.is_symlink() or not path.is_dir():
            print(f'warning: skipping non-directory entry {path}', file=sys.stderr)
            continue
        if not is_well_formed(name, 'shared_reference'):
            print(f'warning: skipping malformed reference name {name}', file=sys.stderr)
            continue
        refs.append(name)
    return refs


def _find_quarantines(root: Path, reference_id: str) -> List[Path]:
    revisions_dir = root / 'shared' / 'spec' / reference_id / 'revisions'
    if not revisions_dir.is_dir():
        return []
    found = []
    for name in sorted(os.listdir(str(revisions_dir))):
        if QUARANTINE_RE.match(name):
            path = revisions_dir / name
            if path.is_symlink() or not path.is_dir():
                raise BackfillError(f'quarantine entry is not a directory: {path}')
            found.append(path)
    return found


_FRAGMENT_PREFIXES = (QUARANTINE_PREFIX, STAGING_PREFIX, OLD_PREFIX,
                      TRASH_PREFIX, SWAP_PREFIX, META_TMP_PREFIX)


def _pending_fragments(root: Path, reference_id: str) -> List[Path]:
    """Every backfill fragment (quarantine, staging, old, trash, meta tmp)."""
    revisions_dir = root / 'shared' / 'spec' / reference_id / 'revisions'
    if not revisions_dir.is_dir():
        return []
    return [revisions_dir / name for name in sorted(os.listdir(str(revisions_dir)))
            if name.startswith(_FRAGMENT_PREFIXES)]


def _quarantine_parts(qdir: Path) -> Tuple[str, str]:
    rest = qdir.name[len(QUARANTINE_PREFIX):]
    return rest[:37], rest[38:]


def _staging_path(revisions_dir: Path, revision_id: str, suffix: str) -> Path:
    return revisions_dir / (STAGING_PREFIX + revision_id + '-' + suffix)


def _old_path(revisions_dir: Path, revision_id: str, suffix: str) -> Path:
    return revisions_dir / (OLD_PREFIX + revision_id + '-' + suffix)


def _read_if_exists(path: Path) -> Optional[bytes]:
    try:
        with open(str(path), 'rb') as handle:
            return handle.read()
    except OSError:
        return None


def _trash_remove(revisions_dir: Path, path: Path) -> Path:
    """Rename *path* out of its live name; the trash tree is removed next."""
    trash = revisions_dir / (TRASH_PREFIX + os.urandom(8).hex())
    os.rename(str(path), str(trash))
    _fsync_dir(revisions_dir)
    return trash


def _discard_and_remove(revisions_dir: Path, paths: List[Path]) -> None:
    """Trash-rename then delete each existing path.

    A crash during the deletions leaves only ``.backfill-trash-*`` trees,
    which recovery removes unconditionally (any operation reaching this
    point has already been verified or rolled back).
    """
    trashes = []
    for path in paths:
        if os.path.lexists(str(path)):
            trashes.append(_trash_remove(revisions_dir, path))
    for trash in trashes:
        try:
            storage.unseal_directories(trash)
            shutil.rmtree(str(trash))
        except OSError as error:
            raise BackfillError(
                f'leftover backfill trash {trash} could not be removed ({error}); '
                f'the next --apply run removes it') from error
    if trashes:
        _fsync_dir(revisions_dir)


# --------------------------------------------------------------------------
# atomic directory swap (renameat2 exchange, with two-rename fallback)


_RENAMEAT2_NR = {'x86_64': 316, 'amd64': 316, 'aarch64': 276, 'arm64': 276}
_EXCHANGE_CACHE: Dict[str, bool] = {}


def _exchange_dirs(first: Path, second: Path) -> bool:
    """Atomically exchange two directories via renameat2(RENAME_EXCHANGE)."""
    import platform
    number = _RENAMEAT2_NR.get(platform.machine())
    if number is None:
        return False
    try:
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        result = libc.syscall(number, ctypes.c_int(-100),
                              ctypes.c_char_p(os.fsencode(str(first))),
                              ctypes.c_int(-100),
                              ctypes.c_char_p(os.fsencode(str(second))),
                              ctypes.c_uint(2))  # RENAME_EXCHANGE
        return result == 0
    except Exception:  # noqa: BLE001 - any failure means: use the fallback
        return False


def _probe_exchange(revisions_dir: Path) -> bool:
    """Whether this filesystem supports atomic directory exchange (cached)."""
    key = str(revisions_dir)
    if key not in _EXCHANGE_CACHE:
        supported = False
        first = revisions_dir / ('.backfill-probe-a-' + os.urandom(8).hex())
        second = revisions_dir / ('.backfill-probe-b-' + os.urandom(8).hex())
        try:
            first.mkdir()
            second.mkdir()
            (first / 'marker').write_bytes(b'a')
            (second / 'marker').write_bytes(b'b')
            supported = _exchange_dirs(first, second)
        except OSError:
            supported = False
        finally:
            shutil.rmtree(str(first), ignore_errors=True)
            shutil.rmtree(str(second), ignore_errors=True)
        _EXCHANGE_CACHE[key] = supported
    return _EXCHANGE_CACHE[key]


def _swap_in(rev_dir: Path, staging: Path, old: Path) -> str:
    """Put *staging* live in place of *rev_dir*; return the mode used.

    Exchange mode keeps the old content at *staging*; rename mode keeps it
    at *old*. Readers see either the old or the new revision, except for
    the brief missing-directory gap of the rename fallback.
    """
    revisions_dir = rev_dir.parent
    if _probe_exchange(revisions_dir) and _exchange_dirs(rev_dir, staging):
        _fsync_dir(revisions_dir)
        return 'exchange'
    os.rename(str(rev_dir), str(old))
    _fsync_dir(revisions_dir)
    try:
        os.rename(str(staging), str(rev_dir))
    except BaseException:
        os.rename(str(old), str(rev_dir))
        raise
    _fsync_dir(revisions_dir)
    return 'rename'


def _swap_back(rev_dir: Path, staging: Path, old: Path, mode: str) -> None:
    """Undo :func:`_swap_in` (same mode), restoring the old content live."""
    revisions_dir = rev_dir.parent
    if mode == 'exchange':
        if not _exchange_dirs(rev_dir, staging):
            raise BackfillError(
                f'atomic swap-back of {rev_dir} failed; old content is at {staging}')
    else:
        os.rename(str(rev_dir), str(staging))
        try:
            os.rename(str(old), str(rev_dir))
        except BaseException:
            os.rename(str(staging), str(rev_dir))
            raise
    _fsync_dir(revisions_dir)


def _link_or_copy(src: Path, dst: Path, entry: Optional[dict], *, mode: str) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if mode == 'link':
        try:
            os.link(str(src), str(dst))
            return
        except OSError:
            pass  # fall through to the verified copy
    digest = hashlib.sha256()
    total = 0
    fd = os.open(str(src), os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
    try:
        out_fd = os.open(str(dst), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        with os.fdopen(out_fd, 'wb') as out:
            while True:
                chunk = os.read(fd, CHUNK)
                if not chunk:
                    break
                digest.update(chunk)
                total += len(chunk)
                out.write(chunk)
            out.flush()
            os.fsync(out.fileno())
    finally:
        os.close(fd)
    if entry is not None and ('sha256:' + digest.hexdigest() != entry['sha256']
                              or total != entry['byte_size']):
        dst.unlink(missing_ok=True)
        raise BackfillError(
            f'staging copy bytes mismatch for {src} '
            f'(manifest {entry["sha256"][:19]}…/{entry["byte_size"]}B); nothing was committed')


def _build_staging(revisions_dir: Path, reference_id: str, revision_id: str,
                   suffix: str, header_raw: bytes,
                   placements: List[Tuple[str, Path, Optional[dict], str]],
                   expected_physical) -> Path:
    """Create the staging revision directory and verify its roster locally."""
    staging = _staging_path(revisions_dir, revision_id, suffix)
    staging.mkdir(parents=False)
    _fsync_dir(revisions_dir)
    for rel, src, entry, mode in placements:
        _link_or_copy(src, staging.joinpath(*_parts_or_error(rel)), entry, mode=mode)
    _write_file_exclusive(staging / 'revision.json', header_raw)
    _fsync_tree_dirs(staging)
    _fsync_dir(staging)
    found = set()
    for current, _dirs, files in os.walk(str(staging)):
        for name in files:
            rel = (Path(current) / name).relative_to(staging).as_posix()
            if rel != 'revision.json':
                found.add(rel)
    if found != set(expected_physical):
        raise BackfillError(
            f'staging roster mismatch for {reference_id}/{revision_id}: '
            f'{sorted(found)} != expected {sorted(expected_physical)}')
    record = _load_json(staging / 'revision.json', what='staging header')
    if (record.get('shared_reference_id') != reference_id
            or record.get('shared_reference_revision_id') != revision_id):
        raise BackfillError(f'staging header identity mismatch: {staging}')
    return staging


# --------------------------------------------------------------------------
# quarantine / recovery

def _quarantine_meta(qdir: Path) -> dict:
    meta = _load_json(qdir / META_NAME, what='quarantine meta')
    if (not isinstance(meta.get('files'), list)
            or not all(isinstance(p, str) for p in meta['files'])
            or not is_well_formed(meta.get('revision_id'), 'shared_reference_revision')
            or not is_well_formed(meta.get('reference_id'), 'shared_reference')):
        raise BackfillError(f'quarantine meta is malformed: {qdir}')
    if meta.get('op') not in ('convert', 'restore'):
        raise BackfillError(f'quarantine meta has unknown op: {qdir}')
    return meta


def _new_quarantine(root: Path, reference_id: str, revision_id: str, op: str,
                    files: List[str], header_raw: bytes) -> Path:
    """Create a quarantine, meta first.

    The meta is written (and fsynced) under a temporary name in
    ``revisions/`` before the quarantine directory exists, then renamed in
    atomically — so a crash can leave at most: a meta tmp file with no
    quarantine (cleaned by recovery), or a quarantine holding only the
    backup header (recovered from the backup/live headers). The directory
    entry itself is fsynced right after mkdir.
    """
    revisions_dir = root / 'shared' / 'spec' / reference_id / 'revisions'
    suffix = os.urandom(8).hex()
    meta = {'reference_id': reference_id, 'revision_id': revision_id, 'op': op,
            'files': sorted(files)}
    meta_tmp = revisions_dir / (META_TMP_PREFIX + suffix + '.tmp')
    _write_file_exclusive(meta_tmp, (json.dumps(meta, sort_keys=True) + '\n').encode())
    _fsync_dir(revisions_dir)
    qdir = revisions_dir / (QUARANTINE_PREFIX + revision_id + '-' + suffix)
    qdir.mkdir(parents=False)
    _fsync_dir(revisions_dir)
    _write_file_exclusive(qdir / HEADER_BAK_NAME, header_raw)
    os.rename(str(meta_tmp), str(qdir / META_NAME))
    _fsync_dir(qdir)
    _fsync_dir(revisions_dir)
    return qdir


def _rollback_quarantine(root: Path, reference_id: str, qdir: Path, meta: dict) -> None:
    """Undo a convert/restore: restore header bytes, then files. Verify by reader."""
    revision_id = meta['revision_id']
    rev_dir = root / 'shared' / 'spec' / reference_id / 'revisions' / revision_id
    with open(str(qdir / HEADER_BAK_NAME), 'rb') as handle:
        header_raw = handle.read()
    storage.unseal_directories(rev_dir)
    if meta['op'] == 'convert':
        _swap_header(rev_dir, header_raw, qdir)
        files_dir = qdir / 'files'
        for rel in meta['files']:
            _refuse_symlink_prefix(rev_dir, rel)
            dst = rev_dir.joinpath(*_parts_or_error(rel))
            if os.path.lexists(str(dst)):
                if os.path.lexists(str(files_dir.joinpath(*_parts_or_error(rel)))):
                    raise BackfillError(f'rollback target already exists: {dst}')
                continue  # already moved back by an earlier rollback attempt
            src = _existing_file(files_dir, rel)
            dst.parent.mkdir(parents=True, exist_ok=True)
            os.rename(str(src), str(dst))
        _fsync_tree_dirs(rev_dir)
    else:  # restore: materialized files are the ones to remove
        for rel in meta['files']:
            target = rev_dir.joinpath(*_parts_or_error(rel))
            if os.path.lexists(str(target)):
                if target.is_symlink() or not target.is_file():
                    raise BackfillError(f'rollback target is not a regular file: {target}')
                target.unlink()
        _swap_header(rev_dir, header_raw, qdir)
        _fsync_tree_dirs(rev_dir)
    try:
        storage.read_revision(root, reference_id, revision_id)
    except StorageError as error:
        raise BackfillError(
            f'rollback of {reference_id}/{revision_id} does not verify: {error}') from error
    storage.seal_revision(rev_dir)


def _legacy_file_list(qdir: Path) -> List[str]:
    """Files actually present under a legacy quarantine ``files/`` tree."""
    files_dir = qdir / 'files'
    found = []
    if files_dir.is_dir() and not files_dir.is_symlink():
        for current, _dirs, files in os.walk(str(files_dir)):
            for name in files:
                rel = (Path(current) / name).relative_to(files_dir).as_posix()
                _parts_or_error(rel)  # refuse unsafe legacy entries loudly
                found.append(rel)
    return sorted(found)


def _rollback_swap(root: Path, reference_id: str, revision_id: str, bak: bytes,
                   siblings: List[Path]) -> Optional[Path]:
    """Restore the sibling holding the backup header live; verify by reader.

    Returns a displaced-content path to discard, or None.
    """
    revisions_dir = root / 'shared' / 'spec' / reference_id / 'revisions'
    rev_dir = revisions_dir / revision_id
    holder = next((p for p in siblings
                   if os.path.lexists(str(p))
                   and _read_if_exists(p / 'revision.json') == bak), None)
    if holder is None:
        raise BackfillError(
            f'cannot roll back {reference_id}/{revision_id}: no staging/old '
            f'directory holds the backup header among {siblings}')
    displaced = None
    if os.path.lexists(str(rev_dir)):
        if _exchange_dirs(rev_dir, holder):
            displaced = holder  # now holds the displaced new content
        else:
            displaced = revisions_dir / (SWAP_PREFIX + os.urandom(8).hex())
            os.rename(str(rev_dir), str(displaced))
            try:
                os.rename(str(holder), str(rev_dir))
            except BaseException:
                os.rename(str(displaced), str(rev_dir))
                raise
    else:
        os.rename(str(holder), str(rev_dir))
    _fsync_dir(revisions_dir)
    try:
        storage.read_revision(root, reference_id, revision_id)
    except StorageError as error:
        raise BackfillError(
            f'rollback of {reference_id}/{revision_id} does not verify: {error}') from error
    return displaced


def _recover_one(root: Path, reference_id: str, qdir: Path) -> str:
    """Resolve one quarantine, meta present or not. Returns an action string."""
    revision_id, suffix = _quarantine_parts(qdir)
    revisions_dir = qdir.parent
    rev_dir = revisions_dir / revision_id
    staging = _staging_path(revisions_dir, revision_id, suffix)
    old = _old_path(revisions_dir, revision_id, suffix)
    siblings = [p for p in (old, staging) if os.path.lexists(str(p))]
    meta = None
    if os.path.lexists(str(qdir / META_NAME)):
        meta = _quarantine_meta(qdir)  # present-but-malformed stays a loud error
        if meta['reference_id'] != reference_id:
            raise BackfillError(f'quarantine meta reference mismatch: {qdir}')
        if meta['revision_id'] != revision_id:
            raise BackfillError(f'quarantine meta revision mismatch: {qdir}')
    op = meta['op'] if meta else 'convert'
    bak = _read_if_exists(qdir / HEADER_BAK_NAME)
    current = _read_if_exists(rev_dir / 'revision.json')
    legacy_files = _legacy_file_list(qdir)
    discard = siblings + [qdir]

    def finish(action: str, extra: Optional[Path] = None) -> str:
        _discard_and_remove(revisions_dir,
                            discard + ([extra] if extra is not None else []))
        return action

    if not os.path.lexists(str(rev_dir)):
        # Crash between the two swap renames (or before any rename with the
        # live directory otherwise lost): put a complete sibling back.
        holder = next((p for p in (old, staging) if os.path.lexists(str(p))), None)
        if holder is None:
            raise BackfillError(
                f'revision {reference_id}/{revision_id} is missing and no '
                f'staging/old directory remains to restore it from; '
                f'quarantine kept at {qdir} for manual recovery')
        os.rename(str(holder), str(rev_dir))
        _fsync_dir(revisions_dir)
        try:
            storage.read_revision(root, reference_id, revision_id)
        except StorageError as error:
            raise BackfillError(
                f'restored {reference_id}/{revision_id} from {holder} but it '
                f'does not verify ({error}); quarantine kept at {qdir}') from error
        remaining = [p for p in discard if p != holder]
        _discard_and_remove(revisions_dir, remaining)
        return (f'recovered {revision_id}: restored missing revision directory '
                f'from interrupted {op}')
    if bak is not None and current == bak:
        # Swap never happened (or a legacy header was never swapped): the
        # live revision is the original; only legacy in-place moves and a
        # legacy restore's materialized files need undoing.
        if legacy_files:
            legacy_meta = meta or {'reference_id': reference_id,
                                   'revision_id': revision_id, 'op': 'convert',
                                   'files': legacy_files}
            _rollback_quarantine(root, reference_id, qdir, legacy_meta)
        elif meta is not None and meta['op'] == 'restore' and not siblings:
            _rollback_quarantine(root, reference_id, qdir, meta)
        return finish(f'recovered {revision_id}: rolled back interrupted {op}')
    try:
        storage.read_revision(root, reference_id, revision_id)
    except StorageError:
        # The swapped-in revision does not verify: roll back, then stop.
        if bak is not None and siblings:
            displaced = _rollback_swap(root, reference_id, revision_id, bak, siblings)
            _discard_and_remove(
                revisions_dir,
                discard + ([displaced] if displaced is not None else []))
        elif legacy_files or (meta is not None and meta['op'] == 'restore'):
            legacy_meta = meta or {'reference_id': reference_id,
                                   'revision_id': revision_id, 'op': 'convert',
                                   'files': legacy_files}
            _rollback_quarantine(root, reference_id, qdir, legacy_meta)
            _discard_and_remove(revisions_dir, discard)
        else:
            raise BackfillError(
                f'interrupted {op} of {reference_id}/{revision_id} does not '
                f'verify and no rollback material remains; quarantine kept '
                f'at {qdir} for manual recovery')
        raise BackfillError(
            f'recovered {reference_id}/{revision_id} by rollback after its '
            f'interrupted {op} failed verification; rerun to retry')
    if bak is None and meta is None:
        action = f'recovered {revision_id}: cleaned leftover quarantine'
    else:
        action = f'recovered {revision_id}: completed interrupted {op}'
    return finish(action)


def _recover_reference(root: Path, reference_id: str) -> List[str]:
    """Resolve dangling quarantines before planning. Returns action strings.

    Handles quarantines with no ``meta.json`` (crash right after mkdir, or
    an interrupted cleanup that deleted it first): the state is decided
    from the backup header vs live header and the directories present.
    """
    actions: List[str] = []
    revisions_dir = root / 'shared' / 'spec' / reference_id / 'revisions'
    if not revisions_dir.is_dir():
        return actions
    # Post-decision trash from an interrupted cleanup: safe to delete.
    for name in sorted(os.listdir(str(revisions_dir))):
        if name.startswith(TRASH_PREFIX):
            path = revisions_dir / name
            if path.is_symlink() or not path.is_dir():
                raise BackfillError(f'backfill trash entry is not a directory: {path}')
            _discard_and_remove(revisions_dir, [path])
            actions.append(f'recovered: removed leftover trash {name}')
        elif name.startswith(META_TMP_PREFIX) and name.endswith('.tmp'):
            path = revisions_dir / name
            if not path.is_file() or path.is_symlink():
                raise BackfillError(f'backfill meta tmp entry is not a file: {path}')
            path.unlink()
            actions.append(f'recovered: removed orphan meta tmp {name}')
    for qdir in _find_quarantines(root, reference_id):
        actions.append(_recover_one(root, reference_id, qdir))
    # Orphan staging/old/swap fragments whose quarantine is already gone.
    for name in sorted(os.listdir(str(revisions_dir))):
        match = STAGING_RE.match(name) or OLD_RE.match(name)
        if match:
            frag = revisions_dir / name
            if frag.is_symlink() or not frag.is_dir():
                raise BackfillError(f'backfill fragment is not a directory: {frag}')
            revision_id = match.group(1)
            rev_dir = revisions_dir / revision_id
            if not os.path.lexists(str(rev_dir)):
                os.rename(str(frag), str(rev_dir))
                _fsync_dir(revisions_dir)
                try:
                    storage.read_revision(root, reference_id, revision_id)
                except StorageError as error:
                    raise BackfillError(
                        f'restored {reference_id}/{revision_id} from orphan '
                        f'{frag} but it does not verify: {error}') from error
                actions.append(f'recovered {revision_id}: restored from orphan {name}')
            else:
                _discard_and_remove(revisions_dir, [frag])
                actions.append(f'recovered {revision_id}: removed orphan {name}')
        elif name.startswith(SWAP_PREFIX):
            frag = revisions_dir / name
            if frag.is_symlink() or not frag.is_dir():
                raise BackfillError(f'backfill swap fragment is not a directory: {frag}')
            _discard_and_remove(revisions_dir, [frag])
            actions.append(f'recovered: removed orphan swap fragment {name}')
    _fsync_dir(revisions_dir)
    return actions


# --------------------------------------------------------------------------
# conversion

def _hash_physical(root: Path, reference_id: str, phys: PhysSrc,
                   cache: Dict[Tuple[str, str, str], Tuple[str, int]]) -> Tuple[str, int]:
    key = (reference_id, phys[0], phys[1])
    if key not in cache:
        base = root / 'shared' / 'spec' / reference_id / 'revisions' / phys[0]
        cache[key] = _sha256_file(_existing_file(base, phys[1]))
    return cache[key]


def _verify_with_reader(root: Path, row: RevPlan) -> None:
    try:
        tree, record = storage.read_revision(root, row.reference_id, row.revision_id)
    except StorageError as error:
        raise BackfillError(f'reader verification failed: {error}') from error
    if set(tree) != set(row.entries):
        raise BackfillError('reader verification: logical file set changed')
    if (record.get('content_digest') != row.record.get('content_digest')
            or record.get('files') != row.record.get('files')):
        raise BackfillError('reader verification: manifest changed during conversion')


def _verify_revision_ids(root: Path, reference_id: str, revision_ids: List[str],
                         *, context_revision: str) -> None:
    """End-to-end reader check of consumers (and the latest revision)."""
    for rid in revision_ids:
        try:
            storage.read_revision(root, reference_id, rid)
        except StorageError as error:
            raise BackfillError(
                f'consumer verification failed for {reference_id}/{rid} after '
                f'converting {reference_id}/{context_revision}: {error}') from error


def _rollback_staged(root: Path, row: RevPlan, qdir: Path, staging: Path,
                     old: Path, mode: Optional[str]) -> None:
    """Undo a staged convert/restore, verify the original, discard staging."""
    revisions_dir = staging.parent
    rev_dir = revisions_dir / row.revision_id
    if mode:
        _swap_back(rev_dir, staging, old, mode)
        try:
            storage.read_revision(root, row.reference_id, row.revision_id)
        except StorageError as error:
            raise BackfillError(
                f'rollback of {row.reference_id}/{row.revision_id} does not '
                f'verify: {error}') from error
    _discard_and_remove(revisions_dir,
                        [p for p in (staging, qdir) if os.path.lexists(str(p))])


def _convert_revision(root: Path, row: RevPlan,
                      cache: Dict[Tuple[str, str, str], Tuple[str, int]],
                      consumers: List[str]) -> None:
    reference_id, revision_id = row.reference_id, row.revision_id
    revisions_dir = root / 'shared' / 'spec' / reference_id / 'revisions'
    rev_dir = revisions_dir / revision_id
    # 1. Pre-verify every physical source against the manifest; touch nothing yet.
    for path in sorted(row.entries):
        phys = row.plan_sources.get(path, (revision_id, path))
        digest, size = _hash_physical(root, reference_id, phys, cache)
        want = row.entries[path]
        if digest != want['sha256'] or size != want['byte_size']:
            raise BackfillError(
                f'pre-verification mismatch at {reference_id}/{revision_id}/{path}: '
                f'manifest sha256:{want["sha256"][7:19]}…/{want["byte_size"]}B, '
                f'physical {digest[:19]}…/{size}B; revision left untouched')
    header_raw = (rev_dir / 'revision.json').read_bytes()
    qdir = _new_quarantine(root, reference_id, revision_id, 'convert',
                           sorted(row.new_stored), header_raw)
    _rid, suffix = _quarantine_parts(qdir)
    staging = _staging_path(revisions_dir, revision_id, suffix)
    old = _old_path(revisions_dir, revision_id, suffix)
    mode: Optional[str] = None
    try:
        # 2. Build the converted revision beside the untouched live one:
        #    kept physical files linked/copied in, schema-2 header written.
        record = dict(row.record)
        record['schema_version'] = 2
        record['stored_in'] = {p: {'revision_id': phys[0], 'source_path': phys[1]}
                               for p, phys in sorted(row.plan_sources.items())}
        record['physical_file_count'] = row.after_files
        record['physical_byte_size'] = row.after_bytes
        kept = [p for p in sorted(row.entries) if p not in row.plan_sources]
        _build_staging(revisions_dir, reference_id, revision_id, suffix,
                       _header_bytes(record),
                       [(rel, rev_dir.joinpath(*_parts_or_error(rel)),
                         row.entries[rel], 'link') for rel in kept],
                       kept)
        # 3. Swap directories (atomic exchange where supported).
        mode = _swap_in(rev_dir, staging, old)
        # 4. End-to-end reader verification: this revision, every revision
        #    already referencing it, and the latest. Any failure rolls back
        #    while the old directory is still intact.
        _verify_with_reader(root, row)
        _verify_revision_ids(root, reference_id, consumers,
                             context_revision=revision_id)
    except BaseException as error:
        try:
            _rollback_staged(root, row, qdir, staging, old, mode)
        except Exception as rollback_error:  # keep fragments for next-run recovery
            raise BackfillError(
                f'conversion of {reference_id}/{revision_id} failed ({error}) and '
                f'rollback also failed ({rollback_error}); quarantine kept at '
                f'{qdir} (staging {staging}, old {old})'
            ) from error
        if isinstance(error, BackfillError):
            raise error
        raise BackfillError(f'conversion of {reference_id}/{revision_id} failed: {error}') from error
    _discard_and_remove(revisions_dir,
                        [p for p in (old, staging, qdir) if os.path.lexists(str(p))])
    storage.seal_revision(rev_dir)


# --------------------------------------------------------------------------
# restore

def _restore_plan(root: Path, reference_id: str, revision_id: str) -> Tuple[RevPlan, Dict[str, PhysSrc]]:
    ref_dir = root / 'shared' / 'spec' / reference_id
    reference = _load_json(ref_dir / 'reference.json', what='reference')
    if reference.get('latest_revision_id') == revision_id:
        raise BackfillError(
            f'refusing to restore the latest revision {revision_id} '
            f'(the current/ view is materialized from it); restore an earlier revision')
    try:
        record = storage.read_inventory(root, reference_id, revision_id)
    except StorageError as error:
        raise BackfillError(f'inventory check failed for {reference_id}/{revision_id}: {error}') from error
    entries = {row['path']: row for row in record['files']}
    sources = _normalize_sources(record, entries)
    row = RevPlan(reference_id, revision_id, -1, record.get('sequence'), record.get('schema_version', 1),
                  'restore', record=record, entries=entries, sources_before=sources)
    return row, sources


def _restore_revision(root: Path, row: RevPlan, sources: Dict[str, PhysSrc]) -> None:
    reference_id, revision_id = row.reference_id, row.revision_id
    revisions_dir = root / 'shared' / 'spec' / reference_id / 'revisions'
    rev_dir = revisions_dir / revision_id
    header_raw = (rev_dir / 'revision.json').read_bytes()
    # Targets must be absent (they are stored, not physical) before any write.
    for rel in sorted(sources):
        _refuse_symlink_prefix(rev_dir, rel)
        if os.path.lexists(str(rev_dir.joinpath(*_parts_or_error(rel)))):
            raise BackfillError(f'restore target already exists: {rev_dir / rel}')
    qdir = _new_quarantine(root, reference_id, revision_id, 'restore',
                           sorted(sources), header_raw)
    _rid, suffix = _quarantine_parts(qdir)
    staging = _staging_path(revisions_dir, revision_id, suffix)
    old = _old_path(revisions_dir, revision_id, suffix)
    mode: Optional[str] = None
    try:
        # Build the full copy in staging: kept files linked/copied,
        # provider bytes materialized with hash verification.
        record = dict(row.record)
        record['schema_version'] = 1
        record.pop('stored_in', None)
        record['physical_file_count'] = len(row.entries)
        record['physical_byte_size'] = sum(r['byte_size'] for r in row.entries.values())
        placements: List[Tuple[str, Path, Optional[dict], str]] = []
        for rel in sorted(row.entries):
            if rel in sources:
                phys = sources[rel]
                provider = _existing_file(revisions_dir / phys[0], phys[1])
                placements.append((rel, provider, row.entries[rel], 'copy'))
            else:
                placements.append((rel, rev_dir.joinpath(*_parts_or_error(rel)),
                                   row.entries[rel], 'link'))
        _build_staging(revisions_dir, reference_id, revision_id, suffix,
                       _header_bytes(record), placements, sorted(row.entries))
        mode = _swap_in(rev_dir, staging, old)
        _verify_with_reader(root, row)
    except BaseException as error:
        try:
            _rollback_staged(root, row, qdir, staging, old, mode)
        except Exception as rollback_error:  # keep fragments for next-run recovery
            raise BackfillError(
                f'restore of {reference_id}/{revision_id} failed ({error}) and '
                f'rollback also failed ({rollback_error}); quarantine kept at '
                f'{qdir} (staging {staging}, old {old})'
            ) from error
        if isinstance(error, BackfillError):
            raise error
        raise BackfillError(f'restore of {reference_id}/{revision_id} failed: {error}') from error
    _discard_and_remove(revisions_dir,
                        [p for p in (old, staging, qdir) if os.path.lexists(str(p))])
    storage.seal_revision(rev_dir)


# --------------------------------------------------------------------------
# reporting

def _row_dict(row: RevPlan) -> dict:
    return {
        'revision_id': row.revision_id,
        'sequence': row.sequence,
        'schema_before': row.schema_before,
        'status': row.status,
        'files_before': row.before_files,
        'bytes_before': row.before_bytes,
        'files_after': row.after_files,
        'bytes_after': row.after_bytes,
        'saved_files': row.saved_files,
        'saved_bytes': row.saved_bytes,
        'kept_protected_files': row.kept_protected,
        'providers': dict(sorted(row.providers.items())),
    }


def _print_plans(plans: List[RefPlan], mode: str) -> dict:
    grand = {'saved_files': 0, 'saved_bytes': 0, 'converted': 0, 'revisions': 0}
    for plan in plans:
        print(f'ref {plan.reference_id} latest={_short(plan.latest_revision_id or "-")} '
              f'revisions={len(plan.rows)}')
        print(f'  {"revision":<16} {"seq":>4} {"schema":>6} {"status":<14} '
              f'{"physical before":>18} {"physical after":>18} {"saved":>18}  providers')
        for row in plan.rows:
            providers = ','.join(f'{_short(p)}×{n}' for p, n in sorted(row.providers.items()))
            if len(providers) > 48:
                providers = providers[:45] + '…'
            print(f'  {_short(row.revision_id):<16} {str(row.sequence):>4} '
                  f'{("v" + str(row.schema_before)) if row.schema_before is not None else "-":>6} '
                  f'{row.status:<14} '
                  f'{str(row.before_files) + "f/" + _human(row.before_bytes):>18} '
                  f'{str(row.after_files) + "f/" + _human(row.after_bytes):>18} '
                  f'{str(row.saved_files) + "f/" + _human(row.saved_bytes):>18}  {providers}'
                  f'{" kept×" + str(row.kept_protected) if row.kept_protected else ""}')
        totals = plan.totals()
        print(f'  total saved {totals["saved_files"]} files / {_human(totals["saved_bytes"])} '
              f'({totals["saved_bytes"]} bytes); convertible={totals["converted"]}')
        for key in grand:
            grand[key] += totals[key]
    print(f'total saved {grand["saved_files"]} files / {_human(grand["saved_bytes"])} '
          f'({grand["saved_bytes"]} bytes) across {grand["converted"]} revisions'
          + (' [dry-run: nothing was written]' if mode == 'dry-run' else ''))
    return grand


def _emit_json(payload: dict) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))


# --------------------------------------------------------------------------

def _run_restore(root: Path, refs: List[str], revision_id: str, apply: bool,
                 as_json: bool) -> int:
    if not is_well_formed(revision_id, 'shared_reference_revision'):
        print(f'error: invalid revision id: {revision_id}', file=sys.stderr)
        return 1
    matches = []
    for ref in refs:
        if os.path.lexists(str(root / 'shared/spec' / ref / 'revisions' / revision_id / 'revision.json')):
            matches.append(ref)
    if not matches:
        print(f'error: revision {revision_id} not found (no revision.json in searched references)',
              file=sys.stderr)
        return 1
    if len(matches) > 1:
        print(f'error: revision {revision_id} exists in multiple references {matches}; '
              f'pass --reference', file=sys.stderr)
        return 1
    reference_id = matches[0]
    pending = _pending_fragments(root, reference_id)
    row, sources = _restore_plan(root, reference_id, revision_id)
    to_materialize = len(sources)
    to_bytes = sum(row.entries[p]['byte_size'] for p in sources)
    if not sources:
        if as_json:
            _emit_json({'mode': 'restore', 'reference_id': reference_id,
                        'revision_id': revision_id, 'status': 'already-full',
                        'files': 0, 'bytes': 0})
        else:
            print(f'{reference_id}/{revision_id}: already a full physical copy; nothing to restore')
        return 0
    if pending and not apply:
        print(f'error: pending quarantine under {reference_id}; rerun with --apply to recover first',
              file=sys.stderr)
        return 1
    if not apply:
        if as_json:
            _emit_json({'mode': 'restore-dry-run', 'reference_id': reference_id,
                        'revision_id': revision_id, 'status': 'planned',
                        'files': to_materialize, 'bytes': to_bytes,
                        'providers': dict(sorted(Counter(p[0] for p in sources.values()).items()))})
        else:
            providers = ','.join(f'{_short(p)}×{n}'
                                  for p, n in sorted(Counter(p[0] for p in sources.values()).items()))
            print(f'{reference_id}/{revision_id}: restore would materialize {to_materialize} files / '
                  f'{_human(to_bytes)} from providers {providers} [dry-run: nothing was written]')
        return 0
    import artifact_admission
    try:
        print(READER_WINDOW_WARNING, file=sys.stderr)
        with artifact_admission.lock_roots([root]):
            for action in _recover_reference(root, reference_id):
                print(action)
            row, sources = _restore_plan(root, reference_id, revision_id)
            if not sources:
                print(f'{reference_id}/{revision_id}: already a full physical copy; nothing to restore')
                return 0
            _restore_revision(root, row, sources)
    except artifact_admission.AdmissionBusy as error:
        print(f'error: admission lock busy: {error}', file=sys.stderr)
        return 1
    except BackfillError as error:
        print(f'error: {error}', file=sys.stderr)
        return 1
    if as_json:
        _emit_json({'mode': 'restore', 'reference_id': reference_id,
                    'revision_id': revision_id, 'status': 'restored',
                    'files': to_materialize, 'bytes': to_bytes})
    else:
        print(f'{reference_id}/{revision_id}: restored full physical copy '
              f'({to_materialize} files / {_human(to_bytes)})')
    return 0


READER_WINDOW_WARNING = (
    'note: --apply holds the admission lock against publishers only; '
    'lock-free readers are not blocked. A reader snapshot spanning the '
    'atomic directory swap may fail transiently (on filesystems without '
    'exchange, it may briefly see a missing revision directory); retrying '
    'the read succeeds. Prefer a maintenance window.')


def _consumers_for(root: Path, plan: RefPlan, row: RevPlan) -> List[str]:
    """Revisions to re-verify end-to-end after converting *row*."""
    consumers = [rid for rid in plan.consumers.get(row.revision_id, [])
                 if rid != row.revision_id]
    latest = plan.latest_revision_id
    if (latest and latest != row.revision_id and latest not in consumers
            and os.path.lexists(str(root / 'shared' / 'spec' / plan.reference_id
                                    / 'revisions' / latest / 'revision.json'))):
        consumers.append(latest)
    return consumers


def _run_backfill(root: Path, refs: List[str], apply: bool, as_json: bool) -> int:
    if apply:
        import artifact_admission
        try:
            print(READER_WINDOW_WARNING, file=sys.stderr)
            with artifact_admission.lock_roots([root]):
                for ref in refs:
                    for action in _recover_reference(root, ref):
                        print(action)
                plans = [_plan_reference(root, ref) for ref in refs]
                if not as_json:
                    _print_plans(plans, 'apply')
                cache: Dict[Tuple[str, str, str], Tuple[str, int]] = {}
                done = 0
                for plan in plans:
                    for row in plan.rows:
                        if row.status != 'convert':
                            continue
                        _convert_revision(root, row, cache,
                                          _consumers_for(root, plan, row))
                        done += 1
                        print(f'converted {row.reference_id}/{row.revision_id}: '
                              f'saved {row.saved_files} files / {_human(row.saved_bytes)}')
                if as_json:
                    _emit_json({
                        'root': str(root), 'mode': 'apply',
                        'references': [{'reference_id': p.reference_id,
                                        'latest_revision_id': p.latest_revision_id,
                                        'rows': [_row_dict(r) for r in p.rows],
                                        'totals': p.totals()} for p in plans],
                        'converted': done,
                    })
                else:
                    print(f'done: converted {done} revisions')
                return 0
        except artifact_admission.AdmissionBusy as error:
            print(f'error: admission lock busy: {error}', file=sys.stderr)
            return 1
        except BackfillError as error:
            print(f'error: stopped: {error}', file=sys.stderr)
            return 1
    # dry-run: read-only planning, no lock
    pending = [(ref, _pending_fragments(root, ref)) for ref in refs]
    pending = [(ref, qs) for ref, qs in pending if qs]
    if pending:
        for ref, qs in pending:
            for q in qs:
                print(f'error: pending quarantine {q}; rerun with --apply to recover first',
                      file=sys.stderr)
        return 1
    try:
        plans = [_plan_reference(root, ref) for ref in refs]
    except BackfillError as error:
        print(f'error: {error}', file=sys.stderr)
        return 1
    if as_json:
        _emit_json({
            'root': str(root), 'mode': 'dry-run',
            'references': [{'reference_id': p.reference_id,
                            'latest_revision_id': p.latest_revision_id,
                            'rows': [_row_dict(r) for r in p.rows],
                            'totals': p.totals()} for p in plans],
            'totals': {k: sum(p.totals()[k] for p in plans)
                       for k in ('saved_files', 'saved_bytes', 'converted', 'revisions')},
        })
    else:
        _print_plans(plans, 'dry-run')
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        allow_abbrev=False,
        description='Migrate shared-spec revisions from full copies (schema v1) to '
                    'delta storage (schema v2, stored_in). Default is a read-only dry-run.')
    parser.add_argument('--root', required=True,
                        help='artifact root containing shared/spec/')
    parser.add_argument('--reference', help='limit to one shared reference id')
    parser.add_argument('--apply', action='store_true',
                        help='perform the migration (backfill, or the --restore below) '
                             'under the admission lock; without it nothing is written')
    parser.add_argument('--restore', metavar='REVISION_ID',
                        help='materialize one delta revision back to a full physical copy')
    parser.add_argument('--json', action='store_true', help='emit a JSON summary instead of a table')
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    try:
        refs = _discover_references(root, args.reference)
    except BackfillError as error:
        print(f'error: {error}', file=sys.stderr)
        return 1
    try:
        if args.restore:
            return _run_restore(root, refs, args.restore, args.apply, args.json)
        return _run_backfill(root, refs, args.apply, args.json)
    except BackfillError as error:
        print(f'error: {error}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
