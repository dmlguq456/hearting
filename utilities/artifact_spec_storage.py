"""Logical shared-spec files over full-tree and direct-reference revisions.

No reference-chain traversal, persistent cache or producer imports. Reads never
write; the only writes here are the permission changes that seal a committed
revision. One read snapshots metadata and verifies the bytes it returns. A file
lookup verifies that file; read_revision verifies the entire logical inventory.

Inside `held_reads()` (one publication) a file already read is not read again
while its stat mark is the same: the bytes and their digest stay in memory and
every check still runs on them. A logical file confirmed that way is only
`lstat`ed, so a share is not asked to open each one again. A revision record is
parsed and checked once for the same bytes.
"""
from __future__ import annotations

import contextlib
import contextvars
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import stat

import artifact_identity
from artifact_nofollow import open_relative, open_root

META_LIMIT = 32 * 1024 * 1024
_SHA = re.compile(r'^sha256:[0-9a-f]{64}$')
_WRITE_BITS = stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH


class StorageError(ValueError):
    def __init__(self, detail, *, code='shared-revision-integrity'):
        super().__init__(detail)
        self.code = code


def _digest(raw):
    return 'sha256:' + hashlib.sha256(raw).hexdigest()


# (dev, inode) -> (stat mark, digest or parsed value), and digest -> bytes.
# Memory only, for one publication; nothing is stored on disk.
_HELD: "contextvars.ContextVar" = contextvars.ContextVar('spec_held_reads', default=None)


@contextlib.contextmanager
def held_reads():
    """Keep what is read until the block ends. Nested blocks share the outer one."""
    if _HELD.get() is not None:
        yield
        return
    token = _HELD.set(({}, {}))
    try:
        yield
    finally:
        _HELD.reset(token)


def _mark(info):
    # Any rewrite moves one of these, and a replacement is another inode.
    return info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _seen(held, info):
    """`(bytes, digest)` held for this regular file as it is now, or None."""
    seen = held[0].get((info.st_dev, info.st_ino))
    if not stat.S_ISREG(info.st_mode) or seen is None or seen[0] != _mark(info):
        return None
    return held[1][seen[1]], seen[1]


def read_open(handle, info, limit=-1):
    """`(bytes, digest, held still while read)` of the open regular file `info` describes."""
    held = _HELD.get()
    if held is not None:
        kept = _seen(held, info)
        if kept is not None:
            return *kept, True
    raw = handle.read(limit)
    after = os.fstat(handle.fileno())
    digest = _digest(raw)
    still = (info.st_mtime_ns, info.st_size) == (after.st_mtime_ns, after.st_size)
    if held is not None and _mark(info) == _mark(after) and len(raw) == after.st_size:
        held[0][info.st_dev, info.st_ino] = _mark(after), digest
        raw = held[1].setdefault(digest, raw)
    return raw, digest, still


def held_at(path, *, dir_fd=None, parts=(), directories=None):
    """`(bytes, digest)` of the held, unchanged regular file at `path`, or None.

    Only `lstat` is used, so nothing is opened. With `parts` (under `dir_fd`), every
    directory on the way must still be a directory and not a link (`directories`
    remembers those looked at). None leaves the caller to open and read it, with
    its own refusals.

    On NFS `lstat` may answer from this host's attribute cache, so an edit another host
    made within about the last minute (`acregmax`) can go unseen, where an open would
    have seen it. For a file of an earlier revision (sealed read-only) the new revision
    then points at bytes its next reader refuses, naming the copy to restore from."""
    held = _HELD.get()
    if held is None:
        return None
    try:
        for depth in range(1, len(parts)):
            prefix = '/'.join(parts[:depth])
            if prefix not in directories:
                if not stat.S_ISDIR(os.lstat(prefix, dir_fd=dir_fd).st_mode):
                    return None
                directories.add(prefix)
        return _seen(held, os.lstat(path, dir_fd=dir_fd))
    except OSError:
        return None


def read_bytes(path):
    """`Path(path).read_bytes()`, not repeated inside `held_reads` while unchanged."""
    if _HELD.get() is None:
        return Path(path).read_bytes()
    held = held_at(path)
    if held is not None:
        return held[0]
    with open(path, 'rb') as handle:
        return read_open(handle, os.fstat(handle.fileno()))[0]


