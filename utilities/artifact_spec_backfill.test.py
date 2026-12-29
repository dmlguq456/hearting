"""artifact_spec_backfill: synthetic shared-spec tree, deployed reader as truth."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
from pathlib import Path
import hashlib
import io
import json
import contextlib
import shutil
import tempfile
import threading
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import artifact_producer as P
import artifact_spec_backfill as bf
import artifact_spec_storage as storage

A1, A2, B1, C1, P0, P1, N1 = (b'authority one\n', b'authority two changed\n', b'body bee\n',
                             b'body cee\n', b'# Old PRD\n', b'# Current PRD\n', b'new file\n')
V1 = 'topic/_internal/versions/v1/prd.md'
V2 = 'topic/_internal/versions/v2/prd.md'


def digest(raw):
    return 'sha256:' + hashlib.sha256(raw).hexdigest()


class BackfillTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='spec-backfill-')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / '.agent_reports'
        self.ref = 'ref_' + 'a' * 32
        self.rev0 = 'rrev_' + '0' * 32
        self.r1, self.r2, self.r3 = 'rrev_' + '1' * 32, 'rrev_' + '2' * 32, 'rrev_' + '3' * 32
        self.r4, self.r5 = 'rrev_' + '4' * 32, 'rrev_' + '5' * 32  # r4: already v2, r5: latest
        self.base = self.root / 'shared/spec' / self.ref
        t1 = {'a.txt': A1, 'b.txt': B1, 'dir/c.txt': C1, 'topic/prd.md': P1, V1: P0}
        t2 = {**t1, 'a.txt': A2, V2: P1}
        t4_phys = {'new.txt': N1}
        t4_logical = {**t2, 'new.txt': N1}
        t5 = dict(t2)
        # rev0: adopted full copy, no revision.json.
        d0 = self.base / 'revisions' / self.rev0
        for name, raw in t1.items():
            target = d0 / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
        self.revision(self.r1, t1, t1, sequence=2)
        self.revision(self.r2, t2, t2, sequence=3)
        self.revision(self.r3, t2, t2, sequence=4)
        self.revision(self.r4, t4_phys, t4_logical, sequence=5, schema_version=2, stored_in={
            'a.txt': {'revision_id': self.r2, 'source_path': 'a.txt'},
            'b.txt': {'revision_id': self.r1, 'source_path': 'b.txt'},
            'dir/c.txt': {'revision_id': self.r1, 'source_path': 'dir/c.txt'},
            'topic/prd.md': {'revision_id': self.r1, 'source_path': 'topic/prd.md'},
            V1: {'revision_id': self.r1, 'source_path': V1},
            V2: {'revision_id': self.r1, 'source_path': 'topic/prd.md'},
        })
        self.revision(self.r5, t5, t5, sequence=6)
        (self.base / 'reference.json').write_text(json.dumps({
            'shared_reference_id': self.ref, 'latest_revision_id': self.r5,
            'revisions': [self.rev0, self.r1, self.r2, self.r3, self.r4, self.r5]}))
        # current/ view of the latest revision.
        current = self.base / 'current'
        for name, raw in t5.items():
            target = current / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
        rows = P._spec_inventory(t5)
        (current / 'revision.json').write_text(json.dumps({
            'schema': 'shared-spec-current/v1', 'reference_id': self.ref,
            'revision_id': self.r5, 'content_digest': P._spec_inventory_digest(rows)}))
        self.logical_before = {r: storage.read_revision(self.root, self.ref, r)[0]
                               for r in (self.r1, self.r2, self.r3, self.r4, self.r5)}
        self.snapshot_before = self._snapshot()

    def revision(self, rid, physical, logical, **extra):
        directory = self.base / 'revisions' / rid
        directory.mkdir(parents=True)
        for name, raw in physical.items():
            target = directory / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
        rows = P._spec_inventory(logical)
        record = {'schema_version': extra.pop('schema_version', 1),
                  'shared_reference_id': self.ref, 'shared_reference_revision_id': rid,
                  'kind': 'shared-spec', 'files': rows,
                  'content_digest': P._spec_inventory_digest(rows), **extra}
        (directory / 'revision.json').write_text(json.dumps(record, indent=2, sort_keys=True) + '\n')
        return directory

    def _snapshot(self):
        result = {}
        for current, _dirs, files in os.walk(self.root / 'shared/spec'):
            for name in files:
                path = Path(current) / name
                result[path.relative_to(self.root).as_posix()] = digest(path.read_bytes())
        return result

    def run_tool(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = bf.main(['--root', str(self.root), *args])
        return code, out.getvalue(), err.getvalue()

    def header(self, rid):
        return json.loads((self.base / 'revisions' / rid / 'revision.json').read_text())

    def assert_all_logical(self):
        for rid, expected in self.logical_before.items():
            self.assertEqual(storage.read_revision(self.root, self.ref, rid)[0], expected, rid)

    def test_dry_run_writes_nothing_and_reports_savings(self):
        code, out, _err = self.run_tool('--json')
        self.assertEqual(code, 0, out)
        payload = json.loads(out)
        self.assertEqual(payload['totals']['saved_files'], 5 + 6)
        self.assertEqual(self._snapshot(), self.snapshot_before)
        code, out, _err = self.run_tool()
        self.assertEqual(code, 0)
        self.assertIn('dry-run: nothing was written', out)

    def test_apply_converts_v1_preserves_providers_and_skips(self):
        code, out, err = self.run_tool('--apply')
        self.assertEqual(code, 0, out + err)
        self.assert_all_logical()
        r2, r3 = self.header(self.r2), self.header(self.r3)
        self.assertEqual(r2['schema_version'], 2)
        self.assertEqual(r2['stored_in']['b.txt'], {'revision_id': self.r1, 'source_path': 'b.txt'})
        self.assertEqual(r2['stored_in'][V2], {'revision_id': self.r1, 'source_path': 'topic/prd.md'})
        self.assertNotIn('a.txt', r2['stored_in'])  # changed bytes stay physical
        self.assertEqual(len(r3['stored_in']), 6)  # identical to r2: everything stored
        r3_dir = self.base / 'revisions' / self.r3
        self.assertEqual([p.name for p in r3_dir.rglob('*') if p.is_file()], ['revision.json'])
        # Provider bytes were never moved.
        self.assertEqual((self.base / 'revisions' / self.r1 / 'b.txt').read_bytes(), B1)
        self.assertEqual((self.base / 'revisions' / self.r2 / 'a.txt').read_bytes(), A2)
        # First headered revision, already-v2, latest, rev0 and current/ untouched.
        after = self._snapshot()
        for rel, before_digest in self.snapshot_before.items():
            if any(tag in rel for tag in (f'/revisions/{self.r2}/', f'/revisions/{self.r3}/')):
                continue
            self.assertEqual(after.get(rel), before_digest, rel)
        self.assertEqual([q for q in after if '.backfill-quarantine-' in q], [])
        # Idempotent rerun.
        converted_snapshot = self._snapshot()
        code, out, err = self.run_tool('--apply', '--json')
        self.assertEqual(code, 0, out + err)
        self.assertEqual(json.loads(out)['converted'], 0)
        self.assertEqual(self._snapshot(), converted_snapshot)
        self.assert_all_logical()

    def test_mid_failure_leaves_revision_untouched_and_stops(self):
        (self.base / 'revisions' / self.r1 / 'b.txt').write_bytes(b'corrupted provider\n')
        code, out, err = self.run_tool('--apply')
        self.assertNotEqual(code, 0)
        self.assertIn('pre-verification mismatch', err)
        # r2 (first convertible, needs the corrupted provider) is byte-identical.
        for path, before_digest in self.snapshot_before.items():
            if f'/revisions/{self.r2}/' in path or f'/revisions/{self.r3}/' in path:
                self.assertEqual(digest((self.root / path).read_bytes()), before_digest, path)
        self.assertEqual(self.header(self.r2)['schema_version'], 1)
        self.assertEqual(self.header(self.r3)['schema_version'], 1)

    def test_restore_materializes_full_copy(self):
        code, _out, err = self.run_tool('--apply')
        self.assertEqual(code, 0, err)
        code, out, _err = self.run_tool('--restore', self.r3)
        self.assertEqual(code, 0)
        self.assertIn('dry-run', out)
        self.assertEqual(self.header(self.r3)['schema_version'], 2)  # dry-run wrote nothing
        code, out, err = self.run_tool('--restore', self.r3, '--apply')
        self.assertEqual(code, 0, out + err)
        record = self.header(self.r3)
        self.assertEqual(record['schema_version'], 1)
        self.assertNotIn('stored_in', record)
        on_disk = {p.relative_to(self.base / 'revisions' / self.r3).as_posix(): p.read_bytes()
                   for p in (self.base / 'revisions' / self.r3).rglob('*') if p.is_file()
                   and p.name != 'revision.json'}
        self.assertEqual(on_disk, self.logical_before[self.r3])
        self.assert_all_logical()
        # Latest revision is never restored in place.
        code, _out, err = self.run_tool('--restore', self.r5, '--apply')
        self.assertNotEqual(code, 0)
        self.assertIn('latest', err)

    def test_sealed_revisions_convert_and_restore_and_stay_sealed(self):
        for name in (self.r1, self.r2, self.r3, self.r4, self.r5):
            storage.seal_revision(self.base / 'revisions' / name)
        code, out, err = self.run_tool('--apply')
        self.assertEqual(code, 0, out + err)
        code, out, err = self.run_tool('--restore', self.r3, '--apply')
        self.assertEqual(code, 0, out + err)
        self.assert_all_logical()
        for name in (self.r2, self.r3):
            directory = self.base / 'revisions' / name
            self.assertEqual([p for p in [directory, *directory.rglob('*')] if p.stat().st_mode & 0o222], [], name)
        self.assertEqual([p.name for p in (self.base / 'revisions').iterdir() if p.name.startswith('.')], [])

    def test_crash_quarantine_is_recovered_by_next_apply(self):
        # Simulate a crash after moving r2/b.txt out but before the header swap.
        rev_dir = self.base / 'revisions' / self.r2
        qdir = self.base / 'revisions' / ('.backfill-quarantine-' + self.r2 + '-deadbeef')
        (qdir / 'files').mkdir(parents=True)
        shutil.copy2(qdir / '..' / self.r2 / 'revision.json', qdir / 'revision.json.bak')
        (qdir / 'meta.json').write_text(json.dumps({
            'reference_id': self.ref, 'revision_id': self.r2, 'op': 'convert',
            'files': ['b.txt']}))
        os.rename(rev_dir / 'b.txt', qdir / 'files' / 'b.txt')
        code, out, err = self.run_tool('--apply')
        self.assertEqual(code, 0, out + err)
        self.assertIn('rolled back interrupted convert', out)
        self.assertFalse(qdir.exists())
        self.assert_all_logical()

    def test_meta_less_quarantine_bak_only_is_recovered(self):
        # Crash after _new_quarantine's mkdir+bak write, before meta lands (review 🔴-3).
        qdir = self.base / 'revisions' / ('.backfill-quarantine-' + self.r2 + '-deadbeef')
        qdir.mkdir(parents=True)
        shutil.copy2(self.base / 'revisions' / self.r2 / 'revision.json',
                     qdir / 'revision.json.bak')
        code, out, err = self.run_tool('--apply')
        self.assertEqual(code, 0, out + err)
        self.assertIn('recovered', out)
        self.assertFalse(qdir.exists())
        self.assert_all_logical()

    def test_meta_less_quarantine_after_completion_is_cleaned(self):
        # Interruption during post-verification rmtree: meta (and bak) partially gone.
        original_r3_header = (self.base / 'revisions' / self.r3 / 'revision.json').read_bytes()
        code, out, err = self.run_tool('--apply')
        self.assertEqual(code, 0, out + err)
        qdir = self.base / 'revisions' / ('.backfill-quarantine-' + self.r3 + '-cafef00d')
        (qdir / 'files').mkdir(parents=True)
        (qdir / 'revision.json.bak').write_bytes(original_r3_header)
        (qdir / 'files' / 'b.txt').write_bytes(B1)  # leftover not yet deleted
        qdir2 = self.base / 'revisions' / ('.backfill-quarantine-' + self.r2 + '-beeff00d')
        qdir2.mkdir(parents=True)  # bak and meta both already deleted by the interrupted rmtree
        code, out, err = self.run_tool('--apply')
        self.assertEqual(code, 0, out + err)
        self.assertFalse(qdir.exists())
        self.assertFalse(qdir2.exists())
        self.assert_all_logical()

    def test_consumer_verification_failure_rolls_back(self):
        original = storage.read_revision

        def flaky(root, reference_id, revision_id, *args, **kwargs):
            if revision_id == self.r4:  # consumer referencing the converted r2
                raise storage.StorageError('injected consumer failure')
            return original(root, reference_id, revision_id, *args, **kwargs)

        bf.storage.read_revision = flaky
        try:
            code, _out, err = self.run_tool('--apply')
        finally:
            bf.storage.read_revision = original
        self.assertNotEqual(code, 0)
        self.assertIn('consumer', err + _out)
        self.assertEqual(self.header(self.r2)['schema_version'], 1)
        self.assertEqual((self.base / 'revisions' / self.r2 / 'b.txt').read_bytes(), B1)
        self.assertEqual([q for q in self._snapshot() if '.backfill-' in q], [])
        self.assert_all_logical()

    def test_rename_fallback_swap_converts_and_rolls_back(self):
        # Filesystems without renameat2 exchange (e.g. some NFS servers)
        # take the two-rename path; force it and prove both directions.
        original_probe = bf._probe_exchange
        bf._probe_exchange = lambda _path: False
        try:
            code, out, err = self.run_tool('--apply')
            self.assertEqual(code, 0, out + err)
            self.assert_all_logical()
            self.assertEqual(self.header(self.r2)['schema_version'], 2)
            self.assertEqual([q for q in self._snapshot() if '.backfill-' in q], [])
        finally:
            bf._probe_exchange = original_probe

    def test_rename_fallback_rolls_back_on_consumer_failure(self):
        original_probe = bf._probe_exchange
        original_read = storage.read_revision

        def flaky(root, reference_id, revision_id, *args, **kwargs):
            if revision_id == self.r4:
                raise storage.StorageError('injected consumer failure')
            return original_read(root, reference_id, revision_id, *args, **kwargs)

        bf._probe_exchange = lambda _path: False
        bf.storage.read_revision = flaky
        try:
            code, _out, err = self.run_tool('--apply')
        finally:
            bf._probe_exchange = original_probe
            bf.storage.read_revision = original_read
        self.assertNotEqual(code, 0)
        self.assertEqual(self.header(self.r2)['schema_version'], 1)
        self.assertEqual([q for q in self._snapshot() if '.backfill-' in q], [])
        self.assert_all_logical()

    def test_reader_during_apply_never_sees_inconsistent_revision(self):
        failures = []
        persistent = []
        stop = threading.Event()

        def reader():
            while not stop.is_set():
                for rid in (self.r2, self.r4, self.r5):
                    try:
                        storage.read_revision(self.root, self.ref, rid)
                    except Exception as error:  # noqa: BLE001 - recorded, asserted below
                        failures.append((rid, str(error)))
                        # A snapshot spanning the swap may fail transiently;
                        # an immediate retry must succeed. Sustained failure
                        # means the reader saw a mid-move revision.
                        try:
                            storage.read_revision(self.root, self.ref, rid)
                        except Exception as retry_error:  # noqa: BLE001
                            persistent.append((rid, str(retry_error)))
                time.sleep(0.001)

        reader_thread = threading.Thread(target=reader, daemon=True)
        reader_thread.start()
        original_rename = os.rename
        paused = threading.Event()
        release = threading.Event()
        state = {'done': False}

        def spy(src, dst, *args, **kwargs):
            result = original_rename(src, dst, *args, **kwargs)
            if (not state['done'] and '.backfill-quarantine-' in str(dst)
                    and '/files' in str(dst).replace(os.sep, '/')):
                state['done'] = True
                paused.set()
                release.wait(timeout=10)
            return result

        result = {}

        def applier():
            result['code'], result['out'], result['err'] = self.run_tool('--apply')

        applier_thread = threading.Thread(target=applier)
        os.rename = spy
        try:
            applier_thread.start()
            while applier_thread.is_alive() and not paused.is_set():
                paused.wait(0.02)
            if paused.is_set():
                time.sleep(0.3)  # let the reader sample the old-style move window
            release.set()
            applier_thread.join(timeout=30)
        finally:
            release.set()
            applier_thread.join(timeout=30)
            os.rename = original_rename
            stop.set()
            reader_thread.join(timeout=10)
        self.assertEqual(result.get('code'), 0, result.get('out', '') + result.get('err', ''))
        # No sustained inconsistency: every failure was transient (a snapshot
        # spanning the atomic swap, or the brief two-rename gap where the
        # filesystem has no exchange) and an immediate retry succeeded.
        self.assertEqual(persistent, [])
        if paused.is_set():
            # The legacy move-into-quarantine window was hit; readers must
            # not have failed at all while it was held open.
            self.assertEqual(failures, [])
        self.assert_all_logical()


class ProtectedProviderTest(unittest.TestCase):
    """Later revisions already referencing a convertible provider's physical
    files must keep those files in place (review 🔴-1)."""

    F1, G1, H1 = b'file eff\n', b'body gee\n', b'body aitch\n'

    def _build(self, kind):
        tmp = tempfile.TemporaryDirectory(prefix='spec-backfill-prot-')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / '.agent_reports'
        self.ref = 'ref_' + 'b' * 32
        self.ra, self.rb, self.rc = ('rrev_' + 'a' * 32, 'rrev_' + 'b' * 32,
                                     'rrev_' + 'c' * 32)
        self.base = self.root / 'shared/spec' / self.ref
        logical_ab = {'f.txt': self.F1, 'g.txt': self.G1, 'topic/prd.md': P1, V1: P0}
        self._write_rev(self.ra, logical_ab, logical_ab, sequence=1)
        self._write_rev(self.rb, logical_ab, logical_ab, sequence=2)
        logical_rc = {**logical_ab, 'h.txt': self.H1}
        if kind == 'v2':
            self._write_rev(self.rc, {'h.txt': self.H1}, logical_rc, sequence=3,
                            schema_version=2, stored_in={
                                name: {'revision_id': self.rb, 'source_path': name}
                                for name in logical_ab})
        elif kind == 'v1legacy':
            self._write_rev(self.rc, {'h.txt': self.H1}, logical_rc, sequence=3,
                            stored_in={name: self.rb for name in logical_ab})
        elif kind == 'preimage':
            logical_rc = {**logical_ab, 'h.txt': self.H1, V2: P1}
            self._write_rev(self.rc, {**logical_ab, 'h.txt': self.H1}, logical_rc,
                            sequence=3, schema_version=2, stored_in={
                                V2: {'revision_id': self.rb, 'source_path': 'topic/prd.md'}})
        else:
            raise AssertionError(kind)
        (self.base / 'reference.json').write_text(json.dumps({
            'shared_reference_id': self.ref, 'latest_revision_id': self.rc,
            'revisions': [self.ra, self.rb, self.rc]}))
        self.logical_before = {r: storage.read_revision(self.root, self.ref, r)[0]
                               for r in (self.ra, self.rb, self.rc)}

    def _write_rev(self, rid, physical, logical, *, sequence, schema_version=1,
                   stored_in=None):
        directory = self.base / 'revisions' / rid
        directory.mkdir(parents=True)
        for name, raw in physical.items():
            target = directory / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
        rows = P._spec_inventory(logical)
        record = {'schema_version': schema_version, 'sequence': sequence,
                  'shared_reference_id': self.ref, 'shared_reference_revision_id': rid,
                  'kind': 'shared-spec', 'files': rows,
                  'content_digest': P._spec_inventory_digest(rows)}
        if stored_in is not None:
            record['stored_in'] = stored_in
        (directory / 'revision.json').write_text(
            json.dumps(record, indent=2, sort_keys=True) + '\n')

    def run_tool(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = bf.main(['--root', str(self.root), *args])
        return code, out.getvalue(), err.getvalue()

    def header(self, rid):
        return json.loads((self.base / 'revisions' / rid / 'revision.json').read_text())

    def assert_all_logical(self):
        for rid, expected in self.logical_before.items():
            self.assertEqual(storage.read_revision(self.root, self.ref, rid)[0], expected, rid)

    def _rb_row(self, payload):
        return next(row for row in payload['references'][0]['rows']
                    if row['revision_id'] == self.rb)

    def test_later_v2_referencing_provider_keeps_physical_files(self):
        self._build('v2')
        code, out, err = self.run_tool('--json')
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self._rb_row(json.loads(out))['saved_files'], 0)
        code, out, err = self.run_tool('--apply')
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.header(self.rb)['schema_version'], 1)
        self.assertEqual((self.base / 'revisions' / self.rb / 'f.txt').read_bytes(), self.F1)
        self.assert_all_logical()

    def test_later_v1_legacy_stored_in_keeps_physical_files(self):
        self._build('v1legacy')
        code, out, err = self.run_tool('--json')
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self._rb_row(json.loads(out))['saved_files'], 0)
        code, out, err = self.run_tool('--apply')
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.header(self.rb)['schema_version'], 1)
        self.assert_all_logical()

    def test_preimage_cross_path_reference_keeps_referenced_file(self):
        self._build('preimage')
        code, out, err = self.run_tool('--json')
        self.assertEqual(code, 0, out + err)
        # topic/prd.md stays physical in rb (rc's V2 points at it cross-path);
        # the other three duplicates still convert.
        self.assertEqual(self._rb_row(json.loads(out))['saved_files'], 3)
        code, out, err = self.run_tool('--apply')
        self.assertEqual(code, 0, out + err)
        record = self.header(self.rb)
        self.assertEqual(record['schema_version'], 2)
        self.assertNotIn('topic/prd.md', record['stored_in'])
        self.assertEqual(record['stored_in']['f.txt'],
                         {'revision_id': self.ra, 'source_path': 'f.txt'})
        self.assertEqual((self.base / 'revisions' / self.rb / 'topic/prd.md').read_bytes(), P1)
        self.assert_all_logical()


if __name__ == '__main__':
    unittest.main(verbosity=2)
