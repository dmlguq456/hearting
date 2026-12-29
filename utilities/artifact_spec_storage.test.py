"""Approved D reader contract; real current implementation, private trees."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
from pathlib import Path
import contextlib
import json
import importlib.util
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import artifact_producer as P
import artifact_spec_storage as storage


@contextlib.contextmanager
def opened_files(root):
    """The files under `root` opened for reading in the block, one entry per open."""
    root, opened, real = Path(root).resolve(), [], os.fdopen
    named = lambda: {(info.st_dev, info.st_ino): path.relative_to(root).as_posix()
                     for path in root.rglob('*') if path.is_file() for info in [path.lstat()]}
    before, inodes = named(), []
    def fdopen(fd, mode='r', *rest, **options):
        info = os.fstat(fd)
        if 'r' in mode: inodes.append((info.st_dev, info.st_ino))
        return real(fd, mode, *rest, **options)
    with mock.patch.object(os, 'fdopen', fdopen):
        yield opened
    names = {**named(), **before}
    opened.extend(names[inode] for inode in inodes if inode in names)


class LogicalRevisionReaderTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='spec-d-reader-')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / '.agent_reports'
        self.ref = 'ref_' + 'a' * 32
        self.old, self.new = 'rrev_' + '1' * 32, 'rrev_' + '2' * 32
        self.base = self.root / 'shared/spec' / self.ref
        self.previous = {'topic/prd.md': b'# Earlier exact PRD\n',
                         'topic/_internal/versions/v1/prd.md': b'# Older exact PRD\n'}
        self.revision(self.old, self.previous, self.previous, sequence=1)

    def revision(self, rid, physical, logical, **extra):
        directory = self.base / 'revisions' / rid
        directory.mkdir(parents=True)
        for name, raw in physical.items():
            target = directory / name; target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
        rows = P._spec_inventory(logical)
        record = {'schema_version': 1, 'shared_reference_id': self.ref,
            'shared_reference_revision_id': rid, 'kind': 'shared-spec',
            'files': rows, 'content_digest': P._spec_inventory_digest(rows), **extra}
        (directory / 'revision.json').write_text(json.dumps(record))
        (self.base / 'reference.json').write_text(json.dumps({'shared_reference_id': self.ref,
            'latest_revision_id': rid, 'revisions': [self.old, self.new]}))
        return directory

    def read(self):
        return P._verified_shared_spec(self.root, self.ref, self.new)[0]

    def assert_complete(self, expected):
        try:
            result = self.read()
        except P.ProducerError as error:
            self.fail('logical revision must remain readable: ' + str(error))
        self.assertEqual(result, expected)

    def test_v1_stored_in_reconstructs_the_full_inventory(self):
        logical = {**self.previous, 'topic/prd.md': b'# Current PRD\n'}
        self.revision(self.new, {'topic/prd.md': logical['topic/prd.md']}, logical, sequence=2,
            stored_in={'topic/_internal/versions/v1/prd.md': self.old})
        self.assert_complete(logical)

    def lent(self):
        """`new` keeps one changed file and borrows the other from `old`."""
        logical = {**self.previous, 'topic/prd.md': b'# Current PRD\n'}
        self.revision(self.new, {'topic/prd.md': logical['topic/prd.md']}, logical, schema_version=2, sequence=2,
            stored_in={'topic/_internal/versions/v1/prd.md':
                {'revision_id': self.old, 'source_path': 'topic/_internal/versions/v1/prd.md'}})
        return logical

    def test_one_publication_opens_only_the_asked_record_and_the_pointer_again(self):
        logical = self.lent()
        with storage.held_reads():
            self.assertEqual(self.read(), logical)
            with opened_files(self.root) as opened:
                self.assertEqual(self.read(), logical)
        self.assertEqual(sorted(opened), [f'shared/spec/{self.ref}/reference.json',
                                          f'shared/spec/{self.ref}/revisions/{self.new}/revision.json'])
        with opened_files(self.root) as opened:  # nothing is kept once the publication ends
            self.read()
        self.assertEqual(len(opened), 5, opened)

    def test_a_record_that_changes_between_two_reads_is_still_refused(self):
        self.lent()
        def rewrite(record):
            """Same length and mtime: only what the file says is different."""
            raw, info = record.read_bytes(), record.stat()
            digest = storage._digest(self.previous['topic/_internal/versions/v1/prd.md'])[7:].encode()
            record.write_bytes(raw.replace(digest, digest[::-1])); os.utime(record, ns=(info.st_atime_ns, info.st_mtime_ns))
            return lambda: record.write_bytes(raw)
        def link(record):
            """The folder is moved away and linked back, so the record itself is the same file."""
            folder, away = record.parent, self.root.parent / record.parent.name
            folder.rename(away); folder.symlink_to(away)
            return lambda: (folder.unlink(), away.rename(folder))
        for change in (rewrite, link):
            for revision in (self.old, self.new):
                with self.subTest(change=change.__name__, revision=revision), storage.held_reads():
                    self.read()
                    undo = change(self.base / 'revisions' / revision / 'revision.json')
                    with self.assertRaises(P.ProducerError):
                        self.read()
                    undo(); self.read()

    def test_versioned_source_path_reuses_exact_previous_prd_for_its_new_preimage_slot(self):
        history = 'topic/_internal/versions/v2/prd.md'
        logical = {'topic/prd.md': b'# Current PRD\n', history: self.previous['topic/prd.md']}
        self.revision(self.new, {'topic/prd.md': logical['topic/prd.md']}, logical,
            schema_version=2, sequence=2, stored_in={history: {'revision_id': self.old, 'source_path': 'topic/prd.md'}})
        self.assert_complete(logical)

    def test_ordinary_full_revisions_remain_compatible(self):
        self.revision(self.new, self.previous, self.previous, sequence=2)
        self.assert_complete(self.previous)

    def broken(self, raw):
        self.revision(self.new, self.previous, self.previous, sequence=2)
        source = self.base / 'revisions' / self.new / 'topic/prd.md'
        source.write_bytes(raw)
        return source

    def test_size_drift_names_the_file_both_sizes_and_the_copy_that_restores_it(self):
        recorded = self.previous['topic/prd.md']
        source = self.broken(recorded + b'edited in place\n')
        copy = self.base / 'current/topic/prd.md'
        copy.parent.mkdir(parents=True); copy.write_bytes(recorded)
        source.chmod(0o444)
        with self.assertRaises(P.ProducerError) as caught:
            self.read()
        line = str(caught.exception)
        self.assertNotIn('\n', line)
        for expected in ('physical source size/type mismatch', f'{source} is {len(recorded) + 16} B',
                         f'recorded {len(recorded)} B {storage._digest(recorded)}', f'the recorded bytes are in {copy}'):
            self.assertIn(expected, line)
        # The line's own command is the whole recovery.
        subprocess.run(line.split('then: ', 1)[1], shell=True, check=True)
        self.assert_complete(self.previous)

    def test_hash_drift_finds_the_copy_another_revision_holds(self):
        recorded = self.previous['topic/prd.md']
        self.broken(recorded.upper())
        with self.assertRaises(P.ProducerError) as caught:
            self.read()
        self.assertIn('physical source bytes mismatch', str(caught.exception))
        self.assertIn(f'is {len(recorded)} B {storage._digest(recorded.upper())}', str(caught.exception))
        self.assertIn(f"the recorded bytes are in {self.base / 'revisions' / self.old / 'topic/prd.md'}",
                      str(caught.exception))

    def test_drift_without_a_surviving_copy_says_so_and_offers_no_command(self):
        source = self.broken(b'short')
        (self.base / 'revisions' / self.old / 'topic/prd.md').write_bytes(b'also changed')
        with self.assertRaises(P.ProducerError) as caught:
            self.read()
        self.assertIn(f'{source} is 5 B', str(caught.exception))
        self.assertIn('no copy with the recorded bytes', str(caught.exception))
        self.assertNotIn('chmod', str(caught.exception))

    def test_missing_and_undeclared_files_are_named(self):
        self.revision(self.new, {**self.previous, 'extra': b'undeclared'}, self.previous, sequence=2)
        (self.base / 'revisions' / self.new / 'topic/prd.md').unlink()
        with self.assertRaises(P.ProducerError) as caught:
            self.read()
        self.assertIn("missing ['topic/prd.md'], undeclared ['extra']", str(caught.exception))

    def test_tampered_physical_source_never_returns_an_empty_success(self):
        logical = dict(self.previous)
        self.revision(self.new, {}, logical, sequence=2,
            stored_in={name: self.old for name in logical})
        (self.base / 'revisions' / self.old / 'topic/prd.md').write_bytes(b'changed')
        with self.assertRaises(P.ProducerError):self.read()

    def test_storage_reference_cannot_escape_to_another_reference(self):
        self.revision(self.new, {}, self.previous, sequence=2,
            stored_in={'topic/prd.md': '../another-reference/revisions/' + self.old})
        with self.assertRaises(P.ProducerError):self.read()

    def test_symlink_source_is_not_a_regular_storage_file(self):
        source = self.base / 'revisions' / self.old / 'topic/prd.md'
        outside = self.root.parent / 'outside-prd'; outside.write_bytes(source.read_bytes())
        source.unlink(); source.symlink_to(outside)
        self.revision(self.new, {}, self.previous, sequence=2,
            stored_in={name: self.old for name in self.previous})
        with self.assertRaises(P.ProducerError) as caught:self.read()
        # A copy-over command would write through the link, so none is offered.
        self.assertIn(str(source), str(caught.exception))
        self.assertNotIn('chmod', str(caught.exception))

    def test_extra_physical_bytes_not_in_the_inventory_are_rejected(self):
        self.revision(self.new, {**self.previous, 'extra': b'undeclared'}, self.previous, sequence=2)
        with self.assertRaises(P.ProducerError):self.read()

    def test_storage_rows_not_in_the_logical_inventory_are_rejected(self):
        self.revision(self.new, self.previous, self.previous, sequence=2,
            stored_in={'undeclared/prd.md': self.old})
        with self.assertRaises(P.ProducerError):self.read()

    def test_one_logical_file_cannot_have_two_storage_declarations(self):
        self.revision(self.new, self.previous, self.previous, sequence=2,
            stored_in={'topic/prd.md': self.old})
        with self.assertRaises(P.ProducerError):self.read()

    def test_storage_metadata_is_not_silently_ignored_when_its_shape_is_wrong(self):
        self.revision(self.new, self.previous, self.previous, sequence=2, stored_in=['not-a-mapping'])
        with self.assertRaises(P.ProducerError):self.read()

    def test_versioned_source_path_cannot_contain_parent_traversal(self):
        self.revision(self.new, self.previous, self.previous, schema_version=2, sequence=2,
            stored_in={'topic/prd.md': {'revision_id': self.old, 'source_path': '../outside-prd'}})
        with self.assertRaises(P.ProducerError):self.read()

    def test_a_later_revision_cannot_supply_an_earlier_logical_revision(self):
        future = 'rrev_' + '3' * 32
        self.revision(future, self.previous, self.previous, sequence=3)
        self.revision(self.new, {}, self.previous, sequence=2,
            stored_in={name: future for name in self.previous})
        (self.base / 'reference.json').write_text(json.dumps({'shared_reference_id': self.ref,
            'latest_revision_id': future, 'revisions': [self.old, self.new, future]}))
        with self.assertRaises(P.ProducerError):self.read()

    def test_file_lookup_keeps_the_logical_revision_and_actual_provider_distinct(self):
        history = 'topic/_internal/versions/v2/prd.md'
        logical = {'topic/prd.md': b'# Current\n', history: self.previous['topic/prd.md']}
        self.revision(self.new, {'topic/prd.md': logical['topic/prd.md']}, logical,
            schema_version=2, sequence=2, stored_in={history: {'revision_id': self.old, 'source_path': 'topic/prd.md'}})
        result = storage.read_file(self.root, self.ref, self.new, history)
        self.assertEqual(result.data, self.previous['topic/prd.md'])
        self.assertEqual((result.reference_id, result.revision_id, result.logical_path), (self.ref, self.new, history))
        self.assertEqual((result.source_revision_id, result.source_path), (self.old, 'topic/prd.md'))
        self.assertEqual(result.path, self.base / 'revisions' / self.old / 'topic/prd.md')

    def test_verification_before_the_existing_pointer_commit_needs_no_override_flag(self):
        logical = {**self.previous, 'topic/prd.md': b'# Next\n'}
        self.revision(self.new, {'topic/prd.md': logical['topic/prd.md']}, logical, sequence=2,
            stored_in={'topic/_internal/versions/v1/prd.md': self.old})
        (self.base / 'reference.json').write_text(json.dumps({'shared_reference_id': self.ref,
            'latest_revision_id': self.old, 'revisions': [self.old]}))
        self.assert_complete(logical)
        self.assertEqual(json.loads((self.base / 'reference.json').read_text())['latest_revision_id'], self.old)

    def test_reading_referenced_files_creates_no_view_or_new_state(self):
        logical = {**self.previous, 'topic/prd.md': b'# Next\n'}
        self.revision(self.new, {'topic/prd.md': logical['topic/prd.md']}, logical, sequence=2,
            stored_in={'topic/_internal/versions/v1/prd.md': self.old})
        def snapshot():
            return {p.relative_to(self.root).as_posix(): p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
        before = snapshot()
        self.assert_complete(logical)
        storage.read_file(self.root, self.ref, self.new, 'topic/_internal/versions/v1/prd.md')
        self.assertEqual(snapshot(), before)
        self.assertFalse((self.base / 'current').exists())

    def test_old_full_revisions_can_contain_empty_directories(self):
        directory = self.revision(self.new, self.previous, self.previous, sequence=2)
        (directory / 'empty/subdir').mkdir(parents=True)
        self.assert_complete(self.previous)

    def test_payload_directory_symlinks_cannot_be_used_as_physical_sources(self):
        source = self.base / 'revisions' / self.old / 'topic'
        outside = self.root.parent / 'outside-topic'
        source.rename(outside); source.symlink_to(outside, target_is_directory=True)
        self.revision(self.new, {}, self.previous, sequence=2,
            stored_in={name: self.old for name in self.previous})
        with self.assertRaises(P.ProducerError):self.read()

    def indirect(self):
        history = 'topic/_internal/versions/v20/prd.md'
        logical = {**self.previous, history: self.previous['topic/prd.md']}
        self.revision(self.new, {}, logical, schema_version=2, sequence=2,
            stored_in={name: {'revision_id': self.old,
                'source_path': 'topic/prd.md' if name == history else name} for name in logical})
        return logical

    def test_existing_resolve_surface_opens_exact_logical_file_and_retains_both_identities(self):
        import artifact_reader
        self.indirect()
        rel = f'shared/spec/{self.ref}/revisions/{self.new}/topic/_internal/versions/v20/prd.md'
        result = artifact_reader.resolve_path(self.root, rel)
        self.assertEqual(result.get('resolution'), 'stored')
        self.assertEqual(result['absolute'], str(self.base / 'revisions' / self.old / 'topic/prd.md'))
        self.assertEqual((result['revision_id'], result['source_revision_id']), (self.new, self.old))

    def test_governing_prd_candidates_keep_the_actual_immutable_read_path(self):
        import artifact_cutover
        self.indirect()
        self.assertEqual(artifact_cutover.prd_candidates(self.root),
            [str(self.base / 'revisions' / self.old / 'topic/prd.md')])

    def large_revision(self):
        logical = {'prd.md': b'# Root\n', 'topic/prd.md': self.previous['topic/prd.md'],
                   'zeta/prd.md': b'# Zeta\n', '_internal/prd.md': b'# Not governing\n',
                   'topic/sub/prd.md': b'# Too deep\n', 'topic/notes.md': b'notes\n',
                   'assets/blob.bin': b'x' * (4 * 1024 * 1024)}
        physical = {name: raw for name, raw in logical.items() if name != 'topic/prd.md'}
        return self.revision(self.new, physical, logical, sequence=2, stored_in={'topic/prd.md': self.old})

    def digested(self, call):
        """(result, bytes hashed): every payload byte a reader verifies passes the digest."""
        from unittest import mock
        with mock.patch.object(storage, '_digest', wraps=storage._digest) as digest:
            result = call()
        return result, sum(len(args[0]) for args, _ in digest.call_args_list)

    def test_prd_candidates_answer_as_a_full_read_did_without_reading_the_other_files(self):
        import artifact_cutover
        directory = self.large_revision()
        files, _ = storage.read_files(self.root, self.ref, self.new)
        # The list and order the full read used to filter out of the whole revision.
        expected = [str(files[name].path) for name in sorted(files, key=lambda name: (name.count('/'), name))
                    if name == 'prd.md' or (name.count('/') == 1 and name.endswith('/prd.md')
                                            and not name.startswith('_internal/'))]
        result, read = self.digested(lambda: artifact_cutover.prd_candidates(self.root))
        self.assertEqual(result, expected)
        self.assertEqual(result, [str(directory / 'prd.md'),
                                  str(self.base / 'revisions' / self.old / 'topic/prd.md'),
                                  str(directory / 'zeta/prd.md')])
        self.assertLess(read, 64 * 1024)
        # A damaged unrelated payload is left to the readers that return it; a returned PRD is still verified.
        (directory / 'assets/blob.bin').write_bytes(b'damaged')
        self.assertEqual(artifact_cutover.prd_candidates(self.root), expected)
        with self.assertRaises(storage.StorageError):
            storage.read_revision(self.root, self.ref, self.new)
        (directory / 'zeta/prd.md').write_bytes(b'# Zeta?\n')
        with self.assertRaises(storage.StorageError):
            artifact_cutover.prd_candidates(self.root)

    def test_a_compose_looks_at_the_shared_spec_once_and_reads_only_its_prds(self):
        from unittest import mock
        import capability_route_compose as compose
        directory = self.large_revision()
        with mock.patch.object(storage._Snapshot, 'roster', autospec=True,
                               side_effect=storage._Snapshot.roster) as looks:
            result, read = self.digested(lambda: compose.compose_spec_read(self.root.parent, self.root, 'auto'))
        self.assertIn(str(directory / 'zeta/prd.md'), result['source'])
        self.assertEqual(looks.call_count, 1)
        self.assertLess(read, 64 * 1024)

    def transaction(self):
        spec = importlib.util.spec_from_file_location('d_transaction', Path(__file__).with_name('spec-transaction.py'))
        module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
        return module

    @staticmethod
    def editable(files):
        return {name: data for name, data in files.items() if '_internal' not in name.split('/')}

    def test_component_seed_materializes_logical_files_without_history(self):
        expected = self.editable(self.indirect())
        spec = self.root.parent / 'authoring'; spec.mkdir()
        reference = json.loads((self.base / 'reference.json').read_text())
        self.transaction().seed_component_spec(spec, self.root, reference, None, ('topic',))
        actual = {name: (spec / name).read_bytes() for name in expected if (spec / name).is_file()}
        self.assertEqual(actual, expected)
        self.assertFalse((spec / 'topic/_internal').exists())

    def test_counter_sees_logical_history_slots_without_a_physical_directory(self):
        self.indirect()
        self.assertEqual(self.transaction().versions_max(self.base / 'revisions' / self.new / 'topic'), 20)

    def test_whole_tree_seed_reconstructs_all_editable_logical_files(self):
        expected = self.editable(self.indirect())
        target = self.root.parent / 'authoring'; target.mkdir()
        self.transaction().seed_cycle_spec(target, self.root)
        self.assertEqual({name: (target / name).read_bytes() for name in expected if (target / name).is_file()}, expected)

    def test_latest_file_uses_shared_storage_and_corruption_does_not_fall_back_to_legacy(self):
        import artifact_reader
        self.indirect()
        legacy = self.root / 'spec/topic/prd.md'; legacy.parent.mkdir(parents=True); legacy.write_bytes(b'stale')
        self.assertEqual(artifact_reader.spec_file(self.root, 'topic/prd.md').read_bytes(), self.previous['topic/prd.md'])
        (self.base / 'revisions' / self.old / 'topic/prd.md').write_bytes(b'broken')
        with self.assertRaises(storage.StorageError):artifact_reader.spec_file(self.root, 'topic/prd.md')
        rel = f'shared/spec/{self.ref}/revisions/{self.new}/topic/prd.md'
        self.assertEqual(artifact_reader.resolve_path(self.root, rel)['resolution'], 'unknown')

    def test_handoff_snapshot_observes_the_logical_file_and_direct_provider_metadata(self):
        self.indirect()
        spec = importlib.util.spec_from_file_location('d_handoff', Path(__file__).resolve().parents[1] / 'tools/artifact-w8-handoff.py')
        module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
        snapshot = module.LocatorSnapshot(self.root)
        name = f'shared/spec/{self.ref}/revisions/{self.new}/topic/_internal/versions/v20/prd.md'
        raw = self.previous['topic/prd.md']
        identity = snapshot.observe_target(name, P._digest(raw), len(raw))
        snapshot.population_targets.append((name, P._digest(raw), len(raw), identity))
        snapshot.verify_unchanged()
        (self.base / 'revisions' / self.new / 'revision.json').write_text('{}')
        with self.assertRaisesRegex(ValueError, 'snapshot-drift'):snapshot.verify_unchanged()

    def test_schema_types_are_checked_and_legacy_inventory_order_is_preserved(self):
        for schema in (True, 1.0):
            with self.subTest(schema=schema):
                directory = self.base / 'revisions' / self.new
                if directory.exists():
                    import shutil
                    shutil.rmtree(directory)
                self.revision(self.new, self.previous, self.previous, schema_version=schema, sequence=2)
                with self.assertRaises(P.ProducerError):self.read()
        metadata = self.base / 'revisions' / self.new / 'revision.json'
        record = json.loads(metadata.read_text()); record['schema_version'] = 1
        record['files'].reverse(); record['content_digest'] = P._spec_inventory_digest(record['files'])
        metadata.write_text(json.dumps(record))
        self.assert_complete(self.previous)

    def test_directory_cli_carries_all_logical_file_sources_without_materializing(self):
        import artifact_reader
        import contextlib
        import io
        expected = self.indirect()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = artifact_reader.main(['spec-dir', '--artifact-root', str(self.root)])
        result = json.loads(out.getvalue())
        self.assertEqual(code, 0); self.assertFalse(result['physical_complete'])
        self.assertEqual(result['revision_id'], self.new)
        self.assertEqual({row['logical_path']: Path(row['path']).read_bytes()
            for row in result['logical_files']}, expected)
        self.assertFalse((self.base / 'current').exists())
        self.assertEqual([path.name for path, _ in artifact_reader.iter_bucket_children(self.root, 'spec')], ['topic'])

    def test_legacy_map_targets_use_logical_storage_without_changing_the_map(self):
        from unittest import mock
        import artifact_cutover
        self.indirect()
        rel = f'shared/spec/{self.ref}/revisions/{self.new}/topic/prd.md'
        table = {'spec/topic/prd.md': rel}
        with mock.patch.object(artifact_cutover, '_load_maps', return_value=[('existing-map', table)]):
            result = artifact_cutover.resolve_legacy(self.root, 'spec/topic/prd.md')
        self.assertEqual(result['resolution'], 'mapped')
        self.assertEqual((result['revision_id'], result['source_revision_id']), (self.new, self.old))
        self.assertEqual(Path(result['absolute']).read_bytes(), self.previous['topic/prd.md'])
        self.assertEqual(table, {'spec/topic/prd.md': rel})

    def test_canonical_topic_rows_keep_unknown_axes_and_exact_logical_identity(self):
        import artifact_entrance
        self.indirect()
        identity = self.root / '.runtime/artifact-admission/v1/root-identity.json'
        identity.parent.mkdir(parents=True); identity.write_text('{}')
        source = storage.entrance_snapshot(self.root)
        self.assertEqual(source['coverage'], 'complete')
        self.assertEqual(len(source['rows']), 1)
        row = source['rows'][0]
        self.assertEqual((row['reference_id'], row['component'], row['revision_id'], row['source_revision_id']),
            (self.ref, 'topic', self.new, self.old))
        self.assertTrue(all(row[key] is None for key in ('artifact_root_id', 'campaign_id', 'cycle_id', 'artifact_id')))
        self.assertEqual(row['status'], 'recorded')
        self.assertEqual(artifact_entrance._source_row(self.root, row)['revision_id'], self.new)
        (self.base / 'revisions' / self.old / 'topic/prd.md').write_bytes(b'corrupt')
        damaged = storage.entrance_snapshot(self.root)
        self.assertEqual(damaged['coverage'], 'unknown'); self.assertTrue(damaged['errors'])

    def _stamp(self, revision, created_on):
        path = self.base / 'revisions' / revision / 'revision.json'
        record = json.loads(path.read_text())
        record['created_on'] = created_on
        path.write_text(json.dumps(record))

    def test_topic_date_is_the_day_of_the_revision_that_stores_its_prd(self):
        self.indirect()
        self._stamp(self.old, '2026-11-10T09:00:00Z')
        self._stamp(self.new, '2026-11-18T09:00:00Z')
        (row,) = storage.entrance_snapshot(self.root)['rows']
        self.assertEqual((row['source_revision_id'], row['revision_id']), (self.old, self.new))
        self.assertEqual(row['date'], '2026-11-10')
        self.assertEqual(storage.revision_created_on(self.root, self.ref, self.old), '2026-11-10T09:00:00Z')

    def test_a_row_carries_the_first_heading_and_the_date_without_reopening_the_file_or_header(self):
        from unittest import mock
        self.indirect()
        self._stamp(self.old, '2026-11-10T09:00:00Z')
        self._stamp(self.new, '2026-11-18T09:00:00Z')
        with mock.patch.object(storage, 'revision_created_on', side_effect=AssertionError('reopened')):
            (row,) = storage.entrance_snapshot(self.root)['rows']
        self.assertEqual((row['h1'], row['date']), ('Earlier exact PRD', '2026-11-10'))
        self.assertEqual(storage._first_h1(b'---\ntitle: x\n---\n\n# After front matter\n'), 'After front matter')
        self.assertEqual(storage._first_h1(b'no heading\n## sub\n'), '')
        seen, live = [], [True]
        def hook(event, args):
            if live[0] and event == 'open' and isinstance(args[0], str):
                seen.append(os.path.basename(args[0]))
        sys.addaudithook(hook)
        try:
            storage.entrance_snapshot(self.root)
        finally:
            live[0] = False
        self.assertEqual(seen.count('topic') + seen.count('prd.md'), 2)  # one no-follow walk to the one PRD
        self.assertEqual(seen.count('revision.json'), 3)  # inventory, the latest header, the source header: once each

    def test_topic_date_falls_back_to_the_latest_revision_when_the_storing_header_has_no_date(self):
        self.indirect()
        self._stamp(self.new, '2026-11-18T09:00:00Z')
        (row,) = storage.entrance_snapshot(self.root)['rows']
        self.assertEqual(row['date'], '2026-11-18')
        self.assertIsNone(storage.revision_created_on(self.root, self.ref, self.old))

    def test_an_unreadable_header_gives_no_date_and_never_raises(self):
        self.indirect()
        (self.base / 'revisions' / self.old / 'revision.json').write_text('{')
        self.assertIsNone(storage.revision_created_on(self.root, self.ref, self.old))
        self.assertIsNone(storage.revision_created_on(self.root, self.ref, 'rrev_' + '9' * 32))
        self.assertIsNone(storage.revision_created_on(self.root, 'ref_' + 'b' * 32, self.old))
        # The payload lives in the unreadable revision: no row, never a wrong date.
        self.assertEqual(storage.entrance_snapshot(self.root)['rows'], [])

    def test_fleet_and_memory_read_the_same_stored_pipeline_state(self):
        import subprocess
        state = b'phases:\n  dev: in_progress\n'
        for name in ('pipeline_state.yaml', 'topic/pipeline_state.yaml'):
            self.previous[name] = state
            path = self.base / 'revisions' / self.old / name
            path.parent.mkdir(parents=True, exist_ok=True); path.write_bytes(state)
        metadata = self.base / 'revisions' / self.old / 'revision.json'
        record = json.loads(metadata.read_text())
        record['files'] = P._spec_inventory(self.previous)
        record['content_digest'] = P._spec_inventory_digest(record['files'])
        metadata.write_text(json.dumps(record))
        self.indirect()
        source = Path(__file__).resolve().parents[1]
        sys.path.insert(0, str(source / 'tools'))
        from fleet import projection
        self.assertEqual(projection._spec_stage_parts(str(self.root.parent), 'topic'), ('topic', 'dev'))
        result = subprocess.run([sys.executable, str(source / 'tools/memory/mem.py'), 'curate-artifacts'],
            cwd=self.root.parent, capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('SPEC phases:', result.stdout)
        self.assertIn('dev: in_progress', result.stdout)
        # Consumers use the already observed bytes, never reopen the address
        # after it has been returned by the common reader.
        from unittest import mock
        read = projection._artifact_reader().read_spec_file
        outside = self.root.parent / 'outside-state'; outside.write_bytes(b'phases:\n  outside: in_progress\n')
        def swap_after_read(*args, **kwargs):
            observed = read(*args, **kwargs)
            observed.path.unlink(); observed.path.symlink_to(outside)
            return observed
        with mock.patch.object(projection._artifact_reader(), 'read_spec_file', side_effect=swap_after_read):
            self.assertEqual(projection._spec_stage_parts(str(self.root.parent), 'topic'), ('topic', 'dev'))

    def test_plain_legacy_spec_does_not_follow_a_directory_link(self):
        import artifact_reader
        root = self.root.parent / 'plain-root'; root.mkdir()
        outside = self.root.parent / 'outside-spec'; outside.mkdir()
        (outside / 'pipeline_state.yaml').write_bytes(b'outside')
        (root / 'spec').symlink_to(outside, target_is_directory=True)
        self.assertIsNone(artifact_reader.read_spec_file(root, 'pipeline_state.yaml'))

    def test_seed_does_not_reread_obsolete_prd_bytes_when_latest_has_exact_history(self):
        self.revision(self.new, self.previous, self.previous, sequence=2)
        expected = self.editable(self.previous)
        (self.base / 'revisions' / self.old / 'topic/prd.md').write_bytes(b'obsolete bytes changed')
        target = self.root.parent / 'authoring'; target.mkdir()
        reference = json.loads((self.base / 'reference.json').read_text())
        try:
            self.transaction().seed_component_spec(target, self.root, reference, None, ('topic',))
        except P.ProducerError as error:
            self.fail('a seed reads its base revision, not obsolete current PRDs: ' + str(error))
        self.assertEqual({name: (target / name).read_bytes() for name in expected}, expected)

    def test_counter_counts_recorded_slots_without_reading_irrelevant_payload_bytes(self):
        (self.base / 'revisions' / self.old / 'topic/prd.md').write_bytes(b'obsolete bytes changed')
        try:
            result = self.transaction().versions_max(self.base / 'revisions' / self.old / 'topic')
        except Exception as error:
            self.fail('history numbering enumerates slots; it does not read unrelated PRD bytes: ' + str(error))
        self.assertEqual(result, 1)

    def test_open_topic_search_keeps_unknown_cycle_and_uses_the_logical_viewer_address(self):
        import contextlib
        import io
        from unittest import mock
        import artifact_entrance as entrance
        self.indirect()
        row = entrance._source_row(self.root, storage.entrance_snapshot(self.root)['rows'][0])
        with mock.patch.object(entrance, '_refresh_and_snapshot',
                               return_value=({}, {'recent': [], 'topics': [row], 'campaigns': [], 'all_campaigns': []})), \
                mock.patch.object(entrance, '_open_externally') as external, \
                mock.patch.object(entrance, '_show_viewer', return_value=None) as viewer, \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(entrance._command_open(self.root, ['topic']), 0)
        self.assertEqual(viewer.call_args.args[1], self.root / row['logical_locator'])
        external.assert_called_once()


if __name__ == '__main__':unittest.main()