def held_facts(path):
    """`(digest, size)` of a regular file inside `held_reads`; None when the caller must read."""
    if _HELD.get() is None:
        return None
    held = held_at(path)
    if held is not None:
        return held[1], len(held[0])
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            return None
        raw, digest, still = read_open(handle, info)
    return (digest, len(raw)) if still else None


def held_value(path, parse):
    """`parse(path)`, not repeated inside `held_reads` while unchanged. The value is shared: read only."""
    held = _HELD.get()
    if held is None:
        return parse(path)
    try:
        info = os.lstat(path)
    except OSError:
        return parse(path)
    key = 'value', info.st_dev, info.st_ino
    seen = held[0].get(key)
    if seen is not None and seen[0] == _mark(info):
        return seen[1]
    value = parse(path)
    if value is not None:  # a read that failed is tried again, not remembered
        held[0][key] = _mark(info), value
    return value


def _inventory_digest(rows):
    value = [[row['path'], row['sha256'], row['byte_size']] for row in rows]
    return _digest(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode())


def _parts(value):
    if (not isinstance(value, str) or not value or value.startswith('/')
            or '\\' in value or '\x00' in value
            or any(part in ('', '.', '..') for part in value.split('/'))
            or value == 'revision.json'):
        raise StorageError('unsafe logical or source path')
    return value.split('/')


def _revision_id(value):
    if not artifact_identity.is_well_formed(value, 'shared_reference_revision'):
        raise StorageError('invalid storage revision')
    return value


def seal_revision(directory):
    """Take the write bits off a committed revision, so an edit fails where it is made.

    Read-only files alone do not stop editors that write a temporary file and
    rename it over the target; the directories have to be read-only too.
    Children go first and the revision directory last, so a read-only revision
    directory means a sealed tree and is not walked again. Best effort: a
    permission that cannot be changed never fails the publication.
    """
    def fail(error):
        raise error

    try:
        mode = os.lstat(directory).st_mode
        if not stat.S_ISDIR(mode) or not mode & _WRITE_BITS:
            return
        for current, _, names in os.walk(directory, topdown=False, onerror=fail):
            for path in [*(os.path.join(current, name) for name in names), current]:
                mode = os.lstat(path).st_mode
                if not stat.S_ISLNK(mode) and mode & _WRITE_BITS:
                    os.chmod(path, stat.S_IMODE(mode) & ~_WRITE_BITS)
    except OSError:
        pass


def unseal_directories(directory):
    """Give the owner write back on every directory, before moving or removing entries."""
    for current, _, _ in os.walk(directory):
        mode = stat.S_IMODE(os.lstat(current).st_mode)
        if not mode & stat.S_IWUSR:
            os.chmod(current, mode | stat.S_IWUSR)


@contextlib.contextmanager
def owner_writable(directory):
    """Owner write on one directory for the length of one checked replacement."""
    mode = stat.S_IMODE(os.lstat(directory).st_mode)
    if mode & stat.S_IWUSR:
        yield
        return
    os.chmod(directory, mode | stat.S_IWUSR)
    try:
        yield
    finally:
        os.chmod(directory, mode)


@dataclass(frozen=True)
class SpecFile:
    data: bytes
    path: Path
    logical_path: str
    reference_id: str
    revision_id: str
    source_revision_id: str
    source_path: str
    sha256: str
    byte_size: int


