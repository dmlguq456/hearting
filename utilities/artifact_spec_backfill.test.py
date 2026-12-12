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


if __name__ == '__main__':
    unittest.main(verbosity=2)
