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
2. move duplicate local files into a per-revision quarantine directory under
   ``revisions/`` (never delete outright) together with the original header;
3. atomically swap in the schema-2 header;
4. verify the converted revision with the deployed reader
   (``artifact_spec_storage.read_revision``); only then delete the quarantine.

A verification failure rolls the revision back (header + quarantined files)
and stops the run. A crash mid-revision is recovered on the next ``--apply``
run from the quarantine manifest. Re-running is idempotent: schema-2
revisions, the latest revision, ``current/`` and headerless adopted
revisions are never modified, and a provider's physical files are never
moved or deleted.

``--restore <revision_id>`` with ``--apply`` materializes one delta revision
back into a full physical copy (schema 1, no ``stored_in``); without
``--apply`` it only prints the plan.

Readers may observe a transient roster mismatch inside the revision being
converted/restored while ``--apply`` runs; run it when admission is quiesced
(the admission lock is held throughout).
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
                   own_revision: str) -> Dict[str, PhysSrc]:
    """artifact_producer_shared admission rule replayed against the predecessor."""
    if not prev:
        return {}
    by_content: Dict[Tuple[str, int], PhysSrc] = {}
    for path in sorted(prev):
        sha, size, phys = prev[path]
        by_content.setdefault((sha, size), phys)
    out: Dict[str, PhysSrc] = {}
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
            out[path] = candidate
    return out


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
    # path -> (sha256, byte_size, physical source) of the predecessor after its plan
    prev: Optional[Dict[str, Tuple[str, int, PhysSrc]]] = None
    for index, revision_id in enumerate(revisions):
        rev_dir = ref_dir / 'revisions' / revision_id
        header_path = rev_dir / 'revision.json'
        if not os.path.lexists(str(rev_dir)):
            raise BackfillError(f'revision directory missing: {rev_dir}')
        if not os.path.lexists(str(header_path)):
            # Adopted base (no manifest): never a provider, next revision starts fresh.
            plan.rows.append(RevPlan(reference_id, revision_id, index, index + 1, None,
                                     'skip-no-header'))
            prev = None
            continue
        try:
            record = storage.read_inventory(root, reference_id, revision_id)
        except StorageError as error:
            raise BackfillError(
                f'inventory check failed for {reference_id}/{revision_id}: {error}') from error
        entries = {row['path']: row for row in record['files']}
        schema = record.get('schema_version', 1)
        sources = _normalize_sources(record, entries)
        row = RevPlan(reference_id, revision_id, index,
                      record.get('sequence') if type(record.get('sequence')) is int else index + 1,
                      schema, 'skip-noop', record=record, entries=entries,
                      sources_before=sources)
        new_stored: Dict[str, PhysSrc] = {}
        if schema == 2:
            row.status = 'skip-v2'
        elif revision_id == latest:
            row.status = 'skip-latest'
        else:
            new_stored = _dedup_vs_prev(prev, entries, sources, revision_id)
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
        plan.rows.append(row)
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
    revisions_dir = root / 'shared' / 'spec' / reference_id / 'revisions'
    suffix = os.urandom(8).hex()
    qdir = revisions_dir / (QUARANTINE_PREFIX + revision_id + '-' + suffix)
    qdir.mkdir(parents=False)
    _write_file_exclusive(qdir / HEADER_BAK_NAME, header_raw)
    meta = {'reference_id': reference_id, 'revision_id': revision_id, 'op': op,
            'files': sorted(files)}
    tmp = qdir / (META_NAME + '.tmp-' + os.urandom(4).hex())
    _write_file_exclusive(tmp, (json.dumps(meta, sort_keys=True) + '\n').encode())
    os.replace(str(tmp), str(qdir / META_NAME))
    _fsync_dir(qdir)
    return qdir


def _rollback_quarantine(root: Path, reference_id: str, qdir: Path, meta: dict) -> None:
    """Undo a convert/restore: restore header bytes, then files. Verify by reader."""
    revision_id = meta['revision_id']
    rev_dir = root / 'shared' / 'spec' / reference_id / 'revisions' / revision_id
    with open(str(qdir / HEADER_BAK_NAME), 'rb') as handle:
        header_raw = handle.read()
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


def _recover_reference(root: Path, reference_id: str) -> List[str]:
    """Resolve dangling quarantines before planning. Returns action strings."""
    actions: List[str] = []
    for qdir in _find_quarantines(root, reference_id):
        meta = _quarantine_meta(qdir)
        if meta['reference_id'] != reference_id:
            raise BackfillError(f'quarantine meta reference mismatch: {qdir}')
        revision_id = meta['revision_id']
        rev_dir = root / 'shared' / 'spec' / reference_id / 'revisions' / revision_id
        with open(str(qdir / HEADER_BAK_NAME), 'rb') as handle:
            bak = handle.read()
        header_path = rev_dir / 'revision.json'
        current = header_path.read_bytes() if os.path.lexists(str(header_path)) else None
        if current == bak:
            _rollback_quarantine(root, reference_id, qdir, meta)
            shutil.rmtree(str(qdir))
            actions.append(f'recovered {revision_id}: rolled back interrupted {meta["op"]}')
        else:
            try:
                storage.read_revision(root, reference_id, revision_id)
            except StorageError:
                _rollback_quarantine(root, reference_id, qdir, meta)
                shutil.rmtree(str(qdir))
                raise BackfillError(
                    f'recovered {reference_id}/{revision_id} by rollback after its '
                    f'interrupted {meta["op"]} failed verification; rerun to retry')
            shutil.rmtree(str(qdir))
            actions.append(f'recovered {revision_id}: completed interrupted {meta["op"]}')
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


