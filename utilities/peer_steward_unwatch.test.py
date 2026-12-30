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
import time
from multiprocessing import get_context
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock

spec = importlib.util.spec_from_file_location('cap_unwatch_fixture', Path(__file__).with_name('peer_steward_cap.test.py'))
f = importlib.util.module_from_spec(spec)
spec.loader.exec_module(f)

WATCH_IDS = {'child-a': 'a' * 16, 'child-b': 'b' * 16, 'child-c': 'c' * 16, 'again-a': 'd' * 16}
PID_BASE = 4_100_000_000  # above any pid_max: no live process is ever read for these rows
TARGET_PID = PID_BASE + 99  # the target's own process, beside the fixture's one per Fleet row
SEATED_PID = PID_BASE + 98  # the native registry's process for a target a person's /clear just made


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

    def past(self, *sids, at='2026-12-26T02:00:00Z'):
        """What an earlier release left in the record for a goal team's target its steward had let go."""
        marker = self.marker()
        marker['targets'].update({sid: {'harness': 'codex', 'session_id': sid, 'name': sid, 'kind': 'ended', 'ts': at, 'source': 'ended',
                                        'goals': [{'goal': '/g/GOAL-one.md', 'joined_at': f.TS, 'ended_at': at}]} for sid in sids})
        self.marker_path.write_text(json.dumps(marker))

    def test_a_target_an_earlier_release_let_go_takes_no_place_and_stands_in_no_way(self):
        pm = f.peer_message
        self.past(*(f'left-{n}' for n in range(pm._STEWARD_TARGETS_MAX - 1)))
        self.mark('child-c')                                                    # neither supervised one is pushed out for it
        self.assertEqual(self.targets(), {'child-a', 'child-b', 'child-c'})
        self.past('child-d')
        self.mark('child-d')                                                    # supervised again: an ordinary new entry
        self.assertEqual((self.marker()['targets']['child-d']['source'], 'goals' in self.marker()['targets']['child-d']), ('watch', False))
        self.past('child-e')
        to = {'harness': 'codex', 'session_id': None, 'name': 'job-e', 'pane': 'w1:p4', 'start_process': [TARGET_PID, '7']}
        self.assertTrue(pm.grant_steward('claude', 'owner', to, 'start', f.TS, source='start', steward_seat=None)['written'])
        self.past('child-e')                                                    # the launch it learns the id of is that same session
        self.assertTrue(pm.complete_started_target('claude', 'owner', target_harness='codex', anchor=[TARGET_PID, '7'], target_session_id='child-e'))
        self.assertEqual(self.marker()['targets']['child-e']['source'], 'start')
        self.past('left')
        self.assertEqual(self.unwatch('codex:child-b')[0], 0)
        self.assertEqual(self.targets(), {'child-a', 'child-c', 'child-d', 'child-e'})

    def test_a_full_record_drops_a_session_that_ended_before_one_that_may_still_run(self):
        most, marker = f.peer_message._STEWARD_TARGETS_MAX, self.marker()
        started = [f'short-{n:02}' for n in range(most - 2)]                      # chosen after child-a and child-b
        marker['targets'].update({sid: {'harness': 'codex', 'session_id': sid, 'name': sid, 'kind': 'start', 'source': 'start',
                                        'ts': f'2099-01-01T00:00:{n:02}Z'} for n, sid in enumerate(started)})
        self.marker_path.write_text(json.dumps(marker))
        ended = set(started) - {'short-00'}

        def state(_harness, sid):    # child-b went on to another server: nothing holds it here, and nothing says it ended
            return 'ended' if sid in ended else 'unknown' if sid == 'child-b' else 'live'
        with mock.patch('human_gate_observation._session_liveness_probe', return_value=state):
            self.mark('child-c')
            self.assertEqual(self.targets(), {'child-a', 'child-b', 'child-c', *started} - {'short-01'})
            ended.clear()                                                       # all of them may run: the oldest goes
            self.mark('child-d')
            self.assertEqual(self.targets(), {'child-b', 'child-c', 'child-d', *started} - {'short-01'})

    def test_a_successor_s_own_let_go_entry_does_not_keep_out_the_target_it_takes_over(self):
        self.session('next', self.primary)
        path = f.peer_message.steward_marker_path('claude', 'next')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({'schema_version': 2, 'harness': 'claude', 'session_id': 'next', 'since': f.TS, 'generation': '0' * 32, 'targets': {
            'child-a': {'harness': 'codex', 'session_id': 'child-a', 'name': 'child-a', 'kind': 'ended', 'ts': f.TS, 'source': 'ended', 'goals': []}}}))
        self.assertTrue(f.peer_message.hand_over_steward('claude', 'owner', 'claude', 'next'))
        self.assertEqual({key: entry['source'] for key, entry in json.loads(path.read_text())['targets'].items()}, {'child-a': 'watch', 'child-b': 'watch'})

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

    def test_a_write_temp_in_the_watch_root_is_never_read_as_an_arm(self):
        import dispatch_seat_handover as handover
        # An atomic-write temp in flight (an observation being replaced) sorts before the arm's
        # name; read as an arm it seeded the watch's reference with no target/steward/seat, so the
        # real arm then mismatched its own reference and the watch vanished from `resolved_*`
        # (a release missed it: `not-released why=rewatched`, or its end request never went).
        arm = json.loads(self.paths('child-a').arm.read_text())
        (self.root / '.tmp-probe0.json').write_text(json.dumps({
            'schema_version': 1, 'watch_id': WATCH_IDS['child-a'], 'state': 'waiting',
            'reason': 'native-watch-runner-owned', 'server': 'default', 'agent': arm['agent']}))
        refs = [ref for ref in handover.resolved_watch_references('claude', 'owner')
                if ref['watch_id'] == WATCH_IDS['child-a']]
        self.assertEqual(len(refs), 1)
        self.assertEqual((refs[0]['target'], refs[0]['origin'], refs[0]['seat_key']),
                         (arm['target'], {'harness': 'claude', 'sid': 'owner'}, None))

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
        self.ps._publish_observation(paths, {
            'schema_version': 1, 'watch_id': WATCH_IDS['child-b'], 'state': 'terminal_pending',
            'reason': 'session-replaced', 'server': 'default', 'agent': arm['agent']})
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

    def real_check(self, state='working', holder=('claude', 'owner')):
        """The real check, carrier and relation ledger over this fixture's marker writes, for one
        holder; only what the check observes of its targets (`_observe_role`: one `state`), session
        liveness and the clock are fixed. ``register()`` starts a fresh duty."""
        spec = importlib.util.spec_from_file_location('steward_check', Path(__file__).with_name('steward_check.py'))
        real = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(real)
        import dispatch_session_sweep as sweep
        import peer_obligations
        from harness_capabilities import parent_completion
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.dict(sys.modules, {'steward_check': real}))
        for name in ('ensure_normal_runner', 'request_dispatch_reconciliation'):  # no runner process
            stack.enter_context(mock.patch.object(peer_obligations, name, return_value=False))
        seen = {'targets': [{'name': 'w', 'harness': 'codex', 'session_id': 'child-a',
                             'state': state, 'liveness': 'live'}], 'pending_messages': 0}
        store, duty, clock = real._store(), real.duty_id(*holder), [1_000_000.0]
        for name, value in (('_observe_role', lambda h, s: dict(seen)), ('_role_flagged', lambda h, s: True),
                            ('_human_wait_open', lambda h, s, now: False),
                            ('_session_liveness', lambda *a, **k: 'live'),
                            ('_release_if_window_closed', lambda *a, **k: False), ('_now', lambda: clock[0])):
            stack.enter_context(mock.patch.object(real, name, side_effect=value))
        check, carrier = SimpleNamespace(real=real), parent_completion(holder[0])['carrier']

        def register():
            store._record_path(duty).unlink(missing_ok=True)
            self.assertIsNotNone(real.register(*holder, now=clock[0], ensure_runner=False))

        def runner(step):
            clock[0] += step
            real.advance(store.get(duty), store, now=clock[0])
            return store.get(duty)['observation']

        def delivered():  # what the holder's carrier hands over now
            claimed, _count = sweep.sweep_deliver(real._notice_root(), carrier, holder[1])
            sweep.ack_delivered(real._notice_root(), holder[1], claimed, acked_by='test')
            return len(claimed)

        def waiting_notice():
            observation = runner(real.interval_seconds() + 1000)
            self.assertEqual(observation['phase'], 'notified')
            return observation['notice_delivery_id']

        check.register, check.runner, check.delivered, check.waiting_notice = register, runner, delivered, waiting_notice
        return check

    def test_a_pending_check_notice_is_taken_back_when_the_steward_chooses_again(self):
        """Scene 11 on the real marker writes, for a Claude, Codex and OpenCode holder, with live
        or finished targets: while a check notice waits, `watch`/`wait` taking a new target of this
        repository, `unwatch` letting one go or emptying the list takes it back then and there. The
        carrier never hands it over, the next due check sends one notice, and a quiet role then
        stays quiet. A wait on another repository's session takes nothing back."""
        self.settings(limit=4)
        for harness in ('claude', 'codex', 'opencode'):
            holder = (harness, 'holder-' + harness)
            self.session(holder[1], self.primary, harness=harness)
            for tsid in ('a', 'b', 'c', 'far'):
                self.session(f'{tsid}-{harness}', self.primary if tsid != 'far' else self.other, harness='codex')

            def watch(tsid, cwd=self.primary):  # what `watch` and `wait` both call
                self.ps._mark_observed('codex', f'{tsid}-{holder[0]}', tsid, holder[::-1], target_cwd=str(cwd),
                                       steward_seat=None)

            def let_go(*tsids):  # `unwatch`, the panel's check taken off or TURN OFF's releases
                for tsid in tsids:
                    self.assertEqual(self.ps.release_steward_target(*holder, 'codex', f'{tsid}-{holder[0]}')
                                     ['marker'], 'removed')
            watch('a')
            watch('b')
            for state in ('working', 'done'):
                check = self.real_check(state=state, holder=holder)
                for change, act in (('taken', lambda: watch('c')), ('let-go', lambda: let_go('a')),
                                    ('emptied', lambda: let_go('b', 'c')), ('wait-elsewhere', lambda: watch('far', self.other))):
                    with self.subTest(holder=harness, state=state, change=change):
                        if change == 'taken':
                            watch('a')
                            watch('b')
                        check.register()
                        old = check.waiting_notice()
                        with self.as_owner():
                            act()
                        if change == 'wait-elsewhere':
                            self.assertEqual(check.delivered(), 1)  # no choice: the waiting notice goes
                            continue
                        self.assertEqual(check.real._notice_record(holder[1], old)['state'], 'rejected')
                        self.assertEqual(check.delivered(), 0)  # the carrier never hands it over
                        self.assertEqual(check.runner(100)['reason'], 'notice-rejected')  # unsent, counted from now
                        check.waiting_notice()
                        self.assertEqual(check.delivered(), 1)  # one notice, made from the list as it is now
                        self.assertEqual(check.runner(100)['reason'], 'notice-acked')
                        if state == 'done':
                            self.assertEqual(check.runner(check.real.interval_seconds() + 1000)['reason'],
                                             'quiet-no-change')
                            self.assertEqual(check.delivered(), 0)

    def test_a_change_the_steward_did_not_choose_leaves_the_waiting_notice(self):
        """Every target finished and the tidy notice waiting. A wait or watch on another
        repository's Claude, Codex or OpenCode session, the same target watched again, an id
        joining a launched target, `steward on` again, `rearm`, a target ending, clearing or
        restarting (in this or another repository), or the holder's own row, repository or the
        session list unread: none is a choice, and the waiting notice arrives as before."""
        check = self.real_check(state='done')
        self.session('far-a', self.other, harness='codex')
        self.mark('far-a')  # a target in another repository, then ended or cleared below
        launch = {'harness': 'codex', 'name': 'launched', 'pane': 'w1:p9', 'server': 'default'}
        self.rows.append(SimpleNamespace(harness='codex', session_id='sid-launched', cwd=str(self.primary),
                                         runtime_name='launched'))
        self.assertTrue(f.peer_message.grant_steward('claude', 'owner', launch, 'start', f.TS, source='start',
                                                     steward_seat=None)['written'])

        def wait_elsewhere(harness):
            self.session(f'far-{harness}', self.other, harness=harness)
            self.ps._mark_observed(harness, f'far-{harness}', 'far', ('owner', 'claude'),
                                   target_cwd=str(self.other), steward_seat=None)

        def rows(change):
            def act():
                self.rows[:] = change(list(self.rows))
            return act
        shapes = {
            'wait-elsewhere-claude': lambda: wait_elsewhere('claude'),
            'wait-elsewhere-codex': lambda: wait_elsewhere('codex'),
            'wait-elsewhere-opencode': lambda: wait_elsewhere('opencode'),
            'watched-again': lambda: self.mark('child-a'),
            'id-joins-launched': lambda: self.mark('sid-launched', name='launched', pane='w1:p9', server='default'),
            'steward-on-again': lambda: f.peer_message.grant_steward('claude', 'owner', f.EXPLICIT_TO, 'explicit',
                                                                     f.TS, source='explicit', steward_seat=None),
            'rearm': lambda: self.recover(WATCH_IDS['child-a']),
            'target-ended': rows(lambda r: [x for x in r if x.session_id != 'sid-launched']),
            'target-cleared-or-restarted': rows(lambda r: r + [SimpleNamespace(
                harness='codex', session_id='sid-launched-2', cwd=str(self.primary), runtime_name='launched')]),
            'foreign-target-ended': rows(lambda r: [x for x in r if x.session_id != 'far-a']),
            'own-row-unread': rows(lambda r: [x for x in r if x.session_id != 'owner']),
            'session-list-unread': rows(lambda r: []),
        }
        for shape, act in shapes.items():
            with self.subTest(shape=shape):
                saved = list(self.rows)
                check.register()
                check.waiting_notice()
                with self.as_owner():
                    act()
                self.assertEqual(check.runner(100)['reason'], 'tidy-and-release')  # still waiting
                self.assertEqual(check.delivered(), 1)
                if shape in ('own-row-unread', 'session-list-unread'):
                    self.rows[:] = saved

    def test_a_failing_take_back_never_changes_a_grant_or_a_release(self):
        check = self.real_check()
        check.register()
        check.waiting_notice()
        with mock.patch.object(check.real, 'chose_again', side_effect=OSError('store down')):
            result = f.peer_message.grant_steward('claude', 'owner', {'harness': 'codex', 'session_id': 'child-c',
                                                  'name': 'child-c'}, 'watch', f.TS, source='watch', steward_seat=None)
            self.assertEqual((result['status'], result['written'], result['reason']), ('extended', True, None))
            self.assertEqual(self.unwatch('codex:child-a'), (0, 'steward-target=released harness=codex '
                                                                'session_id=child-a watches=1 marker=removed'))
        self.assertEqual(check.delivered(), 1)  # nothing was taken back

    @contextlib.contextmanager
    def native(self, harness, sid, child, target_env, resolved=None):
        """Run native_agent on a window-started child with the given pane environment.
        Its service ancestry is part of the fixture. The test runner itself may
        be running under an app server, which would hide the child's pane."""
        import peer_address
        import session_shell
        import terminal_surface
        rows = [{'harness': harness, 'sid': sid, 'pid': child.pid, 'binding': None, 'env': dict(target_env)}]
        ident = {'harness': harness, 'session_id': sid, **({'pane': resolved} if resolved else {})}
        with mock.patch.object(peer_address, 'resolve', return_value=(ident, None)), \
                mock.patch.object(peer_address, '_service_hosted', return_value=False), \
                mock.patch.object(peer_address, 'native_sessions', return_value=rows), \
                mock.patch.object(session_shell, 'exact_binding', return_value=(None, None)), \
                mock.patch.object(terminal_surface, 'native_turn', return_value='idle'), \
                self.as_owner(), contextlib.redirect_stdout(io.StringIO()):
            yield

    def child(self):
        import subprocess
        # Long-lived: the loop below outlasts a short sleep under load, and an expired
        # child reads as no native agent at all (`native_agent` -> None), not as a slow one.
        child = subprocess.Popen(['sleep', '3600'], cwd=str(self.primary))
        self.addCleanup(lambda: (child.kill(), child.wait()))
        return child

    def real_wait(self, harness, sid, child, target_env, resolved=None):
        """`peer-steward wait <harness>:<sid> --until idle` (or by a window address: ``resolved``)."""
        with self.native(harness, sid, child, target_env, resolved):
            return self.ps.cmd_wait(self.ps.build_parser().parse_args(
                ['wait', f'{harness}:{sid}', '--until', 'idle', '--timeout', '3000']))

    def real_watch(self, harness, sid, child, target_env):
        """What `cmd_watch` hands its grant: the native agent's window, its server, name and cwd."""
        import peer_steward_native
        with self.native(harness, sid, child, target_env):
            agent = peer_steward_native.native_agent(harness, sid, server=self.ps._HERDR_SESSION or 'default')
        agent = agent['result']['agent']
        return self.ps._mark_observed(harness, sid, agent['name'], ('owner', 'claude'), pane=agent['pane_id'],
                                      target_cwd=agent['cwd'], steward_seat=None,
                                      server=agent.get('server') or self.ps._HERDR_SESSION or 'default')

    def test_an_id_a_wait_or_watch_sees_in_a_launched_window_is_the_same_target(self):
        """Reviews R4 and R5 of #2202: a target `start`ed before its id was seen, then a real `wait` by its
        id or its window address, or `watch`'s grant, on Herdr's default server (R1), a server named by an
        inherited `HERDR_SESSION` (R2) or by `--herdr-session` at `start` only (R2b), or tmux with the
        steward in that socket (R3), the socket written through a symlink (R4) or the steward outside tmux
        (N2); Codex, OpenCode and Claude. The window and its server are read from the target's own
        environment, nothing guessed from the steward's: the waiting notice stays and goes at once, and
        the launch entry takes the id with its recorded pane and server (one entry). The same pane number
        on another server (X1 tmux, X2 named Herdr, X3 default Herdr) is another session: it takes no
        one's launch entry, both stay, and as a new target it takes the waiting notice back."""
        check = self.real_check(state='done')
        base = self.base / 'tx'
        for folder in ('a', 'b'):
            (base / folder).mkdir(parents=True, exist_ok=True)
        (base / 'link').symlink_to(base / 'a')
        sock, link, sock_b = str(base / 'a' / 'sock'), str(base / 'link' / 'sock'), str(base / 'b' / 'sock')
        herdr = lambda server=None: {'HERDR_PANE_ID': 'w1:p7', **({'HERDR_SESSION': server} if server else {})}
        tmux = lambda socket: {'TMUX_PANE': '%7', 'TMUX': socket + ',1,0'}
        rows = {  # start env, start --herdr-session, start's tmux server, start pane; steward env; target env;
            # the window address a wait names and the --herdr-session it must name it with; same window
            'R1': ({}, None, None, 'w1:p7', {}, herdr(), ('w1:p7', None), True),
            'R2': ({'HERDR_SESSION': 'work'}, None, None, 'w1:p7', {'HERDR_SESSION': 'work'}, herdr('work'),
                   ('w1:p7', 'work'), True),
            'R2b': ({}, 'work', None, 'w1:p7', {}, herdr('work'), ('w1:p7', 'work'), True),
            'R3': ({'TMUX': sock}, None, 'tmux:' + sock, '%7@' + sock, {'TMUX': sock}, tmux(sock), ('%7@' + sock, None), True),
            'R4': ({'TMUX': link}, None, 'tmux:' + link, '%7@' + link, {'TMUX': sock}, tmux(sock), ('%7@' + sock, None), True),
            'N2': ({}, None, 'tmux:' + sock, '%7@' + sock, {}, tmux(sock), ('%7@' + sock, None), True),
            'X1': ({'TMUX': sock}, None, 'tmux:' + sock, '%7@' + sock, {'TMUX': sock}, tmux(sock_b), ('%7@' + sock_b, None), False),
            'X2': ({'HERDR_SESSION': 'work'}, None, None, 'w1:p7', {'HERDR_SESSION': 'work'}, herdr('other'),
                   ('w1:p7', 'other'), False),
            'X3': ({}, None, None, 'w1:p7', {}, herdr('other'), ('w1:p7', 'other'), False),
        }
        launched, target = self.child(), self.child()
        from dispatch_contract_process import process_start_ticks
        clear = {key: '' for key in ('TMUX', 'TMUX_PANE', 'HERDR_SESSION', 'HERDR_PANE_ID')}
        for row, (start_env, start_flag, tmux_server, pane, steward_env, target_env, window, same) in rows.items():
            for harness in ('codex', 'opencode', 'claude'):
                for how in ('wait-by-id', 'wait-by-window', 'watch'):
                    with self.subTest(row=row, harness=harness, how=how):
                        sid, name = f'{row}-{harness}-{how}', f'W-{row}-{harness}-{how}'
                        with mock.patch.dict(os.environ, {**clear, **start_env}), \
                                mock.patch.object(self.ps, '_HERDR_SESSION', start_flag), self.as_owner(), \
                                mock.patch.object(self.ps, '_record'):
                            for key in [key for key, value in os.environ.items() if key in clear and not value]:
                                del os.environ[key]
                            self.ps._mark_started(SimpleNamespace(kind=harness, name=name, pane=pane, cwd=str(self.primary),
                                                                  start_request={'server': tmux_server} if tmux_server else {}), '', 'bypass')
                        start = dict(self.marker()['targets'][name])
                        if harness == 'codex':  # a launched Codex process, alive
                            data = self.marker()
                            data['targets'][name]['start_process'] = [launched.pid, process_start_ticks(launched.pid)]
                            self.marker_path.write_text(json.dumps(data))
                        check.register()
                        old = check.waiting_notice()
                        reported = name if harness == 'claude' and same else sid[:8]  # Claude's registry keeps a start name
                        flag = window[1] if how == 'wait-by-window' else None
                        with mock.patch.dict(os.environ, {**clear, **steward_env}), \
                                mock.patch.object(self.ps, '_HERDR_SESSION', flag), \
                                mock.patch('peer_steward_base._from_name', return_value=reported):
                            for key in [key for key, value in os.environ.items() if key in clear and not value]:
                                del os.environ[key]
                            if how == 'watch':
                                self.real_watch(harness, sid, target, target_env)
                            else:
                                self.assertEqual(self.real_wait(harness, sid, target, target_env,
                                                                window[0] if how == 'wait-by-window' else None), 0)
                        entries = self.marker()['targets']
                        self.assertEqual((name in entries, sid in entries), (not same, True))
                        self.assertEqual(check.real._notice_record('owner', old)['state'], 'pending' if same else 'rejected')
                        self.assertEqual(check.delivered(), 1 if same else 0)
                        if same:  # the recorded window stays
                            self.assertEqual((entries[sid].get('pane'), entries[sid].get('server')),
                                             (start.get('pane'), start.get('server')))
                        else:  # the launch entry is still its own
                            self.assertEqual(entries[name], {**start, **({'start_process': entries[name]['start_process']}
                                                                         if harness == 'codex' else {})})

    def test_a_reused_pane_id_or_another_server_is_a_new_target(self):
        """The same pane id on another server, or a launched process proven gone, is not the
        launch entry's window: the wait is a new target and takes the waiting notice back."""
        from dispatch_contract_process import process_start_ticks
        check = self.real_check(state='done')
        alive = [os.getpid(), process_start_ticks(os.getpid())]
        for number, (case, server, launched, same) in enumerate((
                ('another-server', 'other', alive, False), ('launched-process-gone', 'default', [os.getpid(), '1'], False),
                ('launched-process-alive', 'default', alive, True))):
            with self.subTest(case=case):
                name, sid, pane = 'L-' + case, 'sid-' + case, f'w9:p{number}'
                self.assertTrue(f.peer_message.grant_steward('claude', 'owner', {
                    'harness': 'codex', 'name': name, 'pane': pane, 'server': server, 'start_process': launched},
                    'start', f.TS, source='start', steward_seat=None)['written'])
                check.register()
                old = check.waiting_notice()
                self.ps._mark_observed('codex', sid, sid[:8], ('owner', 'claude'), pane=pane,
                                       target_cwd=str(self.primary), server='default', steward_seat=None)
                self.assertEqual(name in self.targets(), not same)
                self.assertEqual(check.real._notice_record('owner', old)['state'], 'pending' if same else 'rejected')
                self.assertEqual(check.delivered(), 1 if same else 0)

    def test_a_rearm_keeps_an_entrys_time_and_brings_a_lost_one_back_as_a_new_target(self):
        """(r2 N1) The rewake hook's `rearm` and `steward on` re-mark the open watches with no new choice: child-b's entry
        keeps the time it was chosen; child-a's, lost meanwhile, comes back with the time its watch was armed (rv-2220 A
        🟡1: never newer than a claim made since) and, as a target back again, takes the waiting check notice back."""
        check = self.real_check()
        marker = self.marker()
        del marker['targets']['child-a']
        self.marker_path.write_text(json.dumps(marker))
        arm = json.loads(self.paths('child-a').arm.read_text())
        self.paths('child-a').arm.write_text(json.dumps(dict(arm, armed_ts='2026-10-27T00:05:00Z')))
        check.register()
        old = check.waiting_notice()
        with mock.patch.object(self.ps, '_utc_now', return_value=later()):
            self.recover(WATCH_IDS['child-a'])
        entries = self.marker()['targets']
        self.assertEqual((entries['child-b']['ts'], entries['child-a']['ts']), (f.TS, '2026-10-27T00:05:00Z'))
        self.assertEqual(check.real._notice_record('owner', old)['state'], 'rejected')

    def test_held_check_or_delivery_locks_never_hold_the_grant_lock(self):
        """Reviews B and R4: the take-back never waits on the check record lock (the runner unsends the
        notice on its next pass), waits on the notice's delivery record lock for one second at most, and
        never under the seat or grant lock. While another process holds one, `watch` and `unwatch`
        answer within about a second and another steward's grant goes through. A notice not taken back
        in time goes as it would have."""
        import dispatch_pending_delivery as pending
        self.settings(limit=4)
        self.session('other-steward', self.primary)
        check = self.real_check()
        store, workers, chose = check.real._store(), [], check.real.chose_again

        def recorded(*args, **kwargs):
            workers.append(chose(*args, **kwargs))
            return workers[-1]
        for which, act in (('check-record', lambda: self.unwatch('codex:child-a')),
                           ('delivery-record', lambda: self.mark('child-c')),
                           ('delivery-record', lambda: self.unwatch('codex:child-b'))):
            with self.subTest(lock=which, act=len(workers)), mock.patch.object(check.real, 'chose_again', side_effect=recorded):
                check.register()
                old = check.waiting_notice()
                if which == 'check-record':
                    lock = store._record_path(check.real.duty_id('claude', 'owner')).with_suffix('.lock')
                else:
                    record = pending.record_path(check.real._notice_root(), 'owner', old)
                    lock = record.with_name(record.name[:-5] + pending._RECORD_LOCK_SUFFIX)
                fd = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
                fcntl.flock(fd, fcntl.LOCK_EX)
                try:
                    started = time.monotonic()
                    act()
                    self.assertLess(time.monotonic() - started, 4)  # bounded: about a second at most
                    mine = workers[-1]
                    started = time.monotonic()
                    other = f.peer_message.grant_steward('claude', 'other-steward', {
                        'harness': 'codex', 'session_id': f'kid-{len(workers)}', 'name': 'kid'}, 'watch', f.TS,
                        source='watch', steward_seat=None)
                    self.assertEqual((other['status'] in ('granted', 'extended'), other['written']), (True, True))
                    self.assertLess(time.monotonic() - started, 5)  # no grant-lock-timeout
                finally:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                    os.close(fd)
                mine.join(10)
                taken = which == 'check-record'
                self.assertEqual(check.real._notice_record('owner', old)['state'], 'rejected' if taken else 'pending')
                self.assertEqual(check.delivered(), 0 if taken else 1)

    def test_letting_go_a_target_in_another_repository_takes_nothing_back(self):
        """As a wait or watch there is communication, so is letting it go (`unwatch`)."""
        check = self.real_check()
        self.session('far-x', self.other, harness='codex')
        self.ps._mark_observed('codex', 'far-x', 'far-x', ('owner', 'claude'), target_cwd=str(self.other),
                               steward_seat=None)
        check.register()
        check.waiting_notice()
        self.assertEqual(self.unwatch('codex:far-x')[1].split()[0], 'steward-target=released')
        self.assertNotIn('far-x', self.targets())
        self.assertEqual(check.runner(100)['reason'], 'run-steward-check')  # still waiting
        self.assertEqual(check.delivered(), 1)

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