class _Snapshot:
    def __init__(self, root, reference_id, revision_id):
        if not artifact_identity.is_well_formed(reference_id, 'shared_reference'):
            raise StorageError('invalid reference', code='shared-base-invalid')
        if not artifact_identity.is_well_formed(revision_id, 'shared_reference_revision'):
            raise StorageError('invalid revision', code='shared-base-invalid')
        self.root = Path(root).resolve()
        self.reference_id, self.revision_id = reference_id, revision_id
        self.fd = None
        self.headers, self.data, self.directories = {}, {}, set()
        self.reference = None
        root_fd = None
        try:
            root_fd = open_root(self.root)
            self.fd = open_relative(root_fd, ['shared', 'spec', reference_id])
            self.header(revision_id, initial=True)
        except StorageError:
            self.close()
            raise
        except (OSError, RuntimeError, ValueError) as error:
            self.close()
            raise StorageError(str(error), code='shared-base-invalid') from error
        finally:
            if root_fd is not None:
                os.close(root_fd)

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def _read(self, parts):
        """`(bytes, digest)` of one metadata file, opened without following a link."""
        fd = open_relative(self.fd, parts)
        with os.fdopen(fd, 'rb') as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise StorageError('metadata is not regular')
            raw, digest, _still = read_open(handle, info, META_LIMIT + 1)
        if len(raw) > META_LIMIT:
            raise StorageError('metadata exceeds read bound')
        return raw, digest

    def _json(self, raw):
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise StorageError('metadata is not an object')
        return value

    def header(self, revision, *, initial=False):
        if revision in self.headers:
            return self.headers[revision]
        held, parts = _HELD.get(), ['revisions', revision, 'revision.json']
        try:
            # The record of the revision asked for is opened every time. One that only
            # lends files is confirmed as those files are, by its stat mark.
            raw, digest = (not initial and held_at('/'.join(parts), dir_fd=self.fd, parts=parts,
                                                   directories=self.directories)) or self._read(parts)
            # What the checks below find depends on nothing but these.
            checked = 'header', self.reference_id, revision, digest
            if held is not None and checked in held[0]:
                return self.headers.setdefault(revision, held[0][checked])
            record = self._json(raw)
        except (OSError, RuntimeError, ValueError) as error:
            raise StorageError(str(error), code='shared-base-invalid' if initial else 'shared-revision-integrity') from error
        if (record.get('shared_reference_id') != self.reference_id
                or record.get('shared_reference_revision_id') != revision):
            raise StorageError('revision identity mismatch',
                code='shared-base-invalid' if initial else 'shared-revision-integrity')
        version = record.get('schema_version', 1)
        if type(version) is not int or version not in (1, 2):
            raise StorageError('unsupported revision storage schema')
        rows = record.get('files')
        if not isinstance(rows, list):
            raise StorageError('logical inventory missing')
        entries = {}
        for row in rows:
            if not isinstance(row, dict) or set(row) != {'path', 'sha256', 'byte_size'}:
                raise StorageError('invalid inventory row')
            name, size, digest = row['path'], row['byte_size'], row['sha256']
            _parts(name)
            if (name in entries or not isinstance(size, int) or isinstance(size, bool) or size < 0
                    or not isinstance(digest, str) or not _SHA.fullmatch(digest)):
                raise StorageError('invalid inventory facts')
            entries[name] = row
        if record.get('content_digest') != _inventory_digest(rows):
            raise StorageError('logical inventory digest mismatch')
        for key, actual in (('file_count', len(rows)), ('byte_size', sum(row['byte_size'] for row in rows))):
            if key in record and (type(record[key]) is not int or record[key] != actual):
                raise StorageError('logical inventory size mismatch')
        stored = record.get('stored_in', {})
        if not isinstance(stored, dict) or any(name not in entries for name in stored):
            raise StorageError('invalid storage inventory')
        sources = {}
        for name, value in stored.items():
            if version == 1:
                provider, source_path = _revision_id(value), name
            elif isinstance(value, dict) and set(value) == {'revision_id', 'source_path'}:
                provider, source_path = _revision_id(value['revision_id']), value['source_path']
                _parts(source_path)
            else:
                raise StorageError('invalid direct storage source')
            sources[name] = (provider, source_path)
        result = self.headers[revision] = record, entries, sources
        if held is not None:
            held[0][checked] = result
        return result

    def roster(self):
        record, entries, sources = self.header(self.revision_id)
        fd = open_relative(self.fd, ['revisions', self.revision_id])
        found = set()
        def walk(parent, prefix=''):
            with os.scandir(parent) as items:
                for entry in items:
                    rel = prefix + entry.name
                    mode = entry.stat(follow_symlinks=False).st_mode
                    if stat.S_ISDIR(mode):
                        child = open_relative(parent, [entry.name])
                        try:
                            walk(child, rel + '/')
                        finally:
                            os.close(child)
                    elif stat.S_ISREG(mode):
                        if rel != 'revision.json':
                            found.add(rel)
                    else:
                        raise StorageError('linked or special revision entry')
        try:
            walk(fd)
        finally:
            os.close(fd)
        declared = set(entries) - set(sources)
        if found != declared:
            directory = self.root / 'shared/spec' / self.reference_id / 'revisions' / self.revision_id
            raise StorageError(f'physical and logical storage declarations disagree in {directory}: '
                f'missing {sorted(declared - found)[:5]}, undeclared {sorted(found - declared)[:5]}')

    def _earlier(self, provider):
        if provider == self.revision_id:
            raise StorageError('storage source is the same revision')
        if self.reference is None:
            self.reference = self._json(self._read(['reference.json'])[0])
        reference = self.reference
        revisions = reference.get('revisions')
        if (reference.get('shared_reference_id') != self.reference_id or not isinstance(revisions, list)
                or any(not artifact_identity.is_well_formed(value, 'shared_reference_revision') for value in revisions)
                or len(set(revisions)) != len(revisions) or provider not in revisions):
            raise StorageError('storage source is not in this reference')
        if self.revision_id in revisions:
            if revisions.index(provider) >= revisions.index(self.revision_id):
                raise StorageError('storage source is not earlier')
        else:
            # Normal publication verifies its immutable target before the
            # existing CAS appends that target to the reference roster.
            sequence = self.header(self.revision_id)[0].get('sequence')
            if type(sequence) is not int or sequence != len(revisions) + 1:
                raise StorageError('uncommitted storage revision has no next sequence')

    def _copy_of(self, expected, provider, source_path, logical):
        """A file of this reference that still holds the recorded bytes, or None."""
        try:
            fd = open_relative(self.fd, ['revisions'])
            try:
                revisions = sorted(name for name in os.listdir(fd) if not name.startswith('.'))
            finally:
                os.close(fd)
        except OSError:
            revisions = []
        for holder in [['current'], *(['revisions', name] for name in revisions)]:
            for name in dict.fromkeys((logical, source_path)):
                parts = [*holder, *name.split('/')]
                if parts == ['revisions', provider, *source_path.split('/')]:
                    continue
                try:
                    fd = open_relative(self.fd, parts)
                    with os.fdopen(fd, 'rb') as handle:
                        info = os.fstat(handle.fileno())
                        if not stat.S_ISREG(info.st_mode) or info.st_size != expected['byte_size']:
                            continue
                        if _digest(handle.read(expected['byte_size'] + 1)) != expected['sha256']:
                            continue
                except OSError:
                    continue
                return (self.root / 'shared/spec' / self.reference_id).joinpath(*parts)
        return None

    def _mismatch(self, reason, expected, provider, source_path, logical, found):
        """Which file is off, by how much, and where the recorded bytes still are."""
        base = self.root / 'shared/spec' / self.reference_id
        path = base / 'revisions' / provider / source_path
        detail = (f'{reason}: {path} {found}, recorded {expected["byte_size"]} B {expected["sha256"]}')
        copy = self._copy_of(expected, provider, source_path, logical)
        if copy is None:
            return StorageError(f'{detail}; no copy with the recorded bytes under {base}')
        if path.is_symlink() or not path.is_file():
            # `cp` onto a link would write through it; name the copy and stop there.
            return StorageError(f'{detail}; the recorded bytes are in {copy}')
        target, source = shlex.quote(str(path)), shlex.quote(str(copy))
        return StorageError(f'{detail}; the recorded bytes are in {copy} -- keep any edit elsewhere, '
            f'then: chmod u+w {target} && cp {source} {target}')

    def file(self, logical):
        _parts(logical)
        _, entries, sources = self.header(self.revision_id)
        if logical not in entries:
            raise StorageError('logical file absent')
        expected = entries[logical]
        provider, source_path = sources.get(logical, (self.revision_id, logical))
        if provider != self.revision_id:
            if provider not in self.headers:  # its record is read once it has passed
                self._earlier(provider)
            _, prior_entries, prior_sources = self.header(provider)
            prior = prior_entries.get(source_path)
            if (prior is None or source_path in prior_sources
                    or (prior['sha256'], prior['byte_size']) != (expected['sha256'], expected['byte_size'])):
                raise StorageError('storage source is not the matching physical file')
        key = provider, source_path
        if key not in self.data:
            parts = ['revisions', provider, *_parts(source_path)]
            held = held_at('/'.join(parts), dir_fd=self.fd, parts=parts, directories=self.directories)
            if held is not None and (len(held[0]), held[1]) == (expected['byte_size'], expected['sha256']):
                self.data[key] = held
        if key not in self.data:
            where = expected, provider, source_path, logical
            try:
                fd = open_relative(self.fd, ['revisions', provider, *_parts(source_path)])
            except OSError as error:
                raise self._mismatch('physical source size/type mismatch', *where,
                    f'cannot be opened ({error.strerror or "not a regular file"})') from error
            with os.fdopen(fd, 'rb') as handle:
                before = os.fstat(handle.fileno())
                if not stat.S_ISREG(before.st_mode):
                    raise self._mismatch('physical source size/type mismatch', *where, 'is not a regular file')
                if before.st_size != expected['byte_size']:
                    raise self._mismatch('physical source size/type mismatch', *where, f'is {before.st_size} B')
                # ctime is not compared by `still`: sealing changes it while the bytes,
                # checked below against the recorded digest, stay the same.
                raw, digest, still = read_open(handle, before, expected['byte_size'] + 1)
            if not still or len(raw) != expected['byte_size'] or digest != expected['sha256']:
                raise self._mismatch('physical source bytes mismatch', *where, f'is {len(raw)} B {digest}')
            self.data[key] = raw, digest
        raw, digest = self.data[key]
        if len(raw) != expected['byte_size'] or digest != expected['sha256']:
            raise StorageError('one source has conflicting logical declarations')
        path = self.root / 'shared/spec' / self.reference_id / 'revisions' / provider / source_path
        return SpecFile(raw, path, logical, self.reference_id, self.revision_id,
                        provider, source_path, expected['sha256'], expected['byte_size'])


