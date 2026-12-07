#!/usr/bin/env python3
"""`peer-steward unwatch`: a steward lets go of one target and keeps its role.

Synthetic homes, registry rows and watch arms only (the `peer_steward_cap` fixture);
no Herdr, no observer process, no model session.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import fcntl
import importlib.util
import io
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock

spec = importlib.util.spec_from_file_location('cap_unwatch_fixture', Path(__file__).with_name('peer_steward_cap.test.py'))
f = importlib.util.module_from_spec(spec)
spec.loader.exec_module(f)

WATCH_IDS = {'child-a': 'a' * 16, 'child-b': 'b' * 16, 'child-c': 'c' * 16, 'again-a': 'd' * 16}
PID_BASE = 4_100_000_000  # above any pid_max: no live process is ever read for these rows


class UnwatchTest(f.GrantFixture):
    def setUp(self):
        super().setUp()
        self.ps = f.peer_steward
        self.session('owner', self.primary)
        self.root = self.ps._watch_root()
        self.root.mkdir(parents=True, exist_ok=True)
        for sid in ('child-a', 'child-b'):
            self.arm(sid)
            result = f.peer_message.grant_steward(
                'claude', 'owner', {'harness': 'codex', 'session_id': sid, 'name': sid, 'pane': '%' + sid[-1]},
                'watch', f.TS, source='watch', steward_seat=None)
            self.assertTrue(result['written'], result)
        self.marker_path = f.peer_message.steward_marker_path('claude', 'owner')

    def arm(self, sid, key=None):
        watch_id = WATCH_IDS[key or sid]
        self.ps._watch_paths(watch_id, self.root).arm.write_text(json.dumps({
            'schema_version': 1, 'watch_id': watch_id, 'target': 'codex:' + sid, 'server': 'default',
            'armed_ts': f.TS, 'refs': [], 'until': ['idle'],
            'steward': {'harness': 'claude', 'session_id': 'owner'},
            'agent': {'harness': 'codex', 'session_id': sid, 'name': sid, 'pane': '%' + sid[-1]}}))

    def paths(self, sid):
        return self.ps._watch_paths(WATCH_IDS[sid], self.root)

    def marker(self):
        return json.loads(self.marker_path.read_text())

    def targets(self):
        return set(self.marker()['targets'])

    def as_owner(self):
        return mock.patch.object(self.ps, '_current_session_identity', return_value=('owner', 'claude'))

    def unwatch(self, target):
        out = io.StringIO()
        with self.as_owner(), contextlib.redirect_stdout(out):
            rc = self.ps.cmd_unwatch(SimpleNamespace(target=target))
        return rc, out.getvalue().strip()

    def settle_calls(self):
        return [call for call in self.check.calls if call[0] == 'settle_session']

    def hold_observer_lock(self, sid):
        """A live observer holds the watch lock, so only the end request lands."""
        fd = os.open(self.paths(sid).lock, os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)

    def mark(self, sid, *, source='watch', name=None, pane=None, server='default'):
        to = {'harness': 'codex', 'session_id': sid, 'name': name or sid, 'pane': pane, 'server': server}
        result = f.peer_message.grant_steward('claude', 'owner', to, source, f.TS, source=source,
                                              steward_seat=None)
        self.assertTrue(result['written'], result)

    def windows(self, table, threads=None):
        """A fake process table read through the real window rule: each (window, server)
        holds the native Codex rows listed (a SID, ``""`` while unseen, or a list of them).
        ``threads`` is the Codex service's daemon read, the root threads each TUI process
        holds; the real collector rules read it. No Herdr call."""
        config, rows, threads = os.environ['XDG_CONFIG_HOME'], [], threads or {}
        for (window, server), sids in table.items():
            for sid in (sids if isinstance(sids, list) else [sids]):
                rows.append({'harness': 'codex', 'sid': sid, 'pid': PID_BASE + len(rows), 'binding': None,
                             'env': {'HERDR_PANE_ID': window, 'HERDR_SESSION': server,
                                     'XDG_CONFIG_HOME': config}})
        self.table = mock.MagicMock(return_value=rows)
        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch('peer_address.native_sessions', self.table))
        # Each TUI listens on its own port; every thread it holds names that port.
        origins = {thread: (9000 + pid - PID_BASE, 'cli') for pid, held in threads.items() for thread in held}
        from fleet.collectors import procscan
        start = procscan.read_proc_start
        for name, fake in (('codex._daemon_thread_origins', lambda *a, **k: dict(origins)),
                           ('codex._tcp_listener_snapshot',
                            lambda port, scan=None: (frozenset({port}), frozenset({PID_BASE + port - 9000}))),
                           ('codex._live_tui_start', lambda pid: '1' if pid in threads else None),
                           ('codex._daemon_endpoint_current', lambda origins: True),
                           ('procscan.read_proc_start', lambda pid: '1' if pid in threads else start(pid))):
            stack.enter_context(mock.patch('fleet.collectors.' + name, side_effect=fake))
        fake = self.base / 'fakebin' / 'herdr'  # an isolated Herdr that only records a call
        if not fake.exists():
            fake.parent.mkdir(exist_ok=True)
            fake.write_text(f'#!/bin/sh\necho "$*" >> {self.base}/herdr.calls\nexit 1\n')
            fake.chmod(0o755)
            self.addCleanup(lambda: self.assertFalse((self.base / 'herdr.calls').exists()))
        stack.enter_context(mock.patch.dict(os.environ, {'PATH': f"{fake.parent}{os.pathsep}{os.environ.get('PATH', '')}"}))
        return stack

    def recover(self, watch_id):
        """`rearm` with a live observer, then `steward on`: both re-mark open watches."""
        with self.as_owner(), mock.patch.object(self.ps, '_ensure_steward_runner'), \
                mock.patch.object(self.ps, '_watcher_present', return_value=True), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(self.ps.cmd_rearm(SimpleNamespace(watch_id=watch_id)), 0)
            self.assertEqual(self.ps.cmd_steward(SimpleNamespace(state='on')), 0)
        return out.getvalue()

    def test_releasing_one_of_two_targets_ends_only_its_watch_and_marker_entry(self):
        args = self.ps.build_parser().parse_args(['unwatch', 'codex:child-a'])
        self.assertIs(args.func, self.ps.cmd_unwatch)
        before = self.marker()
        rc, line = self.unwatch('codex:child-a')
        self.assertEqual(rc, 0)
        self.assertEqual(line, 'steward-target=released harness=codex session_id=child-a watches=1 marker=removed')
        receipt = json.loads(self.paths('child-a').receipt.read_text())
        self.assertEqual((receipt['state'], receipt['reason']), ('released', 'target-released'))
        self.assertFalse(self.paths('child-b').receipt.exists())
        after = self.marker()
        self.assertEqual(set(after['targets']), {'child-b'})
        self.assertEqual(after['targets']['child-b'], before['targets']['child-b'])
        self.assertEqual((after['generation'], after['since']), (before['generation'], before['since']))
        self.assertTrue(f.peer_message.is_steward_marker(after))
        self.assertEqual(self.settle_calls(), [])

    def test_rearm_and_steward_on_do_not_restore_a_released_target(self):
        # child-a: no observer, so the release writes its receipt at once.
        self.assertEqual(self.ps.release_steward_target('claude', 'owner', 'codex', 'child-a')['status'],
                         'released')
        # child-b: a live observer holds the watch lock, so only the terminal request lands.
        self.hold_observer_lock('child-b')
        with mock.patch.object(self.ps, '_wake_watch_observer', return_value=True) as wake:
            result = self.ps.release_steward_target('claude', 'owner', 'codex', 'child-b')
        wake.assert_called_once()
        self.assertEqual((result['watches'], result['marker']), (1, 'removed'))
        self.assertFalse(self.paths('child-b').receipt.exists())
        observation = json.loads(self.paths('child-b').observation.read_text())
        self.assertEqual((observation['state'], observation['reason']), ('terminal_pending', 'target-released'))
        with self.as_owner(), mock.patch.object(self.ps, '_ensure_steward_runner'), \
                mock.patch.object(self.ps, '_watcher_present', return_value=True), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            for sid in ('child-a', 'child-b'):
                self.assertEqual(self.ps.cmd_rearm(SimpleNamespace(watch_id=WATCH_IDS[sid])), 0)
            self.assertEqual(self.ps.cmd_steward(SimpleNamespace(state='on')), 0)
        self.assertIn(f"watch_id={WATCH_IDS['child-a']} state=already-done", out.getvalue())
        self.assertIn(f"watch_id={WATCH_IDS['child-b']} state=pending reason=target-released", out.getvalue())
        self.assertIn('steward=on', out.getvalue())
        self.assertEqual(self.targets(), {'-'})

    def test_stale_observer_write_cannot_drop_the_release(self):
        paths, arm = self.paths('child-b'), json.loads(self.paths('child-b').arm.read_text())
        self.hold_observer_lock('child-b')
        with mock.patch.object(self.ps, '_wake_watch_observer', return_value=True):
            self.ps.release_steward_target('claude', 'owner', 'codex', 'child-b')
        # The observer computed its state before the request and writes it only now,
        # through each observation writer it and the shared runner use.
        self.ps._write_watch_observation(paths, {
            'schema_version': 1, 'watch_id': WATCH_IDS['child-b'], 'state': 'pending',
            'reason': 'idle', 'server': 'default', 'agent': arm['agent']})
        self.ps._preserve_watch_native_result_unknown(paths, arm, None, 'target-identity-unverified')
        self.ps._record_watch_native_result(paths, arm, {
            'agent_state': 'idle', 'agent': dict(arm['agent']), 'reason': 'native-turn-idle'})
        observation = json.loads(paths.observation.read_text())
        self.assertEqual((observation['state'], observation['reason']), ('terminal_pending', 'target-released'))
        self.assertEqual(self.ps._terminal_watch_request(paths, arm['agent'], 'default'), 'target-released')
        self.recover(WATCH_IDS['child-b'])
        self.assertEqual(self.targets(), {'-', 'child-a'})  # `steward on` adds its own entry

    def test_recovery_rechecks_the_release_under_the_grant_lock(self):
        # `rearm` (child-a) and `steward on` (child-b) read their watch before the grant;
        # the release lands right after that read, before the grant takes its lock.
        original = self.ps.peer_message.grant_steward

        def grant(harness, sid, to, *args, **kwargs):
            if kwargs.get('source') == 'watch' and to.get('session_id') in WATCH_IDS:
                self.ps.release_steward_target('claude', 'owner', 'codex', to['session_id'])
            return original(harness, sid, to, *args, **kwargs)

        with mock.patch.object(self.ps.peer_message, 'grant_steward', side_effect=grant):
            self.recover(WATCH_IDS['child-a'])
        for sid in ('child-a', 'child-b'):
            self.assertEqual(json.loads(self.paths(sid).receipt.read_text())['state'], 'released')
        self.assertEqual(self.targets(), {'-'})

    def test_window_address_leaves_another_servers_same_window_entry(self):
        # child-c is watched in w1:p3 on `default`; job-x was started in w1:p3 on `second`
        # and is still name-only there.
        self.arm('child-c')
        self.mark('child-c', pane='w1:p3')
        self.mark(None, source='start', name='job-x', pane='w1:p3', server='second')
        with mock.patch('peer_address.resolve', return_value=(
                {'harness': 'codex', 'session_id': 'child-c', 'pane': 'w1:p3'}, None)), \
                self.windows({('w1:p3', 'default'): 'child-c', ('w1:p3', 'second'): 'job-x-sid'}):
            self.assertEqual(self.unwatch('w1:p3'), (0, 'steward-target=released harness=codex '
                                                        'session_id=child-c watches=1 marker=removed'))
        self.assertEqual(self.targets(), {'child-a', 'child-b', 'job-x'})
        self.assertFalse(self.paths('child-b').receipt.exists())

    def test_session_id_target_drops_its_name_only_launch_entry(self):
        # `start` launched job-y into w1:p4 and job-z into w1:p5; neither SID was seen yet.
        self.mark(None, source='start', name='job-y', pane='w1:p4')
        self.mark(None, source='start', name='job-z', pane='w1:p5')
        with self.windows({('w1:p4', 'default'): 'child-y', ('w1:p5', 'default'): 'child-z'}):
            self.assertEqual(self.unwatch('codex:stranger'), (
                0, 'steward-target=none harness=codex session_id=stranger watches=0 '
                   'marker=absent reason=not-supervised'))
            self.assertEqual(self.unwatch('codex:child-y'), (
                0, 'steward-target=released harness=codex session_id=child-y watches=0 marker=removed'))
        self.assertEqual(self.targets(), {'child-a', 'child-b', 'job-z'})

    def test_rerun_finishes_a_release_whose_marker_write_failed(self):
        with mock.patch.object(self.ps.peer_message, '_steward_grant_lock', side_effect=BlockingIOError):
            rc, line = self.unwatch('codex:child-a')
        self.assertEqual(rc, 1)
        self.assertEqual(line, 'steward-target=failed harness=codex session_id=child-a watches=1 '
                               'marker=failed reason=marker-write-failed:BlockingIOError')
        self.assertTrue(self.paths('child-a').receipt.exists())
        self.assertIn('child-a', self.targets())
        rc, line = self.unwatch('codex:child-a')
        self.assertEqual(rc, 0)
        self.assertEqual(line, 'steward-target=released harness=codex session_id=child-a watches=0 marker=removed')
        self.assertEqual(self.targets(), {'child-b'})
        self.assertFalse(self.paths('child-b').receipt.exists())

    def test_unsupervised_or_already_closed_target_returns_none_harmlessly(self):
        # child-c's watch already ended with its session and holds no marker entry.
        self.arm('child-c')
        self.assertTrue(self.ps.settle_steward_exited_watch(WATCH_IDS['child-c'], reason='session-ended'))
        closed_receipt = self.paths('child-c').receipt.read_bytes()
        before = self.marker_path.read_bytes()
        for target in ('codex:stranger', 'codex:child-c'):
            with self.subTest(target=target):
                rc, line = self.unwatch(target)
                self.assertEqual(rc, 0)
                self.assertTrue(line.startswith('steward-target=none ') and line.endswith(' reason=not-supervised'), line)
        with mock.patch('peer_address.resolve', return_value=(None, 'target-pane-unresolved')):
            self.assertEqual(self.unwatch('w9:p9'),
                             (0, 'steward-target=none target=w9:p9 reason=target-pane-unresolved'))
        self.assertEqual(self.marker_path.read_bytes(), before)
        self.assertEqual(self.paths('child-c').receipt.read_bytes(), closed_receipt)
        # A target this steward already let go of is closed too.
        self.assertEqual(self.unwatch('codex:child-a')[0], 0)
        self.assertEqual(self.unwatch('codex:child-a'),
                         (0, 'steward-target=none harness=codex session_id=child-a watches=0 '
                             'marker=absent reason=not-supervised'))
        self.assertFalse(self.paths('child-b').receipt.exists())
        self.assertEqual(self.targets(), {'child-b'})

    def test_releasing_the_last_target_keeps_the_role_on(self):
        for sid in ('child-a', 'child-b'):
            self.assertEqual(self.unwatch('codex:' + sid)[0], 0)
        marker = self.marker()
        self.assertEqual(set(marker['targets']), {'-'})
        self.assertTrue(f.peer_message._has_explicit_self_entry(marker))
        self.assertIn(('claude', 'owner'), f.peer_message.read_steward_markers())
        self.assertEqual(self.settle_calls(), [])
        result = f.peer_message.grant_steward('claude', 'owner', f.EXPLICIT_TO, 'explicit', f.TS,
                                              source='explicit', steward_seat=None)
        self.assertEqual(result['status'], 'extended')


    def test_a_watch_armed_during_the_release_keeps_its_entry(self):
        # `watch codex:child-a` arms again after the release's first pass, and grants
        # before the release takes the grant lock: the later watch wins, entry and all.
        original, armed = self.ps.peer_message._steward_grant_lock, []

        @contextlib.contextmanager
        def grant_lock(*args, **kwargs):
            if not armed:
                armed.append(True)
                self.arm('child-a', key='again-a')
                self.mark('child-a', pane='%a')
            with original(*args, **kwargs):
                yield

        with mock.patch.object(self.ps.peer_message, '_steward_grant_lock', grant_lock):
            result = self.ps.release_steward_target('claude', 'owner', 'codex', 'child-a')
        self.assertEqual((result['status'], result['watches'], result['marker'], result['reason']),
                         ('released', 1, 'kept', 'rewatched'))
        self.assertEqual(json.loads(self.paths('child-a').receipt.read_text())['state'], 'released')
        self.assertFalse(self.ps._watch_ending(self.paths('again-a')))
        self.assertEqual(self.targets(), {'child-a', 'child-b'})
        # The next release ends that watch and drops its entry together.
        self.assertEqual(self.unwatch('codex:child-a'), (0, 'steward-target=released harness=codex '
                                                            'session_id=child-a watches=1 marker=removed'))
        self.assertTrue(self.ps._watch_ending(self.paths('again-a')))
        self.assertEqual(self.targets(), {'child-b'})

    def test_rearm_reports_every_pending_end_even_with_a_live_observer(self):
        self.hold_observer_lock('child-b')
        with mock.patch.object(self.ps, '_wake_watch_observer', return_value=True):
            self.assertTrue(self.ps.settle_steward_exited_watch(WATCH_IDS['child-b'], reason='steward-exited'))
        before = self.marker_path.read_bytes()
        for observer, spawned in ((True, 0), (False, 1)):
            with self.subTest(observer=observer), self.as_owner(), \
                    mock.patch.object(self.ps, '_watcher_present', return_value=observer), \
                    mock.patch.object(self.ps, '_spawn_watch_observer', return_value=True) as spawn, \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(self.ps.cmd_rearm(SimpleNamespace(watch_id=WATCH_IDS['child-b'])), 0)
                self.assertEqual(out.getvalue().strip(), f"watch_id={WATCH_IDS['child-b']} state=pending "
                                                         f"reason=steward-exited receipt={self.paths('child-b').receipt}")
                self.assertEqual(spawn.call_count, spawned)
        self.assertEqual(self.marker_path.read_bytes(), before)
        with self.as_owner(), mock.patch.object(self.ps, '_watcher_present', return_value=True), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.ps.cmd_rearm(SimpleNamespace(watch_id=WATCH_IDS['child-a']))
        self.assertIn(f"watch_id={WATCH_IDS['child-a']} state=alive", out.getvalue())

    def test_launch_entries_use_the_window_rule_on_one_process_table_read(self):
        import peer_address
        self.mark(None, source='start', name='job-y', pane='w1:p4')
        self.mark(None, source='start', name='job-z', pane='w1:p5')
        # job-y's window shows one session on two rows; job-z's shows two sessions.
        table = {('w1:p4', 'default'): ['child-y', 'child-y'], ('w1:p5', 'default'): ['child-y', 'child-z']}
        with self.windows(table):
            self.assertEqual(self.unwatch('codex:child-y'), (
                0, 'steward-target=released harness=codex session_id=child-y watches=0 marker=removed'))
            self.assertEqual(self.table.call_count, 1)
            self.assertEqual(peer_address.resolve('w1:p4', server='default'),
                             ({'harness': 'codex', 'session_id': 'child-y', 'pane': 'w1:p4'}, None))
            self.assertEqual(peer_address.resolve('w1:p5', server='default'), (None, 'target-pane-ambiguous'))
        self.assertEqual(self.targets(), {'child-a', 'child-b', 'job-z'})

    def test_codex_start_whose_session_id_shows_late_is_released_by_that_id(self):
        def start(name, pane):
            self.ps._mark_started(SimpleNamespace(kind='codex', name=name, pane=pane, cwd=str(self.primary)),
                                  '', 'bypass')

        unseen = {('w1:p6', 'default'): '', ('w1:p7', 'default'): ''}
        with self.windows(unseen), self.as_owner(), mock.patch.object(self.ps, '_record'):
            start('job-q', 'w1:p6')  # neither window shows its Codex session id at start
            start('job-r', 'w1:p7')
        launched = {key: (entry['session_id'], entry['pane']) for key, entry in self.marker()['targets'].items()}
        self.assertEqual((launched['job-q'], launched['job-r']), (('', 'w1:p6'), ('', 'w1:p7')))
        none = 'steward-target=none harness=codex session_id={} watches=0 marker=absent reason=not-supervised'
        released = 'steward-target=released harness=codex session_id={} watches=0 marker=removed'
        with self.windows(unseen):  # seen nowhere yet: nothing ties an entry to the id
            self.assertEqual(self.unwatch('codex:thread-q'), (0, none.format('thread-q')))
        # The Codex service now names thread-q as job-q's process's one root thread (thread-x
        # is another process's); its window still shows no id.
        with self.windows(unseen, {PID_BASE: ['thread-q'], PID_BASE + 7: ['thread-x']}):
            self.assertEqual(self.unwatch('codex:thread-x'), (0, none.format('thread-x')))
            self.assertEqual(self.unwatch('codex:thread-q'), (0, released.format('thread-q')))
        # job-r's window shows its id now.
        with self.windows({('w1:p6', 'default'): '', ('w1:p7', 'default'): 'thread-r'}):
            self.assertEqual(self.unwatch('codex:thread-r'), (0, released.format('thread-r')))
        self.assertEqual(self.targets(), {'child-a', 'child-b'})

    def test_a_codex_window_holding_two_root_threads_keeps_its_start_entry(self):
        # job-q's TUI also holds thread z (`/resume`): its window shows no id, and the Codex
        # service names that one process as the owner of both threads.
        q, z = '019a0000-0000-7000-8000-0000000000a1', '019a0000-0000-7000-8000-0000000000a2'
        with self.windows({('w1:p6', 'default'): ''}), self.as_owner(), mock.patch.object(self.ps, '_record'):
            self.ps._mark_started(SimpleNamespace(kind='codex', name='job-q', pane='w1:p6', cwd=str(self.primary)),
                                  '', 'bypass')
        none = 'steward-target=none harness=codex session_id={} watches=0 marker=absent reason=not-supervised'
        with self.windows({('w1:p6', 'default'): ''}, {PID_BASE: [q, z]}):
            from fleet.collectors import codex
            self.assertEqual((codex.process_for_thread(q), codex.process_for_thread(z)),
                             ((PID_BASE, '1'), (PID_BASE, '1')))
            self.assertEqual(self.unwatch('codex:' + z), (0, none.format(z)))
            self.assertEqual(self.unwatch('codex:' + q), (0, none.format(q)))
        self.assertIn('job-q', self.targets())
        # Once that process holds q alone, the window's thread is decided: the entry goes.
        with self.windows({('w1:p6', 'default'): ''}, {PID_BASE: [q]}):
            self.assertEqual(self.unwatch('codex:' + q), (0, 'steward-target=released harness=codex '
                                                             f'session_id={q} watches=0 marker=removed'))
        self.assertEqual(self.targets(), {'child-a', 'child-b'})

    def test_a_window_that_cannot_be_read_keeps_its_launch_entry_and_is_not_released(self):
        self.mark('child-y')
        self.mark(None, source='start', name='job-y', pane='w1:p4')
        with self.windows({('w1:p4', 'default'): 'child-y'}), \
                mock.patch('peer_address.pane_sessions', side_effect=OSError('window table')):
            self.assertEqual(self.unwatch('codex:child-y'), (1, 'steward-target=failed harness=codex '
                                                                'session_id=child-y watches=0 marker=absent '
                                                                'reason=release-request-failed:OSError'))
        self.assertEqual(self.targets(), {'child-a', 'child-b', 'child-y', 'job-y'})


if __name__ == '__main__':
    unittest.main()