class OldIdAfterClearTest(f.GrantFixture):
    """Scenes 9 and 5: after a /clear handed A1's role to A2, only A2 (the holder) can let it
    go, and A2's unwatch moves what it keeps of that role into its own marker."""

    def setUp(self):
        super().setUp()
        import dispatch_seat_handover as handover
        import session_tidy as tidy
        self.ho, self.tidy, self.ps = handover, tidy, f.peer_steward
        self.seat = tidy.Seat('pane', 'b1' * 8)
        for sid in ('a1', 'a2', 'a3'):
            self.session(sid, self.primary)
        for sid in ('x', 'y'):
            self.watch(sid, self.seat)
        self.marker_path = f.peer_message.steward_marker_path('claude', 'a1')

    def watch(self, sid, seat, steward='a1'):
        """``steward`` arms a watch on codex:<sid> from ``seat`` and gains (or extends) its role."""
        self.session(sid, self.primary, harness='codex')
        root = self.ps._watch_root()
        root.mkdir(parents=True, exist_ok=True)
        agent = {'harness': 'codex', 'session_id': sid, 'name': sid, 'pane': '%' + sid}
        (root / f'{sid * 16}.json').write_text(json.dumps({
            'schema_version': 1, 'watch_id': sid * 16, 'target': 'codex:' + sid,
            'server': 'default', 'armed_ts': f.TS, 'refs': [], 'until': ['idle'],
            'steward': {'harness': 'claude', 'session_id': steward},
            'steward_seat': seat.as_dict(), 'agent': agent}))
        result = f.peer_message.grant_steward('claude', steward, agent, 'watch', f.TS,
                                              source='watch', steward_seat=seat)
        self.assertTrue(result['written'], result)

    def resumed(self):
        """After the handover A1 is resumed in another window (seat2) and watches z there."""
        self.hand_over()
        self.seat2 = self.tidy.Seat('pane', 'c2' * 8)
        self.watch('z', self.seat2)
        self.assertEqual(self.winners(), {'x': 'a2', 'y': 'a2', 'z': 'a1'})

    def snapshot(self, old='a1', new='a2'):
        """``old``'s /clear booked as tidy booked it (on the session's own seat, with its input
        number): the seat snapshot carries its role and watches; then ``new`` starts, if named."""
        with self.tidy.seat_lock(self.seat.key):
            self.ho.write_snapshot_locked(self.tidy.session_seat(self.seat, 'claude', old), 'claude', old,
                                          now=time.time())
        if new:
            self.started(new, 'clear')

    def started(self, sid, source):
        self.tidy._append_ledger_entry(self.seat, {'ts': time.time(), 'harness': 'claude',
                                                   'sid': sid, 'event': 'start', 'source': source})

    def prompted(self, sid):
        with self.tidy.seat_lock(self.seat.key):
            self.tidy.bump_prompt_seq(self.seat, 'claude', sid, time.time())

    def commit(self, lock=None, new='a2'):
        """``new``'s start hook confirms the /clear under the seat lock and adopts what is held."""
        with (lock or self.tidy.seat_lock)(self.seat.key):
            return self.ho._record_locked(self.seat, 'claude', new, 'start', 'clear', time.time())

    def hand_over(self, watches=2):
        self.snapshot()
        row = self.commit()
        self.assertEqual(len(row['steward']['roles']), 1)
        self.assertEqual(len(row['steward']['watches']), watches)

    def open_roles(self):
        return sorted((r['holder']['sid'], tuple(sorted(t['session_id'] for t in r['targets'])))
                      for r in self.ho.resolved_steward_relations())

    def winners(self):
        won = f.fleet_steward._role_winners(
            f.peer_message.read_steward_markers(), list(self.rows),
            f.peer_message.steward_evidence_targets,
            self.ho.resolved_steward_relations(include_released=True))
        return {child[1]: claim[1][1] for child, claim in won.items()}

    def run_as(self, sid, func, args):
        out = io.StringIO()
        with mock.patch.object(self.ps, '_current_session_identity', return_value=(sid, 'claude')), \
                contextlib.redirect_stdout(out):
            rc = func(args)
        return rc, out.getvalue().strip().splitlines()

    def off(self, sid):
        return self.run_as(sid, self.ps.cmd_steward, SimpleNamespace(state='off'))

    def unwatch(self, sid, target):
        return self.run_as(sid, self.ps.cmd_unwatch, SimpleNamespace(target=target))

    def receipts(self):
        return sorted(p.name for p in self.ps._watch_root().glob('*.receipt.json'))

    def settled(self, sid):
        return [c for c in self.check.calls if c[0] == 'settle_session' and c[1][1] == sid]

    def test_resumed_old_id_new_grant_does_not_reclaim_handed_targets(self):
        # A1 handed (x, y) to A2, then resumed in another window and granted
        # again (watch z, then steward on): the handed targets stay A2's.
        self.resumed()
        self.run_as('a1', self.ps.cmd_steward, SimpleNamespace(state='on'))
        self.assertEqual(self.winners(), {'x': 'a2', 'y': 'a2', 'z': 'a1'})
        roles = sorted((r['holder']['sid'],
                        tuple(sorted(t['session_id'] for t in r['targets']
                                     if t['session_id'])))
                       for r in self.ho.resolved_steward_relations())
        self.assertEqual(roles, [('a1', ('z',)), ('a2', ('x', 'y'))])

    def test_same_window_resumed_old_id_new_grant_does_not_reclaim_handed_targets(self):
        self.hand_over()
        self.watch('z', self.seat)
        self.run_as('a1', self.ps.cmd_steward, SimpleNamespace(state='on'))
        self.assertEqual(self.winners(), {'x': 'a2', 'y': 'a2', 'z': 'a1'})
        roles = sorted((r['holder']['sid'],
                        tuple(sorted(t['session_id'] for t in r['targets']
                                     if t['session_id'])))
                       for r in self.ho.resolved_steward_relations())
        self.assertEqual(roles, [('a1', ('z',)), ('a2', ('x', 'y'))])

    def test_resumed_old_id_explicit_new_watch_reclaims_that_target(self):
        # The one way back: a new action by the old ID naming the target
        # again (entry written after the handover) reclaims just that target.
        self.resumed()
        agent = {'harness': 'codex', 'session_id': 'x', 'name': 'x', 'pane': '%x'}
        result = f.peer_message.grant_steward(
            'claude', 'a1', agent, 'watch', '2027-01-01T00:00:00Z',
            source='watch', steward_seat=self.seat2)
        self.assertTrue(result['written'], result)
        self.assertEqual(self.winners(), {'x': 'a1', 'y': 'a2', 'z': 'a1'})

    def test_resumed_old_id_watch_in_other_window_alone_does_not_reclaim(self):
        # 🔴1 (round-2 review): grant in another window rewrites the marker's
        # seat_key, and no `steward on` restore runs to rewrite it back — the
        # handed targets must still not resurrect in resolved relations.
        self.hand_over()
        seat2 = self.tidy.Seat('pane', 'c2' * 8)
        self.watch('z', seat2)
        roles = sorted((r['holder']['sid'],
                        tuple(sorted(t['session_id'] for t in r['targets'] if t['session_id'])))
                       for r in self.ho.resolved_steward_relations())
        self.assertEqual(roles, [('a1', ('z',)), ('a2', ('x', 'y'))])
        self.assertEqual(self.winners(), {'x': 'a2', 'y': 'a2', 'z': 'a1'})

    def test_multi_handover_trim_and_release_payload_agree(self):
        # 🔴2 (round-2 review): A->B->A->C in one generation; x was re-watched
        # by A between the first and last handovers. The fold's trim (which
        # sees only the last successor) and the release-row fold (which sees
        # the whole canonical ledger) must compute the same handed time, or
        # the payload identity written at record time binds nothing.
        import datetime as _dt
        def iso(epoch):
            return _dt.datetime.fromtimestamp(epoch, _dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        me = {'harness': 'claude', 'sid': 'a1'}
        def target(sid, epoch):
            return {'harness': 'codex', 'session_id': sid, 'name': sid, 'kind': 'watch',
                    'source': 'watch', 'ts': iso(epoch)}
        t0, t1, t2, t_mid, t3, t4 = 1700000000, 1700000010, 1700000020, 1700000025, 1700000030, 1700000040
        x0, y0, x2, z4 = target('x', t0), target('y', t0), target('x', t2), target('z', t4)
        edge = lambda frm, to, snap: {'from': frm, 'to': to, 'snapshot_id': snap}
        rel_b = {'generation': 'g1', 'marker_digest': 'd1', 'origin': me,
                 'holder': {'harness': 'claude', 'sid': 'a2'}, 'seat_key': 'seat',
                 'targets': [x0, y0], 'lineage': [edge('a1', 'a2', 's1')]}
        rel_a = {**rel_b, 'holder': me, 'targets': [x2, y0],
                 'lineage': [edge('a1', 'a2', 's1'), edge('a2', 'a1', 's2')]}
        rel_c = {**rel_b, 'holder': {'harness': 'claude', 'sid': 'a3'}, 'targets': [x2, y0],
                 'lineage': [edge('a1', 'a2', 's1'), edge('a2', 'a1', 's2'), edge('a1', 'a3', 's3')]}
        marker = {'generation': 'g2', 'marker_digest': 'd2', 'origin': me, 'holder': me,
                  'seat_key': 'seat', 'targets': [x2, y0, z4], 'lineage': [], 'released': False}
        payload = self.ho._role_identity({**marker, 'targets': [z4]})
        def row(ts, frm, sid, snap, roles):
            return {'event': 'handover', 'ts': ts, 'seat_key': 'seat', 'harness': 'claude',
                    'from': frm, 'sid': sid, 'snapshot_id': snap, 'source': 'clear',
                    'steward': {'roles': roles}}
        rows = [('seat', r) for r in (
            row(t1, 'a1', 'a2', 's1', [rel_b]), row(t_mid, 'a2', 'a1', 's2', [rel_a]),
            row(t3, 'a1', 'a3', 's3', [rel_c]),
            {'event': 'steward-release', 'ts': t4 + 10, 'seat_key': 'seat', 'harness': 'claude',
             'sid': 'a1', 'generation': 'g2', 'role_identity': payload})]
        current, released = self.ho._role_states(rows=rows, marker_relations=[marker])
        marker_identity = (self.ho._role_identity(marker), 'marker')
        self.assertIn(marker_identity, released)
        self.assertEqual([t['session_id'] for t in current[marker_identity]['targets']], ['z'])

    def test_old_id_off_leaves_the_holders_role_and_targets(self):
        self.hand_over()
        before = self.marker_path.read_bytes()
        self.assertEqual(self.off('a1'), (0, ['handed-over holder=claude:a2',
                                              'steward=handed-over holder=claude:a2']))
        self.assertEqual(self.open_roles(), [('a2', ('x', 'y'))])
        self.assertEqual(self.winners(), {'x': 'a2', 'y': 'a2'})
        self.assertEqual(self.marker_path.read_bytes(), before)
        self.assertEqual((self.receipts(), self.settled('a1')), ([], []))

    def test_same_window_resumed_old_id_off_releases_its_own_role(self):
        # A1 handed its role to A2, then the same window resumes A1 (same
        # seat, same native session) and A1 watches z there — its own new
        # role. `steward off` from that same window must release A1's own
        # role, not fail relation-unresolved over the handed-over generation.
        self.hand_over()
        self.watch('z', self.seat)
        self.assertEqual(self.winners(), {'x': 'a2', 'y': 'a2', 'z': 'a1'})
        self.assertEqual(self.off('a1'), (0, ['released', 'steward=off harness=claude session_id=a1']))
        self.assertEqual(self.open_roles(), [('a2', ('x', 'y'))])
        self.assertEqual(self.winners(), {'x': 'a2', 'y': 'a2'})

    def test_two_hop_resumed_old_id_off_releases_only_its_own_role(self):
        # A1 -> A2 -> A3, then A1 resumed in the same window watches z and
        # turns steward off: only A1's own z role may release; A3's role
        # (x, y) must stay open (round-2 review symptom C).
        self.hand_over()
        self.snapshot('a2', 'a3')
        self.commit(new='a3')
        self.watch('z', self.seat)
        self.assertEqual(self.winners(), {'x': 'a3', 'y': 'a3', 'z': 'a1'})
        self.assertEqual(self.off('a1'), (0, ['released', 'steward=off harness=claude session_id=a1']))
        self.assertEqual(self.open_roles(), [('a3', ('x', 'y'))])
        self.assertEqual(self.winners(), {'x': 'a3', 'y': 'a3'})

    def test_release_without_relation_picks_the_held_role_only_when_unique(self):
        # Direct record_steward_release without a relation: the shared
        # selection rule picks the actor's held role when it is unique, and
        # refuses when held candidates are ambiguous.
        self.hand_over()
        self.watch('z', self.seat)
        generation = self.ho.steward_marker_generation(
            __import__('json').loads(self.marker_path.read_text()))
        with self.tidy.seat_lock(self.seat.key):
            self.assertTrue(self.ho.record_steward_release(
                self.seat, 'claude', 'a1', generation))
        self.assertEqual(self.open_roles(), [('a2', ('x', 'y'))])
        me = {'harness': 'claude', 'sid': 'a1'}
        other = {'harness': 'claude', 'sid': 'a2'}
        held = {'holder': me, 'origin': me, 'lineage': []}
        held2 = {'holder': me, 'origin': me, 'lineage': [], 'targets': ['other']}
        predecessor = {'holder': other, 'origin': me, 'lineage': [{'from': 'a1', 'to': 'a2'}]}
        multi_hop = {'holder': {'harness': 'claude', 'sid': 'a3'}, 'origin': me,
                     'lineage': [{'from': 'a1', 'to': 'a2', 'snapshot_id': 's1'},
                                 {'from': 'a2', 'to': 'a3', 'snapshot_id': 's2'}]}
        broken_hop = {'holder': {'harness': 'claude', 'sid': 'a3'}, 'origin': me,
                      'lineage': [{'from': 'a1', 'to': 'a2', 'snapshot_id': 's1'},
                                  {'from': 'a9', 'to': 'a3', 'snapshot_id': 's2'}]}
        self.assertIs(self.ho._release_selection([held, predecessor], 'claude', 'a1'), held)
        self.assertIsNone(self.ho._release_selection([held, held2], 'claude', 'a1'))
        self.assertIsNone(self.ho._release_selection([predecessor], 'claude', 'a1'))
        self.assertIs(self.ho._release_selection([multi_hop], 'claude', 'a1'), multi_hop)
        self.assertIsNone(self.ho._release_selection([broken_hop], 'claude', 'a1'))

    def test_old_id_unwatch_changes_nothing_and_revives_no_holder(self):
        self.hand_over()
        before = self.marker_path.read_bytes()
        self.assertEqual(self.unwatch('a1', 'codex:x'), (0, [
            'steward-target=none harness=codex session_id=x watches=0 marker=kept '
            'reason=handed-over holder=claude:a2']))
        self.assertEqual(self.marker_path.read_bytes(), before)
        self.assertEqual(self.open_roles(), [('a2', ('x', 'y'))])
        self.assertEqual(self.winners(), {'x': 'a2', 'y': 'a2'})
        self.assertEqual(self.receipts(), [])

    def test_the_holders_off_works_as_before(self):
        self.hand_over()
        self.assertEqual(self.off('a2'), (0, ['released', 'steward=off harness=claude session_id=a2']))
        self.assertEqual((self.open_roles(), self.winners()), ([], {}))
        self.assertEqual(len(self.settled('a2')), 1)

    def targets_of(self, sid):
        return set(json.loads(f.peer_message.steward_marker_path('claude', sid).read_text())['targets'])

    def role_state(self):
        """What a refused call must leave as it was: both markers, the roles, Fleet, receipts."""
        a2 = f.peer_message.steward_marker_path('claude', 'a2')
        return (self.marker_path.read_bytes(), a2.exists(), self.open_roles(), self.winners(),
                self.receipts())

    def while_waiting_for_the_seat_lock(self, action):
        """Run ``action`` once, when `release_steward_target` asks for its seat lock."""
        real, seen = self.tidy.seat_lock, []

        def seat_lock(key, **kwargs):
            if not seen and sys._getframe(1).f_code.co_name == 'release_steward_target':
                seen.append(key)
                action()
            return real(key, **kwargs)
        self.addCleanup(lambda: self.assertEqual(seen, [self.seat.key]))
        return mock.patch.object(self.tidy, 'seat_lock', seat_lock)

    def test_successor_unwatch_moves_what_it_keeps_into_its_own_marker(self):
        self.hand_over()
        before = self.marker_path.read_bytes()
        self.assertEqual(self.unwatch('a2', 'codex:x'), (0, [
            'steward-target=released harness=codex session_id=x watches=1 marker=removed']))
        self.assertEqual(self.receipts(), ['x' * 16 + '.receipt.json'])
        self.assertIn('y' * 16, [w['watch_id'] for w in self.ho.resolved_watch_references('claude', 'a2')])
        self.assertEqual(self.targets_of('a2'), {'y'})
        self.assertEqual(self.open_roles(), [('a2', ('y',))])
        self.assertEqual(self.winners(), {'y': 'a2'})
        inherited = [(r['holder']['sid'], r['released']) for r in
                     self.ho.resolved_steward_relations(include_released=True) if r['origin']['sid'] == 'a1']
        self.assertEqual(inherited, [('a2', True)])
        self.assertEqual(self.marker_path.read_bytes(), before)

    def test_after_the_move_the_successor_steers_and_clears_like_any_steward(self):
        self.hand_over()
        self.unwatch('a2', 'codex:x')
        self.watch('z', self.seat, steward='a2')
        self.assertEqual(self.winners(), {'y': 'a2', 'z': 'a2'})
        # y's watch was armed by A1; A2 holds it through the handover and ends it.
        self.assertEqual(self.unwatch('a2', 'codex:y'), (0, [
            'steward-target=released harness=codex session_id=y watches=1 marker=removed']))
        self.assertEqual((self.open_roles(), self.winners()), ([('a2', ('z',))], {'z': 'a2'}))
        self.snapshot('a2', 'a3')
        self.assertEqual(len(self.commit(new='a3')['steward']['roles']), 1)
        self.assertEqual((self.open_roles(), self.winners()), ([('a3', ('z',))], {'z': 'a3'}))
        self.assertEqual(self.unwatch('a2', 'codex:z')[1], [
            'steward-target=none harness=codex session_id=z watches=0 marker=kept '
            'reason=handed-over holder=claude:a3'])

    def test_after_the_move_the_successors_off_releases_its_role(self):
        self.hand_over()
        self.unwatch('a2', 'codex:x')
        self.assertEqual(self.off('a2'), (0, ['released', 'steward=off harness=claude session_id=a2']))
        self.assertFalse(f.peer_message.steward_marker_path('claude', 'a2').exists())
        self.assertEqual((self.open_roles(), self.winners()), ([], {}))
        self.assertEqual(len(self.settled('a2')), 1)

    def test_successor_unwatch_while_its_own_clear_is_booked_changes_nothing(self):
        self.hand_over()
        self.snapshot('a2', 'a3')                     # A2's next /clear booked, not confirmed
        state = self.role_state()
        self.assertEqual(self.unwatch('a2', 'codex:x'), (1, [
            'steward-target=failed harness=codex session_id=x watches=0 marker=kept reason=clear-pending']))
        self.assertEqual(self.role_state(), state)
        self.assertEqual(len(self.commit(new='a3')['steward']['roles']), 1)
        self.assertEqual(self.open_roles(), [('a3', ('x', 'y'))])
        # The same call again, now from the window's confirmed session.
        self.assertEqual(self.unwatch('a3', 'codex:x'), (0, [
            'steward-target=released harness=codex session_id=x watches=1 marker=removed']))
        self.assertEqual((self.open_roles(), self.winners()), ([('a3', ('y',))], {'y': 'a3'}))

    def test_a_clear_booked_while_the_move_waits_for_the_seat_lock_is_refused_under_it(self):
        self.hand_over()
        with self.while_waiting_for_the_seat_lock(lambda: self.snapshot('a2', 'a3')):
            # x's end request was already out; the role it is in stays whole.
            self.assertEqual(self.unwatch('a2', 'codex:x'), (1, [
                'steward-target=failed harness=codex session_id=x watches=1 marker=kept '
                'reason=clear-pending']))
        self.assertFalse(f.peer_message.steward_marker_path('claude', 'a2').exists())
        self.assertEqual((self.open_roles(), self.winners()), ([('a2', ('x', 'y'))], {'x': 'a2', 'y': 'a2'}))
        self.commit(new='a3')
        self.assertEqual(self.unwatch('a3', 'codex:x'), (0, [
            'steward-target=released harness=codex session_id=x watches=0 marker=removed']))
        self.assertEqual((self.open_roles(), self.winners()), ([('a3', ('y',))], {'y': 'a3'}))

    def test_old_id_unwatch_after_its_clear_is_booked_leaves_no_ghost(self):
        self.snapshot()                               # A1's /clear booked, not confirmed
        before = self.marker_path.read_bytes()
        self.assertEqual(self.unwatch('a1', 'codex:x'), (1, [
            'steward-target=failed harness=codex session_id=x watches=0 marker=kept reason=clear-pending']))
        self.assertEqual((self.marker_path.read_bytes(), self.receipts()), (before, []))
        self.assertEqual(len(self.commit()['steward']['roles']), 1)
        self.assertEqual(self.open_roles(), [('a2', ('x', 'y'))])
        self.assertEqual(self.winners(), {'x': 'a2', 'y': 'a2'})

    def test_a_booking_the_steward_prompted_after_no_longer_holds_the_release(self):
        self.hand_over()
        self.snapshot('a2', 'a3')
        self.prompted('a2')                           # A2 went on working: that /clear is not coming
        self.assertEqual(self.unwatch('a2', 'codex:x'), (0, [
            'steward-target=released harness=codex session_id=x watches=1 marker=removed']))
        self.assertEqual((self.open_roles(), self.winners()), ([('a2', ('y',))], {'y': 'a2'}))

    def test_an_ordinary_stewards_stale_booking_lets_unwatch_and_the_panel_off_through(self):
        self.snapshot(new=None)                       # A1's own /clear booked and never confirmed
        self.started('a1', 'resume')                  # A1 came back as itself
        for target in ('x', 'y'):                     # the panel's TURN OFF: each target, then off
            self.assertEqual(self.ps.release_steward_target('claude', 'a1', 'codex', target)['status'],
                             'released')
        self.assertEqual(self.off('a1'), (0, ['released', 'steward=off harness=claude session_id=a1']))
        self.assertEqual((self.open_roles(), self.winners()), ([], {}))

    def test_a_watch_reference_read_failure_answers_failed_and_keeps_the_entry(self):
        before = self.marker_path.read_bytes()
        with mock.patch.object(self.ho, '_watch_states', side_effect=OSError('unreadable')):
            self.assertEqual(self.unwatch('a1', 'codex:x'), (1, [
                'steward-target=failed harness=codex session_id=x watches=0 marker=absent '
                'reason=release-request-failed:OSError']))
        self.assertEqual((self.marker_path.read_bytes(), self.receipts()), (before, []))
        self.assertEqual(self.winners(), {'x': 'a1', 'y': 'a1'})

    def test_a_seat_lock_held_too_long_answers_failed_and_the_same_call_finishes_later(self):
        real, waits = self.tidy.seat_lock, []

        def seat_lock(key, **kwargs):
            if sys._getframe(1).f_code.co_name == 'release_steward_target':
                waits.append(kwargs.get('wait'))
                kwargs['wait'] = 0.2                  # the bound itself, shortened for the test
            return real(key, **kwargs)
        with real(self.seat.key), mock.patch.object(self.tidy, 'seat_lock', seat_lock):
            self.assertEqual(self.unwatch('a1', 'codex:x'), (1, [
                'steward-target=failed harness=codex session_id=x watches=1 marker=failed '
                'reason=marker-write-failed:BlockingIOError']))
        self.assertEqual(waits, [10.0])
        self.assertEqual(self.winners(), {'x': 'a1', 'y': 'a1'})
        self.assertEqual(self.unwatch('a1', 'codex:x'), (0, [
            'steward-target=released harness=codex session_id=x watches=0 marker=removed']))

    def test_the_moved_marker_carries_the_repository_the_census_counts_it_by(self):
        self.hand_over()
        repository = json.loads(self.marker_path.read_text()).get('repository')
        self.assertTrue(repository)
        self.unwatch('a2', 'codex:x')
        self.assertEqual(json.loads(f.peer_message.steward_marker_path('claude', 'a2').read_text())
                         .get('repository'), repository)
        # A2's own row does not name its folder: the census goes by the marker's repository.
        rows = [SimpleNamespace(**{**vars(row), 'cwd': None}) if row.session_id == 'a2' else row
                for row in self.rows]
        holders = f.fleet_steward._repo_holders(
            repository, markers=f.peer_message.read_steward_markers(),
            relations=self.ho.resolved_steward_relations(include_released=True), sessions=rows, agents=())
        self.assertEqual([(h['session_id'], h['basis']) for h in holders], [('a2', 'grant')])

    def test_a_check_that_fails_under_the_lock_is_answered_and_changes_nothing(self):
        self.hand_over()
        real = self.ho.resolved_steward_relations
        for error, watches in ((KeyError, 1), (TypeError, 0)):
            def relations(*args, seat_key=None, **kwargs):
                if seat_key is not None:              # only the read under the seat lock fails
                    raise error('broken')
                return real(*args, **kwargs)
            with mock.patch.object(self.ho, 'resolved_steward_relations', relations):
                self.assertEqual(self.unwatch('a2', 'codex:x'), (1, [
                    f'steward-target=failed harness=codex session_id=x watches={watches} marker=kept '
                    f'reason=release-check-failed:{error.__name__}']))
            self.assertFalse(f.peer_message.steward_marker_path('claude', 'a2').exists())
            self.assertEqual(self.open_roles(), [('a2', ('x', 'y'))])
        self.assertEqual(self.unwatch('a2', 'codex:x'), (0, [
            'steward-target=released harness=codex session_id=x watches=0 marker=removed']))

    def test_a_ledger_read_failure_under_the_lock_is_failed_not_released(self):
        # The read under the seat lock fails inside `resolved_steward_relations` itself
        # (not at its caller): a swallowed failure used to read as an empty ledger, so
        # the release went through and answered `released` while the role stayed.
        self.hand_over()
        real_rows = self.ho._transition_rows

        def rows(seat_key=None):
            if seat_key is not None:                  # only the read under the seat lock fails
                raise OSError('unreadable')
            return real_rows(seat_key)
        with mock.patch.object(self.ho, '_transition_rows', rows):
            self.assertEqual(self.unwatch('a2', 'codex:x'), (1, [
                'steward-target=failed harness=codex session_id=x watches=1 marker=kept '
                'reason=release-check-failed:OSError']))
        self.assertFalse(f.peer_message.steward_marker_path('claude', 'a2').exists())
        self.assertEqual(self.open_roles(), [('a2', ('x', 'y'))])
        self.assertEqual(self.unwatch('a2', 'codex:x'), (0, [
            'steward-target=released harness=codex session_id=x watches=0 marker=removed']))
        self.assertEqual(self.open_roles(), [('a2', ('y',))])

    def test_strict_relations_read_distinguishes_failure_from_an_empty_ledger(self):
        empty = 'e' * 16                              # a seat with no ledger at all
        self.assertEqual(self.ho.resolved_steward_relations(seat_key=empty), [])
        self.assertEqual(self.ho.resolved_steward_relations(seat_key=empty, strict=True), [])
        with mock.patch.object(self.ho, '_transition_rows', side_effect=OSError('unreadable')):
            self.assertEqual(self.ho.resolved_steward_relations(seat_key=empty), [])
            with self.assertRaises(OSError):
                self.ho.resolved_steward_relations(seat_key=empty, strict=True)

    def test_under_the_seat_lock_only_that_seats_ledger_is_read(self):
        self.session('b', self.primary)
        self.watch('w', self.tidy.Seat('pane', 'c2' * 8), steward='b')   # another seat's ledger and role
        self.hand_over()
        real_lock, real_rows, inside, reads = self.tidy.seat_lock, self.ho._seat_transition_rows, [], []

        def seat_lock(key, **kwargs):
            lock = real_lock(key, **kwargs)
            if sys._getframe(1).f_code.co_name != 'release_steward_target':
                return lock

            @contextlib.contextmanager
            def held():
                with lock:
                    inside.append(key)
                    try:
                        yield
                    finally:
                        inside.remove(key)
            return held()

        def rows(st, path, key):
            if inside:
                reads.append(key)
            return real_rows(st, path, key)
        with mock.patch.object(self.tidy, 'seat_lock', seat_lock), \
                mock.patch.object(self.ho, '_seat_transition_rows', rows):
            self.assertEqual(self.unwatch('a2', 'codex:x'), (0, [
                'steward-target=released harness=codex session_id=x watches=1 marker=removed']))
        self.assertEqual(set(reads), {self.seat.key})
        self.assertEqual(self.winners(), {'y': 'a2', 'w': 'b'})

    def test_the_seat_snapshot_a_retire_leaves_its_successor_is_no_pending_clear(self):
        self.assertTrue(self.ho.record_retire_handover('p0', 'claude', 'a1', 'claude', successor_seat=self.seat))
        self.assertEqual(self.ho.read_snapshot(self.seat.key)['from'], {'harness': 'claude', 'sid': 'a1'})
        self.assertEqual(self.unwatch('a1', 'codex:x'), (0, [
            'steward-target=released harness=codex session_id=x watches=1 marker=removed']))
        self.assertEqual(self.winners(), {'y': 'a1'})

    def test_old_id_unwatch_overtaken_by_a_whole_clear_leaves_no_ghost(self):
        before = self.marker_path.read_bytes()
        # x's watch, released and acknowledged by A1 before the /clear booked, is no duty to hand over.
        with self.while_waiting_for_the_seat_lock(lambda: self.hand_over(watches=1)):
            self.assertEqual(self.unwatch('a1', 'codex:x'), (0, [
                'steward-target=none harness=codex session_id=x watches=1 marker=kept '
                'reason=handed-over holder=claude:a2']))
        self.assertEqual(self.marker_path.read_bytes(), before)
        self.assertEqual(self.open_roles(), [('a2', ('x', 'y'))])
        self.assertEqual(self.winners(), {'x': 'a2', 'y': 'a2'})

    def test_a_move_cut_off_before_the_release_loses_no_target_and_the_same_call_finishes_it(self):
        self.hand_over()
        with mock.patch.object(self.ho, 'record_steward_release', side_effect=OSError('killed')):
            self.assertEqual(self.unwatch('a2', 'codex:x'), (1, [
                'steward-target=failed harness=codex session_id=x watches=1 marker=removed '
                'reason=relation-release-failed:OSError']))
        self.assertEqual(self.targets_of('a2'), {'y'})            # the marker came first
        self.assertEqual(self.open_roles(), [('a2', ('x', 'y')), ('a2', ('y',))])
        self.assertEqual(self.winners(), {'x': 'a2', 'y': 'a2'})
        self.assertEqual(self.unwatch('a2', 'codex:x'), (0, [
            'steward-target=released harness=codex session_id=x watches=0 marker=removed']))
        self.assertEqual(self.targets_of('a2'), {'y'})
        self.assertEqual((self.open_roles(), self.winners()), ([('a2', ('y',))], {'y': 'a2'}))

    def test_off_without_a_handover_releases_as_before(self):
        self.assertEqual(self.winners(), {'x': 'a1', 'y': 'a1'})
        self.assertEqual(self.off('a1'), (0, ['released', 'steward=off harness=claude session_id=a1']))
        self.assertFalse(self.marker_path.exists())
        self.assertEqual((self.open_roles(), self.winners()), ([], {}))
        self.assertEqual(len(self.settled('a1')), 1)

    def test_old_id_off_released_before_the_clear_commits_is_not_handed_over(self):
        self.snapshot()
        real = self.ps.peer_message._release_role_relations
        committed = []

        def clear_commits_right_after_the_release(*args, **kwargs):
            answer = real(*args, **kwargs)
            committed.append(self.commit())    # the seat lock is free again
            return answer

        with mock.patch.object(self.ps.peer_message, '_release_role_relations',
                               side_effect=clear_commits_right_after_the_release):
            self.assertEqual(self.off('a1'), (0, ['released', 'steward=off harness=claude session_id=a1']))
        self.assertFalse(((committed[0] or {}).get('steward') or {}).get('roles'))
        self.assertFalse(self.marker_path.exists())
        self.assertEqual((self.open_roles(), self.winners()), ([], {}))

    def test_clear_committed_while_old_off_waits_for_the_seat_lock_leaves_a_holder(self):
        self.snapshot()
        real = self.tidy.seat_lock
        seen = []

        def seat_lock(key, **kwargs):
            caller = sys._getframe(1).f_code.co_name
            if key == self.seat.key and not seen and caller == '_release_role_relations':
                seen.append(self.open_roles())  # off chose A1's role before this lock
                seen.append(self.commit(lock=real))
            return real(key, **kwargs)

        with mock.patch.object(self.tidy, 'seat_lock', seat_lock):
            self.assertEqual(self.off('a1'), (0, ['handed-over holder=claude:a2',
                                                  'steward=handed-over holder=claude:a2']))
        self.assertEqual(seen[0], [('a1', ('x', 'y'))])
        self.assertEqual(len(seen[1]['steward']['roles']), 1)
        self.assertEqual(self.open_roles(), [('a2', ('x', 'y'))])
        self.assertEqual(self.winners(), {'x': 'a2', 'y': 'a2'})
        self.assertTrue(self.marker_path.exists())

    def test_resumed_old_id_unwatch_releases_its_own_target(self):
        self.resumed()
        self.assertEqual(self.unwatch('a1', 'codex:z'), (0, [
            'steward-target=released harness=codex session_id=z watches=1 marker=removed']))
        self.assertEqual(self.receipts(), ['z' * 16 + '.receipt.json'])
        self.assertIn(('a2', ('x', 'y')), self.open_roles())
        self.assertEqual(self.winners(), {'x': 'a2', 'y': 'a2'})

    def test_resumed_old_id_off_closes_its_own_role_and_a_new_watch_opens_again(self):
        self.resumed()
        self.assertEqual(self.off('a1'), (0, ['released', 'steward=off harness=claude session_id=a1']))
        self.assertFalse(self.marker_path.exists())
        self.assertEqual(self.open_roles(), [('a2', ('x', 'y'))])
        self.assertEqual(self.winners(), {'x': 'a2', 'y': 'a2'})
        self.assertEqual(len(self.settled('a1')), 1)
        self.watch('w', self.seat2)           # a fresh generation, not born released
        self.assertEqual(self.open_roles(), [('a1', ('w',)), ('a2', ('x', 'y'))])
        self.assertEqual(self.winners(), {'w': 'a1', 'x': 'a2', 'y': 'a2'})

    def test_without_a_seat_snapshot_the_kept_marker_is_what_names_the_successors_seat(self):
        self.hand_over()
        self.ho._snapshot_path(self.seat.key).unlink()
        saved = self.marker_path.read_bytes()
        self.marker_path.unlink()
        self.assertEqual(self.open_roles(), [])           # removing it would hide A2's role
        self.marker_path.write_bytes(saved)
        self.assertEqual(self.off('a1')[1], ['handed-over holder=claude:a2',
                                             'steward=handed-over holder=claude:a2'])
        self.assertEqual(self.marker_path.read_bytes(), saved)
        self.assertEqual(self.open_roles(), [('a2', ('x', 'y'))])
        self.assertEqual(self.winners(), {'x': 'a2', 'y': 'a2'})

    def test_resumed_old_id_off_removes_a_marker_that_no_longer_names_the_successors_seat(self):
        self.resumed()
        snapshot = self.ho._snapshot_path(self.seat.key)
        saved = snapshot.read_bytes()
        snapshot.unlink()
        # The resumed grant moved A1's marker to seat2, so without seat1's snapshot A2's
        # relation is out of view before the off already; keeping the marker cannot help.
        self.assertEqual(self.open_roles(), [('a1', ('x', 'y', 'z'))])
        self.assertEqual(self.off('a1'), (0, ['released', 'steward=off harness=claude session_id=a1']))
        self.assertFalse(self.marker_path.exists())
        self.assertEqual(self.open_roles(), [])
        snapshot.write_bytes(saved)                         # the seat's own snapshot names it
        self.assertEqual(self.open_roles(), [('a2', ('x', 'y'))])
        self.assertEqual(self.winners(), {'x': 'a2', 'y': 'a2'})


class _TargetClear:
    """Scene 5, the target's side (12-07): a supervised target's /clear keeps it supervised, and
    letting go of the row Fleet shows lets go of the target's old and new IDs together.

    Steward A (claude a1, window b1…) watches target X `--until idle`. X's /clear is confirmed as
    Hearting confirms one: the window's open tidy booking sees the person's /clear, and
    `session_tidy._record_tidy_clear_succession_locked` writes the one succession edge (one writer
    for the three harnesses: Claude and Codex reach it from their `start source=clear` hook, OpenCode
    from its first prompt). Fleet's row for the new session carries the join keys Fleet's own window
    join gives it (`session_tidy.pane_session_aliases` over the window's ledger, live IDs left out),
    and `_role_winners` reads the screen. A steward's own /clear runs the real seat handover
    (`write_snapshot_locked`, then `_record_locked` under the seat lock). The target's native row and
    address are stand-ins; a new watch's observer is recorded, never started."""
    harness = None
    PANE = '%t'
    SOCKETED = False  # the window ledger keyed by the default Herdr server's socket, as a pane's own hooks key it

    def setUp(self):
        self.world()
        self.opened('x', 'startup')
        self.first = self.arm('x')

    def world(self):
        """The window, the target's native stand-ins, the recorded observer and Herdr, Fleet's screen (`_Takeover` too)."""
        f.GrantFixture.setUp(self)
        import dispatch_seat_handover as handover
        import session_tidy as tidy
        import session_tidy_clear as clear
        self.ho, self.tidy, self.booking, self.ps, self.h = handover, tidy, clear, f.peer_steward, self.harness
        self.seat, self.window = tidy.Seat('pane', 'b1' * 8), tidy._pane_seat_of(self.PANE, endpoint=tidy._env_endpoint_scope(
            {'HERDR_SOCKET_PATH': herdr_socket()}) if self.SOCKETED else '')
        for sid in ('a1', 'a2'):
            self.session(sid, self.primary)
        self.root, self.spawned, self.current, self.on_resolve = self.ps._watch_root(), [], 'x', None
        self.root.mkdir(parents=True, exist_ok=True)
        self.ended, self.reads = set(), []

        def lifetime(harness, sid, **kwargs):  # Fleet's liveness: a session with a row of its own is live
            self.reads.append('lifetime')
            return 'ended' if sid in self.ended else 'live' if any(
                (row.harness, row.session_id) == (harness, sid) for row in self.rows) else 'unknown'

        def processes():  # the process table: one native TUI per Fleet row, proving the session it shows
            self.reads.append('processes')
            return [{'harness': row.harness, 'sid': row.session_id, 'pid': PID_BASE + n, 'env': {}, 'binding': None}
                    for n, row in enumerate(self.rows)]
        real = self.ps.subprocess.Popen

        def popen(argv, *args, **kwargs):
            if '__watch-run' not in argv:
                return real(argv, *args, **kwargs)
            self.spawned.append(argv)
            return SimpleNamespace(pid=PID_BASE + len(self.spawned))

        def native(harness, sid, pane=None, server=None, census=None):  # only the target's current session answers
            return {'result': {'agent': {
                'agent': harness, 'agent_status': 'working', 'agent_session': {'value': sid}, 'name': sid,
                'pane_id': self.PANE, 'pid': PID_BASE, 'pid_start': '1', 'pid_namespace': 'ns',
                'cwd': str(self.primary)}}} if (harness, sid) == (self.h, self.current) else None
        fake = self.base / 'fakebin' / 'herdr'  # an isolated Herdr that only records a call: none is made
        fake.parent.mkdir()
        fake.write_text(f'#!/bin/sh\necho "$*" >> {self.base}/herdr.calls\nexit 1\n')
        fake.chmod(0o755)
        self.addCleanup(lambda: self.assertFalse((self.base / 'herdr.calls').exists()))
        for patcher in (mock.patch.object(self.ps.subprocess, 'Popen', side_effect=popen),
                        mock.patch.object(self.ps, 'native_agent', side_effect=native),
                        mock.patch.object(self.ps, 'native_lifetime', side_effect=lifetime),
                        mock.patch('peer_address.native_sessions', side_effect=processes),
                        mock.patch('peer_address.resolve', side_effect=self.resolve),
                        mock.patch.dict(os.environ, {'PATH': f"{fake.parent}{os.pathsep}{os.environ.get('PATH', '')}"})):
            patcher.start()
            self.addCleanup(patcher.stop)
        # The screen's rows are Fleet's rows (`_projection_sessions`, here `self.rows`); a read under the grant lock shows.
        self.locks, real_lock = [], self.ps.peer_message._steward_grant_lock

        @contextlib.contextmanager
        def grant_lock(*args, **kwargs):
            with real_lock(*args, **kwargs):
                self.locks.append(1)
                try:
                    yield
                finally:
                    self.locks.pop()
        f.fleet_steward._projection_sessions.side_effect = lambda: (
            self.reads.append('screen-under-lock' if self.locks else 'screen'), list(self.rows))[1]
        patcher = mock.patch.object(self.ps.peer_message, '_steward_grant_lock', grant_lock)
        patcher.start()
        self.addCleanup(patcher.stop)

    def opened(self, sid, source, before=None):
        """<harness>:<sid> starts in the target window (its hook's ledger row) and Fleet lists it,
        in place of ``before``'s row when one is named."""
        self.tidy.record_event(self.window, self.h, sid, 'start', source=source, cwd=str(self.primary),
                               now=time.time())
        self.rows[:] = [row for row in self.rows if row.session_id != before]
        live = {(row.harness, row.session_id) for row in self.rows}
        self.rows.append(SimpleNamespace(harness=self.h, session_id=sid, cwd=str(self.primary), session_aliases=[
            old for old in self.tidy.pane_session_aliases(self.h, sid, self.PANE, str(self.primary), endpoint=self.window.endpoint)
            if (self.h, old) not in live]))
        self.current = sid

    def resolve(self, target, **kwargs):
        hook, self.on_resolve = self.on_resolve, None
        if hook:
            hook()
        harness, sid = target.split(':', 1)
        return {'harness': harness, 'session_id': sid, 'pane': self.PANE}, None

    def arm(self, sid, steward='a1', pane=None, harness='claude', key=None, seated=True):
        """``steward`` (a ``harness`` session) watches <harness>:<sid> from its window (none unless ``seated``), as `watch
        --until idle` armed it; its watch ID is made of ``key`` (else ``sid``)."""
        watch_id, seat = ((key or sid) * 16)[:16], self.seat if seated else None
        agent = {'harness': self.h, 'session_id': sid, 'name': sid, 'pane': pane or self.PANE}
        self.ps._watch_paths(watch_id, self.root).arm.write_text(json.dumps({
            'schema_version': 1, 'watch_id': watch_id, 'target': f'{self.h}:{sid}', 'server': 'default',
            'armed_ts': f.TS, 'refs': [], 'until': ['idle'], 'timeout': 3600000, 'wake': 'hook',
            'wake_requested': 'auto', 'steward': {'harness': harness, 'session_id': steward, 'project': 'alpha'},
            'steward_seat': seat and seat.as_dict(), 'agent': agent}))
        result = f.peer_message.grant_steward(harness, steward, agent, 'watch', f.TS, source='watch', steward_seat=seat)
        self.assertTrue(result['written'], result)
        return watch_id

    def clear(self, old, new):
        """<harness>:<old>'s /clear makes <new> in its window, confirmed by the window's booking."""
        self.booking._write_reservation({
            'schema': 1, 'nonce': 'n-' + new, 'status': 'reserved', 'created': time.time() - 5,
            'seat': self.window.as_dict(), 'harness': self.h, 'sid': old,
            'observed': {'sid': new, 'harness': self.h, 'at': time.time()}})
        self.opened(new, 'clear', before=old)
        with self.tidy.seat_lock(self.window.key):
            self.assertTrue(self.tidy._record_tidy_clear_succession_locked(self.window, self.h, new, time.time()))
        self.assertEqual(self.ho.chain_end(self.h, old), (new, 'successor'))
        self.assertIn(old, self.rows[-1].session_aliases)

    def replaced(self, watch_id):
        """The watch ends as its observer ends one whose target's session changed in place."""
        arm = json.loads(self.ps._watch_paths(watch_id, self.root).arm.read_text())
        self.assertTrue(self.ps._settle_terminal_watch_if_unobserved(
            watch_id, arm, self.root, reason_override='session-replaced'))
        return self.receipt(watch_id)

    def receipt(self, watch_id):
        return json.loads(self.ps._watch_paths(watch_id, self.root).receipt.read_text())

    def open_watches(self):
        return [(watch_id, arm['steward']['session_id'], arm['agent']['session_id'], arm['until'], arm['wake'],
                 arm.get('wake_requested'), arm['timeout'], (arm['steward_seat'] or {}).get('key'), arm.get('followed_from'))
                for watch_id, arm in self.ps._watch_entries(self.root)
                if not self.ps._watch_ending(self.ps._watch_paths(watch_id, self.root))]

    def followed(self, steward='a1', target='x2', after=None):
        """The open watch on ``target`` is the follow of ``after`` (the first watch), for ``steward``
        and as that one was armed; its hook wake rides the courier. Its observer was started for it."""
        (watch_id, *rest), = [watch for watch in self.open_watches() if watch[2] == target]
        self.assertEqual(rest, [steward, target, ['idle'], 'none', 'auto', 3600000, self.seat.key, after or self.first])
        argv = self.spawned[-1]
        self.assertEqual([argv[argv.index(flag) + 1] for flag in (
            '--watch-id', '--expected-session-id', '--steward-session-id', '--until', '--timeout')],
            [watch_id, target, steward, 'idle', '3600000'])
        return watch_id

    def targets_of(self, sid):
        path = f.peer_message.steward_marker_path('claude', sid)
        return set(json.loads(path.read_text())['targets']) if path.exists() else None

    def winners(self):
        won = f.fleet_steward._role_winners(
            f.peer_message.read_steward_markers(), list(self.rows), f.peer_message.steward_evidence_targets,
            self.ho.resolved_steward_relations(include_released=True))
        return {child[1]: claim[1][1] for child, claim in won.items()}

    def unwatch(self, sid, target):
        out = io.StringIO()
        with mock.patch.object(self.ps, '_current_session_identity', return_value=(sid, 'claude')), \
                contextlib.redirect_stdout(out):
            rc = self.ps.cmd_unwatch(SimpleNamespace(target=target))
        return rc, out.getvalue().strip().splitlines()

    def released(self, target, watches):
        return (0, [f'steward-target=released harness={self.h} session_id={target} watches={watches} marker=removed'])

    def recover(self, sid, watch_id):
        """`rearm` with a live observer, then `steward on`: both re-mark open watches."""
        with mock.patch.object(self.ps, '_current_session_identity', return_value=(sid, 'claude')), \
                mock.patch.object(self.ps, '_ensure_steward_runner'), \
                mock.patch.object(self.ps, '_watcher_present', return_value=True), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.ps.cmd_rearm(SimpleNamespace(watch_id=watch_id)), 0)
            self.assertEqual(self.ps.cmd_steward(SimpleNamespace(state='on')), 0)

    def test_1_the_watch_goes_on_with_the_successor_for_its_steward_and_fleet_shows_it(self):
        self.clear('x', 'x2')
        self.assertEqual(self.winners(), {'x2': 'a1'})       # Fleet joined X's entry to X2 already
        with mock.patch.object(self.ps, '_steward_seat', side_effect=AssertionError('the seat is given')):
            receipt = self.replaced(self.first)
        self.assertEqual((receipt['state'], receipt['successor_session_id']), ('session-replaced', 'x2'))
        self.followed()
        self.assertEqual((self.targets_of('a1'), self.winners()), ({'x2'}, {'x2': 'a1'}))

    def test_2_unwatch_of_the_new_id_lets_both_ids_and_its_watch_go_for_good(self):
        self.clear('x', 'x2')
        self.replaced(self.first)
        follow = self.followed()
        self.assertEqual(self.unwatch('a1', f'{self.h}:x2'), self.released('x2', 1))
        self.assertEqual(self.receipt(follow)['reason'], 'target-released')
        self.assertEqual((self.targets_of('a1'), self.open_watches(), self.winners()), ({'-'}, [], {}))
        self.recover('a1', follow)
        self.assertEqual((self.targets_of('a1'), self.open_watches(), self.winners()), ({'-'}, [], {}))

    def test_3a_a_release_right_after_the_old_watch_ended_leaves_nothing_to_follow(self):
        self.clear('x', 'x2')
        real, answers = self.ps._prepare_watch_notice, []

        def notice(*args, **kwargs):  # the old receipt is written; the follow has not begun
            real(*args, **kwargs)
            answers.append(self.unwatch('a1', f'{self.h}:x2'))
        with mock.patch.object(self.ps, '_prepare_watch_notice', side_effect=notice):
            self.replaced(self.first)
        self.assertEqual(answers, [self.released('x2', 0)])
        self.assertEqual((self.spawned, self.open_watches(), self.targets_of('a1'), self.winners()),
                         ([], [], {'-'}, {}))

    def released_during_the_follow(self, moment, rounds):
        """After ``rounds`` - 1 followed /clears, the next one's follow meets the steward's `unwatch` of
        the new ID at ``moment``: ``resolve`` (the follow reads its target: no arm yet, so only its
        grant, asked under the grant lock, can refuse it) or ``grant`` (its arm is written)."""
        ids, watch_id = ['x', 'x2', 'x3'][:rounds + 1], self.first
        for old, new in zip(ids, ids[1:-1]):
            self.clear(old, new)
            self.replaced(watch_id)
            watch_id = self.followed(target=new, after=watch_id)
        self.clear(ids[-2], ids[-1])
        answers, real = [], self.ps._mark_observed

        def unwatch():
            answers.append(self.unwatch('a1', f'{self.h}:{ids[-1]}'))

        def grant(*args, **kwargs):
            unwatch()
            return real(*args, **kwargs)
        self.on_resolve = unwatch if moment == 'resolve' else None
        with mock.patch.object(self.ps, '_mark_observed', side_effect=grant if moment == 'grant' else real):
            self.replaced(watch_id)
        follow = self.spawned[-1][self.spawned[-1].index('--watch-id') + 1]
        self.assertEqual((len(self.spawned), answers), (rounds, [self.released(ids[-1], int(moment == 'grant'))]))
        self.assertEqual(self.receipt(follow)['reason'], 'target-released')
        self.assertEqual((self.targets_of('a1'), self.open_watches(), self.winners()), ({'-'}, [], {}))
        self.recover('a1', follow)
        self.assertEqual((self.targets_of('a1'), self.open_watches(), self.winners()), ({'-'}, [], {}))

    def test_3b_a_release_while_the_follow_reads_its_target_refuses_its_grant(self):
        self.released_during_the_follow('resolve', 1)

    def test_3c_a_release_after_the_follows_arm_ends_it(self):
        self.released_during_the_follow('grant', 1)

    def test_3d_the_second_clear_too_refuses_a_follow_a_release_got_ahead_of(self):
        self.released_during_the_follow('resolve', 2)

    def test_3e_the_second_clear_too_ends_a_follow_a_release_caught(self):
        self.released_during_the_follow('grant', 2)

    def test_4_an_end_without_a_confirmed_successor_follows_nowhere(self):
        # Another session opened in X's window: Fleet's window join shows it in X's place; no edge.
        self.opened('y', 'startup', before='x')
        self.assertEqual((self.rows[-1].session_aliases, self.ho.chain_end(self.h, 'x')), (['x'], ('x', 'self')))
        self.assertEqual(self.winners(), {'y': 'a1'})
        self.assertNotIn('successor_session_id', self.replaced(self.first))
        # A retire hands X's work to Z2 in another window: not a /clear lineage.
        self.session('z', self.primary, harness=self.h)
        retired = self.arm('z')
        self.ho.record_retire_handover('z', self.h, 'z2', self.h, successor_seat=self.tidy.Seat('pane', 'd4' * 8))
        self.assertEqual(self.ho.chain_end(self.h, 'z'), ('z', 'self'))
        self.assertNotIn('successor_session_id', self.replaced(retired))
        # A closed window ends its session.
        self.session('w', self.primary, harness=self.h)
        closed = self.arm('w')
        arm = json.loads(self.ps._watch_paths(closed, self.root).arm.read_text())
        self.ps._settle_terminal_watch_if_unobserved(closed, arm, self.root, reason_override='pane-exited')
        self.assertEqual((self.receipt(closed)['state'], self.spawned, self.open_watches()), ('pane-exited', [], []))
        # The window join still lets the steward take the row Fleet shows off (design §5).
        self.assertEqual(self.unwatch('a1', f'{self.h}:y'), self.released('y', 0))
        self.assertEqual(self.targets_of('a1'), {'z', 'w'})

    def cut(self, reason, ended=('x', 'a1'), **seen):
        """Every window is gone (a reboot, a move to another server): X was last seen idle, or as ``seen``."""
        self.ps._write_json_atomic(self.ps._watch_paths(self.first, self.root).observation,
                                   {'watch_id': self.first, **(seen or {'observed_status': 'idle'})})
        self.current, self.ended = None, set(ended)
        arm = json.loads(self.ps._watch_paths(self.first, self.root).arm.read_text())
        self.ps._settle_terminal_watch_if_unobserved(self.first, arm, self.root, reason_override=reason)
        self.assertEqual((self.receipt(self.first)['state'], self.open_watches()), (reason, []))
        self.assertFalse(self.ps._watch_paths(self.first, self.root).ack.exists())

    def steward_clear(self):
        """A1's own /clear in its window, confirmed: A2 holds its role and its watch."""
        with self.tidy.seat_lock(self.seat.key):
            self.ho.write_snapshot_locked(self.tidy.session_seat(self.seat, 'claude', 'a1'), 'claude', 'a1',
                                          now=time.time())
        self.tidy._append_ledger_entry(self.seat, {'ts': time.time(), 'harness': 'claude', 'sid': 'a2',
                                                   'event': 'start', 'source': 'clear'})
        with self.tidy.seat_lock(self.seat.key):
            row = self.ho._record_locked(self.seat, 'claude', 'a2', 'start', 'clear', time.time())
        self.assertEqual((len(row['steward']['roles']), len(row['steward']['watches'])), (1, 1))

    def reopened(self, sid, harness=None):
        if sid == 'x':
            self.current = 'x'
        self.ended.discard(sid)
        with mock.patch.object(self.ps.peer_obligations, 'ensure_normal_runner') as runner:
            self.ps.session_reopened(harness or self.h, sid)
        return runner.called

    def test_4b_a_watch_a_closed_session_ended_goes_on_once_both_are_open_again(self):
        # Whichever window opens last brings it back, on the target's process of now; its end is no news then.
        for reason, order in (('session-ended', ('a1', 'x')), ('steward-exited', ('x', 'a1'))):
            with self.subTest(reason=reason), self.marked('turn-now'):
                self.cut(reason)
                harnesses = {'x': self.h, 'a1': 'claude'}
                self.assertFalse(self.reopened(order[0], harnesses[order[0]]))
                self.assertEqual(self.open_watches(), [])
                self.assertTrue(self.reopened(order[1], harnesses[order[1]]))
                (again, *rest), = self.open_watches()
                self.assertEqual(rest, ['a1', 'x', ['idle'], 'none', 'auto', 3600000, self.seat.key, self.first])
                arm = json.loads(self.ps._watch_paths(again, self.root).arm.read_text())
                self.assertEqual((arm['agent']['pid'], arm['target']), (PID_BASE, f'{self.h}:x'))
                self.assertEqual(json.loads(self.ps._watch_paths(self.first, self.root).ack.read_text())['carrier'],
                                 'session-reopened')
                self.reopened('x')                      # opened once more: the one watch stands
                self.assertEqual([watch[0] for watch in self.open_watches()], [again])
                self.first = again                      # and a second reboot carries that one on

    def test_4c_a_target_reopened_before_its_old_watch_is_settled_goes_on_as_it_settles(self):
        arm = json.loads(self.ps._watch_paths(self.first, self.root).arm.read_text())
        self.reopened('x')                              # no receipt yet: nothing to carry on
        self.assertEqual([watch[0] for watch in self.open_watches()], [self.first])
        with mock.patch.object(self.ps.peer_obligations, 'ensure_normal_runner'):
            self.ps._settle_terminal_watch_if_unobserved(self.first, arm, self.root, reason_override='session-ended')
        self.assertEqual([watch[-1] for watch in self.open_watches()], [self.first])

    def marked(self, turn):
        """The target's native row carries ``turn``, its latest turn's mark."""
        native = self.ps.native_agent.side_effect

        def row(*args, **kwargs):
            found = native(*args, **kwargs)
            return found and {'result': {'agent': {**found['result']['agent'], 'turn_mark': turn}}}
        return mock.patch.object(self.ps, 'native_agent', side_effect=row)

    def test_4d_only_an_end_with_nothing_untold_is_quiet(self):
        # Cut at work, or its turn's end not told yet: the turn it was armed at stays, and the end is told.
        for seen, quiet in (({'observed_status': 'working'}, False), ({'observed_status': 'idle'}, True), (
                {'observed_status': 'idle', 'native_wait': {'state': 'result', 'agent_state': 'idle'}}, False)):
            with self.subTest(seen=seen):
                path = self.ps._watch_paths(self.first, self.root).arm
                path.write_text(json.dumps({**json.loads(path.read_text()), 'initial_turn': 'armed-turn'}))
                self.cut('session-ended', **seen)
                with self.marked('turn-now'):
                    self.reopened('a1', 'claude')
                    self.reopened('x')
                (again, *_rest), = self.open_watches()
                self.assertEqual(json.loads(self.ps._watch_paths(again, self.root).arm.read_text())['initial_turn'],
                                 'turn-now' if quiet else 'armed-turn')
                self.assertEqual(self.ps._watch_paths(self.first, self.root).ack.exists(), quiet)
                self.first = again

    def test_4e_a_target_let_go_stays_unwatched(self):
        self.cut('session-ended')
        self.assertEqual(self.unwatch('a1', f'{self.h}:x')[0], 0)
        self.reopened('a1', 'claude')
        self.assertFalse(self.reopened('x'))
        self.assertEqual(self.open_watches(), [])

    def test_4f_a_later_watch_that_told_its_turn_leaves_the_older_one_ended(self):
        self.cut('session-ended')
        self.ended = set()
        later = self.ps._watch_paths(self.arm('x', key='n'), self.root)
        later.arm.write_text(json.dumps({**json.loads(later.arm.read_text()), 'until': [], 'armed_ts': '2099-01-01T00:00:00Z'}))
        self.ps._write_json_atomic(later.receipt, {'watch_id': 'n' * 16, 'state': 'idle'})
        self.assertFalse(self.reopened('x'))
        self.assertEqual(self.open_watches(), [])

    def test_4g_a_steward_that_cleared_before_the_reboot_has_its_watch_back(self):
        for order in (('a2', 'x'), ('x', 'a2')):
            with self.subTest(order=order):
                if order[0] == 'a2':
                    self.steward_clear()
                self.cut('session-ended', ended={'x', 'a1', 'a2'})
                harnesses = {'x': self.h, 'a2': 'claude'}
                self.assertFalse(self.reopened(order[0], harnesses[order[0]]))
                self.assertTrue(self.reopened(order[1], harnesses[order[1]]))
                (again, *rest), = self.open_watches()
                self.assertEqual(rest[:2], ['a2', 'x'])
                self.first = again

    def test_4h_the_steward_asking_again_brings_its_own_carrier(self):
        self.cut('session-ended')
        self.reopened('a1', 'claude')
        self.reopened('x')
        (again, *_rest), = self.open_watches()
        path, out = self.ps._watch_paths(again, self.root).arm, io.StringIO()
        with mock.patch.object(self.ps, '_current_session_identity', return_value=('a1', 'claude')), \
                mock.patch.object(self.ps, '_steward_seat', return_value=self.seat.as_dict()), \
                mock.patch.object(self.ps, '_caller_is_claude', return_value=True), \
                mock.patch.object(self.ps, '_watcher_present', return_value=True), contextlib.redirect_stdout(out):
            self.ps.cmd_watch(SimpleNamespace(target=f'{self.h}:x', until=['idle'], timeout=3600000, ref=[], wake='auto',
                                              rearmed_from=None, rearm_count=0))
        self.assertIn('state=already-armed', out.getvalue())
        self.assertIn('parent_next=end-turn', out.getvalue())
        self.assertEqual(json.loads(path.read_text())['wake'], 'hook')      # the hook arms from this line

    @contextlib.contextmanager
    def on_the_other_server(self):
        """A state of its own; the steward sits there in window w9:p9."""
        there = self.base / 'there'
        window = self.tidy._pane_seat_of('w9:p9', endpoint='')

        def processes():
            return [{'harness': row.harness, 'sid': row.session_id, 'pid': PID_BASE + n, 'binding': None,
                     'env': {'HERDR_PANE_ID': 'w9:p9'} if row.harness == 'claude' else {}}
                    for n, row in enumerate(self.rows)]
        with mock.patch.dict(os.environ, {'AGENT_PEER_LEDGER_ROOT': str(there / 'peer-state'),
                                          'XDG_STATE_HOME': str(there / 'xdg-state')}), \
                mock.patch.object(self, 'root', there / 'peer-state/peer-watches'), mock.patch.object(self, 'seat', window), \
                mock.patch('peer_address.native_sessions', side_effect=processes):
            yield

    def files(self):
        return sorted(path.name for path in self.root.iterdir() if not path.name.endswith(('.lock', '.log')))

    def test_4i_a_watch_goes_on_on_the_server_both_sessions_moved_to_and_comes_back(self):
        steward, target = ('claude', 'a1'), (self.h, 'x')
        for reason in ('steward-exited', 'session-ended'):       # whichever window closed first
            with self.subTest(reason=reason), self.marked('turn-now'):
                self.cut(reason)
                self.assertIsNone(self.ps.supervision_of(('claude', 'a2'), {steward, target}))
                self.assertIsNone(self.ps.supervision_of(steward, {('claude', 'a2')}))       # its target did not move
                role = json.loads(json.dumps(self.ps.supervision_of(steward, {target})))
                with self.on_the_other_server(), mock.patch.object(self.ps.peer_obligations, 'ensure_normal_runner'):
                    self.ps.supervision_arrives(role)
                    self.assertEqual((self.targets_of('a1'), self.open_watches()), ({'x'}, []))
                    self.reopened('a1', 'claude')
                    self.assertTrue(self.reopened('x'))
                    (again, *rest), = self.open_watches()
                    # Its end wakes the steward in the window it has there.
                    self.assertEqual(rest, ['a1', 'x', ['idle'], 'none', 'auto', 3600000, self.seat.key, self.first])
                    self.ps.supervision_arrives(role)            # told again: nothing twice
                    self.assertEqual([watch[0] for watch in self.open_watches()], [again])
                self.assertEqual(self.targets_of('a1'), {'x'})   # until then it is all here still
                for _twice in range(2):
                    self.ps.supervision_left(role)
                    self.assertIsNone(self.targets_of('a1'))
                    self.assertEqual([name for name in self.files() if not name.endswith('.ack.json')], [])
                self.assertIsNone(self.ps.supervision_of(steward, {target}))
                self.current = None
                self.ended = {'x', 'a1'}
                with self.on_the_other_server():
                    back = self.ps.supervision_of(steward, {target})     # its open watch ends as it is asked for
                    self.assertEqual([arm['watch_id'] for arm, _receipt in back['watches']], [again])
                    self.ps.supervision_left(back)
                    self.assertIsNone(self.targets_of('a1'))
                    self.assertEqual([name for name in self.files() if not name.endswith('.ack.json')], [])
                with mock.patch.object(self.ps, '_seat_of_now', return_value=self.seat.as_dict()):
                    self.ps.supervision_arrives(back)
                    self.assertFalse(self.reopened('x'))
                    self.assertTrue(self.reopened('a1', 'claude'))
                (watch, *rest), = self.open_watches()
                self.assertEqual(rest[:2] + rest[-2:], ['a1', 'x', self.seat.key, again])
                self.assertEqual(self.targets_of('a1'), {'x'})
                self.first = watch

    def test_4j_a_steward_that_cleared_moves_with_what_it_took_over_and_may_clear_again_there(self):
        self.steward_clear()
        self.cut('session-ended', ended={'x', 'a1', 'a2'})
        self.session('y', self.primary, harness=self.h)
        self.arm('y', steward='a2')                              # one of its own, which stays
        role = self.ps.supervision_of(('claude', 'a2'), {(self.h, 'x')})
        with self.on_the_other_server(), mock.patch.object(self.ps.peer_obligations, 'ensure_normal_runner'), self.marked('turn-now'):
            self.ps.supervision_arrives(role)
            self.reopened('a2', 'claude')
            self.assertTrue(self.reopened('x'))
            (_again, *rest), = self.open_watches()
            self.assertEqual((rest[:2], self.targets_of('a2')), (['a2', 'x'], {'x'}))
            snapshot = self.ho.collect_snapshot_steward(self.seat, 'claude', 'a2')      # what its next /clear hands on
            self.assertEqual((len(snapshot['roles']), len(snapshot['watches'])), (1, 1))
        self.ps.supervision_left(role)
        self.assertEqual({entry['session_id'] for row in f.peer_message.open_roles_of('claude', 'a2')
                          for entry in row['targets']}, {'y'})
        self.assertIsNone(self.ps.supervision_of(('claude', 'a2'), {(self.h, 'x')}))

    def test_4j2_an_old_and_a_new_steward_each_move_with_their_own_watch(self):
        for mover, watch in (('a1', 'k' * 16), ('a2', 'x' * 16)):
            with self.subTest(mover=mover):
                test = type(self)()
                test.setUp()
                try:
                    test.steward_clear()                         # A2 took over the first watch; A1, open again, has one of its own
                    test.arm('x', key='k')
                    test.current, test.ended = None, {'a1', 'a2', 'x'}
                    for watch_id in ('x' * 16, 'k' * 16):
                        self.assertTrue(test.ps.settle_steward_exited_watch(watch_id))
                    role = test.ps.supervision_of(('claude', mover), {(self.h, 'x')})
                    self.assertEqual([(arm['watch_id'], arm['steward']['session_id']) for arm, _receipt in role['watches']], [(watch, mover)])
                finally:
                    test.doCleanups()

    def test_4k_a_target_that_cleared_goes_under_its_id_of_now(self):
        self.clear('x', 'x2')                                    # its watch has not followed yet: the entry names X
        self.assertEqual(self.targets_of('a1'), {'x'})
        self.ended = {'a1', 'x', 'x2'}
        self.rows[:] = [row for row in self.rows if row.session_id != 'x2']
        self.current = None
        arm = json.loads(self.ps._watch_paths(self.first, self.root).arm.read_text())
        self.ps._settle_terminal_watch_if_unobserved(self.first, arm, self.root, reason_override='steward-exited')
        role = self.ps.supervision_of(('claude', 'a1'), {(self.h, 'x2')})
        self.assertEqual([entry['session_id'] for entry in role['targets']], ['x2'])
        self.assertEqual([(arm['target'], arm['agent']['session_id']) for arm, _receipt in role['watches']], [(f'{self.h}:x2', 'x2')])
        with self.on_the_other_server(), self.marked('turn-now'):
            self.ps.supervision_arrives(role)
            self.session('x2', self.primary, harness=self.h)
            self.reopened('a1', 'claude')
            self.current = 'x2'
            self.assertTrue(self.reopened('x2'))
            (again, *rest), = self.open_watches()
            self.assertEqual((rest[:2], self.targets_of('a1')), (['a1', 'x2'], {'x2'}))
            self.assertEqual(json.loads(self.ps._watch_paths(again, self.root).arm.read_text())['initial_turn'], 'turn-now')
        self.ps.supervision_left(role)
        self.assertEqual((self.targets_of('a1'), [name for name in self.files() if not name.endswith('.ack.json')]), (None, []))

    def test_4l_an_old_id_on_its_own_row_is_not_the_new_one_that_moves(self):
        self.clear('x', 'x2')
        second = self.arm('x2')
        self.x_opened_again()                                    # A supervises both, X in another window
        self.x2_window_closed()
        self.current = None
        self.ended.add('a1')
        role = self.ps.supervision_of(('claude', 'a1'), {(self.h, 'x2')})
        self.assertEqual(([entry['session_id'] for entry in role['targets']], [arm['watch_id'] for arm, _receipt in role['watches']]),
                         (['x2'], [second]))
        self.ps.supervision_left(role)
        for _again in range(2):                                  # X is no part of X2's move, then or at the same command again
            self.assertEqual((self.targets_of('a1'), [watch[0] for watch in self.open_watches()], self.winners()),
                             ({'x'}, [self.first], {'x': 'a1'}))
            self.assertIsNone(self.ps.supervision_of(('claude', 'a1'), {(self.h, 'x2')}))

    def cleared_and_opened_again(self, *targets):
        """X's /clear made X2, and X runs again in a window of its own; A1's list and watches name ``targets`` alone."""
        self.clear('x', 'x2')
        second = self.arm('x2')
        self.x_opened_again()
        for sid in {'x', 'x2'} - set(targets):
            self.assertEqual(self.unwatch('a1', f'{self.h}:{sid}')[0], 0)
            if sid == 'x':                                       # (the panel's release by an old ID takes the new one too)
                second = self.arm('x2', key='n') if 'x2' not in (self.targets_of('a1') or ()) else second
        self.assertEqual((self.targets_of('a1'), self.winners()), (set(targets), {sid: 'a1' for sid in targets}))
        return {'x': self.first, 'x2': second}

    def goes(self, *moved):
        """A1 and ``moved`` close here and go: ``(who stays on its list here, whom an unended watch or one that can go
        on is of here, the list there, the watches there)``."""
        self.rows[:] = [row for row in self.rows if row.session_id not in moved]
        self.current = None
        self.ended |= {'a1', *moved}
        role = self.ps.supervision_of(('claude', 'a1'), {(self.h, sid) for sid in moved})
        there = None, []
        if role:
            with self.on_the_other_server():
                self.ps.supervision_arrives(role)
                there = self.targets_of('a1'), sorted(arm['agent']['session_id'] for _id, arm in self.ps._watch_entries(self.root))
            self.ps.supervision_left(role)
        return (self.targets_of('a1'), sorted(arm['agent']['session_id'] for watch_id, arm in self.ps._watch_entries(self.root)
                                              if self.receipt_reason(watch_id) != 'target-released'), *there)

    def receipt_reason(self, watch_id):
        return (self.ps._read_json(self.ps._watch_paths(watch_id, self.root).receipt) or {}).get('reason')

    def test_4m_the_new_id_that_stays_is_not_the_old_one_that_moves(self):
        self.cleared_and_opened_again('x2')
        self.assertEqual(self.goes('x'), ({'x2'}, ['x2'], None, []))

    def test_4n_of_an_old_and_a_new_id_each_goes_as_itself(self):
        for moved, answer in ((('x',), ({'x2'}, ['x2'], {'x'}, ['x'])), (('x2',), ({'x'}, ['x'], {'x2'}, ['x2'])),
                              (('x', 'x2'), (None, [], {'x', 'x2'}, ['x', 'x2']))):
            with self.subTest(moved=moved):
                test = type(self)()
                test.setUp()
                try:
                    test.cleared_and_opened_again('x', 'x2')
                    self.assertEqual(test.goes(*moved), answer)
                finally:
                    test.doCleanups()

    def test_4o_an_id_that_ended_goes_with_the_end_of_its_lineage(self):
        self.clear('x', 'x2')
        self.clear('x2', 'x3')                                   # the list and the watch still name X
        self.assertEqual((self.targets_of('a1'), self.goes('x2', 'x3')), ({'x'}, (None, [], {'x3'}, ['x3'])))

    def test_5_after_the_stewards_own_clear_its_successor_holds_the_follow_and_lets_it_go(self):
        self.steward_clear()
        self.clear('x', 'x2')
        self.replaced(self.first)
        self.followed(steward='a2')
        self.assertEqual((self.targets_of('a2'), self.winners()), ({'x2'}, {'x2': 'a2'}))
        self.assertEqual(self.unwatch('a2', f'{self.h}:x2'), self.released('x2', 1))
        self.assertEqual((self.targets_of('a2'), self.open_watches(), self.winners()), ({'-'}, [], {}))
        self.assertEqual([(r['holder']['sid'], r['released']) for r in self.ho.resolved_steward_relations(
            include_released=True) if r['origin']['sid'] == 'a1'], [('a2', True)])

    def test_6_a_second_clear_follows_again_with_no_new_supervisor_or_check(self):
        repository = f.fleet_steward.repository_for_session('claude', 'a1', sessions=list(self.rows))

        def census():  # a1 is open (the limit counts only sessions seen open)
            with mock.patch.object(f.fleet_steward, 'session_liveness', return_value='live'):
                seen = f.fleet_steward.repo_supervision(repository_key=repository, sessions=list(self.rows), agents=())
            return seen['counted'], [holder['session_id'] for holder in seen['holders']]
        before = census()
        self.clear('x', 'x2')
        self.replaced(self.first)
        second = self.followed()
        self.clear('x2', 'x3')
        self.replaced(second)
        self.followed(target='x3', after=second)
        self.assertEqual((self.targets_of('a1'), self.winners()), ({'x3'}, {'x3': 'a1'}))
        self.assertEqual((before, census()), ((1, ['a1']), (1, ['a1'])))
        self.assertEqual({call[1][:2] for call in self.check.calls if call[0] == 'register'}, {('claude', 'a1')})
        self.assertEqual(self.unwatch('a1', f'{self.h}:x3'), self.released('x3', 1))
        self.assertEqual((self.targets_of('a1'), self.open_watches(), self.winners()), ({'-'}, [], {}))

    def test_7_without_a_clear_watches_end_and_targets_go_one_by_one_as_before(self):
        self.session('y', self.primary, harness=self.h)
        other = self.arm('y')
        arm = json.loads(self.ps._watch_paths(other, self.root).arm.read_text())
        self.ps._settle_terminal_watch_if_unobserved(other, arm, self.root, reason_override='watch-deadline')
        self.assertEqual((self.receipt(other)['state'], self.spawned), ('timeout', []))
        self.assertEqual(self.unwatch('a1', f'{self.h}:x'), self.released('x', 1))
        self.assertEqual((self.targets_of('a1'), self.open_watches(), self.winners()), ({'y'}, [], {'y': 'a1'}))


    # -- review round 1 of #2205 (12-07) ---------------------------------------------------------------------

    def runner_replaced(self, watch_id, successor='x2'):
        """The runner pass saw the target's /clear: the watch's end request names its successor."""
        paths = self.ps._watch_paths(watch_id, self.root)
        self.ps._publish_observation(paths, {
            'schema_version': self.ps._WATCH_SCHEMA, 'watch_id': watch_id, 'state': 'terminal_pending',
            'reason': 'session-replaced', 'server': 'default',
            'native_wait': {'state': 'result', 'terminal_reason': 'session-replaced', 'successor_session_id': successor},
            'agent': {'harness': self.h, 'session_id': 'x', 'pane': self.PANE}})

    def between_the_release_passes(self, action):
        """Run ``action`` once, at the end of the release's first pass (outside its locks)."""
        real, fired = self.ps._launch_entries_of, []

        def between(*args, **kwargs):
            if not fired:
                fired.append(True)
                action()
            return real(*args, **kwargs)
        self.addCleanup(lambda: self.assertEqual(fired, [True]))
        return mock.patch.object(self.ps, '_launch_entries_of', side_effect=between)

    def last_follow(self):
        return self.spawned[-1][self.spawned[-1].index('--watch-id') + 1]

    def assert_let_go(self, answer, watches, follow):
        """(가): the release wins over a follow armed between its passes, now and after recovery."""
        self.assertEqual((answer, self.receipt(follow)['reason']), (self.released('x2', watches), 'target-released'))
        self.assertEqual((self.targets_of('a1'), self.open_watches(), self.winners()), ({'-'}, [], {}))
        self.recover('a1', follow)
        self.assertEqual((self.targets_of('a1'), self.open_watches(), self.winners()), ({'-'}, [], {}))

    def test_8a_a_follow_armed_between_the_release_passes_ends_with_it_runner_path(self):
        self.clear('x', 'x2')
        self.runner_replaced(self.first)  # ending already: the first pass leaves it to its observer
        with self.between_the_release_passes(lambda: self.replaced(self.first)):  # which settles and follows
            answer = self.unwatch('a1', f'{self.h}:x2')
        self.assert_let_go(answer, 1, self.last_follow())

    def test_8b_a_follow_the_observer_sets_off_while_the_release_runs_ends_with_it(self):
        self.clear('x', 'x2')
        paths = self.ps._watch_paths(self.first, self.root)
        held = os.open(paths.lock, os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(held, fcntl.LOCK_EX)  # the live observer, which already chose session-replaced
        arm = json.loads(paths.arm.read_text())

        def observer():
            self.ps._write_terminal_watch_receipt(self.first, arm, 'session-replaced')
            os.close(held)
        with self.between_the_release_passes(observer):
            answer = self.unwatch('a1', f'{self.h}:x2')
        self.assertEqual(self.receipt(self.first)['reason'], 'session-replaced')
        self.assert_let_go(answer, 2, self.last_follow())

    def test_8c_under_its_locks_the_release_reads_the_lineage_again(self):
        self.clear('x', 'x2')
        self.runner_replaced(self.first)

        def meanwhile():  # X2 clears to X3, and the old watch's follow goes to the end of the lineage
            self.clear('x2', 'x3')
            self.replaced(self.first)
            self.followed(target='x3')
        with self.between_the_release_passes(meanwhile):
            answer = self.unwatch('a1', f'{self.h}:x2')
        self.assert_let_go(answer, 1, self.last_follow())

    def test_9_a_successor_that_cleared_again_before_the_receipt_is_followed_to_the_end(self):
        self.clear('x', 'x2')
        self.runner_replaced(self.first)
        self.clear('x2', 'x3')
        self.assertEqual(self.replaced(self.first)['successor_session_id'], 'x2')
        self.followed(target='x3')
        self.assertEqual((self.targets_of('a1'), self.winners()), ({'x3'}, {'x3': 'a1'}))

    def x_opened_again(self):
        """X opened again in another window (Codex `resume`, an OpenCode session reopened): a row of
        its own, so Fleet leaves it out of X2's join keys and shows both."""
        self.rows[-1].session_aliases.remove('x')
        self.rows.append(SimpleNamespace(harness=self.h, session_id='x', cwd=str(self.primary), session_aliases=[]))
        self.assertEqual(self.winners(), {'x': 'a1', 'x2': 'a1'})

    def test_10a_a_live_old_id_stays_when_the_new_one_goes_and_no_follow_brings_the_new_one_back(self):
        self.clear('x', 'x2')
        second = self.arm('x2')
        self.x_opened_again()
        self.assertEqual(self.unwatch('a1', f'{self.h}:x2'), self.released('x2', 1))
        self.assertEqual((self.targets_of('a1'), [w[0] for w in self.open_watches()], self.winners()),
                         ({'x'}, [self.first], {'x': 'a1'}))
        self.assertEqual(self.receipt(second)['reason'], 'target-released')
        self.replaced(self.first)  # a late end of X's watch names X2: X's own entry does not hold X2
        self.assertEqual((self.spawned, self.targets_of('a1'), self.winners()), ([], {'x'}, {'x': 'a1'}))

    def test_10b_a_live_old_id_goes_alone(self):
        self.clear('x', 'x2')
        second = self.arm('x2')
        self.x_opened_again()
        self.assertEqual(self.unwatch('a1', f'{self.h}:x'), (0, [
            f'steward-target=released harness={self.h} session_id=x watches=1 marker=removed']))
        self.assertEqual((self.targets_of('a1'), [w[0] for w in self.open_watches()], self.winners()),
                         ({'x2'}, [second], {'x2': 'a1'}))

    def test_11_a_target_clearing_again_and_again_keeps_one_entry_and_pushes_no_other_out(self):
        self.session('y', self.primary, harness=self.h)
        other = self.arm('y', pane='%y')
        path = f.peer_message.steward_marker_path('claude', 'a1')
        marker = json.loads(path.read_text())
        marker['targets']['y']['ts'] = '2000-01-01T00:00:00Z'  # Y, the oldest entry, is the first the cap drops
        marker['targets']['x']['start_ts'] = '2001-01-01T00:00:00Z'  # A started X
        marker['targets'].update({f'z{n}': {'harness': self.h, 'session_id': f'z{n}', 'kind': 'watch', 'source': 'watch',
                                            'ts': f'2002-01-01T00:00:{n:02d}Z'} for n in range(30)})  # 32 entries now
        path.write_text(json.dumps(marker))
        watch_id, ids = self.first, ['x', 'x2', 'x3', 'x4']
        for old, new in zip(ids, ids[1:]):
            self.clear(old, new)
            self.replaced(watch_id)
            watch_id = self.followed(target=new, after=watch_id)
        targets = json.loads(path.read_text())['targets']
        self.assertEqual((len(targets), 'y' in targets, 'x4' in targets, targets['x4'].get('start_ts')),
                         (32, True, True, '2001-01-01T00:00:00Z'))
        self.assertEqual(([w[0] for w in self.open_watches() if w[2] == 'y'], self.winners()),
                         ([other], {'y': 'a1', 'x4': 'a1'}))

    def wake_of_the_follow(self, wake, requested):
        """The first watch armed with ``wake`` and ``wake_requested``: the follow's two, and whether
        the notice of its receipt rides the courier (its observer's settlement, here a timeout)."""
        paths = self.ps._watch_paths(self.first, self.root)
        paths.arm.write_text(json.dumps({**json.loads(paths.arm.read_text()), 'wake': wake, 'wake_requested': requested}))
        self.clear('x', 'x2')
        self.replaced(self.first)
        follow = self.last_follow()
        arm = json.loads(self.ps._watch_paths(follow, self.root).arm.read_text())
        queued = []
        with mock.patch('peer_steward_watch._queue_watch_notice', side_effect=lambda ref, a: queued.append(a['watch_id'])):
            self.ps._settle_terminal_watch_if_unobserved(follow, arm, self.root, reason_override='watch-deadline')
        return (arm['wake'], arm['wake_requested']), queued == [follow]

    def test_12a_a_hook_wake_rode_the_stewards_own_call_so_the_follow_rides_the_courier(self):
        self.assertEqual(self.wake_of_the_follow('hook', 'auto'), (('none', 'auto'), True))

    def test_12b_a_codex_queue_wake_is_kept(self):
        self.assertEqual(self.wake_of_the_follow('queue', 'auto'), (('queue', 'auto'), True))

    def test_12c_an_opencode_plugin_wake_is_kept_and_its_sweep_carries_it(self):
        self.assertEqual(self.wake_of_the_follow('opencode', 'auto'), (('opencode', 'auto'), False))

    def test_12d_a_panel_watchs_courier_wake_is_kept(self):
        self.assertEqual(self.wake_of_the_follow('none', 'auto'), (('none', 'auto'), True))

    def test_12e_a_watch_armed_with_wake_none_stays_quiet(self):
        self.assertEqual(self.wake_of_the_follow('none', 'none'), (('none', 'none'), False))

    def test_13_no_follow_for_a_steward_whose_session_ended(self):
        self.ended.add('a1')
        self.clear('x', 'x2')
        self.replaced(self.first)
        self.assertEqual((self.spawned, self.open_watches(), self.targets_of('a1')), ([], [], {'x'}))
        self.assertNotIn('screen', self.reads)  # an early out asks the screen (Herdr) nothing

    def test_14_the_stewards_own_watch_settling_the_old_one_sets_off_no_follow_waiting_on_its_seat(self):
        self.clear('x', 'x2')  # the old `--until idle` watch's observer is gone; A arms `--until done` itself
        started = time.monotonic()
        with contextlib.redirect_stdout(io.StringIO()):
            rc = self.ps.cmd_watch(SimpleNamespace(
                target=f'{self.h}:x2', until=['done'], timeout=3600000, ref=[], wake='hook', rearmed_from=None,
                rearm_count=0, steward_identity=('a1', 'claude', 'alpha'), steward_seat=self.seat.as_dict()))
        self.assertLess(time.monotonic() - started, 5)
        self.assertNotIn('screen', self.reads)
        self.assertEqual((rc, self.receipt(self.first)['reason']), (0, 'session-replaced'))
        self.assertEqual([(w[2], w[3]) for w in self.open_watches()], [('x2', ['done'])])


    # -- review round 2 of #2205 (12-08) ---------------------------------------------------------------------

    def test_15a_one_process_keeping_the_old_id_open_beside_the_new_is_one_target(self):
        """(X1) The target's process keeps X's rollout open beside X2's (Codex after /new or resume): the liveness
        reader calls X live, but X has no row of its own (that process proves X2). The follow goes on, and
        letting go of X2 takes X along."""
        self.clear('x', 'x2')
        fixture = self.ps.native_lifetime
        with mock.patch.object(self.ps, 'native_lifetime',
                               side_effect=lambda h, s, **k: 'live' if (h, s) == (self.h, 'x') else fixture(h, s, **k)):
            self.replaced(self.first)
            follow = self.followed()
            self.assertEqual(self.unwatch('a1', f'{self.h}:x2'), self.released('x2', 1))
        self.assertEqual((self.receipt(follow)['reason'], self.targets_of('a1'), self.open_watches(), self.winners()),
                         ('target-released', {'-'}, [], {}))

    def test_15b_the_real_liveness_reader_with_both_codex_rollouts_open_changes_nothing(self):
        """(X1b) The real reader, both rollouts open: X and X2 both `live`; the follow and the release still hold."""
        if self.h != 'codex':
            self.skipTest('a Codex process keeps an old rollout open')
        import peer_steward_native as native
        fixture = self.ps.native_lifetime
        self.clear('x', 'x2')
        with mock.patch('fleet.collectors.codex.open_rollout_sessions',
                        return_value={'complete': True, 'open': frozenset({'x', 'x2'})}), \
                mock.patch.object(self.ps, 'native_lifetime', side_effect=lambda h, s, **k: (
                    native.native_lifetime(h, s, **k) if h == 'codex' else fixture(h, s, **k))):
            self.assertEqual((native.native_lifetime('codex', 'x'), native.native_lifetime('codex', 'x2')), ('live', 'live'))
            self.replaced(self.first)
            self.followed()
            self.assertEqual(self.unwatch('a1', 'codex:x2'), self.released('x2', 1))
        self.assertEqual((self.targets_of('a1'), self.open_watches(), self.winners()), ({'-'}, [], {}))

    def test_16_a_follow_and_a_release_read_the_screen_once_and_never_under_a_lock(self):
        self.clear('x', 'x2')
        self.reads.clear()
        self.replaced(self.first)  # the holder's lifetime, and one screen for the pre-check and the grant's admit
        self.followed()
        self.assertEqual(sorted(self.reads), ['lifetime', 'screen'])
        self.reads.clear()
        self.assertEqual(self.unwatch('a1', f'{self.h}:x2'), self.released('x2', 1))
        self.assertEqual(self.reads, ['screen'])  # before the locks; under them, the lineage only

    # -- review round 3 of #2205 (12-08): the screen's rows decide, whatever a process proves ---------------------

    def proving_nothing(self, *sids):
        """The processes holding ``sids`` prove no session of their own (a Codex TUI on y that resumed X keeps y's
        rollout too; Claude under another `CLAUDE_CONFIG_DIR`; OpenCode started with only `--session`)."""
        return mock.patch('peer_address.native_sessions', return_value=[
            {'harness': row.harness, 'sid': '' if row.session_id in sids else row.session_id, 'pid': PID_BASE + n,
             'env': {}, 'binding': None} for n, row in enumerate(self.rows)])

    def test_17a_an_old_id_the_screen_draws_in_another_window_stays_when_the_new_one_goes(self):
        self.clear('x', 'x2')
        second = self.arm('x2')
        self.x_opened_again()
        with self.proving_nothing('x', 'x2'):  # (R2c) the screen draws X on its own row all the same
            self.assertEqual(self.unwatch('a1', f'{self.h}:x2'), self.released('x2', 1))
        self.assertEqual((self.targets_of('a1'), [w[0] for w in self.open_watches()], self.winners(),
                          self.receipt(second)['reason']), ({'x'}, [self.first], {'x': 'a1'}, 'target-released'))

    def test_17b_and_goes_alone(self):
        self.clear('x', 'x2')
        second = self.arm('x2')
        self.x_opened_again()
        with self.proving_nothing('x'):  # (R2d)
            self.assertEqual(self.unwatch('a1', f'{self.h}:x'), (0, [
                f'steward-target=released harness={self.h} session_id=x watches=1 marker=removed']))
        self.assertEqual((self.targets_of('a1'), [w[0] for w in self.open_watches()], self.winners()),
                         ({'x2'}, [second], {'x2': 'a1'}))

    def herdr_silent(self, *registered):
        """Herdr does not answer: Fleet's rows are the registry's alone, without join keys, for ``registered``."""
        return mock.patch.object(f.fleet_steward, '_projection_sessions', side_effect=lambda: [
            SimpleNamespace(harness=row.harness, session_id=row.session_id, cwd=row.cwd)
            for row in self.rows if row.session_id in registered])

    def test_18a_without_herdr_a_confirmed_clear_still_follows_and_lets_go_by_its_lineage(self):
        self.clear('x', 'x2')
        with self.herdr_silent('x2'):
            self.replaced(self.first)
            follow = self.followed()
            self.assertEqual(self.unwatch('a1', f'{self.h}:x2'), self.released('x2', 1))
        self.assertEqual((self.receipt(follow)['reason'], self.targets_of('a1'), self.open_watches()),
                         ('target-released', {'-'}, []))

    def test_18b_without_herdr_a_registered_old_id_open_elsewhere_stays_and_an_unregistered_one_folds(self):
        self.clear('x', 'x2')
        second = self.arm('x2')
        self.x_opened_again()
        with self.herdr_silent('x', 'x2'):  # the registry has X's own row: as on the screen
            self.assertEqual(self.unwatch('a1', f'{self.h}:x2'), self.released('x2', 1))
        self.assertEqual((self.targets_of('a1'), [w[0] for w in self.open_watches()]), ({'x'}, [self.first]))
        self.arm('x2')  # (its watch is the one already let go above; X's watch is still open)
        with self.herdr_silent('x2'):  # the registry lacks X: X folds into X2, so letting go of X2 takes X too
            self.assertEqual(self.unwatch('a1', f'{self.h}:x2'), self.released('x2', 1))
        self.assertEqual((self.targets_of('a1'), self.open_watches(), self.receipt(self.first)['reason']),
                         ({'-'}, [], 'target-released'))


    # -- redesign review (12-08): a row of its own is the screen's, whatever became of the successor's -------------

    def x2_window_closed(self):
        self.rows[:] = [row for row in self.rows if row.session_id != 'x2']
        self.ended.add('x2')

    def test_19a_an_old_id_on_its_own_row_stays_when_the_new_ones_window_is_gone(self):
        """(A N1 · B S1) X opened again in another window, X2's window closed: the screen shows {X: a1}."""
        self.clear('x', 'x2')
        second = self.arm('x2')
        self.x_opened_again()
        self.x2_window_closed()
        self.assertEqual(self.winners(), {'x': 'a1'})
        self.assertEqual(self.unwatch('a1', f'{self.h}:x2'), self.released('x2', 1))
        self.assertEqual((self.targets_of('a1'), [w[0] for w in self.open_watches()], self.winners(),
                          self.receipt(second)['reason']), ({'x'}, [self.first], {'x': 'a1'}, 'target-released'))

    def test_19b_without_herdr_an_old_id_the_registry_shows_stays_though_the_new_one_is_unregistered(self):
        """(A N2 · B S4)"""
        self.clear('x', 'x2')
        self.arm('x2')
        self.x_opened_again()
        with self.herdr_silent('x'):
            self.assertEqual(self.unwatch('a1', f'{self.h}:x2'), self.released('x2', 1))
        self.assertEqual((self.targets_of('a1'), [w[0] for w in self.open_watches()]), ({'x'}, [self.first]))

    def test_19c_a_lineage_moving_between_the_passes_folds_no_old_id_on_its_own_row(self):
        """(A N3) X2 clears to X3 between the release's passes; X keeps its own row: X2 goes, X stays supervised."""
        self.clear('x', 'x2')
        self.arm('x2')
        self.x_opened_again()
        with self.between_the_release_passes(lambda: self.clear('x2', 'x3')):
            self.assertEqual(self.unwatch('a1', f'{self.h}:x2'), self.released('x2', 1))
        self.assertEqual((self.targets_of('a1'), [w[0] for w in self.open_watches()], self.winners()),
                         ({'x'}, [self.first], {'x': 'a1'}))

    def test_19d_no_follow_moves_an_old_id_on_its_own_row_onto_a_new_one_without_a_row(self):
        """(A N5b · B S3) X opened again in another window; X2 alive but drawn without an ID. X's watch ends
        `session-replaced` naming X2: X keeps its entry and stays supervised."""
        self.clear('x', 'x2')
        self.rows[:] = [row for row in self.rows if row.session_id != 'x2']
        self.rows += [SimpleNamespace(harness=self.h, session_id=None, cwd=str(self.primary), session_aliases=[]),
                      SimpleNamespace(harness=self.h, session_id='x', cwd=str(self.primary), session_aliases=[])]
        self.replaced(self.first)
        self.assertEqual((self.spawned, self.targets_of('a1'), self.winners()), ([], {'x'}, {'x': 'a1'}))

    def test_19e_herdr_still_naming_the_cleared_window_by_the_old_id_is_one_target(self):
        """The lag: Herdr still draws the target's window as X, and that row joins X2 (its window join)."""
        self.clear('x', 'x2')
        self.rows[-1] = SimpleNamespace(harness=self.h, session_id='x', cwd=str(self.primary), session_aliases=['x2'])
        self.assertEqual(self.winners(), {'x': 'a1'})
        self.replaced(self.first)
        follow = self.followed()
        self.assertEqual(self.unwatch('a1', f'{self.h}:x2'), self.released('x2', 1))
        self.assertEqual((self.receipt(follow)['reason'], self.targets_of('a1'), self.open_watches()),
                         ('target-released', {'-'}, []))

    def test_20_a_panel_save_reads_the_screen_once_per_harness(self):
        self.clear('x', 'x2')
        self.arm('x2')
        self.x_opened_again()
        self.reads.clear()
        screens = {}  # what the panel's SAVE or OFF hands each release
        answers = [self.ps.release_steward_target('claude', 'a1', self.h, sid, screens=screens)['status'] for sid in ('x2', 'x')]
        self.assertEqual((answers, self.reads.count('screen'), self.targets_of('a1')), (['released'] * 2, 1, {'-'}))


    # -- closure round r2 (12-08): only a confirmed successor in a row's join keys folds that row ------------------

    def x_ran_in_another_window(self):
        self.tidy.record_event(self.tidy._pane_seat_of('%o', endpoint=self.window.endpoint), self.h, 'x', 'start', source='startup',
                               cwd=str(self.primary), now=time.time() - 300)

    def x2_reopened_where_x_once_ran(self):
        """After X -> X2 -> X3 in %t, X2 is opened again in %o, where X once ran: Fleet's window join gives X2's row
        there X (an earlier ID), never X3, and leaves the now live X2 out of X3's row. The screen draws X2 and X3."""
        cwd = str(self.primary)
        self.tidy.record_event(self.tidy._pane_seat_of('%o', endpoint=''), self.h, 'x2', 'start', source='resume', cwd=cwd,
                               now=time.time())
        live = {(row.harness, row.session_id) for row in self.rows} | {(self.h, 'x2')}
        joins = [sid for sid in self.tidy.pane_session_aliases(self.h, 'x2', '%o', cwd, endpoint='') if (self.h, sid) not in live]
        self.rows[-1].session_aliases.remove('x2')
        self.rows.append(SimpleNamespace(harness=self.h, session_id='x2', cwd=cwd, session_aliases=joins))
        self.assertEqual((joins, self.rows[-2].session_id), (['x'], 'x3'))

    def test_21a_an_earlier_id_in_a_reopened_rows_window_join_keeps_that_row_its_own(self):
        """(r2 EARLIER-NF) Letting go of X3 leaves X2, back on its own row in %o, with its watch (as on main). X, on
        no row of its own and ending at X3, goes with X3."""
        self.x_ran_in_another_window()
        self.clear('x', 'x2')
        self.clear('x2', 'x3')
        self.arm('x3')
        self.x2_reopened_where_x_once_ran()
        second = self.arm('x2', pane='%o')
        self.assertEqual(self.winners(), {'x2': 'a1', 'x3': 'a1'})
        self.assertEqual(self.unwatch('a1', f'{self.h}:x3'), self.released('x3', 2))
        self.assertEqual((self.targets_of('a1'), [w[0] for w in self.open_watches()], self.winners()),
                         ({'x2'}, [second], {'x2': 'a1'}))

    def test_21b_no_follow_takes_a_reopened_row_on_to_the_successor(self):
        """(r2 EARLIER-FOLLOW) X2's watch ends `session-replaced` naming X3 while X2 is back on its own row in %o:
        no follow; X2 keeps its entry and its row on the screen (as on main)."""
        self.x_ran_in_another_window()
        self.clear('x', 'x2')
        self.replaced(self.first)
        second = self.followed()
        self.clear('x2', 'x3')
        self.x2_reopened_where_x_once_ran()
        spawned = len(self.spawned)
        self.replaced(second)
        self.assertEqual((len(self.spawned) - spawned, self.targets_of('a1'), self.open_watches(), self.winners()),
                         (0, {'x2'}, [], {'x2': 'a1'}))

    def test_21c_a_panels_shared_screen_read_before_a_clear_still_lets_go_of_the_row_it_drew(self):
        """(r2 🟡1) The SAVE read the screen with X on its row; X then cleared and its watch followed to X2. Its
        release of X on that same screen takes X2 along: X ended its lineage when the screen was read."""
        screens = {self.h: self.ps._live_keys(self.h)}  # what an earlier release of the same SAVE read
        self.clear('x', 'x2')
        self.replaced(self.first)
        follow = self.followed()
        with mock.patch.object(self.tidy, '_env_endpoint_scope', return_value='another-endpoint'):  # no window join
            answer = self.ps.release_steward_target('claude', 'a1', self.h, 'x', screens=screens)
        self.assertEqual((answer['status'], answer['watches'], answer['marker']), ('released', 1, 'removed'))
        self.assertEqual((self.receipt(follow)['reason'], self.targets_of('a1'), self.open_watches(), self.winners()),
                         ('target-released', {'-'}, [], {}))


    # -- merged with #2202 (12-08): a /clear follow is no new choice; a watch keeps the target's own server ----------

    def check_for(self, holder):
        """#2202's real check, carrier and notice records for ``holder`` (`UnwatchTest.real_check`)."""
        return UnwatchTest.real_check(self, state='done', holder=('claude', holder))

    def test_22a_a_clear_follow_takes_no_waiting_check_notice_back_and_a_new_choice_still_does(self):
        check = self.check_for('a1')
        self.clear('x', 'x2')
        check.register()
        old = check.waiting_notice()
        self.replaced(self.first)  # the steward's target went on as X2: no new choice
        self.followed()
        self.assertEqual((check.real._notice_record('a1', old)['state'], check.delivered()), ('pending', 1))
        check.register()
        old = check.waiting_notice()
        self.session('y', self.primary, harness=self.h)
        self.arm('y', pane='%y')  # the steward does choose a new target: the notice waiting is taken back
        self.assertEqual((check.real._notice_record('a1', old)['state'], check.delivered()), ('rejected', 0))

    def test_22b_a_follow_held_by_the_stewards_successor_through_its_role_is_no_new_choice_either(self):
        with self.tidy.seat_lock(self.seat.key):
            self.ho.write_snapshot_locked(self.tidy.session_seat(self.seat, 'claude', 'a1'), 'claude', 'a1', now=time.time())
        self.tidy._append_ledger_entry(self.seat, {'ts': time.time(), 'harness': 'claude', 'sid': 'a2',
                                                   'event': 'start', 'source': 'clear'})
        with self.tidy.seat_lock(self.seat.key):
            self.ho._record_locked(self.seat, 'claude', 'a2', 'start', 'clear', time.time())
        check = self.check_for('a2')
        self.clear('x', 'x2')
        check.register()
        old = check.waiting_notice()
        self.replaced(self.first)  # A2 holds X by A1's role, with no entry of its own yet
        self.followed(steward='a2')
        self.assertEqual((check.real._notice_record('a2', old)['state'], check.delivered()), ('pending', 1))

    def test_22c_a_watch_without_a_server_option_keeps_the_server_its_target_runs_on(self):
        """#2202 R2b through the real `cmd_watch`: the target was started with `--herdr-session work`; a watch
        given no option still records `work` from the target's own environment, so the launch entry takes
        the ID (one entry) and the waiting check notice stays and goes once."""
        check = self.check_for('a1')
        name, sid = 'started', 'sid-work'
        self.PANE, self.current = 'w1:p7', sid
        self.session(sid, self.primary, harness=self.h)
        identity = mock.patch.object(self.ps, '_current_session_identity', return_value=('a1', 'claude'))
        with identity, mock.patch.object(self.ps, '_HERDR_SESSION', 'work'), mock.patch.object(self.ps, '_record'):
            self.ps._mark_started(SimpleNamespace(kind=self.h, name=name, pane=self.PANE, cwd=str(self.primary),
                                                  start_request={}), '', 'bypass')
        path = f.peer_message.steward_marker_path('claude', 'a1')
        self.assertEqual(json.loads(path.read_text())['targets'][name]['server'], 'work')
        check.register()
        old = check.waiting_notice()
        native = self.ps.native_agent  # the fixture's native row, with the server the target's environment names
        with identity, mock.patch.object(self.ps, '_HERDR_SESSION', None), contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.object(self.ps, 'native_agent', side_effect=lambda *a, **k: (lambda row: row and {
                    'result': {'agent': {**row['result']['agent'], 'server': 'work'}}})(native(*a, **k))):
            self.assertEqual(self.ps.cmd_watch(self.ps.build_parser().parse_args(['watch', f'{self.h}:{sid}'])), 0)
        targets = json.loads(path.read_text())['targets']
        self.assertEqual((check.real._notice_record('a1', old)['state'], check.delivered()), ('pending', 1))
        self.assertEqual(([key for key in (name, sid) if key in targets], targets[sid].get('server')), ([sid], 'work'))


    # -- a person's /clear with no booking (12-08, design C): the window's join names the successor -------------------

    def new_id(self, sid):
        """A new session's ID in its harness's own shape: OpenCode's reader checks its `ses_` form."""
        return 'ses_' + sid if self.h == 'opencode' else sid

    def armed_on_its_process(self, **opencode_parents):
        """The first watch as `watch` arms it on the target's process (pid, birth), its observer waiting on the runner;
        that process proves what `runs` names. ``opencode_parents``: OpenCode's own session rows, <sid>=<parent ID>."""
        import peer_address
        paths = self.ps._watch_paths(self.first, self.root)
        arm = json.loads(paths.arm.read_text())
        arm['agent'].update(pid=TARGET_PID, pid_start='1', pid_namespace='ns')
        paths.arm.write_text(json.dumps({**arm, 'observer_protocol': 3}))
        self.ps._write_json_atomic(paths.observation, {
            'schema_version': 1, 'watch_id': self.first, 'state': 'waiting', 'reason': 'native-watch-runner-owned',
            'server': 'default', 'agent': {key: arm['agent'][key] for key in ('harness', 'session_id', 'pane')}})
        fixture, self.proves = peer_address.native_sessions, ('x', False, False)
        self.enterContext(mock.patch.object(peer_address, '_service_hosted', side_effect=lambda pid: self.proves[1]))
        self.enterContext(mock.patch.object(peer_address, 'native_sessions', side_effect=lambda: [
            *(row for row in fixture() if row['sid'] != self.proves[0]),  # its Fleet row's process is the target's
            *({'harness': self.h, 'sid': self.proves[0], 'pid': pid, 'env': {'TMUX_PANE': pane}, 'binding': None}
              for pid, pane in ((TARGET_PID, self.PANE), (TARGET_PID + 1, '%o'))[:1 + self.proves[2]])]))
        if self.h == 'opencode':
            import sqlite3
            import opencode_runtime
            path = opencode_runtime.opencode_db_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            with contextlib.closing(sqlite3.connect(path)) as db, db:
                db.execute('CREATE TABLE session (id TEXT, directory TEXT, time_created INTEGER, time_updated INTEGER, '
                           'parent_id TEXT)')
                db.executemany('INSERT INTO session VALUES (?, ?, 1, 1, ?)', [
                    (sid, str(self.primary), parent) for sid, parent in opencode_parents.items()])

    def runs(self, sid, *, service=False, elsewhere=False):
        """The target's process now proves <harness>:<sid>, its own window value the target's window (a process a
        native service started has none of its own: Codex's shared daemon); ``elsewhere``: another window's too."""
        self.proves = (sid, service, elsewhere)

    def runner_pass(self):
        """One shared-runner pass over the first watch; then its end is settled as its observer settles one."""
        arm = json.loads(self.ps._watch_paths(self.first, self.root).arm.read_text())
        self.ps._publish_watch_readiness(self.ps.peer_obligations.ObligationStore(), {
            'watch_root': self.root, 'watches': [(self.first, arm)]}, read_context=None, incarnation='plain-clear')
        self.ps._settle_terminal_watch_if_unobserved(self.first, arm, self.root)

    def observed_role(self, steward='a1'):
        """#2202's real check over a Claude steward's role (`_observe_role`: Fleet's registry rows, Fleet's liveness)."""
        spec = importlib.util.spec_from_file_location('steward_check', Path(__file__).with_name('steward_check.py'))
        real = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(real)
        with mock.patch.object(real, '_session_liveness', side_effect=lambda h, s, *a, **k: self.ps.native_lifetime(h, s)):
            return [(t['name'], t['session_id'], t['liveness']) for t in real._observe_role('claude', steward)['targets']]

    def assert_followed_to(self, sid):
        """The old watch ended `session-replaced` naming <sid>, the follow stands on it, and the marker, the screen and
        the check all name <sid> alone."""
        self.assertEqual((self.receipt(self.first)['state'], self.receipt(self.first)['successor_session_id']),
                         ('session-replaced', sid))
        self.followed(target=sid)
        self.assertEqual((self.targets_of('a1'), self.winners(), self.observed_role()),
                         ({sid}, {sid: 'a1'}, [(sid, sid, 'live')]))

    def assert_not_followed(self, why):
        """Unconfirmed for ``why`` (the observation's one word): no receipt, no follow, A1's marker as it was."""
        observation = self.ps._read_json(self.ps._watch_paths(self.first, self.root).observation)
        self.assertEqual((observation['reason'], observation.get('unconfirmed'),
                          self.ps._watch_paths(self.first, self.root).receipt.exists(), self.spawned, self.targets_of('a1')),
                         ('target-session-changed-unconfirmed', why, False, [], {'x'}))

    def test_23a_a_persons_clear_with_no_booking_goes_on_with_the_new_session(self):
        new = self.new_id('x2')
        self.armed_on_its_process(**{new: None})
        self.opened(new, 'clear', before='x')  # its hook's start row: no booking, so no succession edge
        self.runs(new)
        self.assertEqual((self.ho.chain_end(self.h, 'x'), self.winners()), (('x', 'self'), {new: 'a1'}))
        self.runner_pass()
        self.assert_followed_to(new)

    def test_23b_a_resume_in_the_same_process_is_followed_too(self):
        resumed = self.new_id('y')
        self.armed_on_its_process(**{resumed: None})
        self.opened(resumed, 'resume', before='x')
        self.runs(resumed)
        self.runner_pass()
        self.assert_followed_to(resumed)

    def test_23c_a_shared_daemon_proving_another_windows_thread_is_no_successor(self):
        new = self.new_id('x2')
        self.armed_on_its_process(**{new: None})
        self.opened(new, 'clear', before='x')
        self.runs(new, service=True)
        self.runner_pass()
        self.assert_not_followed('window')

    def test_23d_an_opencode_child_session_the_tui_shows_is_no_successor_and_a_new_session_is(self):
        if self.h != 'opencode':
            self.skipTest('only OpenCode shows a child session in its window')
        self.armed_on_its_process(ses_child='x', ses_new=None)
        self.opened('ses_child', 'startup', before='x')
        self.runs('ses_child')
        self.runner_pass()
        self.assert_not_followed('child')
        self.opened('ses_new', 'startup', before='ses_child')  # then `/new`
        self.runs('ses_new')
        self.runner_pass()
        self.assert_followed_to('ses_new')

    def test_23e_a_window_ledger_a_pass_late_is_read_again_on_the_next_pass(self):
        new = self.new_id('x2')
        self.armed_on_its_process(**{new: None})
        self.runs(new)  # the process proves X2 (Fleet lists it) before its hook wrote the window's start row
        self.rows[-1], self.current = SimpleNamespace(harness=self.h, session_id=new, cwd=str(self.primary)), new
        self.runner_pass()
        self.assert_not_followed('unjoined')
        self.opened(new, 'clear', before=new)
        self.runner_pass()
        self.assert_followed_to(new)

    def test_23f_herdr_still_naming_the_cleared_window_by_the_old_id_is_followed(self):
        new = self.new_id('x2')
        self.armed_on_its_process(**{new: None})
        self.opened(new, 'clear', before='x')
        self.runs(new)
        self.rows[-1] = SimpleNamespace(harness=self.h, session_id='x', cwd=str(self.primary), session_aliases=[new])
        self.runner_pass()
        self.followed(target=new)
        self.assertEqual(self.targets_of('a1'), {new})

    # -- review A of #2213 (12-08): a session the window shows now is no successor when it is someone's ------------------

    def test_23g_another_stewards_target_resumed_in_the_target_window_is_no_successor(self):
        """(🔴 attack_1) A2's marker names Y, whose process ended and which A2 has not let go of. In X's window the person
        resumes Y: A1 stays on X, unconfirmed, and A2 keeps Y (its check still names Y)."""
        resumed = self.new_id('y')
        self.assertTrue(f.peer_message.grant_steward('claude', 'a2', {'harness': self.h, 'session_id': resumed, 'name': resumed,
                                                                      'pane': '%o'}, 'watch', f.TS, source='watch',
                                                     steward_seat=self.tidy.Seat('pane', 'c2' * 8))['written'])
        self.armed_on_its_process(**{resumed: None})
        self.opened(resumed, 'resume', before='x')
        self.runs(resumed)
        self.runner_pass()
        self.assert_not_followed('supervised')
        self.assertEqual((self.targets_of('a2'), self.observed_role('a2')), ({resumed}, [(resumed, resumed, 'live')]))

    def test_23h_the_watchs_own_steward_resumed_in_the_target_window_is_no_successor(self):
        """(🔴 attack_2) The watch's steward S, a session of the target's own harness, is resumed in X's window (S's own
        process proves nothing it could be told apart by): S does not come to watch itself."""
        steward = self.new_id('s1')
        self.armed_on_its_process(**{steward: None})
        self.watched_by(steward)
        self.resumed_alone(steward)
        self.runner_pass()
        self.assert_not_followed('supervised')
        self.assertEqual(self.marker_of(steward), {'x'})

    def watched_by(self, steward):
        """The first watch's steward is <harness>:<steward>, a session of the target's own harness in its own window
        (``self.own_seat``), its marker naming X."""
        paths, self.own_seat = self.ps._watch_paths(self.first, self.root), self.tidy.Seat('pane', 'd1' * 8)
        arm = json.loads(paths.arm.read_text())
        paths.arm.write_text(json.dumps({**arm, 'steward_seat': self.own_seat.as_dict(),
                                         'steward': {'harness': self.h, 'session_id': steward, 'project': 'alpha'}}))
        self.assertTrue(f.peer_message.grant_steward(self.h, steward, arm['agent'], 'watch', f.TS, source='watch',
                                                     steward_seat=self.own_seat)['written'])

    def marker_of(self, steward, harness=None):
        path = f.peer_message.steward_marker_path(harness or self.h, steward)
        return set(json.loads(path.read_text())['targets']) if path.exists() else None

    def resumed_alone(self, sid):
        """In X's window the person resumes <sid>; no other window's process proves it (its own window is gone)."""
        self.opened(sid, 'resume', before='x')
        self.rows.pop()
        self.runs(sid)

    def steward_cleared(self, old, new, seat):
        """<harness>:<old>'s own /clear in its window ``seat``: the real seat handover (test_5); <new> holds its role and
        has no marker of its own."""
        with self.tidy.seat_lock(seat.key):
            self.ho.write_snapshot_locked(self.tidy.session_seat(seat, self.h, old), self.h, old, now=time.time())
        self.tidy._append_ledger_entry(seat, {'ts': time.time(), 'harness': self.h, 'sid': new, 'event': 'start',
                                              'source': 'clear'})
        with self.tidy.seat_lock(seat.key):
            self.ho._record_locked(seat, self.h, new, 'start', 'clear', time.time())
        self.assertEqual((self.ho.chain_end(self.h, old), self.marker_of(new)), ((new, 'successor'), None))

    def booked_clear(self, old, new, pane):
        """<harness>:<old>'s /clear in another window ``pane``, confirmed as `clear` confirms X's: one succession edge."""
        window = self.tidy._pane_seat_of(pane, endpoint='')
        self.tidy.record_event(window, self.h, old, 'start', source='startup', cwd=str(self.primary), now=time.time() - 10)
        self.booking._write_reservation({
            'schema': 1, 'nonce': 'n-' + new, 'status': 'reserved', 'created': time.time() - 5, 'seat': window.as_dict(),
            'harness': self.h, 'sid': old, 'observed': {'sid': new, 'harness': self.h, 'at': time.time()}})
        self.tidy.record_event(window, self.h, new, 'start', source='clear', cwd=str(self.primary), now=time.time())
        with self.tidy.seat_lock(window.key):
            self.assertTrue(self.tidy._record_tidy_clear_succession_locked(window, self.h, new, time.time()))
        self.assertEqual(self.ho.chain_end(self.h, old), (new, 'successor'))

    def test_23i_a_session_another_process_runs_too_is_no_successor(self):
        """(🟡2) Y, nobody's target, runs live in another window too: two processes prove it, so a follow could not
        tell them apart (`cmd_watch` refuses an ambiguous target). It stays unconfirmed, with no receipt."""
        resumed = self.new_id('y')
        self.armed_on_its_process(**{resumed: None})
        self.opened(resumed, 'resume', before='x')
        self.runs(resumed, elsewhere=True)
        self.runner_pass()
        self.assert_not_followed('shared')

    # -- closure review R2 of #2213 (12-08): no session in any steward's lineage or any steward's target's -------------

    def test_23j_the_watchs_stewards_successor_resumed_in_the_target_window_is_no_successor(self):
        """(R2 V1) The watch's steward S cleared to S2, which holds S's role with no marker of its own yet; S2's window is
        gone. In X's window the person resumes S2: S does not come to watch its own successor."""
        steward, successor = self.new_id('s1'), self.new_id('s2')
        self.armed_on_its_process(**{successor: None})
        self.watched_by(steward)
        self.steward_cleared(steward, successor, self.own_seat)
        self.resumed_alone(successor)
        self.runner_pass()
        self.assert_not_followed('supervised')
        self.assertEqual((self.marker_of(steward), self.marker_of(successor)), ({'x'}, None))

    def test_23k_another_stewards_successor_resumed_in_the_target_window_is_no_successor(self):
        """(R2 V1b) Another steward B cleared to B2, which holds B's role over Y; B2 is resumed in X's window."""
        other, successor, held = self.new_id('b1'), self.new_id('b2'), self.new_id('y')
        seat = self.tidy.Seat('pane', 'c2' * 8)
        self.assertTrue(f.peer_message.grant_steward(self.h, other, {'harness': self.h, 'session_id': held, 'name': held,
                                                                     'pane': '%o'}, 'watch', f.TS, source='watch',
                                                     steward_seat=seat)['written'])
        self.armed_on_its_process(**{successor: None})
        self.steward_cleared(other, successor, seat)
        self.resumed_alone(successor)
        self.runner_pass()
        self.assert_not_followed('supervised')
        self.assertEqual((self.marker_of(other), self.marker_of(successor)), ({held}, None))

    def test_23l_the_stewards_old_id_and_another_stewards_targets_successor_are_no_successors(self):
        """The watch is S2's (S cleared to S2), and in X's window the person resumes S, S2's old ID; then Y2, which Y, A2's
        target, cleared to in its own window (now gone). Neither is followed; nothing moves."""
        steward, successor, held, next_held = self.new_id('s1'), self.new_id('s2'), self.new_id('y'), self.new_id('y2')
        self.settings(limit=3)  # A1, S (OpenCode's own rows place it in the repository) and A2
        self.armed_on_its_process(**{steward: None, next_held: None})
        self.watched_by(steward)
        self.steward_cleared(steward, successor, self.own_seat)
        paths = self.ps._watch_paths(self.first, self.root)  # the watch as a follow armed it for the holder now
        paths.arm.write_text(json.dumps({**json.loads(paths.arm.read_text()),
                                         'steward': {'harness': self.h, 'session_id': successor, 'project': 'alpha'}}))
        self.resumed_alone(steward)
        self.runner_pass()
        self.assert_not_followed('old-id')
        granted = f.peer_message.grant_steward('claude', 'a2', {'harness': self.h, 'session_id': held, 'name': held,
                                                                'pane': '%o'}, 'watch', f.TS, source='watch',
                                               steward_seat=self.tidy.Seat('pane', 'c2' * 8))
        self.assertTrue(granted['written'], granted)
        self.booked_clear(held, next_held, '%o')
        self.tidy.record_event(self.window, self.h, next_held, 'start', source='resume', cwd=str(self.primary),
                               now=time.time())
        self.runs(next_held)
        self.runner_pass()
        self.assert_not_followed('supervised')
        self.assertEqual((self.marker_of(steward), self.targets_of('a2')), ({'x'}, {held}))

    def test_23m_a_file_in_a_marker_folder_that_is_no_marker_is_skipped_and_an_unreadable_one_holds(self):
        """(R2 🟡1, V4) A `*.json` that is no marker is skipped there, as the screen and the check skip it; one that
        cannot be read at all might name the session, so the change stays unconfirmed (`marker-unreadable`) until it goes."""
        new = self.new_id('x2')
        self.armed_on_its_process(**{new: None})
        folder = f.peer_message.peer_state_root() / 'peer-steward' / 'claude'
        (folder / 'list.json').write_text('[]')
        (folder / 'torn.json').write_text('{"half')
        unreadable = folder / 'held.json'
        unreadable.write_text('{}')
        unreadable.chmod(0)
        self.addCleanup(lambda: unreadable.exists() and unreadable.chmod(0o600))
        if os.access(unreadable, os.R_OK):
            self.skipTest('this user reads every file')
        self.opened(new, 'clear', before='x')
        self.runs(new)
        self.runner_pass()
        self.assert_not_followed('marker-unreadable')
        unreadable.unlink()
        self.runner_pass()
        self.assert_followed_to(new)

    def test_24_a_successor_stewards_release_of_an_inherited_watch_acks_as_the_successor_not_the_old_id(self):
        """(12-10 t2b) Steward a1 armed the watch; a1's /clear hands it to a2; a2 lets the target go.
        The released receipt must be acknowledged as a2 -- the confirmed current holder -- not as a1:
        acknowledging as a1 is not-recipient, so the watch's released notice goes out beside the
        unwatch answer itself (two notices). No notice is queued when the ack lands as a2."""
        with self.tidy.seat_lock(self.seat.key):
            self.ho.write_snapshot_locked(self.tidy.session_seat(self.seat, 'claude', 'a1'), 'claude', 'a1',
                                          now=time.time())
        self.tidy._append_ledger_entry(self.seat, {'ts': time.time(), 'harness': 'claude', 'sid': 'a2',
                                                   'event': 'start', 'source': 'clear'})
        with self.tidy.seat_lock(self.seat.key):
            row = self.ho._record_locked(self.seat, 'claude', 'a2', 'start', 'clear', time.time())
        self.assertEqual((len(row['steward']['roles']), len(row['steward']['watches'])), (1, 1))
        self.assertEqual(self.unwatch('a2', f'{self.h}:x'), self.released('x', 1))
        self.assertEqual(self.receipt(self.first)['reason'], 'target-released')
        paths = self.ps._watch_paths(self.first, self.root)
        self.assertTrue(self.ho.watch_ack_valid(paths.ack, self.first, 'claude', 'a2'))
        arm = json.loads(paths.arm.read_text())
        self.assertNotIn('notice_transfer_ref', arm)
        self.assertEqual((self.targets_of('a2'), self.open_watches(), self.winners()), ({'-'}, [], {}))


def herdr_socket(server='default'):
    """Where a Herdr server listens under this environment's own configuration folder: what its panes' hooks find in
    `HERDR_SOCKET_PATH` and key their window ledgers by (`session_tidy`)."""
    base = os.path.join(os.environ.get('XDG_CONFIG_HOME') or os.path.join(os.environ['HOME'], '.config'), 'herdr')
    return os.path.join(base, 'herdr.sock') if server == 'default' else os.path.join(base, 'sessions', server, 'herdr.sock')


def later(seconds=60):
    """A time after now, in the one form every steward entry and watch carries."""
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(time.time() + seconds))