def read_revision(root, reference_id, revision_id):
    """The complete verified logical tree and its unchanged metadata."""
    snapshot = None
    try:
        snapshot = _Snapshot(root, reference_id, revision_id)
        snapshot.roster()
        record, entries, _ = snapshot.header(revision_id)
        return {name: snapshot.file(name).data for name in sorted(entries)}, record
    except StorageError:
        raise
    except (OSError, RuntimeError, ValueError, TypeError, KeyError) as error:
        raise StorageError(str(error)) from error
    finally:
        if snapshot is not None:
            snapshot.close()


def read_file(root, reference_id, revision_id, logical_path, *, missing_ok=False):
    """Verify a single logical file, without claiming unrelated file health."""
    snapshot = None
    try:
        snapshot = _Snapshot(root, reference_id, revision_id)
        snapshot.roster()
        if missing_ok and logical_path not in snapshot.header(revision_id)[1]:
            _parts(logical_path)
            return None
        return snapshot.file(logical_path)
    except StorageError:
        raise
    except (OSError, RuntimeError, ValueError, TypeError, KeyError) as error:
        raise StorageError(str(error)) from error
    finally:
        if snapshot is not None:
            snapshot.close()


def read_files(root, reference_id, revision_id, *, paths=None):
    """Verified files and physical addresses in one snapshot.

    With paths (logical names, or a predicate over the inventory's names), only
    the selected payload bytes are verified; the complete metadata and physical
    roster are still checked. No persistent cache.
    """
    snapshot = None
    try:
        snapshot = _Snapshot(root, reference_id, revision_id)
        snapshot.roster()
        record, entries, _ = snapshot.header(revision_id)
        selected = entries if paths is None else filter(paths, entries) if callable(paths) else paths
        return {name: snapshot.file(name) for name in sorted(selected)}, record
    except StorageError:
        raise
    except (OSError, RuntimeError, ValueError, TypeError, KeyError) as error:
        raise StorageError(str(error)) from error
    finally:
        if snapshot is not None:
            snapshot.close()


