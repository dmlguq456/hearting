"""Normal derived projection, interruption/replay and read-only fallback."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import importlib.util
import json
from pathlib import Path
import shutil
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import artifact_reader as reader
import artifact_spec_current as current
import artifact_spec_storage as storage

spec = importlib.util.spec_from_file_location('current_fixture', Path(__file__).with_name('artifact_spec_storage.test.py'))
fixture_module = importlib.util.module_from_spec(spec); spec.loader.exec_module(fixture_module)


class CurrentViewTest(unittest.TestCase):
    def setUp(self):
        self.f = fixture_module.LogicalRevisionReaderTest()
        self.f.setUp(); self.addCleanup(self.f.doCleanups)
        self.view = self.f.base / 'current'
        self.pointer(self.f.old)

    def pointer(self, revision):
        (self.f.base / 'reference.json').write_text(json.dumps({'shared_reference_id': self.f.ref,
            'latest_revision_id': revision, 'revisions': [self.f.old, self.f.new]}))

    def refresh(self, revision=None):
        return current.refresh(self.f.root, self.f.ref, revision or self.f.new)

    def next_revision(self):
        logical = {**self.f.previous, 'topic/prd.md': b'# Changed\n'}
        self.f.revision(self.f.new, {'topic/prd.md': logical['topic/prd.md']}, logical,
            schema_version=2, sequence=2, stored_in={'topic/_internal/versions/v1/prd.md':
                {'revision_id': self.f.old, 'source_path': 'topic/_internal/versions/v1/prd.md'}})
        return logical

    def test_unchanged_files_keep_their_inode_and_old_replay_cannot_rewind(self):
        self.assertEqual(self.refresh(self.f.old)['file_count'], 2)
        history = self.view / 'topic/_internal/versions/v1/prd.md'; before = history.stat().st_ino
        self.next_revision()
        report = self.refresh()
        self.assertEqual((report['state'], report['file_count'], report['deleted_files']), ('updated', 1, 0))
        self.assertEqual(history.stat().st_ino, before)
        marker = (self.view / 'revision.json').read_bytes()
        self.assertEqual(self.refresh(self.f.old)['reason'], 'newer-latest')
        self.assertEqual((self.view / 'revision.json').read_bytes(), marker)

    def spaced(self, revision):
        """`refresh` with each write in its own clock tick, as on a real disk."""
        real_put = current._put
        def put(*args):
            time.sleep(.02); return real_put(*args)
        with mock.patch.object(current, '_put', put):
            report = self.refresh(revision)
        time.sleep(.02)
        return report

    def settled(self):
        """Three publications: `last` changes one file, long after the others were put in the view.

        Its new bytes are as long as the old ones, so only the recorded digests tell them apart."""
        self.f.previous.update({f'topic/_internal/versions/v{n}/prd.md': b'# Kept %d\n' % n for n in range(2, 9)},
                               **{'other/prd.md': b'# Other\n'})
        shutil.rmtree(self.f.base / 'revisions' / self.f.old)
        self.f.revision(self.f.old, self.f.previous, self.f.previous, sequence=1); self.pointer(self.f.old)
        self.assertEqual(self.spaced(self.f.old)['file_count'], 10)
        self.last = 'rrev_' + '3' * 32
        for revision, changed in ((self.f.new, {'other/prd.md': b'# Other, edited\n'}),
                                  (self.last, {'topic/prd.md': b'# Changed exact PRD\n'})):
            if revision == self.last: self.assertEqual(self.spaced(self.f.new)['file_count'], 1)
            self.f.revision(revision, self.logical(changed), self.logical(changed)); self.latest(revision)
        self.assertEqual(len(self.logical({})['topic/prd.md']), len(self.f.previous['topic/prd.md']))
        return self.logical({})

    def logical(self, changed):
        self.wanted = {**getattr(self, 'wanted', self.f.previous), **changed}
        return self.wanted

    def latest(self, revision):
        (self.f.base / 'reference.json').write_text(json.dumps({'shared_reference_id': self.f.ref,
            'latest_revision_id': revision, 'revisions': [self.f.old, self.f.new, self.last]}))

    def in_view(self):
        return {path.relative_to(self.view).as_posix(): path.read_bytes() for path in self.view.rglob('*')
                if path.is_file() and path.name != 'revision.json'}

    def test_refresh_opens_only_the_files_that_differ_or_changed_since_the_marker(self):
        expected = self.settled()
        with fixture_module.opened_files(self.f.base) as opened:
            report = self.refresh(self.last)
        self.assertEqual((report['state'], report['file_count']), ('updated', 1))
        self.assertEqual(self.in_view(), expected)
        self.assertEqual({name for name in opened if not name.endswith('.json')},
                         {'current/topic/prd.md', f'revisions/{self.last}/topic/prd.md'})

    def test_a_hand_edited_view_file_is_read_again_and_restored(self):
        name = 'topic/_internal/versions/v3/prd.md'
        def rewrite(path, raw=b'# Hand 3\n'):
            path.write_bytes(raw)
        def dated_back(path):
            before = path.stat()
            path.write_bytes(b'# Hand 3\n'); os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
            self.assertEqual((path.stat().st_size, path.stat().st_mtime_ns), (before.st_size, before.st_mtime_ns))
        def in_the_marker_tick(path):
            rewrite(path); at = path.stat().st_ctime_ns
            os.utime(self.view / 'revision.json', ns=(at, at))
        def folder_swapped(path):
            """An older folder with other bytes of the same size: neither the file nor its own folder is new."""
            older = self.f.root.parent / 'older'
            (older / 'v3').mkdir(parents=True); (older / 'v3/prd.md').write_bytes(b'# Hand 3\n')
            time.sleep(.02); os.utime(self.view / 'revision.json'); time.sleep(.02)
            shutil.rmtree(path.parent); (older / 'v3').rename(path.parent)
        for change in (rewrite, lambda path: rewrite(path, b'longer than recorded\n'), dated_back, in_the_marker_tick,
                       folder_swapped, Path.unlink, lambda path: shutil.rmtree(path.parent)):
            with self.subTest(change=getattr(change, '__name__', '')):
                expected = self.settled(); change(self.view / name)
                self.assertEqual(self.refresh(self.last)['state'], 'updated')
                self.assertEqual(self.in_view(), expected)
            self.doCleanups(); del self.wanted; self.setUp()

    def test_a_view_file_or_folder_turned_into_a_link_is_refused_and_left_alone(self):
        for name in ('topic/_internal/versions/v3/prd.md', 'topic/_internal/versions/v3'):
            with self.subTest(name=name):
                self.settled(); path, away = self.view / name, self.f.root.parent / 'away'
                path.rename(away); path.symlink_to(away)
                marker = (self.view / 'revision.json').read_bytes()
                self.assertEqual(self.refresh(self.last)['state'], 'unknown')
                self.assertTrue(path.is_symlink())
                self.assertEqual((self.view / 'revision.json').read_bytes(), marker)
            self.doCleanups(); del self.wanted; self.setUp()

    def test_a_change_made_while_the_view_is_being_brought_up_is_put_right_next_time(self):
        """The refresh ends, or dies at its last look, with the change in place; the next one reads it."""
        real_put, real_entries = current._put, current._entries
        kept, put_now = 'topic/_internal/versions/v3/prd.md', 'topic/prd.md'
        def edit(path):
            path.write_bytes(bytes(path.stat().st_size))
        def swap(path):
            """An older folder with other bytes of the same size is moved in: no file in it is new."""
            shutil.rmtree(path.parent); (self.f.root.parent / 'older').rename(path.parent)
        for name, change, moment, dies in (
                (kept, edit, 'before the marker', False), (put_now, edit, 'before the marker', False),
                (kept, edit, 'after the last look', False), (put_now, edit, 'after the last look', False),
                (put_now, edit, 'right after its put', False), (put_now, edit, 'right after its put', True),
                (kept, edit, 'before the marker', True), (put_now, edit, 'before the marker', True),
                (kept, swap, 'before the marker', False), (kept, swap, 'before the marker', True),
                (kept, swap, 'after the last look', False)):
            with self.subTest(name=name, change=change.__name__, moment=moment, dies=dies):
                older = self.f.root.parent / 'older'; older.mkdir(); (older / 'prd.md').write_bytes(b'# Hand 3\n')
                self.settled(); looks = []
                def now(at):
                    if at == moment:
                        time.sleep(.02); change(self.view / name); time.sleep(.02)
                def put(fd, parts, *rest):
                    if parts == ['revision.json']: now('before the marker')
                    written = real_put(fd, parts, *rest)
                    if '/'.join(parts) == name: now('right after its put')
                    return written
                def entries(fd, prefix='', moved=0):
                    if not prefix:
                        looks.append(name)
                        if dies and len(looks) == 2: raise KeyboardInterrupt
                    found = real_entries(fd, prefix, moved)
                    if not prefix and len(looks) == 2: now('after the last look')
                    return found
                with mock.patch.object(current, '_put', put), mock.patch.object(current, '_entries', entries), \
                        self.assertRaises(KeyboardInterrupt) if dies else contextlib.nullcontext():
                    self.assertEqual(self.refresh(self.last)['state'], 'updated')
                self.assertEqual(json.loads((self.view / 'revision.json').read_bytes())['revision_id'], self.last)
                self.assertNotEqual(self.in_view(), self.logical({}))
                self.assertEqual(self.refresh(self.last)['file_count'], 1)
                self.assertEqual(self.in_view(), self.logical({}))
                with fixture_module.opened_files(self.f.base) as opened:  # and it does not go on reading them
                    self.assertEqual(self.refresh(self.last)['file_count'], 0)
                self.assertNotIn('current/other/prd.md', opened)
            self.doCleanups(); del self.wanted; self.setUp()

    def test_a_half_done_refresh_is_finished_even_when_the_next_revision_goes_back(self):
        """The marker names the revision before, while one file already holds the bytes of the one after."""
        real_put = current._put
        def stop(fd, parts, raw, *dated):
            if parts == ['revision.json']: raise OSError('synthetic interruption')
            return real_put(fd, parts, raw, *dated)
        for goes_back in (False, True):
            with self.subTest(goes_back=goes_back):
                self.settled()
                with mock.patch.object(current, '_put', stop):
                    self.assertEqual(self.refresh(self.last)['state'], 'unknown')
                self.assertEqual((self.view / 'topic/prd.md').read_bytes(), b'# Changed exact PRD\n')
                if goes_back:  # to the bytes the marker's own revision had
                    back = self.logical({'topic/prd.md': self.f.previous['topic/prd.md']})
                    shutil.rmtree(self.f.base / 'revisions' / self.last)
                    self.f.revision(self.last, back, back); self.latest(self.last)
                self.assertEqual(self.refresh(self.last)['file_count'], int(goes_back))
                self.assertEqual(self.in_view(), self.logical({}))
            self.doCleanups(); del self.wanted; self.setUp()

    def test_interrupted_projection_uses_immutable_bytes_and_next_writer_resumes(self):
        self.refresh(self.f.old); expected = self.next_revision()
        real_put = current._put
        def interrupt_marker(fd, parts, raw, *dated):
            if parts == ['revision.json']: raise OSError('synthetic interrupted marker')
            return real_put(fd, parts, raw, *dated)
        with mock.patch.object(current, '_put', side_effect=interrupt_marker):
            self.assertEqual(self.refresh()['state'], 'unknown')
        self.assertIsNone(current.read_file(self.f.root, self.f.ref, self.f.new, 'topic/prd.md'))
        before = {p: p.read_bytes() for p in self.view.rglob('*') if p.is_file()}
        resolved = reader.resolve_path(self.f.root, f'shared/spec/{self.f.ref}/current/topic/prd.md')
        self.assertEqual(Path(resolved['absolute']).read_bytes(), expected['topic/prd.md'])
        self.assertFalse(resolved['view'])
        self.assertEqual(before, {p: p.read_bytes() for p in self.view.rglob('*') if p.is_file()})
        self.assertEqual(self.refresh()['state'], 'updated')
        self.assertEqual(current.read_file(self.f.root, self.f.ref, self.f.new, 'topic/prd.md').data, expected['topic/prd.md'])

    def test_first_projection_interruption_reuses_exact_partial_files(self):
        real_put = current._put
        def interrupt_marker(fd, parts, raw, *dated):
            if parts == ['revision.json']: raise OSError('synthetic first interruption')
            return real_put(fd, parts, raw, *dated)
        with mock.patch.object(current, '_put', side_effect=interrupt_marker):
            self.assertEqual(self.refresh(self.f.old)['state'], 'unknown')
        self.assertFalse((self.view / 'revision.json').exists())
        self.assertEqual(self.refresh(self.f.old)['state'], 'updated')

    def test_unknown_and_symlink_entries_are_preserved_and_never_followed(self):
        self.refresh(self.f.old); self.next_revision()
        foreign = self.view / 'foreign'; foreign.write_bytes(b'keep this')
        self.assertEqual(self.refresh()['state'], 'unknown')
        self.assertEqual(foreign.read_bytes(), b'keep this'); foreign.unlink()
        target = self.view / 'topic/prd.md'; target.unlink()
        outside = self.f.root.parent / 'outside'; outside.write_bytes(b'outside')
        target.symlink_to(outside)
        self.assertEqual(self.refresh()['state'], 'unknown')
        self.assertIsNone(current.read_file(self.f.root, self.f.ref, self.f.new, 'topic/prd.md'))
        self.assertEqual(outside.read_bytes(), b'outside')

    def test_deleted_files_leave_the_view_and_immutable_history_stays_exact(self):
        self.refresh(self.f.old)
        logical = {'topic/prd.md': b'# Changed\n'}
        self.f.revision(self.f.new, logical, logical, sequence=2)
        self.assertEqual(self.refresh()['deleted_files'], 1)
        self.assertFalse((self.view / 'topic/_internal/versions/v1/prd.md').exists())
        self.assertEqual(storage.read_revision(self.f.root, self.f.ref, self.f.old)[0], self.f.previous)

    def test_missing_and_drifting_view_reads_do_not_repair(self):
        self.next_revision()
        logical = f'shared/spec/{self.f.ref}/current/topic/prd.md'
        result = reader.resolve_path(self.f.root, logical)
        self.assertFalse(result['view']); self.assertFalse(self.view.exists())
        self.refresh(); (self.view / 'topic/prd.md').write_bytes(b'drift')
        result = reader.resolve_path(self.f.root, logical)
        self.assertFalse(result['view']); self.assertEqual((self.view / 'topic/prd.md').read_bytes(), b'drift')

    def test_orphan_atomic_temporaries_are_ignored_without_deletion(self):
        self.refresh(self.f.old); self.next_revision()
        temporary = self.view / ('.current-' + 'a' * 24); temporary.write_bytes(b'partial atomic bytes')
        self.assertEqual(self.refresh()['state'], 'updated')
        self.assertEqual(temporary.read_bytes(), b'partial atomic bytes')

    def test_viewer_opens_logical_files_directories_and_current_drift_without_writes(self):
        import artifact_viewer as viewer
        import http.client
        import threading
        self.refresh(self.f.old); expected = self.next_revision(); self.refresh()
        (self.view / 'topic/prd.md').write_bytes(b'drift')
        server = viewer.ViewerServer(self.f.root, port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        def stop():
            server.shutdown(); thread.join(5); server.server_close()
        self.addCleanup(stop)
        port = server.server_address[1]
        def get(path, method='GET', headers=None):
            connection = http.client.HTTPConnection('127.0.0.1', port, timeout=3)
            try:
                connection.request(method, path, headers=headers or {})
                response = connection.getresponse()
                return response.status, response.read()
            finally: connection.close()
        before = {p: p.read_bytes() for p in self.f.root.rglob('*') if p.is_file()}
        prefix = f'/shared/spec/{self.f.ref}'
        for base in (f'{prefix}/revisions/{self.f.new}', f'{prefix}/current'):
            self.assertEqual(get(base + '/topic/prd.md?raw=1'), (200, expected['topic/prd.md']))
            self.assertEqual(get(base + '/topic/prd.md?raw=1', headers={'Range': 'bytes=0-2'}),
                (206, expected['topic/prd.md'][:3]))
            self.assertEqual(get(base + '/topic/prd.md?raw=1', method='HEAD'), (200, b''))
            status, body = get(base + '/topic/')
            self.assertEqual(status, 200); self.assertIn(b'prd.md', body); self.assertNotIn(b'_internal', body)
            self.assertEqual(get(base + '/topic/_internal/versions/v1/prd.md')[0], 404)
            logical = self.f.root / base.lstrip('/') / 'topic/prd.md'
            self.assertIsNotNone(viewer.viewer_url(self.f.root, logical, port=port))
        self.assertEqual(before, {p: p.read_bytes() for p in self.f.root.rglob('*') if p.is_file()})


if __name__ == '__main__': unittest.main()