class _Takeover:
    """Scene 4 (12-08): steward B checks target X in the panel and saves. Another steward A of the repository who held X
    before ends its entry and its watch on X, stays a steward of no target, and is told once; the screen is B's from then on.

    The real panel save (`session_shell._panel_steward`: `steward on`, `watch`, `release_steward_target`, Fleet's own list)
    and the takeover it ends with, the real grant and release, and Fleet's `_role_winners` for the screen. `_TargetClear`'s
    world stands in for X's native row and address, its observer and Herdr; a steward's seat is not proven (none), and what
    `peer-steward prompt` would seal, and each Hearting notice a steward is given (12-11, `session_notice.notify`, its ref
    ``('hearting', required_action)``), are recorded (``told``): nothing reaches a window."""
    stewards = None  # ((A's harness, A's ID), (B's harness, B's ID))
    PANE = _TargetClear.PANE
    SOCKETED = True  # X's window ledger keyed as its own hooks in a Herdr pane key it (12-10, rv-2240 🔴1)
    world, opened, resolve, arm, winners, receipt, clear, replaced = (
        _TargetClear.world, _TargetClear.opened, _TargetClear.resolve, _TargetClear.arm, _TargetClear.winners,
        _TargetClear.receipt, _TargetClear.clear, _TargetClear.replaced)

    def setUp(self):
        self.world()
        (self.A, self.B), self.told = self.stewards, []
        for harness, sid in self.stewards:
            self.session(sid, self.primary, harness=harness)
        self.opened('x', 'startup')
        self.first = self.arm('x', steward=self.A[1], harness=self.A[0])
        self.assertEqual(self.winners(), {'x': self.A[1]})

    def panel(self, who, *changes):
        """``who`` saves the panel with each ``(sid, checked)`` of X's harness changed; the answer's ``(sid, ok, reason)``."""
        import session_shell

        def prompt(args, resolved_recipient=None):
            self.told.append((resolved_recipient['harness'], resolved_recipient['session_id'], args.text, args.ref))
            print('prompted=queued target=%s ref=r%d' % (args.target, len(self.told)))
            return 0

        def hearting(harness, sid, *, key, subject, text, required_action='read-notice', **_fields):
            self.told.append((harness, sid, text, ('hearting', required_action)))
            return {'delivery_id': 'delivery-' + '0' * 64}
        with mock.patch.dict(sys.modules, {'hearting_shell_peer_steward': self.ps}), \
                mock.patch('session_notice.notify', side_effect=hearting), \
                mock.patch.object(self.ps, '_current_session_identity', self.ps._current_session_identity), \
                mock.patch.object(self.ps, '_steward_seat', return_value=None), \
                mock.patch.object(self.ps, 'cmd_prompt', side_effect=prompt), \
                mock.patch('session_tidy.codex_pane_for_session', return_value=None), \
                mock.patch.object(session_shell, 'answer_attachment_current', return_value=True):
            answer = session_shell._panel_steward({'harness': who[0], 'sid': who[1]}, {'step': 'save', 'changes': [
                {'harness': self.h, 'sid': sid, 'want': want} for sid, want in changes]})
        self.assertTrue(answer['ok'], answer)
        return [(row['sid'], row['ok'], row['reason']) for row in answer['results']]

    def cli(self, who, ts=None, *options):
        """``who`` runs `peer-steward watch <harness>:x [options]` itself (at ``ts``)."""
        with mock.patch.object(self.ps, '_current_session_identity', return_value=(who[1], who[0])), \
                mock.patch.object(self.ps, '_steward_seat', return_value=None), \
                mock.patch.object(self.ps, '_utc_now', return_value=ts or self.ps._utc_now()), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(self.ps.cmd_watch(self.ps.build_parser().parse_args(['watch', f'{self.h}:x', *options])), 0,
                             out.getvalue())

    def waits(self, who, ts):
        """``who``'s `wait` on X answered at ``ts``: the entry it writes (`_mark_observed`), with no watch."""
        with mock.patch.object(self.ps, '_utc_now', return_value=ts), contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(self.ps._mark_observed(self.h, 'x', 'x', from_identity=(who[1], who[0]), pane=self.PANE,
                                                   steward_seat=None)['written'])

    def while_taking_over(self, act, start=False):
        """``act`` runs as the takeover's release of A starts (``start``: Fleet's claim table read, nothing of A's ended
        yet), else as it is about to take the grant lock: A's older watch asked to end, the entries not judged yet."""
        real, lock, steps = self.ps.release_steward_target, self.ps.peer_message._steward_grant_lock, []

        def release(*args, **kwargs):
            if start and kwargs.get('before'):
                act()
            steps.append(not start and kwargs.get('before'))
            return real(*args, **kwargs)

        @contextlib.contextmanager
        def grant_lock(*args, **kwargs):
            if steps and steps[-1]:
                steps.append(None)
                act()
            with lock(*args, **kwargs):
                yield
        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch.object(self.ps, 'release_steward_target', side_effect=release))
        stack.enter_context(mock.patch.object(self.ps.peer_message, '_steward_grant_lock', grant_lock))
        return stack

    def held(self, who):
        path = f.peer_message.steward_marker_path(*who)
        return set(json.loads(path.read_text())['targets']) if path.exists() else None

    def watching(self):
        """``(steward, target)`` of each open watch."""
        return sorted((arm['steward']['session_id'], arm['agent']['session_id']) for watch_id, arm in self.ps._watch_entries(self.root)
                      if not self.ps._watch_ending(self.ps._watch_paths(watch_id, self.root)))

    def told_to(self, who):
        return [(text, ref) for harness, sid, text, ref in self.told if (harness, sid) == who]

    def test_1_a_panel_save_takes_x_over_and_tells_the_earlier_steward_once(self):
        self.assertEqual(self.panel(self.B, ('x', True)), [('x', True, '')])
        self.assertEqual((self.winners(), self.held(self.A), self.watching()), ({'x': self.B[1]}, {'-'}, [(self.B[1], 'x')]))
        self.assertEqual(self.receipt(self.first)['reason'], 'target-released')
        marker = json.loads(f.peer_message.steward_marker_path(*self.A).read_text())
        self.assertTrue(f.peer_message.is_steward_marker(marker))   # A stays a steward, of no target
        (text, ref), = self.told_to(self.A)
        self.assertEqual(ref, ('hearting', 'read-notice'))
        self.assertIn(f'{self.B[0]}:{self.B[1]}', text)
        self.assertIn(f'{self.h}:x', text)
        self.panel(self.B)   # SAVE again: nothing older is left, and A is told nothing more
        self.assertEqual((self.winners(), len(self.told_to(self.A))), ({'x': self.B[1]}, 1))

    def test_2_x_let_go_afterwards_has_no_steward_and_never_goes_back_to_a(self):
        self.panel(self.B, ('x', True))
        self.assertEqual(self.panel(self.B, ('x', False)), [('x', True, '')])
        self.assertEqual((self.winners(), self.watching(), self.held(self.A), self.held(self.B)), ({}, [], {'-'}, {'-'}))

    def test_3a_a_watch_a_makes_after_the_save_stays_and_the_screen_is_as(self):
        self.panel(self.B, ('x', True))
        self.cli(self.A, later())
        self.panel(self.B)   # SAVE again: the later act wins
        self.assertEqual((self.winners(), self.held(self.A), self.watching()),
                         ({'x': self.A[1]}, {'-', 'x'}, sorted([(self.A[1], 'x'), (self.B[1], 'x')])))
        self.assertEqual(len(self.told_to(self.A)), 1)

    def test_3b_a_watch_a_makes_while_the_takeover_runs_stays(self):
        with self.while_taking_over(lambda: self.cli(self.A, later())):
            self.panel(self.B, ('x', True))
        self.assertEqual((self.winners(), self.held(self.A), self.told_to(self.A)), ({'x': self.A[1]}, {'x'}, []))
        self.assertIn((self.A[1], 'x'), self.watching())

    def test_3c_a_wait_a_answers_while_the_takeover_runs_is_judged_under_the_grant_lock(self):
        with self.while_taking_over(lambda: self.waits(self.A, later())):
            self.panel(self.B, ('x', True))
        self.assertEqual((self.winners(), self.held(self.A), self.told_to(self.A)), ({'x': self.A[1]}, {'x'}, []))

    def test_3d_a_watching_x_again_on_its_open_watch_as_the_takeover_starts_keeps_that_watch(self):
        with self.while_taking_over(lambda: self.cli(self.A, later(), '--until', 'idle'), start=True):
            self.panel(self.B, ('x', True))
        self.assertEqual((self.winners(), self.held(self.A), self.told_to(self.A)), ({'x': self.A[1]}, {'x'}, []))
        self.assertIn((self.A[1], 'x'), self.watching())
        self.assertFalse(self.ps._watch_paths(self.first, self.root).receipt.exists())   # the same watch, still open

    def test_3e_a_watch_a_is_arming_as_the_takeover_starts_keeps_x_for_a(self):
        """A `watch` writes its arm before its grant: one A has armed since B's claim, its entry not written yet, stays."""
        def arming():
            arm = json.loads(self.ps._watch_paths(self.first, self.root).arm.read_text())
            self.ps._watch_paths('e' * 16, self.root).arm.write_text(json.dumps(dict(arm, watch_id='e' * 16, armed_ts=later())))
        with self.while_taking_over(arming, start=True):
            self.panel(self.B, ('x', True))
        self.assertEqual((self.held(self.A), self.told_to(self.A)), ({'x'}, []))
        self.assertIn((self.A[1], 'x'), self.watching())

    def test_4a_a_save_whose_role_is_refused_leaves_a_as_it_was(self):
        self.session('sc', self.primary)   # a third steward fills the repository's two
        self.assertEqual(f.peer_message.grant_steward('claude', 'sc', f.EXPLICIT_TO, 'explicit', f.TS, source='explicit',
                                                      steward_seat=None)['status'], 'granted')
        real, seen_open = f.fleet_steward.session_liveness, {self.A[1], 'sc'}   # the limit counts only sessions seen open
        with mock.patch.object(f.fleet_steward, 'session_liveness',
                               side_effect=lambda h, sid, **kw: 'live' if sid in seen_open else real(h, sid, **kw)):
            self.assertEqual(self.panel(self.B, ('x', True)), [('x', False, 'limited')])
        self.assertEqual((self.winners(), self.held(self.A), self.watching(), self.told_to(self.A)),
                         ({'x': self.A[1]}, {'x'}, [(self.A[1], 'x')], []))

    def test_4b_a_save_whose_watch_finds_no_target_leaves_a_as_it_was(self):
        self.current = 'elsewhere'   # X's address answers no native session
        self.assertEqual(self.panel(self.B, ('x', True)), [('x', False, 'not-watched')])
        self.assertEqual((self.winners(), self.held(self.A), self.watching(), self.told_to(self.A)),
                         ({'x': self.A[1]}, {'x'}, [(self.A[1], 'x')], []))

    def test_5_a_watch_b_runs_itself_takes_nothing_over(self):
        self.cli(self.B)
        self.assertEqual((self.winners(), self.held(self.A), self.told), ({'x': self.B[1]}, {'x'}, []))
        self.assertEqual(self.watching(), sorted([(self.A[1], 'x'), (self.B[1], 'x')]))
        self.panel(self.B)   # (r1 P7) B's next SAVE leaves X as it was: it takes nothing over either
        self.assertEqual((self.held(self.A), self.told_to(self.A)), ({'x'}, []))
        self.assertEqual(self.watching(), sorted([(self.A[1], 'x'), (self.B[1], 'x')]))
        self.assertEqual(self.ps.release_steward_target(*self.B, self.h, 'x')['status'], 'released')
        self.assertEqual(self.winners(), {'x': self.A[1]})   # (as before: watches from the CLI share the target)

    def test_6_another_repositorys_steward_keeps_its_claim(self):
        self.session('sd', self.other)
        self.arm('x', steward='sd', key='d', seated=False)
        self.panel(self.B, ('x', True))
        self.assertEqual((self.winners(), self.held(self.A), self.held(('claude', 'sd'))), ({'x': self.B[1]}, {'-'}, {'x'}))
        self.assertEqual((self.watching(), self.told_to(('claude', 'sd'))), (sorted([(self.B[1], 'x'), ('sd', 'x')]), []))

    def test_7_a_workers_wait_for_its_launcher_is_no_claim_to_take_over(self):
        """X launched worker W, which waits for X; steward E has supervised W since. X is no steward on the screen, so
        it is a target: B takes it over from A, and W's wait for X stays."""
        self.settings(limit=8)
        worker = {'harness': 'claude', 'session_id': 'w', 'name': 'w'}
        for sid in ('w', 'se'):
            self.session(sid, self.primary)
        for args in ((self.h, 'x', worker, 'start', f.TS), ('claude', 'se', worker, 'watch', '2026-10-28T00:00:00Z')):
            self.assertTrue(f.peer_message.grant_steward(*args, source=args[3], steward_seat=None)['written'])
        self.arm('x', steward='w', key='w', seated=False)
        self.assertEqual(self.winners(), {'x': self.A[1], 'w': 'se'})
        self.panel(self.B, ('x', True))
        self.assertEqual((self.winners(), self.held(self.A), self.held(('claude', 'w'))), ({'x': self.B[1], 'w': 'se'}, {'-'}, {'x'}))
        self.assertEqual((self.watching(), self.told_to(('claude', 'w'))), (sorted([(self.B[1], 'x'), ('w', 'x')]), []))
        self.assertEqual(len(self.told_to(self.A)), 1)


    # -- review r1 (12-08): only what this SAVE checks; a follow is no new claim; one order; the steward shown is told ---

    def taken_over(self, target='x', steward=None):
        """B holds ``target`` alone on the screen (its watch there too: a /clear follows it); A (``steward``: the one the
        screen showed) keeps no entry or watch on it and was told once."""
        self.assertEqual((self.winners(), self.held(self.A), self.watching()), ({target: self.B[1]}, {'-'}, [(self.B[1], target)]))
        self.assertEqual(len(self.told_to(steward or self.A)), 1)

    def second_notice(self, stamp=None):
        """A's panel watch tells its first notice (X idle) and its observer arms it once more (#2206 `again`), a second
        after B's claim (``stamp``): a follow, no new choice."""
        paths = self.ps._watch_paths(self.first, self.root)
        arm = json.loads(paths.arm.read_text())
        receipt = {'watch_id': self.first, 'state': 'idle', 'agent': arm['agent'], 'steward': arm['steward'],
                   'armed_ts': arm['armed_ts'], 'done_ts': later(), 'reason': None}
        self.ps._write_json_atomic(paths.receipt, receipt)
        with mock.patch.object(self.ps, '_utc_now', return_value=stamp or later()):
            self.assertEqual(self.ps._follow_successor(self.first, arm, {**receipt, 'successor_session_id': 'x'},
                                                       told={'state': 'idle', 'turn': None}), 0)

    def test_8a_a_second_notice_rearm_before_the_claims_are_read_is_no_new_claim(self):
        """(r1 P1) The re-arm lands between B's watch and the claim table's read: A's entry keeps the time X was chosen."""
        real, done = f.fleet_steward.role_targets, []

        def read(*args, **kwargs):
            if kwargs.get('_claims') is not None and not done:
                done.append(self.second_notice())
            return real(*args, **kwargs)
        with mock.patch.object(f.fleet_steward, 'role_targets', side_effect=read):
            self.panel(self.B, ('x', True))
        self.taken_over()

    def test_8b_a_second_notice_rearm_as_the_release_starts_is_no_new_claim(self):
        """(r1 P1b) The re-arm lands as A's release starts: its watch ends with the release, A's X goes."""
        with self.while_taking_over(self.second_notice, start=True):
            self.panel(self.B, ('x', True))
        self.taken_over()

    def test_8c_a_clear_follow_as_the_release_starts_is_no_new_claim(self):
        """(r1) X /clears to X2 as A's release starts and A's watch follows it there: the follow ends, A's X2 entry goes."""
        def cleared():
            self.clear('x', 'x2')
            with mock.patch.object(self.ps, '_utc_now', return_value=later()):
                self.replaced(self.first)
            self.assertIn((self.A[1], 'x2'), self.watching())
        with self.while_taking_over(cleared, start=True):
            self.panel(self.B, ('x', True))
        self.taken_over('x2')

    def as_own_clear(self):
        """A /clears first: the seat handover A -> A2, and A2 holds X through the relation. ``(harness, A2)``."""
        (harness, a1), a2 = self.A, self.A[1] + '2'
        with self.tidy.seat_lock(self.seat.key):
            self.ho.write_snapshot_locked(self.tidy.session_seat(self.seat, harness, a1), harness, a1, now=time.time())
        self.tidy._append_ledger_entry(self.seat, {'ts': time.time(), 'harness': harness, 'sid': a2, 'event': 'start',
                                                   'source': 'clear'})
        with self.tidy.seat_lock(self.seat.key):
            self.ho._record_locked(self.seat, harness, a2, 'start', 'clear', time.time())
        self.rows[:] = [row for row in self.rows if (row.harness, row.session_id) != self.A]
        self.session(a2, self.primary, harness=harness)
        self.assertEqual(self.winners(), {'x': a2})
        return harness, a2

    def test_8d_after_as_own_clear_its_successors_second_notice_rearm_is_no_new_claim_either(self):
        """A /clears first (seat handover A -> A2, A2 holds X through the relation); A2's re-arm as the release starts writes
        a new entry of A2's own, renewed by a follow alone: A's entry as the relation carries it, field for field (its times,
        window, server and namespace). The relation and that entry go, and A2 is told."""
        path = f.peer_message.steward_marker_path(*self.A)
        marker = json.loads(path.read_text())
        chosen = marker['targets']['x'] = dict(marker['targets']['x'], start_ts='2026-10-26T00:00:00Z', server='s-a', namespace='n-a')
        path.write_text(json.dumps(marker))
        (harness, a2), seen = self.as_own_clear(), []

        def rearmed():
            self.second_notice()
            seen.append(json.loads(f.peer_message.steward_marker_path(harness, a2).read_text())['targets']['x'])
        with self.while_taking_over(rearmed, start=True):
            self.panel(self.B, ('x', True))
        self.assertEqual(seen, [chosen])   # (rv-2220 A 🟡4) start_ts, pane, server, namespace and ts move with the relation
        self.assertEqual((self.winners(), self.held((harness, a2)), self.watching()), ({'x': self.B[1]}, {'-'}, [(self.B[1], 'x')]))
        self.assertEqual((len(self.told_to((harness, a2))), self.told_to(self.A)), (1, []))

    def test_9_a_watching_x_again_on_its_open_watch_after_its_watches_were_read_keeps_that_watch(self):
        """(r1 P2) A's reuse lands after the release read A's watches, before its locks: the end request is made under the
        grant lock after the entries are judged, so A's newer claim keeps its watch."""
        import dispatch_seat_handover as handover
        real, done = handover.resolved_watch_references, []

        def refs(harness, sid, *args, **kwargs):
            if kwargs.get('strict') and (harness, sid) == self.A and not done:
                done.append(self.cli(self.A, later(), '--until', 'idle'))
            return real(harness, sid, *args, **kwargs)
        with mock.patch.object(handover, 'resolved_watch_references', side_effect=refs):
            self.panel(self.B, ('x', True))
        self.assertEqual((self.winners(), self.held(self.A), self.told_to(self.A)), ({'x': self.A[1]}, {'x'}, []))
        self.assertFalse(self.ps._watch_paths(self.first, self.root).receipt.exists())   # the same watch, still open
        self.assertIn((self.A[1], 'x'), self.watching())

    def test_10_the_steward_the_screen_shows_is_told_when_its_old_ids_marker_goes(self):
        """(r1 P4) A's watch has no seat; A resumed as A2 and Fleet joins A's marker to A2's row: the marker goes, A2 is told."""
        (harness, a1), a2 = self.A, self.A[1] + '2'
        self.ps._watch_paths(self.first, self.root).arm.unlink()
        f.peer_message.steward_marker_path(*self.A).unlink()
        self.first = self.arm('x', steward=a1, harness=harness, seated=False)
        self.rows[:] = [row for row in self.rows if (row.harness, row.session_id) != self.A]
        self.rows.append(SimpleNamespace(harness=harness, session_id=a2, cwd=str(self.primary), session_aliases=[a1]))
        self.assertEqual(self.winners(), {'x': a2})
        self.panel(self.B, ('x', True))
        self.assertEqual((self.winners(), self.held(self.A)), ({'x': self.B[1]}, {'-'}))
        self.assertEqual((self.told_to(self.A), len(self.told_to((harness, a2)))), ([], 1))

    def test_11_a_claim_in_the_same_second_as_bs_is_no_newer(self):
        """(r1 P5) A watched X again in the very second B saves: B's SAVE takes it over, and letting X go leaves it to none."""
        stamp = later(5)
        self.cli(self.A, stamp, '--until', 'idle')
        with mock.patch.object(self.ps, '_utc_now', return_value=stamp):
            self.panel(self.B, ('x', True))
        self.taken_over()
        self.panel(self.B, ('x', False))
        self.assertEqual(self.winners(), {})

    def test_12_a_takeover_cut_off_finishes_when_x_is_checked_again(self):
        real = self.ps.release_steward_target
        with mock.patch.object(self.ps, 'release_steward_target', side_effect=lambda *a, **k: {
                'status': 'failed', 'watches': 0, 'marker': 'failed', 'reason': 'cut-off'} if k.get('before') else real(*a, **k)):
            self.panel(self.B, ('x', True))
        self.assertEqual((self.held(self.A), self.told_to(self.A)), ({'x'}, []))
        self.panel(self.B)   # a SAVE that leaves X as it was does not finish it
        self.assertEqual(self.held(self.A), {'x'})
        self.panel(self.B, ('x', False))
        self.panel(self.B, ('x', True))
        self.taken_over()

    def test_13_a_save_with_nothing_to_take_over_reads_the_screen_as_on_main(self):
        """(r1 cost) The list before and after are the SAVE's only screen reads, as on main (its steps without the takeover):
        the takeover reads the list's."""
        import session_shell
        self.panel(self.B, ('x', True))
        self.panel(self.B, ('x', False))   # nobody holds X now

        def reads(*changes, main=False):
            del self.reads[:]
            with mock.patch.object(session_shell, '_take_over', return_value=[]) if main else contextlib.nullcontext():
                self.panel(self.B, *changes)
            return self.reads.count('screen'), self.reads.count('screen-under-lock')
        # A new check nobody else holds, a SAVE of nothing, and the check taken off; then the same as on main.
        counts = [[reads(('x', True), main=main), reads(main=main), reads(('x', False), main=main)] for main in (False, True)]
        self.assertEqual(counts[0], counts[1])
        self.assertEqual([under for _screen, under in counts[0]], [0, 0, 0])

    # -- review r2 (12-08): a person's act alone is a new choice; a takeover lets go only while its own claim stands ----

    def rearm(self):
        """The rewake hook's `rearm` of A's first watch (its watcher gone), a minute after B's claim: no new choice."""
        with mock.patch.object(self.ps, '_current_session_identity', return_value=(self.A[1], self.A[0])), \
                mock.patch.object(self.ps, '_watcher_present', return_value=True), \
                mock.patch.object(self.ps, '_utc_now', return_value=later()), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.ps.cmd_rearm(SimpleNamespace(watch_id=self.first)), 0)

    def ts(self, who, target='x'):
        return json.loads(f.peer_message.steward_marker_path(*who).read_text())['targets'][target]['ts']

    def test_14_a_rewake_rearm_as_the_release_starts_is_no_new_claim(self):
        """(r2 N1) A's watcher died and the rewake hook re-arms it as A's release starts: A's entry keeps X's time, X goes."""
        with self.while_taking_over(self.rearm, start=True):
            self.panel(self.B, ('x', True))
        self.taken_over()

    def test_15_a_wait_a_answers_beside_a_follow_while_the_takeover_runs_keeps_x(self):
        """(r2 N3) A's second-notice re-arm (a follow) and A's own `wait` on X both land as the release starts: the wait is
        A's later act, so X stays A's (3c), the follow's watch with it."""
        def both():
            self.second_notice()
            self.waits(self.A, later(90))
        with self.while_taking_over(both, start=True):
            self.panel(self.B, ('x', True))
        self.assertEqual((self.winners(), self.held(self.A), self.told_to(self.A)), ({'x': self.A[1]}, {'x'}, []))
        self.assertIn((self.A[1], 'x'), self.watching())

    def same_second(self, order):
        """A and B each newly check X in the same second, and both read the claims before either release runs; the releases
        then run in ``order`` (1: A's SAVE letting B go first, -1: B's letting A go first). Each release's marker answer."""
        import session_shell
        self.panel(self.B, ('x', True))
        self.panel(self.B, ('x', False))   # nobody holds X now
        stamp, pending, real = later(5), [], self.ps.release_steward_target
        for who in (self.A, self.B):   # each SAVE's watch
            self.cli(who, stamp, '--until', 'idle')
        with mock.patch.object(self.ps, 'release_steward_target', side_effect=lambda *a, **k: pending.append((a, k)) or {}):
            for who in (self.A, self.B):
                session_shell._take_over(self.ps, *who, {}, [(self.h, 'x')], None)
        self.assertEqual([(a[:2], k['before']) for a, k in pending], [(self.B, stamp), (self.A, stamp)])
        return [real(*a, **k)['marker'] for a, k in pending[::order]]

    def test_16_two_panels_checking_x_in_the_same_second_leave_it_to_one(self):
        """(r2 N2) The first release lets the other go, and the second finds its own claim gone and lets nothing go."""
        self.assertEqual(self.same_second(1), ['removed', 'kept'])
        self.assertEqual((self.winners(), self.held(self.A), self.held(self.B), self.watching()),
                         ({'x': self.A[1]}, {'-', 'x'}, {'-'}, [(self.A[1], 'x')]))

    def test_16b_the_same_in_the_other_order_leaves_x_to_the_other_one(self):
        """(r3 N2b) The releases in the other order: B's lets A go first, A's finds its own claim gone; X stays B's alone."""
        self.assertEqual(self.same_second(-1), ['removed', 'kept'])
        self.assertEqual((self.winners(), self.held(self.A), self.held(self.B), self.watching()),
                         ({'x': self.B[1]}, {'-'}, {'-', 'x'}, [(self.B[1], 'x')]))

    def test_17_the_checks_cleared_holder_finds_no_newer_evidence_in_a_rearm_or_a_follow(self):
        """(r2 🟡4) A /cleared (the check's `_seat_cleared` reads that edge, nothing of A's after it); the rewake re-arm and
        the second-notice follow after it keep X's time, so A still reads as cleared, and A's own `wait` after it does not."""
        spec = importlib.util.spec_from_file_location('steward_check', Path(__file__).with_name('steward_check.py'))
        check = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(check)
        row = {'harness': self.A[0], 'sid': self.A[1], 'event': 'clear', 'ts': time.time()}

        def cleared():
            relations = check._relations()   # A's role, read from A's marker as it stands
            with mock.patch.object(check, '_relations', return_value=relations), \
                    mock.patch.object(check, '_agents', return_value=[]), \
                    mock.patch.object(check, '_session_liveness', return_value='ended'), \
                    mock.patch.object(self.ho, 'lineage_graph', return_value=SimpleNamespace(
                        ledger_rows={self.seat.key: [row]}, ledger_keys={}, unread_seats=frozenset())), \
                    mock.patch.object(self.ho, '_chain_end', return_value=(self.A[1] + '2', 'successor')), \
                    mock.patch.object(self.ho, 'read_snapshot', return_value=None), \
                    mock.patch.object(self.tidy, 'tidy_lineage_edge',
                                      side_effect=lambda r: (*self.A, self.A[1] + '2') if r is row else None):
                return check._seat_cleared(*self.A, observation=object())
        self.rearm()
        self.second_notice()
        self.assertEqual((self.ts(self.A), cleared()), (f.TS, True))
        self.waits(self.A, later())
        self.assertFalse(cleared())

    def test_18_a_full_marker_lets_the_entry_a_follow_continued_go_first(self):
        """(r2 🟡4) A's 32 entries: X chosen first, 31 chosen since, then X's second-notice follow; one more target over the
        limit lets X go, the oldest choice, though its watch was re-armed last."""
        path = f.peer_message.steward_marker_path(*self.A)
        marker = json.loads(path.read_text())
        marker['targets'].update({f't{n:02d}': {'harness': self.h, 'session_id': f't{n:02d}', 'name': f't{n:02d}', 'kind': 'watch',
                                                'source': 'watch', 'ts': f'2026-11-01T00:00:{n:02d}Z'} for n in range(31)})
        path.write_text(json.dumps(marker))
        self.second_notice()
        self.assertTrue(f.peer_message.grant_steward(*self.A, {'harness': self.h, 'session_id': 'y', 'name': 'y'}, 'watch',
                                                     later(), source='watch', steward_seat=None)['written'])
        self.assertEqual(self.held(self.A), {f't{n:02d}' for n in range(31)} | {'y'})

    def test_19_a_follow_taking_a_watch_armed_meanwhile_keeps_xs_time(self):
        """A second-notice follow finds, under its claim, a watch of A's on X armed after it looked (its arm written, its
        entry not yet): it takes that watch as it stands, still no new choice."""
        real, armed = self.ps._live_keys, []

        def arming(harness):   # the screen, read after the follow looked for a watch like its own
            if not armed:
                arm = json.loads(self.ps._watch_paths(self.first, self.root).arm.read_text())
                armed.append(self.ps._watch_paths('e' * 16, self.root).arm.write_text(json.dumps(dict(arm, watch_id='e' * 16))))
            return real(harness)
        with mock.patch.object(self.ps, '_live_keys', side_effect=arming):
            self.second_notice()
        self.assertEqual((self.ts(self.A), [w for w in self.watching() if w[0] == self.A[1]]), (f.TS, [(self.A[1], 'x')]))

    # -- review r3 (rv-2220 A, 12-09): no automatic path takes X back; the orderings the r3 probes closed -----------------

    def restore(self):
        """`steward on`'s restore of A's open watches, a minute after B's claim: no new choice either."""
        with mock.patch.object(self.ps, '_utc_now', return_value=later()), contextlib.redirect_stdout(io.StringIO()):
            self.ps._restore_own_watch_roles(*self.A)

    def test_20_a_rewake_rearm_after_the_release_read_as_watches_is_no_new_claim(self):
        """(r3 N1b) A's re-arm lands after its release read A's watches, before the seat and grant locks: X still goes."""
        real, done = self.ps._launch_entries_of, []

        def launched(*args, **kwargs):   # the release's last read before its locks
            if not done:
                done.append(self.rearm())
            return real(*args, **kwargs)
        with mock.patch.object(self.ps, '_launch_entries_of', side_effect=launched):
            self.panel(self.B, ('x', True))
        self.assertEqual(len(done), 1)
        self.taken_over()

    def test_21_a_rewake_rearm_before_the_claims_are_read_is_no_new_claim(self):
        """(r3 N1c) A's re-arm lands between B's watch and the claim table's read (8a's point): A's entry keeps X's time."""
        real, done = f.fleet_steward.role_targets, []

        def read(*args, **kwargs):
            if kwargs.get('_claims') is not None and not done:
                done.append(self.rearm())
            return real(*args, **kwargs)
        with mock.patch.object(f.fleet_steward, 'role_targets', side_effect=read):
            self.panel(self.B, ('x', True))
        self.assertEqual(len(done), 1)
        self.taken_over()

    def test_22_steward_on_restoring_as_watches_as_the_release_starts_is_no_new_claim(self):
        """(r3 N1d) `steward on` re-marks A's open watches as A's release starts: X still goes."""
        with self.while_taking_over(self.restore, start=True):
            self.panel(self.B, ('x', True))
        self.taken_over()

    def test_23_after_as_own_clear_a_wait_of_its_successor_beside_the_follow_keeps_x(self):
        """(r3 N7) 8d's world: A2's second-notice follow and A2's own `wait` on X both land as the release starts. The wait is
        A2's later act, so X stays A2's (15 for A2), and A2 is told nothing."""
        harness, a2 = self.as_own_clear()

        def both():
            self.second_notice()
            self.waits((harness, a2), later(90))
        with self.while_taking_over(both, start=True):
            self.panel(self.B, ('x', True))
        self.assertEqual((self.winners(), self.held((harness, a2)), self.told_to((harness, a2))), ({'x': a2}, {'x'}, []))
        self.assertIn((a2, 'x'), self.watching())

    def test_24_a_lost_entrys_rearm_after_the_takeover_comes_back_with_its_watchs_time(self):
        """(rv-2220 A 🟡1, N6) A's X entry was let go for the 32-entry limit (room again since) while A's watch on X stays
        open, so B's SAVE finds no claim of A's to take over. A's watcher dies and the rewake re-arms it: X comes back to A
        with the time A's watch was armed, older than B's claim, so the screen stays B's and nobody is told. Likewise for
        `steward on`; neither makes a new choice of X."""
        path = f.peer_message.steward_marker_path(*self.A)
        marker = json.loads(path.read_text())
        del marker['targets']['x']
        marker['targets']['y'] = {'harness': self.h, 'session_id': 'y', 'name': 'y', 'kind': 'watch', 'source': 'watch',
                                  'ts': later(-30)}
        path.write_text(json.dumps(marker))
        self.panel(self.B, ('x', True))
        told = list(self.told)
        self.assertEqual((self.winners(), self.held(self.A), self.watching()),
                         ({'x': self.B[1]}, {'y'}, sorted([(self.A[1], 'x'), (self.B[1], 'x')])))
        for again in (self.rearm, self.restore):
            again()
            self.assertEqual((self.winners(), self.held(self.A), self.ts(self.A), self.told), ({'x': self.B[1]}, {'x', 'y'}, f.TS, told))

    def test_25_a_follow_its_holder_let_go_of_meanwhile_arms_nothing_beside_the_watch_it_found(self):
        """(rv-2220 A 🟡3) A's second-notice follow finds A's other open watch on X (armed after it looked), and under the grant
        lock A no longer names X (its entry went for the 32-entry limit meanwhile). The follow is refused right there: no
        fresh watch, observer or ledger row of its own; the watch it found stands (0)."""
        path, other = f.peer_message.steward_marker_path(*self.A), 'e' * 16
        marker = json.loads(path.read_text())
        marker['targets'].update({f't{n:02d}': {'harness': self.h, 'session_id': f't{n:02d}', 'name': f't{n:02d}', 'kind': 'watch',
                                                'source': 'watch', 'ts': f'2026-11-01T00:00:{n:02d}Z'} for n in range(31)})
        path.write_text(json.dumps(marker))

        def meanwhile():   # the follow's target read: after it looked for a watch like its own and for A's entry on X
            arm = json.loads(self.ps._watch_paths(self.first, self.root).arm.read_text())
            self.ps._watch_paths(other, self.root).arm.write_text(json.dumps(dict(arm, watch_id=other)))
            self.assertTrue(f.peer_message.grant_steward(*self.A, {'harness': self.h, 'session_id': 'y', 'name': 'y'}, 'watch',
                                                         later(), source='watch', steward_seat=None)['written'])
            self.assertNotIn('x', self.held(self.A))
        self.on_resolve, spawned = meanwhile, len(self.spawned)
        with mock.patch.object(self.ps, '_record', wraps=self.ps._record) as record:
            self.second_notice()
        self.assertEqual(({watch_id for watch_id, _arm in self.ps._watch_entries(self.root)}, record.call_count,
                          [argv[argv.index('--watch-id') + 1] for argv in self.spawned[spawned:]]),
                         ({self.first, other}, 0, [other]))
        self.assertEqual(([w for w in self.watching() if w[0] == self.A[1]], 'x' in self.held(self.A)), ([(self.A[1], 'x')], False))

    # -- S4 (12-09): the takeover wins; after it, only an act A makes since makes X A's -----------------------------------

    def wait(self, who, begun, answered, meanwhile=lambda: None, target='x'):
        """``who`` runs `peer-steward wait <harness>:<target> --until idle` itself: it begins at ``begun``, ``meanwhile`` runs
        (at the real time) while it waits, and X answers idle at ``answered``. The typed line it prints."""
        real, clock = self.ps._utc_now, [begun]

        def native(harness, sid, until, timeout, pane=None, server=None):
            clock[0] = None
            meanwhile()
            clock[0] = answered
            return {'result': {'agent': {'agent_status': 'idle', 'name': sid, 'pane_id': self.PANE, 'cwd': str(self.primary)}}}
        with mock.patch.object(self.ps, '_current_session_identity', return_value=(who[1], who[0])), \
                mock.patch.object(self.ps, '_steward_seat', return_value=None), \
                mock.patch.object(self.ps, '_utc_now', side_effect=lambda: clock[0] or real()), \
                mock.patch.object(self.ps.terminal_surface, 'wait_native', side_effect=native), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(self.ps.cmd_wait(self.ps.build_parser().parse_args(['wait', f'{self.h}:{target}', '--until', 'idle'])), 0)
        return out.getvalue()

    def test_26_a_wait_a_began_before_the_takeover_answers_after_it_and_x_stays_bs(self):
        """(rv-2220 A 🟡2, N5; S4: the answer goes to A, the steward stays B) A's `wait` on X began before B's SAVE and X
        answers after it: A gets its answer, and the wait counts as chosen when it began, so the later takeover wins. X and
        its watch stay B's, and nobody is told anything more."""
        told = []
        line = self.wait(self.A, later(-30), later(90), lambda: (self.panel(self.B, ('x', True)), told.extend(self.told)))
        self.assertEqual(line.split()[:3], ['state=idle', f'agent={self.h}', 'session_id=x'])
        self.taken_over()
        self.assertEqual(self.told, told)

    def test_26b_that_answer_landing_as_the_takeover_runs_is_no_newer_than_bs_claim(self):
        """(N5 under the takeover) The same wait answers as A's release starts, A's X entry still there: written at the time
        the wait began, it is no newer than B's claim, so the release lets it go and X is B's (3c's wait began after it)."""
        with self.while_taking_over(lambda: self.wait(self.A, later(-30), later(90)), start=True):
            self.panel(self.B, ('x', True))
        self.taken_over()

    def test_27_a_panel_check_or_a_wait_a_makes_after_the_takeover_is_its_new_choice(self):
        """(S4) After B's SAVE, A checking X in its panel again takes X back (B told once); after B's next SAVE, a `wait` A
        begins on X then makes X A's too, at the time it began."""
        self.panel(self.B, ('x', True))
        told = len(self.told_to(self.B))   # B's own SAVE
        self.assertEqual(self.panel(self.A, ('x', True)), [('x', True, '')])
        self.assertEqual((self.winners(), self.held(self.B), self.watching(), len(self.told_to(self.B))),
                         ({'x': self.A[1]}, {'-'}, [(self.A[1], 'x')], told + 1))
        self.assertEqual(self.panel(self.B, ('x', True)), [('x', True, '')])
        begun = later(30)
        self.assertEqual(self.wait(self.A, begun, later(60)).split()[0], 'state=idle')
        self.assertEqual((self.winners(), self.ts(self.A)), ({'x': self.A[1]}, begun))

    # -- reviews of #2232 (12-09): a wait's answer takes nothing back once its steward let go of X since it began, by
    #    the watches of its on X not ending then; an unreadable marker or watch folder takes nothing back either ------

    def test_32_a_wait_begun_naming_no_x_takes_nothing_back_after_a_checks_it_and_b_takes_it_over_meanwhile(self):
        """(rv-2232 A 🟡1, Q8; #2232 residual 1, example 2) A let X go before its `wait` on X began, so it named no X then.
        Meanwhile A checks X in its panel and B's SAVE takes it over, ending that watch (one not ending as the wait began)
        released: that keeps the answer from taking X back. X is B's, and once B lets it go, X has no steward."""
        with mock.patch.object(self.ps, '_utc_now', return_value=later(-60)):
            self.ps.release_steward_target(*self.A, self.h, 'x')   # a minute before; the wait begins half a minute before

        def meanwhile():
            self.panel(self.A, ('x', True))
            self.panel(self.B, ('x', True))
        self.assertEqual(self.wait(self.A, later(-30), later(90), meanwhile).split()[0], 'state=idle')
        self.assertEqual((self.winners(), 'x' in self.held(self.A), self.watching()), ({'x': self.B[1]}, False, [(self.B[1], 'x')]))
        self.panel(self.B, ('x', False))
        self.assertEqual(self.winners(), {})

    def test_33_a_marker_unreadable_as_the_wait_begins_counts_as_naming_x(self):
        """(rv-2232 A 🟡1, Q7) A's marker cannot be read as its `wait` begins: that counts as naming X, so after B's SAVE took X
        over meanwhile the answer takes nothing back, and once B lets X go, X has no steward. The answer still reaches A."""
        real, calls = self.ps._names_target, []

        def names(*args, **kwargs):   # the first read, as the wait begins, fails inside
            calls.append(None)
            with (mock.patch.object(self.ps.peer_message, 'steward_evidence_targets', side_effect=OSError('unreadable'))
                  if len(calls) == 1 else contextlib.nullcontext()):
                return real(*args, **kwargs)
        with mock.patch.object(self.ps, '_names_target', side_effect=names):
            line = self.wait(self.A, later(-30), later(90), lambda: self.panel(self.B, ('x', True)))
        self.assertEqual(line.split()[0], 'state=idle')
        self.taken_over()
        self.panel(self.B, ('x', False))
        self.assertEqual(self.winners(), {})

    def observer_holds(self, watch_id):
        """``watch_id``'s observer is live: it holds the watch lock, so a release only leaves its end request."""
        fd = os.open(self.ps._watch_paths(watch_id, self.root).lock, os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        self.addCleanup(os.close, fd)
        return fd

    def test_34_a_wait_begun_in_the_second_its_steward_let_x_go_itself_is_its_new_choice(self):
        """(rv-2232 B 🔴2, W2) A lets X go itself and begins `wait X` in that same second: its watch on X had ended as the wait
        began, so nothing was let go since. The answer writes X at the time the wait began, as on main."""
        begun = later(-30)
        with mock.patch.object(self.ps, '_utc_now', return_value=begun):
            self.ps.release_steward_target(*self.A, self.h, 'x')
        self.assertEqual(self.wait(self.A, begun, later(90)).split()[0], 'state=idle')
        self.assertEqual((self.winners(), self.ts(self.A)), ({'x': self.A[1]}, begun))

    def test_35_a_release_whose_receipt_comes_after_the_wait_began_is_no_release_since(self):
        """(rv-2232 B 🔴2, W3) A lets X go while X's observer is live: only the end request stands as the wait begins, and the
        observer writes the receipt while the wait runs. That watch was ending already, so the answer writes X."""
        fd = self.observer_holds(self.first)
        with mock.patch.object(self.ps, '_utc_now', return_value=later(-60)):
            self.ps.release_steward_target(*self.A, self.h, 'x')
        self.assertFalse(self.ps._watch_paths(self.first, self.root).receipt.exists())

        def observer_settles():
            fcntl.flock(fd, fcntl.LOCK_UN)
            arm = json.loads(self.ps._watch_paths(self.first, self.root).arm.read_text())
            self.ps._settle_terminal_watch_if_unobserved(self.first, arm, self.root, reason_override='target-released')
        self.assertEqual(self.wait(self.A, later(-30), later(90), observer_settles).split()[0], 'state=idle')
        self.assertEqual((self.receipt(self.first)['reason'], self.winners()), ('target-released', {'x': self.A[1]}))

    def test_36_an_end_request_left_pending_before_the_wait_began_is_no_release_since(self):
        """(rv-2232 B 🔴2, W4) A let X go an hour ago and X's observer never settled it (its end request still pending): A's
        `wait X` now writes X, as on main."""
        self.observer_holds(self.first)
        with mock.patch.object(self.ps, '_utc_now', return_value=later(-3600)):
            self.ps.release_steward_target(*self.A, self.h, 'x')
        self.assertEqual(self.wait(self.A, later(-30), later(90)).split()[0], 'state=idle')
        self.assertFalse(self.ps._watch_paths(self.first, self.root).receipt.exists())
        self.assertEqual(self.winners(), {'x': self.A[1]})

    def test_37_a_new_wait_begun_in_the_second_of_the_takeover_writes_x(self):
        """(rv-2232 B 🔴2, W5) B's SAVE takes X over and A begins a new `wait X` in that same second: A's watch had ended as
        the wait began, so the answer writes X, chosen at that second (B's claim's own; the screen breaks that tie as for a
        `watch` A made in it)."""
        begun = later(-30)
        with mock.patch.object(self.ps, '_utc_now', return_value=begun):
            self.panel(self.B, ('x', True))
        self.assertEqual(self.wait(self.A, begun, later(90)).split()[0], 'state=idle')
        self.assertEqual((self.held(self.A), self.ts(self.A), self.ts(self.B)), ({'-', 'x'}, begun, begun))

    def test_38_an_unreadable_watch_folder_takes_nothing_back_and_a_missing_one_is_no_release(self):
        """(rv-2232 B 🟡1, W6) A let X go long before its `wait X`. A watch folder that cannot be listed may hide a release
        since the wait began, so the answer writes nothing (the answer still reaches A); a folder that is not there holds no
        watch at all, and the answer writes X."""
        with mock.patch.object(self.ps, '_utc_now', return_value=later(-600)):
            self.ps.release_steward_target(*self.A, self.h, 'x')
        unlistable = self.base / 'watches-unlistable'
        unlistable.write_text('')   # (a listing fails: not a folder)
        with mock.patch.object(self.ps, '_watch_root', return_value=unlistable):
            self.assertEqual(self.wait(self.A, later(-30), later(90)).split()[0], 'state=idle')
        self.assertNotIn('x', self.held(self.A))
        with mock.patch.object(self.ps, '_watch_root', return_value=self.base / 'watches-missing'):
            self.assertEqual(self.wait(self.A, later(-30), later(90)).split()[0], 'state=idle')
        self.assertIn('x', self.held(self.A))

    # -- a person's /clear with nothing open (12-09, the 4th and 5th live checks): A's entry stays on X's old ID. The
    #    takeover, a wait, the grant, the panel list and the check read it as X2's by one rule (Fleet's `target_aim`) --

    def cleared(self, booked=False, watch_open=False):
        """A person's /clear in X's window starts X2 (``booked``: confirmed by the window's booking, a lineage edge; else
        none). Unless ``watch_open``, A's first watch told X idle and ended first, and nothing armed another: no watch
        follows X, and A's entry stays on X. The native registry has each session's ID now alone (no window join). X2's
        window ledger already names X2, as after its first prompt (before it: `cleared_unwritten`)."""
        if not watch_open:
            paths = self.ps._watch_paths(self.first, self.root)
            arm = json.loads(paths.arm.read_text())
            self.ps._write_json_atomic(paths.receipt, {'watch_id': self.first, 'state': 'idle', 'agent': arm['agent'],
                                                       'steward': arm['steward'], 'armed_ts': arm['armed_ts'],
                                                       'done_ts': later(-300), 'reason': None})
        self.clear('x', 'x2') if booked else self.opened('x2', 'clear', before='x')
        f.fleet_steward._registry_sessions.side_effect = lambda: [
            SimpleNamespace(harness=row.harness, session_id=row.session_id, cwd=row.cwd) for row in self.rows]
        self.assertEqual((self.ho.chain_end(self.h, 'x')[0], self.winners()), ('x2' if booked else 'x', {} if watch_open else {
            'x2': self.A[1]}))

    def marker_of(self, who):
        return json.loads(f.peer_message.steward_marker_path(*who).read_text())

    def panel_rows(self, who):
        """``who``'s panel list rows for X: ``[(session id, checked)]``."""
        from fleet import session_panel
        return [(row['sid'], row['held']) for row in session_panel.steward_choices(*who)['rows'] if row['sid'] in ('x', 'x2', 'x3')]

    def taken_over_meanwhile(self, booked=False):
        """A's `wait X2` begun after the /clear while B's SAVE takes X2 over: the answer reaches A and writes nothing, X2 is
        B's, and once B lets it go it has no steward."""
        line = self.wait(self.A, later(-30), later(90), lambda: self.panel(self.B, ('x2', True)), target='x2')
        self.assertEqual(line.split()[:3], ['state=idle', f'agent={self.h}', 'session_id=x2'])
        self.assertEqual((self.winners(), self.held(self.A), self.watching()), ({'x2': self.B[1]}, {'-'}, [(self.B[1], 'x2')]))
        self.panel(self.B, ('x2', False))
        self.assertEqual(self.winners(), {})

    def test_39_a_wait_begun_after_a_plain_clear_takes_nothing_back_after_a_takeover(self):
        """(4th live check, defect 1; rc T1) A's entry on X names X2 as the takeover reads it, so A's `wait X2` begins naming
        X2 and B's SAVE meanwhile wins. On main the wait began naming nothing and its answer wrote X2 back to A: shown as
        A's once B let it go."""
        self.cleared()
        self.taken_over_meanwhile()

    def test_40_with_no_takeover_the_answer_renews_as_entry_under_x2_alone(self):
        """(rc T2, T5; (2)) The answer renews A's entry under X2: one entry, keeping the server X's was recorded on (the
        wait runs under another default, 'work') and taking the time the wait began, and one row in A's panel list. The
        screen is read once, as the wait begins, never under the grant lock. On main X's entry stood beside X2's, both
        rows checked, with the wait's own server."""
        self.cleared()
        marker = self.marker_of(self.A)
        marker['targets']['x']['server'] = 'default'
        f.peer_message.steward_marker_path(*self.A).write_text(json.dumps(marker))
        del self.reads[:]
        begun = later(-30)
        with mock.patch.object(self.ps, '_HERDR_SESSION', 'work'):
            self.assertEqual(self.wait(self.A, begun, later(90), target='x2').split()[0], 'state=idle')
        self.assertEqual((self.held(self.A), self.winners(), self.ts(self.A, 'x2'), self.marker_of(self.A)['targets']['x2'].get(
            'server')), ({'x2'}, {'x2': self.A[1]}, begun, 'default'))
        self.assertEqual((self.reads.count('screen'), self.reads.count('screen-under-lock')), (1, 0))
        self.assertEqual(self.panel_rows(self.A), [('x2', True)])

    def test_41_a_booked_clear_with_no_watch_open_reads_the_same(self):
        """(rc T3) The /clear booked (a lineage edge) with no watch open to follow it: as in 39."""
        self.cleared(booked=True)
        self.taken_over_meanwhile()

    def test_42_an_old_id_live_on_a_row_of_its_own_stays_its_own_target(self):
        """(rc T4; #2213) X runs on in another window, on a row of its own: A's entry on X names no X2, so A's `wait X2`
        begins naming nothing, its answer is a new choice, and X keeps its own entry."""
        self.cleared()
        _TargetClear.x_ran_in_another_window(self)
        self.rows[-1].session_aliases.remove('x')   # the screen leaves a live ID out of a window's join
        self.rows.append(SimpleNamespace(harness=self.h, session_id='x', cwd=str(self.primary), session_aliases=[]))
        names, real = [], self.ps._names_target
        with mock.patch.object(self.ps, '_names_target', side_effect=lambda *a, **k: names.append(real(*a, **k)) or names[-1]):
            self.wait(self.A, later(-30), later(90), target='x2')
        self.assertEqual((names, self.held(self.A), self.winners()), ([False, False], {'x', 'x2'}, {'x': self.A[1], 'x2': self.A[1]}))

    def test_43_checking_x2_again_in_the_panel_renews_as_entry_and_leaves_the_waiting_check_notice(self):
        """((2)) A's panel lists X once, as X2 checked. Checking X2 again there renews A's entry under X2, no new choice: the
        check notice waiting for A stays and goes once. On main X and X2 were two checked rows, and the check notice was
        taken back as for a new target."""
        self.cleared()
        self.assertEqual(self.panel_rows(self.A), [('x2', True)])
        check = UnwatchTest.real_check(self, state='done', holder=self.A)
        check.register()
        old = check.waiting_notice()
        self.assertEqual(self.panel(self.A, ('x2', True)), [('x2', True, '')])
        self.assertEqual((self.held(self.A), self.panel_rows(self.A)), ({'x2'}, [('x2', True)]))
        self.assertEqual((check.real._notice_record(self.A[1], old)['state'], check.delivered()), ('pending', 1))

    def observed(self, who, state):
        """The real check over ``who``'s role (`_observe_role`: the native registry's rows, Fleet's liveness) with X's
        session reading ``state``: its targets, its flag and how many targets its `waiting=` line names."""
        import peer_steward_native
        spec = importlib.util.spec_from_file_location('steward_check', Path(__file__).with_name('steward_check.py'))
        real = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(real)
        native = lambda h, s, *a, **k: {'result': {'agent': {'agent_status': state, 'cwd': str(self.primary)}}} if (  # noqa: E731
            h, s) == (self.h, self.current) else None
        with mock.patch.object(real, '_session_liveness', side_effect=lambda h, s, *a, **k: self.ps.native_lifetime(h, s)), \
                mock.patch.object(peer_steward_native, 'native_agent', side_effect=native):
            seen = real._observe_role(*who)
        return ([(t['name'], t['session_id'], t['state'], t['liveness']) for t in seen['targets']], seen['flagged'],
                len(real.waiting_targets(seen)))

    def test_44_the_check_reads_x2s_state_after_a_plain_clear(self):
        """((3), the 5th live check) The check reads X by its ID now: resting, `state=idle` and on its `waiting=` line;
        working, `state=working`. On main it read X's old ID: `state=unknown`, on no `waiting=` line."""
        self.cleared()
        self.assertEqual(self.observed(self.A, 'idle'), ([('x', 'x2', 'idle', 'live')], True, 1))
        self.assertEqual(self.observed(self.A, 'working'), ([('x', 'x2', 'working', 'live')], True, 0))

    def test_45_a_watch_left_on_x_counts_as_one_on_x2(self):
        """((5), rc §3 `_target_watches`) A's watch on X stays open over the /clear, its entry lost (the entry limit), so A's
        `wait X2` begins naming nothing. Meanwhile A lets X2 go itself, ending that watch released: a release since the
        wait began, so the answer writes nothing. On main the watch on X was none on X2, and the answer wrote X2 back."""
        marker = self.marker_of(self.A)
        marker['targets'] = {'-': {'harness': 'unknown', 'session_id': None, 'name': '-', 'kind': 'explicit',
                                   'ts': f.TS, 'source': 'explicit'}}
        f.peer_message.steward_marker_path(*self.A).write_text(json.dumps(marker))
        self.cleared(watch_open=True)

        def meanwhile():
            answer = self.ps.release_steward_target(*self.A, self.h, 'x2')
            self.assertEqual((answer['status'], answer['watches']), ('released', 1))
        self.assertEqual(self.wait(self.A, later(-30), later(90), meanwhile, target='x2').split()[0], 'state=idle')
        self.assertEqual((self.receipt(self.first)['reason'], self.held(self.A), self.winners(), self.watching()),
                         ('target-released', {'-'}, {}, []))


    # -- fix 1 (12-10, rv-2240): the runner's periodic check, two Herdr servers, #2213 under the lock, one lineage read,
    #    an old ID's window ------------------------------------------------------------------------------------------

    def periodic(self, state):
        """The runner's due pass (`advance` -> `_due`) over A's check duty in an environment with no Herdr variable (the
        runner's own), X's session reading ``state``: the pass's reason, its phase and the targets it counts waiting."""
        import peer_obligations
        import peer_steward_native
        spec = importlib.util.spec_from_file_location('steward_check', Path(__file__).with_name('steward_check.py'))
        real = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(real)
        clock = [time.time()]
        native = lambda h, s, *a, **k: {'result': {'agent': {'agent_status': state, 'cwd': str(self.primary)}}} if (  # noqa: E731
            h, s) == (self.h, self.current) else None
        bare = {key: value for key, value in os.environ.items() if not key.startswith(('HERDR_', 'AGENT_HERDR'))}
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.dict(sys.modules, {'steward_check': real}))
            for name in ('ensure_normal_runner', 'request_dispatch_reconciliation'):  # no runner process
                stack.enter_context(mock.patch.object(peer_obligations, name, return_value=False))
            for name, value in (('_session_liveness', lambda h, s, *a, **k: self.ps.native_lifetime(h, s)),
                                ('_human_wait_open', lambda *a, **k: False), ('_release_if_window_closed', lambda *a, **k: False),
                                ('_now', lambda: clock[0])):
                stack.enter_context(mock.patch.object(real, name, side_effect=value))
            stack.enter_context(mock.patch.object(peer_steward_native, 'native_agent', side_effect=native))
            stack.enter_context(mock.patch.dict(os.environ, bare, clear=True))
            store, duty = real._store(), real.duty_id(*self.A)
            store._record_path(duty).unlink(missing_ok=True)
            self.assertIsNotNone(real.register(*self.A, now=clock[0], ensure_runner=False))
            clock[0] += real.interval_seconds() + 1000
            real.advance(store.get(duty), store, now=clock[0])
            seen = store.get(duty)['observation']
        return seen.get('reason'), seen.get('phase'), sorted(seen.get('waiting_since') or {})

    def test_46_the_runners_periodic_check_counts_a_resting_x2_with_no_herdr_in_its_environment(self):
        """(fix 1 (1), rv 🔴1) X's window ledger is keyed as its hooks in a Herdr pane key it; the runner's due pass runs with
        no Herdr variable. With X A's only target, and with another entry beside it, the resting X2 is counted waiting and
        the notice goes; working, it is not counted. Before, the pass read the window by its own environment: with X alone
        no flag (`no-steward-flag`), with another entry nothing waiting."""
        self.cleared()
        self.assertEqual((self.periodic('idle')[1:], self.periodic('working')[2]), (('notified', ['x2']), []))
        marker = self.marker_of(self.A)
        marker['targets']['-'] = {'harness': 'unknown', 'session_id': None, 'name': '-', 'kind': 'explicit',
                                  'ts': f.TS, 'source': 'explicit'}
        f.peer_message.steward_marker_path(*self.A).write_text(json.dumps(marker))
        self.assertEqual((self.periodic('idle')[1:], self.periodic('working')[2]), (('notified', ['x2']), []))

    def test_47_a_wait_and_a_save_in_two_herdr_servers_read_one_window_for_x(self):
        """(fix 1 (1), rv 🟡3) A waits from a pane of another Herdr server (its environment names that server's socket), B
        saves from the default one. Both read A's entry on X by X's own window, so B's SAVE wins and A's answer takes
        nothing back. Before, A's wait read the window by its own server and named nothing: its answer wrote X2 back."""
        self.cleared()

        def save():
            with mock.patch.dict(os.environ, {'HERDR_SOCKET_PATH': herdr_socket()}):
                self.panel(self.B, ('x2', True))
        with mock.patch.dict(os.environ, {'HERDR_SOCKET_PATH': herdr_socket('work')}):
            line = self.wait(self.A, later(-30), later(90), save, target='x2')
        self.assertEqual(line.split()[:3], ['state=idle', f'agent={self.h}', 'session_id=x2'])
        self.assertEqual((self.winners(), self.held(self.A)), ({'x2': self.B[1]}, {'-'}))
        self.panel(self.B, ('x2', False))
        self.assertEqual(self.winners(), {})

    def wait_in(self, target, begun, answered, pane):
        with mock.patch.object(type(self), 'PANE', pane):
            return self.wait(self.A, begun, answered, target=target)

    def test_48_an_old_id_resumed_on_a_row_of_its_own_keeps_its_entry_under_the_grant_lock(self):
        """(fix 1 (2), rv 🔴2, #2213) Product steps alone: A's entry on X and no watch file; a booked /clear X -> X2; A waits X2;
        X is resumed in another window, on a row of its own; A waits X; A waits X2 again, naming X2 by its older entry
        before any screen read. X keeps its own entry and stays A's. Before, the grant took X's entry into X2 under the
        lock: the screen unread there counted as no row."""
        paths = self.ps._watch_paths(self.first, self.root)
        for name in ('arm', 'lock', 'log', 'receipt', 'ack', 'observation'):
            Path(getattr(paths, name)).unlink(missing_ok=True)
        self.clear('x', 'x2')
        f.fleet_steward._registry_sessions.side_effect = lambda: [
            SimpleNamespace(harness=row.harness, session_id=row.session_id, cwd=row.cwd) for row in self.rows]
        self.wait_in('x2', later(-30), later(-20), self.PANE)
        self.assertEqual(self.held(self.A), {'x2'})
        _TargetClear.x_ran_in_another_window(self)
        with contextlib.suppress(ValueError):
            self.rows[-1].session_aliases.remove('x')   # the screen leaves a live ID out of a window's join
        self.rows.append(SimpleNamespace(harness=self.h, session_id='x', cwd=str(self.primary), session_aliases=[]))
        self.current = 'x'
        self.wait_in('x', later(0), later(5), '%o')
        self.current = 'x2'
        self.wait_in('x2', later(20), later(30), self.PANE)
        self.assertEqual((self.held(self.A), self.winners()), ({'x', 'x2'}, {'x': self.A[1], 'x2': self.A[1]}))

    def dead_ids(self):
        """Beside X, A holds six dead IDs on six windows, a live session in three of them."""
        marker, base = self.marker_of(self.A), time.time() - 600
        for n in range(6):
            seat = self.tidy._pane_seat_of(f'%w{n}', endpoint=self.window.endpoint)
            self.tidy.record_event(seat, self.h, f'd{n}', 'start', source='startup', cwd=str(self.primary), now=base + n)
            marker['targets'][f'd{n}'] = {'harness': self.h, 'session_id': f'd{n}', 'name': f'd{n}', 'kind': 'watch',
                                          'ts': f.TS, 'source': 'watch', 'pane': f'%w{n}'}
            if n < 3:
                self.tidy.record_event(seat, self.h, f'live{n}', 'start', source='startup', cwd=str(self.primary), now=base + 60 + n)
                self.rows.append(SimpleNamespace(harness=self.h, session_id=f'live{n}', cwd=str(self.primary), session_aliases=[]))
        f.peer_message.steward_marker_path(*self.A).write_text(json.dumps(marker))

    def test_49_a_check_a_panel_list_and_a_grant_read_the_lineage_at_most_once(self):
        """(fix 1 (3), rv 🔴3) Beside X, A holds six dead IDs on six windows, a live session in three of them. The check, the
        panel list and a wait's grant under its lock each build the /clear lineage graph once at most (before: once per row,
        entry and candidate, every build reading every window ledger)."""
        self.cleared()
        self.dead_ids()
        builds, patch = _Takeover.parses(self)  # (12-11: on every copy of the lineage module the process reads with)
        with patch:
            self.observed(self.A, 'idle')
            check = len(builds)
            self.panel_rows(self.A)
            panel = len(builds) - check
            del builds[:]
            self.wait(self.A, later(-30), later(90), target='x2')
        self.assertLessEqual(max(check, panel, builds.count(True)), 1, (check, panel, builds))

    def test_50_an_old_ids_entry_passes_on_its_window_only_while_x_is_on_it(self):
        """(fix 1 (5), rv 🟡2) X's entry recorded X's window on server 'work' and when X was first chosen. After a booked
        /clear X2 runs in another window: A's `wait X2` renews the entry under X2 on X2's own window and the server the
        wait saw it on, keeping when it was first chosen. (On the same window the recorded server stays: 40.) Before,
        X's old window and server replaced X2's."""
        self.cleared(booked=True)
        marker = self.marker_of(self.A)
        marker['targets']['x'].update(server='work', start_ts='2026-10-01T00:00:00Z')
        f.peer_message.steward_marker_path(*self.A).write_text(json.dumps(marker))
        self.wait_in('x2', later(-30), later(90), '%n')
        entry = self.marker_of(self.A)['targets']['x2']
        self.assertEqual((self.held(self.A), entry.get('pane'), entry.get('server'), entry.get('start_ts')),
                         ({'x2'}, '%n', 'default', '2026-10-01T00:00:00Z'))

    # -- follow-up (12-11; rv-2240 B, the 6th live check): a person's /clear before the target's first prompt, the wait's
    #    lineage cost, a Herdr socket off its configured place, a lineage that left X's window, the legacy window key --------

    def processes(self):
        """The process table this test stands in, ``{pid: (row, comm, environment)}``, read through every copy of
        `process_row` and Fleet's `procscan` this process holds (the fixture's module table can leave Fleet's collector an
        earlier test's copy); any other pid is the real table's. The native registry lists each session of the screen by
        its ID, and on its process each one `shell_window` placed (``self.registered``)."""
        if getattr(self, 'proc_table', None) is None:
            from fleet.collectors import procscan
            self.proc_table, self.registered = {}, {}
            table = self.proc_table

            def patch(module, name, value):
                patcher = mock.patch.object(module, name, side_effect=value)
                patcher.start()
                self.addCleanup(patcher.stop)
            modules = [sys.modules.get('process_row'), f.fleet_steward._utility('process_row'),
                       *(getattr(module, 'process_row', None) for module in (
                           sys.modules.get('session_shell'), f.fleet_steward._utility('session_shell')))]
            for module in {id(module): module for module in modules if module}.values():
                patch(module, 'row', lambda pid, _real=module.row: dict(table[pid][0]) if pid in table else _real(pid))
            for name, value in (('read_environ', lambda pid: dict(table[int(pid)][2])),
                                ('read_proc_start', lambda pid: table[int(pid)][0]['start']),
                                ('_comm_of', lambda pid: table[int(pid)][1])):
                patch(procscan, name, lambda pid, _value=value, _real=getattr(procscan, name): (
                    _value(pid) if int(pid) in table else _real(pid)))
            f.fleet_steward._registry_sessions.side_effect = lambda: [
                *(SimpleNamespace(harness=row.harness, session_id=row.session_id, cwd=row.cwd, **(
                    self.registered.get((row.harness, row.session_id), {})[1] if (row.harness, row.session_id)
                    in self.registered else {})) for row in self.rows),
                *(SimpleNamespace(harness=key[0], session_id=key[1], cwd=cwd, **fields) for key, (cwd, fields)
                  in self.registered.items() if key not in {(row.harness, row.session_id) for row in self.rows})]
        return self.proc_table

    def shell_window(self, sid, *, pane=None, socket=None, inside=None, binding=True, live_start=None, cwd=None, n=0,
                     proc=True):
        """<harness>:<sid>'s native TUI runs in a session shell in ``pane`` (X's window) of the Herdr server listening on
        ``socket``: the native registry lists it on its process (start '77'), a shell binding names it there, and the
        process table holds native -> shell host -> the pane's shell -> the Herdr server, the host leading the pane's
        terminal. ``inside``: 'tmux' (a tmux started in that pane: the session in tmux pane %5) or 'editor' (an editor's
        terminal in that pane). Not ``binding``: a plain process, no session shell. ``live_start``: the start its pid has
        now (reused). Not ``proc``: its process unread (no /proc). Every environment names ``pane`` and ``socket``."""
        table, base, uid = self.processes(), SEATED_PID + 10 * n, os.getuid()
        native, host, shell, editor, outer, server = (base + k for k in range(6))
        pty = 34816 + base % 997

        def row(pid, parent, tty, tpgid, start=None):
            return {'pid': pid, 'parent': parent, 'start': start or str(1000 + pid % 1000), 'uid': uid, 'state': 'S',
                    'tty': tty, 'pgid': pid, 'tpgid': tpgid}
        env = {'HERDR_PANE_ID': pane or self.PANE, 'HERDR_SOCKET_PATH': socket or herdr_socket()}
        if inside == 'tmux':
            env.update(TMUX='/tmp/tmux-1/default,1,0', TMUX_PANE='%5')
        rows = {native: (row(native, host, pty + 1, native, live_start or '77'), 'claude', env),
                host: (row(host, shell, pty, host), 'node', env)}
        if inside == 'tmux':  # tmux's server is a daemon: the pane's shell inside it is no Herdr pane's
            rows.update({shell: (row(shell, server, pty, host), 'zsh', env), server: (row(server, 1, 0, -1), 'tmux: server', {})})
        elif inside == 'editor':  # the editor leads the Herdr pane; the session leads only the editor's terminal
            rows.update({shell: (row(shell, editor, pty, host), 'zsh', env),
                         editor: (row(editor, outer, pty + 2, editor), 'nvim', env),
                         outer: (row(outer, server, pty + 2, editor), 'zsh', env), server: (row(server, 1, 0, -1), 'herdr', {})})
        else:
            rows.update({shell: (row(shell, server, pty, host), 'zsh', env), server: (row(server, 1, 0, -1), 'herdr', {})})
        if proc:
            table.update(rows)
        if binding:
            import session_shell
            path = session_shell.binding_path(self.h, host)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({
                'schema': session_shell.SCHEMA, 'harness': self.h, 'sid': sid, 'incarnation': 'ab' * 16,
                'host_pid': host, 'host_start': rows[host][0]['start'], 'native_pid': native, 'native_start': '77',
                'socket': f'/tmp/hs-{host}.sock'}))
            path.chmod(0o600)
            self.addCleanup(path.unlink, missing_ok=True)
        self.registered[(self.h, sid)] = (cwd or str(self.primary), {'pid': native, 'proc_start': '77'})

    def seated(self, sid, socket=None):
        """<harness>:<sid> right after a person's /clear in X's window: its session shell there names it."""
        self.shell_window(sid, socket=socket)

    def cleared_unwritten(self, socket=None):
        """A person's /clear in X's window starts X2 as the 6th live check saw it: until X2's first prompt the window's
        ledger has X alone (the hook's start row waits for the native record, `session_shell.lifecycle`, and the pane
        proof refuses the window until then, `pane_ownership._shell_seat_pane`; its first prompt writes it), while the
        native registry already lists X2 on X's process and Fleet draws X2's row with no join. A's first watch told X idle
        and ended first: nothing follows X, and A's entry stays on X."""
        paths = self.ps._watch_paths(self.first, self.root)
        arm = json.loads(paths.arm.read_text())
        self.ps._write_json_atomic(paths.receipt, {'watch_id': self.first, 'state': 'idle', 'agent': arm['agent'],
                                                   'steward': arm['steward'], 'armed_ts': arm['armed_ts'],
                                                   'done_ts': later(-300), 'reason': None})
        self.rows[:] = [row for row in self.rows if row.session_id != 'x']
        self.rows.append(SimpleNamespace(harness=self.h, session_id='x2', cwd=str(self.primary), session_aliases=[]))
        self.current = 'x2'
        self.seated('x2', socket=socket)
        self.assertEqual(({key[1] for key in self.tidy.session_summary(self.window)}, self.winners()), ({'x'}, {}))

    def first_prompt(self):
        """X2's first prompt: its hook writes X2's first row into X's window ledger, and Fleet's window join gives X2's
        row X."""
        self.tidy.record_event(self.window, self.h, 'x2', 'prompt', cwd=str(self.primary), now=time.time())
        live = {(row.harness, row.session_id) for row in self.rows}
        row = next(row for row in self.rows if row.session_id == 'x2')
        row.session_aliases = [old for old in self.tidy.pane_session_aliases(
            self.h, 'x2', self.PANE, str(self.primary), endpoint=self.window.endpoint) if (self.h, old) not in live]
        self.assertIn('x', row.session_aliases)

    def test_51_the_check_and_the_panel_read_x2_before_its_first_prompt(self):
        """(follow-up (0), the 6th live check) Right after a person's /clear, X's window ledger has X alone and the native
        registry has X2 on X's process. The check reads X2's state (resting: on its `waiting=` line, also in the runner's
        pass with no Herdr variable), and A's panel lists X once, as X2 checked. Before, `state=unknown` on no `waiting=`
        line (as the 6th live check saw), and two rows, X checked."""
        self.cleared_unwritten()
        self.assertEqual(self.observed(self.A, 'idle'), ([('x', 'x2', 'idle', 'live')], True, 1))
        self.assertEqual(self.periodic('idle')[1:], ('notified', ['x2']))
        self.assertEqual(self.panel_rows(self.A), [('x2', True)])

    def test_52_a_wait_on_x2_before_its_first_prompt_renews_as_entry(self):
        """(follow-up (0)) A's `wait X2` answered before X2's first prompt renews A's entry under X2: one entry, one row.
        Before, X's entry stood beside X2's."""
        self.cleared_unwritten()
        self.assertEqual(self.wait(self.A, later(-30), later(90), target='x2').split()[0], 'state=idle')
        self.assertEqual((self.held(self.A), self.panel_rows(self.A)), ({'x2'}, [('x2', True)]))

    def test_53_a_takeover_before_x2s_first_prompt_leaves_x2_with_no_steward_after_it(self):
        """(follow-up (0), the 6th live check's reading) A's `wait X2` begins before X2's first prompt; B's SAVE takes X2
        over meanwhile: the answer reaches A and writes nothing, and A's entry on X is let go. X2's first prompt then writes
        its window ledger (Fleet's window join gives X2's row X): X2 stays B's, and once B lets it go it has no steward.
        Before, A's entry on X stayed, named X2 again after that prompt, and X2 showed as A's once B let it go."""
        self.cleared_unwritten()
        line = self.wait(self.A, later(-30), later(90), lambda: self.panel(self.B, ('x2', True)), target='x2')
        self.assertEqual(line.split()[:3], ['state=idle', f'agent={self.h}', 'session_id=x2'])
        self.assertEqual((self.winners(), self.held(self.A)), ({'x2': self.B[1]}, {'-'}))
        self.first_prompt()
        self.assertEqual(self.winners(), {'x2': self.B[1]})
        self.panel(self.B, ('x2', False))
        self.assertEqual(self.winners(), {})

    def handovers(self):
        """Every copy of `dispatch_seat_handover` this process reads the lineage with: the fixture's module table drops one
        a test imported, so Fleet's collector may hold an earlier test's."""
        return list({id(module): module for module in (self.ho, f.fleet_steward._utility('dispatch_seat_handover'),
                                                       sys.modules.get('dispatch_seat_handover')) if module}.values())

    def parses(self):
        """Count each read of the /clear lineage graph: every window ledger's bytes, parsed unless this process holds the
        same ones parsed (``(under the grant lock?)``). Each wait counted is a new process: nothing read before it."""
        parsed, stack = [], contextlib.ExitStack()
        for module in self.handovers():
            def counted(*args, _real=module._build_lineage_graph, **kwargs):
                parsed.append(bool(self.locks))
                return _real(*args, **kwargs)
            stack.enter_context(mock.patch.object(module, '_build_lineage_graph', side_effect=counted))
            module._LINEAGE_GRAPH_CACHE.clear()
        return parsed, stack

    def test_54_a_wait_builds_no_lineage_graph_and_none_under_the_grant_lock(self):
        """(follow-up (1), rv B 🟡2) Beside X, A holds six dead IDs on six windows and a watch. A's `wait X` (its entry under
        X's own ID) and, after a person's /clear, A's `wait X2` (its entry left on X) parse no ledger into the /clear lineage
        graph; nor does the 4th scene's worst order (X's entry asked first, B's SAVE in another process taking X2 over
        meanwhile, so the grant lock asks every other entry), under the grant lock or before it. Before, the screen's rows
        read their lineage ends on it as the wait began (0.8-1.25 s at 1,160 ledgers), and that order parsed it under the
        lock."""
        self.dead_ids()
        parsed, patch = self.parses()
        with patch:
            self.assertEqual(self.wait(self.A, later(-30), later(90)).split()[0], 'state=idle')
        self.cleared()
        parsed, patch = self.parses()
        with patch:
            self.assertEqual(self.wait(self.A, later(-30), later(90), target='x2').split()[0], 'state=idle')
        self.assertEqual(parsed, [])
        marker = self.marker_of(self.A)
        marker['targets'] = {'x': {**marker['targets']['x2'], 'session_id': 'x', 'ts': '2026-01-01T00:00:00Z'},
                             **{key: value for key, value in marker['targets'].items() if key != 'x2'}}
        f.peer_message.steward_marker_path(*self.A).write_text(json.dumps(marker))
        parsed, patch = self.parses()

        def save():  # B's SAVE in its own process: what it reads is not this one's
            held = len(parsed)
            self.panel(self.B, ('x2', True))
            del parsed[held:]
            for module in self.handovers():
                module._LINEAGE_GRAPH_CACHE.clear()
        with patch:
            line = self.wait(self.A, later(-30), later(90), save, target='x2')
        self.assertEqual((line.split()[0], parsed, self.winners().get('x2'), 'x2' in self.held(self.A)),
                         ('state=idle', [], self.B[1], False))

    def rekey(self, socket):
        """X's window ledger as its hooks key it when Herdr listens on ``socket`` ('': the endpoint-free legacy key)."""
        window = self.tidy._pane_seat_of(self.PANE, endpoint=self.tidy._env_endpoint_scope(
            {'HERDR_SOCKET_PATH': socket}) if socket else '')
        for path in list((self.tidy.state_root() / 'sessions').glob(self.window.key + '*')):
            os.replace(path, path.with_name(window.key + path.name[len(self.window.key):]))
        self.window = window

    def test_55_a_herdr_socket_off_its_configured_place_reads_xs_window(self):
        """(follow-up (2), rv B 🟡1) Herdr runs on another configuration folder: X's window ledger is keyed by the socket its
        panes export, which the configured place does not give. A waits and B saves from panes of that same server (their
        environments export that socket): both read A's entry on X by X's window, so B's SAVE wins, A's answer takes
        nothing back, and once B lets X2 go it has no steward. Before, both read the configured place alone: A's answer
        wrote X2 back, shown as A's once B let it go."""
        socket = os.path.join(str(self.base), 'alt-herdr', 'herdr.sock')
        self.rekey(socket)
        self.cleared()

        def save():
            with mock.patch.dict(os.environ, {'HERDR_SOCKET_PATH': socket}):
                self.panel(self.B, ('x2', True))
        with mock.patch.dict(os.environ, {'HERDR_SOCKET_PATH': socket}):
            line = self.wait(self.A, later(-30), later(90), save, target='x2')
        self.assertEqual((line.split()[0], self.winners(), self.held(self.A)), ('state=idle', {'x2': self.B[1]}, {'-'}))
        with mock.patch.dict(os.environ, {'HERDR_SOCKET_PATH': socket}):
            self.panel(self.B, ('x2', False))
        self.assertEqual(self.winners(), {})

    def chained(self):
        """X -> X2 by a booked /clear in X's window; X2 resumed in window %n and cleared there (booked) -> X3: a lineage that
        left X's window. A's entry stays on X (no watch open); the native registry has each session's ID now alone."""
        self.cleared(booked=True)
        window = self.window
        self.window = self.tidy._pane_seat_of('%n', endpoint=window.endpoint)
        self.tidy.record_event(self.window, self.h, 'x2', 'start', source='resume', cwd=str(self.primary), now=time.time())
        with mock.patch.object(type(self), 'PANE', '%n'):
            self.clear('x2', 'x3')
        self.window = window
        f.fleet_steward._registry_sessions.side_effect = lambda: [
            SimpleNamespace(harness=row.harness, session_id=row.session_id, cwd=row.cwd) for row in self.rows]
        self.assertEqual((self.ho.chain_end(self.h, 'x'), self.held(self.A)), (('x3', 'successor'), {'x'}))

    def test_56_a_lineage_that_left_xs_window_is_x3_for_the_check_the_panel_and_a_wait(self):
        """(follow-up (3), rv B 🟡3) After X -> X2 -> X3 left X's window, the check reads A's entry on X as X3 (resting: on
        its `waiting=` line), A's panel lists it once, as X3 checked, and A's `wait X3` renews the entry under X3 alone.
        Before, `state=unknown` on no `waiting=` line, two rows, and A held X beside X3."""
        self.chained()
        self.assertEqual(self.observed(self.A, 'idle'), ([('x', 'x3', 'idle', 'live')], True, 1))
        self.assertEqual(self.panel_rows(self.A), [('x3', True)])
        with mock.patch.object(type(self), 'PANE', '%n'):
            self.assertEqual(self.wait(self.A, later(-30), later(90), target='x3').split()[0], 'state=idle')
        self.assertEqual((self.held(self.A), self.panel_rows(self.A)), ({'x3'}, [('x3', True)]))

    def test_57_a_takeover_of_x3_lets_go_of_as_entry_on_x(self):
        """(follow-up (3), rv B 🟡3) The 4th scene after a lineage left X's window: A's `wait X3` begins, B's SAVE takes X3
        over meanwhile; A's entry on X is let go, the answer writes nothing, and once B lets X3 go it has no steward.
        Before, A's entry on X stayed and the answer wrote X3 back: X3 showed as A's once B let it go."""
        self.chained()
        with mock.patch.object(type(self), 'PANE', '%n'):
            line = self.wait(self.A, later(-30), later(90), lambda: self.panel(self.B, ('x3', True)), target='x3')
        self.assertEqual((line.split()[0], self.winners(), self.held(self.A)), ('state=idle', {'x3': self.B[1]}, {'-'}))
        self.panel(self.B, ('x3', False))
        self.assertEqual(self.winners(), {})

    def test_58_the_check_and_the_panel_join_xs_window_by_its_endpoint_free_key(self):
        """(follow-up (5), rv B 🟡5) X's window ledger under the endpoint-free legacy key (a pane whose hooks had no Herdr
        socket to key by): after a person's /clear the check reads X2 and A's panel lists X once, as X2 checked."""
        self.rekey('')
        self.cleared()
        self.assertEqual(self.observed(self.A, 'idle'), ([('x', 'x2', 'idle', 'live')], True, 1))
        self.assertEqual(self.panel_rows(self.A), [('x2', True)])

    def test_59_each_pass_reads_a_window_ledger_as_it_is_now(self):
        """(follow-up (4), rv B 🟡4) Panel passes in one process over A's entry on X: X3 appended to X's window ledger in the
        same second as X2 (two candidates: none), the file rewritten in place at the same size and time, removed and made
        again: each pass reads the window as it is then."""
        self.cleared()
        entry = dict(self.marker_of(self.A)['targets']['x'])
        rows = lambda: list(self.rows)  # noqa: E731
        self.assertEqual(f.fleet_steward.named_rows([entry], rows()), {(self.h, 'x2')})
        path = self.tidy._native_ledger_path(self.window)
        before = path.stat()
        self.tidy.record_event(self.window, self.h, 'x3', 'start', source='clear', cwd=str(self.primary), now=time.time())
        self.rows.append(SimpleNamespace(harness=self.h, session_id='x3', cwd=str(self.primary), session_aliases=[]))
        self.assertEqual(f.fleet_steward.named_rows([entry], rows()), {(self.h, 'x')})
        raw, stamp = path.read_bytes(), path.stat()
        swapped = raw.replace(b'"x3"', b'"y3"')
        with open(path, 'r+b') as handle:
            handle.write(swapped)
        os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        self.assertEqual((len(swapped), path.stat().st_mtime_ns), (len(raw), stamp.st_mtime_ns))
        self.assertEqual(f.fleet_steward.named_rows([entry], rows()), {(self.h, 'x2')})
        path.unlink()
        self.assertEqual(f.fleet_steward.named_rows([entry], rows()), {(self.h, 'x')})
        path.write_bytes(swapped)
        self.assertEqual((before.st_size < len(raw), f.fleet_steward.named_rows([entry], rows())), (True, {(self.h, 'x2')}))

    # -- fix 1 (12-11, rv-2263 A): a session is seated in X's window only by that window's shell binding; the lineage stops
    #    at a merge, as the graph; the new path's guards --------------------------------------------------------------------

    def gone(self, new, cwd=None):
        """X's process is gone and A's first watch ended first: A's entry stays on X. ``new`` has a screen row of its own,
        not joined: a /clear before its first prompt, or another session."""
        paths = self.ps._watch_paths(self.first, self.root)
        arm = json.loads(paths.arm.read_text())
        self.ps._write_json_atomic(paths.receipt, {'watch_id': self.first, 'state': 'idle', 'agent': arm['agent'],
                                                   'steward': arm['steward'], 'armed_ts': arm['armed_ts'],
                                                   'done_ts': later(-300), 'reason': None})
        self.rows[:] = [row for row in self.rows if row.session_id != 'x']
        self.rows.append(SimpleNamespace(harness=self.h, session_id=new, cwd=cwd or str(self.primary), session_aliases=[]))
        self.current = new

    def unjoined(self, other, check=(False, 0)):
        """The check and A's panel read A's entry on X as X's own, unresolved, and ``other`` (listed unless of another
        repository) as no target of A's (main's answer): ``check``: (flag, waiting)."""
        from fleet import session_panel
        self.assertEqual(self.observed(self.A, 'idle'), ([('x', 'x', 'unknown', 'unknown')], *check))
        self.assertEqual(sorted((row['sid'], row['held']) for row in session_panel.steward_choices(*self.A)['rows']
                                if row['sid'] in ('x', 'x2', 'y', 'z', 'w')), sorted([('x', True)] + ([(other, False)] if other else [])))

    def test_60_a_session_in_a_tmux_inside_xs_window_is_not_x(self):
        """(fix 1 🔴1, rv63 s1) X ended; Y, an unrelated session of the repository, runs in a tmux started inside X's Herdr
        pane: its environment names X's pane, its hooks key the tmux pane. The check and A's panel do not read A's entry
        on X as Y, and A's `wait Y` writes Y as a new choice beside X. Before, Y was read as A's target (resting: on A's
        `waiting=` line) and the wait renewed A's entry on X as Y."""
        self.gone('y')
        self.shell_window('y', inside='tmux', binding=False)
        self.unjoined('y')
        self.assertEqual(self.wait(self.A, later(-30), later(90), target='y').split()[0], 'state=idle')
        self.assertEqual(self.held(self.A), {'x', 'y'})

    def test_61_a_session_shell_in_a_tmux_inside_xs_window_sits_in_the_tmux_pane(self):
        """(fix 1 🔴1) As 60, Y in its own session shell inside that tmux: its window is the tmux pane its shell binding
        leads, not X's."""
        self.gone('y')
        self.shell_window('y', inside='tmux')
        self.unjoined('y')

    def test_62_a_session_shell_in_an_editors_terminal_inside_xs_window_is_not_x(self):
        """(fix 1 🔴1) As 60, Y in a session shell in an editor's terminal inside X's pane: the editor leads X's pane, so
        no shell binding is that pane's."""
        self.gone('y')
        self.shell_window('y', inside='editor')
        self.unjoined('y')

    def test_63_a_reused_pid_seats_nothing(self):
        """(fix 1 🟡3, rv63 s2) The native registry's X2 record names a pid another process has now."""
        self.gone('x2')
        self.shell_window('x2', live_start='78')
        self.unjoined('x2')

    def test_64_a_session_of_another_repository_is_not_x(self):
        """(fix 1 🟡3, rv63 s3) Z of another repository sits in X's window right after it starts."""
        self.gone('z', cwd=str(self.other))
        self.shell_window('z', cwd=str(self.other))
        self.unjoined(None)

    def test_65_a_session_on_another_herdr_server_is_not_x(self):
        """(fix 1 🟡3, rv63 s4) Y sits in a pane of the same ID on another Herdr server ('work')."""
        self.gone('y')
        self.shell_window('y', socket=herdr_socket('work'))
        self.unjoined('y')

    def test_66_two_sessions_seated_in_xs_window_name_none(self):
        """(fix 1 🟡3, rv63 s5) Two sessions' shells name X's window (X2 on the screen, W in the registry alone)."""
        self.gone('x2')
        self.shell_window('x2')
        self.shell_window('w', n=1)
        self.unjoined('x2')

    def test_67_an_unread_process_seats_nothing(self):
        """(fix 1 🟡3, rv63 s6) No /proc (macOS): X2's process cannot be read."""
        self.gone('x2')
        self.shell_window('x2', proc=False)
        self.unjoined('x2')

    def test_68_x_resumed_elsewhere_in_the_gap_keeps_its_own_entry(self):
        """(fix 1 🟡3, rv63 s7; #2213) A person's /clear in X's window (X2 before its first prompt) and X resumed in window %n
        at once: X has a row of its own, so A's entry on X stays X's and A's `wait X2` writes X2 beside it."""
        self.gone('x2')
        self.rows.append(SimpleNamespace(harness=self.h, session_id='x', cwd=str(self.primary), session_aliases=[]))
        self.tidy.record_event(self.tidy._pane_seat_of('%n', endpoint=self.window.endpoint), self.h, 'x', 'start',
                               source='resume', cwd=str(self.primary), now=time.time())
        self.shell_window('x2')
        self.shell_window('x', pane='%n', n=1)
        self.assertEqual(self.observed(self.A, 'idle'), ([('x', 'x', 'unknown', 'live')], True, 0))
        self.assertEqual(self.panel_rows(self.A), [('x', True), ('x2', False)])
        self.wait(self.A, later(-30), later(90), target='x2')
        self.assertEqual((self.held(self.A), self.winners()), ({'x', 'x2'}, {'x': self.A[1], 'x2': self.A[1]}))

    def test_69_a_merge_on_the_lineage_joins_nothing(self):
        """(fix 1 🟡1, rv63 l3) X -> X2 -> X3 left X's window, and X3 has a second confirmed predecessor, Y2 (a merge), A's
        entry on Y2 too: as the lineage graph leaves that component unresolved, neither entry is read as X3. Before, both
        were (one row, checked)."""
        self.chained()
        seat = self.tidy._pane_seat_of('%m', endpoint=self.window.endpoint)
        self.tidy._append_ledger_entry(seat, {'ts': time.time(), 'harness': self.h, 'sid': 'x3', 'event': 'succession',
                                              'from': 'y2', 'source': 'tidy-clear'})
        marker = self.marker_of(self.A)
        marker['targets']['y2'] = {'harness': self.h, 'session_id': 'y2', 'name': 'y2', 'kind': 'watch', 'ts': f.TS,
                                   'source': 'watch', 'pane': '%m', 'server': 'default'}
        f.peer_message.steward_marker_path(*self.A).write_text(json.dumps(marker))
        self.assertEqual((self.ho.chain_end(self.h, 'x')[1], self.ho.chain_end(self.h, 'y2')[1]), ('unresolved', 'unresolved'))
        self.assertEqual(self.observed(self.A, 'idle'), ([('x', 'x', 'unknown', 'unknown'), ('y2', 'y2', 'unknown', 'unknown')],
                                                         False, 0))
        from fleet import session_panel
        self.assertEqual(sorted((row['sid'], row['held']) for row in session_panel.steward_choices(*self.A)['rows']
                                if row['sid'] in ('x', 'x3', 'y2')), [('x', True), ('x3', False), ('y2', True)])

    def test_70_a_long_lineage_is_read_to_its_start(self):
        """(fix 1 🟡1, rv63 l2) A lineage of 70 confirmed /clears, each in its own window: C0 is an earlier ID of C70, as
        the lineage graph reads it. Before, 65 or more back was not."""
        for k in range(1, 71):
            self.tidy._append_ledger_entry(self.tidy._pane_seat_of(f'%c{k}', endpoint=self.window.endpoint), {
                'ts': time.time(), 'harness': self.h, 'sid': f'c{k}', 'event': 'succession', 'from': f'c{k - 1}',
                'source': 'tidy-clear'})
        lineage = f.fleet_steward.Lineage()
        self.assertEqual((self.ho.chain_end(self.h, 'c0'), [lineage.related(self.h, f'c{70 - d}', 'c70') for d in (1, 64, 65, 70)]),
                         (('c70', 'successor'), [True, True, True, True]))