def read_inventory(root, reference_id, revision_id):
    """Verified metadata/physical roster; not a claim about payload byte health."""
    snapshot = None
    try:
        snapshot = _Snapshot(root, reference_id, revision_id)
        snapshot.roster()
        return snapshot.header(revision_id)[0]
    except StorageError:
        raise
    except (OSError, RuntimeError, ValueError, TypeError, KeyError) as error:
        raise StorageError(str(error)) from error
    finally:
        if snapshot is not None:
            snapshot.close()


def revision_address(root, path):
    """Split an existing immutable address; never turn a path into a new ID.

    Unrecorded pre-cutover directories retain their legacy reader behavior.
    A present, unreadable or malformed revision record is not legacy absence.
    """
    try:
        relative = Path(path).absolute().relative_to(Path(root).absolute())
        parts = relative.parts
        if (len(parts) >= 5 and parts[:2] == ('shared', 'spec') and parts[3] == 'revisions'
                and artifact_identity.is_well_formed(parts[2], 'shared_reference')
                and artifact_identity.is_well_formed(parts[4], 'shared_reference_revision')
                and os.path.lexists(Path(root).joinpath(*parts[:5], 'revision.json'))):
            return parts[2], parts[4], '/'.join(parts[5:])
    except (OSError, ValueError):
        pass
    return None


