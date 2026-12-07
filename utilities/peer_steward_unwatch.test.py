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

WATCH_IDS = {'child-a': 'a' * 16, 'child-b': 'b' * 16, 'child-c': 'c' * 16}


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

    def arm(self, sid):
        watch_id = WATCH_IDS[sid]
        self.paths(sid).arm.write_text(json.dumps({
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

    def windows(self, table):
        """`pane_sessions`: the one session each (window, server) holds now."""
        def sessions(window, endpoint):
            sid = table.get((window, endpoint['server']))
            return [{'harness': 'codex', 'sid': sid, 'pid': 1, 'env': {}}] if sid else []
        return mock.patch('peer_address.pane_sessions', side_effect=sessions)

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


if __name__ == '__main__':
    unittest.main()