# The three takeover classes live in peer_steward_takeover.test.py (split so
# each file fits the suite timeout); _Takeover above is their shared scene.


class ClaudeTargetClearTest(_TargetClear, f.GrantFixture):
    harness = 'claude'

    def retire_to_codex(self):
        self.armed_on_its_process()
        self.h, self.PANE = 'codex', '%next'
        self.window = self.tidy._pane_seat_of(self.PANE, endpoint=self.window.endpoint)
        self.opened('x2', 'startup', before='x')
        self.runs('x2', elsewhere=True)
        self.ended.add('x')
        row = self.ho.record_retire_handover('x', 'claude', 'x2', 'codex', successor_seat=self.window)
        self.assertEqual(row['from'], {'harness': 'claude', 'sid': 'x'})

    def test_retired_claude_target_projects_and_rearms_once_on_codex(self):
        self.retire_to_codex()
        # The old row can linger during the handover. Only the current target
        # gets the relationship even before the watch itself is re-armed.
        self.session('x', self.primary, harness='claude')
        self.assertEqual(self.winners(), {'x2': 'a1'})
        self.runner_pass()
        self.runner_pass()
        receipt = self.receipt(self.first)
        self.assertEqual((receipt['state'], receipt['agent']['harness'], receipt['agent']['session_id']),
                         ('session-replaced', 'claude', 'x'))
        self.assertEqual((receipt['successor_harness'], receipt['successor_session_id']), ('codex', 'x2'))
        watch_id = self.followed()
        self.assertEqual(len(self.spawned), 1)
        arm = self.ps._read_json(self.ps._watch_paths(watch_id, self.root).arm)
        self.assertEqual((arm['agent']['harness'], arm['agent']['pane']), ('codex', '%next'))
        marker = self.ps._read_json(f.peer_message.steward_marker_path('claude', 'a1'))
        self.assertEqual(set(marker['targets']), {'x2'})
        self.assertEqual(marker['targets']['x2']['ts'], f.TS)
        self.assertEqual(self.winners(), {'x2': 'a1'})
        answer = self.unwatch('a1', 'claude:x')
        self.assertEqual(answer, (0, ['steward-target=released harness=claude session_id=x watches=1 marker=removed']))
        self.assertEqual(self.receipt(watch_id)['reason'], 'target-released')
        self.assertEqual((self.open_watches(), self.winners()), ([], {}))

    def test_simultaneous_retire_followers_arm_and_notify_once(self):
        self.retire_to_codex()
        with mock.patch.object(self.ps, '_follow_successor'):
            self.runner_pass()
        arm = self.ps._read_json(self.ps._watch_paths(self.first, self.root).arm)
        receipt = self.receipt(self.first)
        self.assertEqual(self.open_watches(), [])
        context = get_context('fork')
        checked = context.Barrier(2, timeout=20)
        cmd_watch, popen = self.ps.cmd_watch, self.ps.subprocess.Popen

        def observe(index):
            def watch_after_both_checked(args):
                # Both followers already passed their check for an active arm.
                checked.wait()
                return cmd_watch(args)

            def count_spawn(argv, *args, **kwargs):
                if '__watch-run' in argv:
                    (self.base / f'spawned-{index}').write_text(argv[argv.index('--watch-id') + 1])
                return popen(argv, *args, **kwargs)

            with mock.patch.object(self.ps, 'cmd_watch', side_effect=watch_after_both_checked), \
                    mock.patch.object(self.ps.subprocess, 'Popen', side_effect=count_spawn), \
                    mock.patch.object(self.ps, '_watcher_present', side_effect=lambda arm: bool(arm.get('watcher'))):
                self.assertEqual(self.ps._follow_successor(self.first, arm, receipt), 0)

        observers = [context.Process(target=observe, args=(index,)) for index in range(2)]
        try:
            for observer in observers:
                observer.start()
            for observer in observers:
                observer.join(timeout=25)
                self.assertEqual(observer.exitcode, 0)
        finally:
            checked.abort()
            for observer in observers:
                if observer.pid is None:
                    continue
                if observer.is_alive():
                    observer.kill()
                    observer.join(timeout=5)
                observer.close()

        (watch_id, steward, target, until, *_rest), = self.open_watches()
        self.assertEqual((steward, target, until, _rest[-1]), ('a1', 'x2', ['idle'], self.first))
        self.assertEqual([path.read_text() for path in self.base.glob('spawned-*')], [watch_id])
        self.assertEqual(self.winners(), {'x2': 'a1'})
        paths = self.ps._watch_paths(watch_id, self.root)
        arm = self.ps._read_json(paths.arm)
        with mock.patch('peer_steward_watch._queue_watch_notice') as queue:
            for _ in observers:
                self.assertTrue(self.ps._settle_terminal_watch_if_unobserved(
                    watch_id, arm, self.root, reason_override='watch-deadline'))
            queue.assert_called_once_with(self.ps._read_json(paths.arm)['notice_transfer_ref'], arm)

    def test_release_of_codex_during_retire_follow_does_not_restore_the_target(self):
        self.retire_to_codex()
        real, answers = self.ps._mark_observed, []

        def release_before_grant(*args, **kwargs):
            answers.append(self.unwatch('a1', 'codex:x2'))
            return real(*args, **kwargs)

        with mock.patch.object(self.ps, '_mark_observed', side_effect=release_before_grant):
            self.runner_pass()
        self.assertEqual(answers, [self.released('x2', 1)])
        self.assertEqual(len(self.spawned), 1)
        self.assertEqual(self.receipt(self.last_follow())['reason'], 'target-released')
        self.assertEqual((self.targets_of('a1'), self.open_watches(), self.winners()), ({'-'}, [], {}))

    def test_conflicting_retire_edges_never_select_either_successor(self):
        self.retire_to_codex()
        self.session('x3', self.primary, harness='opencode')
        self.ho._append_transition_row(self.tidy.Seat('pane', 'd4' * 8), {
            'event': 'handover', 'source': 'retire', 'ts': time.time(),
            'from': {'harness': 'claude', 'sid': 'x'}, 'harness': 'opencode', 'sid': 'x3', 'bindings': [],
        })
        self.assertEqual(self.winners(), {})
        self.runner_pass()
        receipt = self.receipt(self.first)
        self.assertEqual(receipt['state'], 'session-ended')
        self.assertNotIn('successor_session_id', receipt)
        self.assertEqual((self.targets_of('a1'), self.spawned), ({'x'}, []))


class CodexTargetClearTest(_TargetClear, f.GrantFixture):
    harness = 'codex'


class OpenCodeTargetClearTest(_TargetClear, f.GrantFixture):
    harness = 'opencode'


if __name__ == '__main__':
    unittest.main()