def resolve_path(root, relative):
    """Existing resolve response, extended with logical and physical identities."""
    from artifact_spec_current import resolve_path as current_resolve
    current = current_resolve(root, relative)
    if current is not None:
        return current
    address = revision_address(root, Path(root) / relative)
    if address is None or not address[2]:
        return None
    reference, revision, logical = address
    try:
        file = read_file(root, reference, revision, logical)
        target = file.path.relative_to(Path(root).resolve()).as_posix()
        return {'path': relative, 'resolution': 'present' if (revision, logical) ==
            (file.source_revision_id, file.source_path) else 'stored',
            'target': target, 'absolute': str(file.path), 'reference_id': reference,
            'revision_id': revision, 'logical_path': logical,
            'source_revision_id': file.source_revision_id, 'source_path': file.source_path,
            'sha256': file.sha256, 'byte_size': file.byte_size}
    except StorageError as error:
        return {'path': relative, 'resolution': 'unknown', 'target': None, 'absolute': None,
            'reference_id': reference, 'revision_id': revision, 'logical_path': logical,
            'error': error.code}


def revision_created_on(root, reference_id, revision_id):
    """`created_on` of one revision's own header, or None when it cannot be read.

    Reads only that revision's metadata (no roster, no payload bytes) and closes
    its descriptor; a failed read never raises."""
    snapshot = None
    try:
        snapshot = _Snapshot(root, reference_id, revision_id)
        value = snapshot.header(revision_id)[0].get('created_on')
        return value if isinstance(value, str) else None
    except (StorageError, OSError, RuntimeError, ValueError, TypeError, KeyError):
        return None
    finally:
        if snapshot is not None:
            snapshot.close()


def _first_h1(data):
    """The first `# ` heading in the first 16 KiB of already-read bytes (front matter skipped)."""
    lines = data[:16 * 1024].decode('utf-8', 'replace').splitlines()
    start = 0
    if lines and lines[0].strip() == '---':
        for at in range(1, len(lines)):
            if lines[at].strip() == '---':
                start = at + 1
                break
    for line in lines[start:]:
        stripped = line.strip()
        if stripped.startswith('# '):
            return stripped[2:].strip()
    return ''


def _read_topic_files(root, reference_id, revision_id, paths):
    """`read_files` plus each source revision's `created_on`, from the headers that same
    snapshot already read while verifying the files (no second open)."""
    snapshot = None
    try:
        snapshot = _Snapshot(root, reference_id, revision_id)
        snapshot.roster()
        snapshot.header(revision_id)
        files = {name: snapshot.file(name) for name in sorted(paths)}
        created = {}
        for provider, (record, _, _) in snapshot.headers.items():
            value = record.get('created_on')
            created[provider] = value if isinstance(value, str) else None
        return files, created
    except StorageError:
        raise
    except (OSError, RuntimeError, ValueError, TypeError, KeyError) as error:
        raise StorageError(str(error)) from error
    finally:
        if snapshot is not None:
            snapshot.close()