def _convert_revision(root: Path, row: RevPlan,
                      cache: Dict[Tuple[str, str, str], Tuple[str, int]]) -> None:
    reference_id, revision_id = row.reference_id, row.revision_id
    rev_dir = root / 'shared' / 'spec' / reference_id / 'revisions' / revision_id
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
    files_dir = qdir / 'files'
    try:
        # 2. Quarantine (move, never delete) the duplicate local copies.
        for rel in sorted(row.new_stored):
            src = _existing_file(rev_dir, rel)
            dst = files_dir.joinpath(*_parts_or_error(rel))
            dst.parent.mkdir(parents=True, exist_ok=True)
            os.rename(str(src), str(dst))
        _fsync_tree_dirs(rev_dir)
        _fsync_tree_dirs(qdir)
        # 3. Swap in the schema-2 header.
        record = dict(row.record)
        record['schema_version'] = 2
        record['stored_in'] = {p: {'revision_id': phys[0], 'source_path': phys[1]}
                               for p, phys in sorted(row.plan_sources.items())}
        record['physical_file_count'] = row.after_files
        record['physical_byte_size'] = row.after_bytes
        _swap_header(rev_dir, _header_bytes(record), qdir)
        # 4. Deployed-reader verification; quarantine is deleted only after it.
        _verify_with_reader(root, row)
    except BaseException as error:
        try:
            meta = _quarantine_meta(qdir)
            _rollback_quarantine(root, reference_id, qdir, meta)
            shutil.rmtree(str(qdir), ignore_errors=True)
        except Exception as rollback_error:  # keep the quarantine for manual recovery
            raise BackfillError(
                f'conversion of {reference_id}/{revision_id} failed ({error}) and '
                f'rollback also failed ({rollback_error}); quarantine kept at {qdir}'
            ) from error
        if isinstance(error, BackfillError):
            raise error
        raise BackfillError(f'conversion of {reference_id}/{revision_id} failed: {error}') from error
    shutil.rmtree(str(qdir))
    revisions_dir = rev_dir.parent
    _fsync_dir(revisions_dir)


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
    rev_dir = root / 'shared' / 'spec' / reference_id / 'revisions' / revision_id
    header_raw = (rev_dir / 'revision.json').read_bytes()
    qdir = _new_quarantine(root, reference_id, revision_id, 'restore',
                           sorted(sources), header_raw)
    try:
        # Targets must be absent (they are stored, not physical) before any write.
        for rel in sorted(sources):
            _refuse_symlink_prefix(rev_dir, rel)
            if os.path.lexists(str(rev_dir.joinpath(*_parts_or_error(rel)))):
                raise BackfillError(f'restore target already exists: {rev_dir / rel}')
        # Materialize provider bytes, hashing while copying.
        for rel in sorted(sources):
            phys = sources[rel]
            provider = _existing_file(
                root / 'shared' / 'spec' / reference_id / 'revisions' / phys[0], phys[1])
            tmp = qdir / ('materialize-' + os.urandom(8).hex())
            digest = hashlib.sha256()
            total = 0
            fd = os.open(str(provider), os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
            try:
                out_fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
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
            want = row.entries[rel]
            if 'sha256:' + digest.hexdigest() != want['sha256'] or total != want['byte_size']:
                tmp.unlink(missing_ok=True)
                raise BackfillError(
                    f'provider bytes mismatch for {reference_id}/{revision_id}/{rel} '
                    f'(provider {phys[0]}/{phys[1]}); nothing was committed')
            dst = rev_dir.joinpath(*_parts_or_error(rel))
            dst.parent.mkdir(parents=True, exist_ok=True)
            os.replace(str(tmp), str(dst))
        _fsync_tree_dirs(rev_dir)
        # Swap in the schema-1 header (no stored_in), then verify with the reader.
        record = dict(row.record)
        record['schema_version'] = 1
        record.pop('stored_in', None)
        record['physical_file_count'] = len(row.entries)
        record['physical_byte_size'] = sum(r['byte_size'] for r in row.entries.values())
        _swap_header(rev_dir, _header_bytes(record), qdir)
        _verify_with_reader(root, row)
    except BaseException as error:
        try:
            meta = _quarantine_meta(qdir)
            _rollback_quarantine(root, reference_id, qdir, meta)
            shutil.rmtree(str(qdir), ignore_errors=True)
        except Exception as rollback_error:
            raise BackfillError(
                f'restore of {reference_id}/{revision_id} failed ({error}) and '
                f'rollback also failed ({rollback_error}); quarantine kept at {qdir}'
            ) from error
        if isinstance(error, BackfillError):
            raise error
        raise BackfillError(f'restore of {reference_id}/{revision_id} failed: {error}') from error
    shutil.rmtree(str(qdir))
    _fsync_dir(rev_dir.parent)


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
                  f'{str(row.saved_files) + "f/" + _human(row.saved_bytes):>18}  {providers}')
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
    pending = _find_quarantines(root, reference_id)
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


def _run_backfill(root: Path, refs: List[str], apply: bool, as_json: bool) -> int:
    if apply:
        import artifact_admission
        try:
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
                        _convert_revision(root, row, cache)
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
    pending = [(ref, _find_quarantines(root, ref)) for ref in refs]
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