def entrance_snapshot(root, *, limit=300):
    """Canonical topics from existing reference/component/revision identities.

    A topic's date is the `created_on` of the revision that physically stores its
    PRD (`source_revision_id`), so an unchanged component keeps the day it was last
    changed; when that header cannot be read the latest revision's date is used.
    Each row also carries `h1`, the PRD's first heading, taken from the bytes this
    one snapshot already verified, so nothing is opened a second time."""
    root = Path(root).resolve()
    rows, errors = [], []
    root_fd = shared_fd = None
    coverage = 'complete'
    try:
        root_fd = open_root(root)
        try:
            shared_fd = open_relative(root_fd, ['shared', 'spec'])
        except FileNotFoundError:
            return {'kind': 'canonical-topic', 'coverage': 'complete', 'rows': [], 'errors': []}
        owner = None
        try:
            fd = open_relative(root_fd, ['.runtime', 'artifact-admission', 'v1', 'root-identity.json'])
            with os.fdopen(fd, 'rb') as stream:
                raw = stream.read(META_LIMIT + 1)
            if len(raw) <= META_LIMIT:
                owner = artifact_identity.RootIdentity.parse(json.loads(raw))
        except (OSError, ValueError, TypeError, KeyError, artifact_identity.IdentityError):
            pass
        # Bound the source independently of how many cycles an entrance found.
        references = []
        with os.scandir(shared_fd) as entries:
            for entry in entries:
                if len(references) >= limit:
                    coverage = 'partial'; break
                if entry.name.startswith('.'):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    references.append(entry.name)
                else:
                    errors.append('reference-not-directory')
        for reference in sorted(references):
            try:
                fd = open_relative(shared_fd, [reference, 'reference.json'])
                with os.fdopen(fd, 'rb') as stream:
                    raw = stream.read(META_LIMIT + 1)
                if len(raw) > META_LIMIT:
                    raise StorageError('reference metadata exceeds read bound')
                record = json.loads(raw)
                if record.get('shared_reference_id') != reference:
                    raise StorageError('reference identity mismatch')
                revision = record.get('latest_revision_id')
                inventory = read_inventory(root, reference, revision)
                paths = [row['path'] for row in inventory['files'] if row['path'] == 'prd.md'
                         or (row['path'].count('/') == 1 and row['path'].endswith('/prd.md')
                             and not row['path'].startswith('_internal/'))]
                if len(rows) + len(paths) > limit:
                    paths = paths[:limit-len(rows)]; coverage = 'partial'
                files, headers = _read_topic_files(root, reference, revision, paths)
                stored_on = {}
                for logical, file in files.items():
                    component = logical.split('/')[0] if '/' in logical else None
                    source = file.source_revision_id
                    if source not in stored_on:
                        stored_on[source] = (inventory.get('created_on') if source == revision
                                             else headers.get(source))
                    date = str(stored_on[source] or inventory.get('created_on') or '')[:10]
                    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', date):
                        date = str(inventory.get('created_on') or '')[:10]
                    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', date): date = ''
                    rows.append({'kind': 'canonical-topic', 'title': component or record.get('title') or record.get('key') or reference,
                        'date': date, 'summary': '', 'h1': _first_h1(file.data), 'doc_path': file.path.relative_to(root).as_posix(),
                        'artifact_root_id': owner.artifact_root_id if owner else None,
                        'repository_id': owner.repository_id if owner else None,
                        'campaign_id': None, 'cycle_id': None, 'cycle_path': None,
                        'artifact_id': None, 'artifact_revision_id': None,
                        'reference_id': reference, 'component': component, 'revision_id': revision,
                        'source_revision_id': file.source_revision_id, 'source_path': file.source_path,
                        'logical_locator': f'shared/spec/{reference}/revisions/{revision}/{logical}',
                        'status': 'recorded', 'coverage': 'complete', 'digest': file.sha256})
            except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
                errors.append('reference-unreadable')
        if errors and coverage == 'complete': coverage = 'unknown'
        return {'kind': 'canonical-topic', 'coverage': coverage, 'rows': rows, 'errors': errors}
    except (OSError, RuntimeError, ValueError):
        return {'kind': 'canonical-topic', 'coverage': 'unknown', 'rows': rows, 'errors': ['source-unreadable']}
    finally:
        if shared_fd is not None: os.close(shared_fd)
        if root_fd is not None: os.close(root_fd)
