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

    def real_check(self, state='working'):
        """The real check, carrier, collector and relation ledger over this fixture's marker
        writes; only what the check observes of its targets (`_observe_role`: one `state`) and
        session liveness are fixed. ``register()`` starts a fresh duty."""
        spec = importlib.util.spec_from_file_location('steward_check', Path(__file__).with_name('steward_check.py'))
        real = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(real)
        import dispatch_session_sweep as sweep
        import peer_obligations
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.dict(sys.modules, {'steward_check': real}))
        for name in ('ensure_normal_runner', 'request_dispatch_reconciliation'):  # no runner process
            stack.enter_context(mock.patch.object(peer_obligations, name, return_value=False))
        seen = {'targets': [{'name': 'w', 'harness': 'codex', 'session_id': 'child-a',
                             'state': state, 'liveness': 'live'}], 'pending_messages': 0}
        for name, value in (('_observe_role', lambda h, s: dict(seen)), ('_role_flagged', lambda h, s: True),
                            ('_human_wait_open', lambda h, s, now: False),
                            ('_session_liveness', lambda *a, **k: 'live'),
                            ('_release_if_window_closed', lambda *a, **k: False)):
            stack.enter_context(mock.patch.object(real, name, side_effect=value))
        store, duty, clock = real._store(), real.duty_id('claude', 'owner'), [1_000_000.0]
        check = SimpleNamespace(real=real, notices=[])

        def register():
            store._record_path(duty).unlink(missing_ok=True)
            self.assertIsNotNone(real.register('claude', 'owner', now=clock[0], ensure_runner=False))

        def runner(step):
            clock[0] += step
            real.advance(store.get(duty), store, now=clock[0])
            return store.get(duty)['observation']

        def delivered():
            claimed, _count = sweep.sweep_deliver(real._notice_root(), 'claude-parent-runtime', 'owner')
            sweep.ack_delivered(real._notice_root(), 'owner', claimed, acked_by='test')
            return len(claimed)

        def waiting_notice():
            observation = runner(real.interval_seconds() + 1000)
            self.assertEqual(observation['phase'], 'notified')
            return observation['notice_delivery_id']

        check.register, check.runner, check.delivered, check.waiting_notice = register, runner, delivered, waiting_notice
        return check

    def test_a_check_notice_made_before_the_steward_chose_again_is_not_sent(self):
        """Scene 11 on the real marker writes and the real check, carrier and relation ledger:
        a check notice waiting while `watch` takes a target, `unwatch` lets one go or empties
        the list is never delivered, and the next due check sends one notice. An unchanged
        list (a rewatch, `steward on`) still gets the waiting notice."""
        check = self.real_check()
        check.register()
        runner, delivered, waiting_notice = check.runner, check.delivered, check.waiting_notice
        waiting_notice()
        self.mark('child-a')  # the same target watched again
        self.assertEqual(f.peer_message.grant_steward('claude', 'owner', f.EXPLICIT_TO, 'explicit', f.TS,
                                                      source='explicit', steward_seat=None)['status'], 'extended')
        self.assertEqual(delivered(), 1)
        self.assertEqual(runner(100)['reason'], 'notice-acked')
        for change in ('taken', 'let-go', 'emptied'):
            with self.subTest(change=change):
                old = waiting_notice()
                if change == 'taken':
                    self.mark('child-c')
                else:
                    for sid in (('child-a',) if change == 'let-go' else ('child-b', 'child-c')):
                        self.assertEqual(self.unwatch('codex:' + sid)[0], 0)
                if change == 'taken':  # the carrier reaches it first
                    self.assertEqual(delivered(), 0)
                    self.assertEqual(runner(100)['reason'], 'notice-rejected')
                else:  # the runner reaches it first
                    self.assertEqual(runner(100)['reason'], 'targets-changed')
                    self.assertEqual(delivered(), 0)
                self.assertEqual(check.real._notice_record('owner', old)['state'], 'rejected')
                waiting_notice()
                self.assertEqual(delivered(), 1)  # one notice, made from the list as it is now
                self.assertEqual(runner(100)['reason'], 'notice-acked')
        self.assertEqual(self.targets(), {'-'})

    def test_a_quiet_role_gets_one_tidy_notice_through_a_contact_wait_an_id_or_a_new_choice(self):
        """Review of #2202: every target finished and the tidy notice waiting. A watch or wait
        on another repository's session, or an id joining a start target the collector already
        joined by name, is no new choice: the waiting notice arrives. A target taken and let
        go again drops it, and the next due check sends one. Each way the holder gets exactly
        one tidy notice, then none while nothing changes; the runner or the carrier first."""
        check = self.real_check(state='done')

        def contact_wait(first):  # what `wait` and `watch` both call
            self.session('far-' + first, self.other, harness='codex')
            self.ps._mark_observed('codex', 'far-' + first, 'far', ('owner', 'claude'),
                                   target_cwd=str(self.other), steward_seat=None)

        def id_joins_name(first):  # a `wait` on the window a `start` launched
            self.mark('kid-' + first, name='kid-name-' + first, pane='%k', server=None)

        def taken_and_let_go(first):
            self.mark('child-y')
        for shape in (contact_wait, id_joins_name, taken_and_let_go):
            for first in ('runner', 'carrier'):
                with self.subTest(shape=shape.__name__, first=first):
                    if shape is id_joins_name:  # the collector joins the start entry by its name
                        self.rows.append(SimpleNamespace(harness='codex', session_id='kid-' + first,
                                                         cwd=str(self.primary), runtime_name='kid-name-' + first))
                        to = {'harness': 'codex', 'name': 'kid-name-' + first, 'pane': '%k'}
                        self.assertTrue(f.peer_message.grant_steward('claude', 'owner', to, 'start', f.TS,
                                                                     source='start', steward_seat=None)['written'])
                    check.register()
                    notice = check.real._notice_record('owner', check.waiting_notice())
                    self.assertEqual(notice['receipt']['required_action'], 'tidy-and-release')
                    with self.as_owner():
                        shape(first)
                    dropped = shape is taken_and_let_go
                    if first == 'runner':
                        self.assertEqual(check.runner(100)['reason'],
                                         'targets-changed' if dropped else 'tidy-and-release')
                    if dropped:
                        self.assertEqual(check.delivered(), 0)  # made before the new choice
                        self.assertEqual(self.unwatch('codex:child-y')[0], 0)  # let go again
                        if first == 'carrier':
                            self.assertEqual(check.runner(100)['reason'], 'notice-rejected')
                        check.waiting_notice()
                    self.assertEqual(check.delivered(), 1)  # the one tidy notice
                    self.assertEqual(check.runner(100)['reason'], 'notice-acked')
                    self.assertEqual(check.runner(check.real.interval_seconds() + 1000)['reason'],
                                     'quiet-no-change')
                    self.assertEqual(check.delivered(), 0)
        self.assertNotIn('kid-name-runner', self.targets())  # the name-only entries took their ids

    def test_a_waiting_notice_survives_a_launched_target_ending_or_an_unread_own_row(self):
        """Review of #2202 r2 (C, C') on the real collector: every target finished and the tidy
        notice waiting, a target `start` named before its id was seen ends and its session row
        goes, or the holder's own row is not read once. Nobody chose again: the notice arrives."""
        check = self.real_check(state='done')
        for case in ('start-ended', 'own-row-unread'):
            for first in ('runner', 'carrier'):
                with self.subTest(case=case, first=first):
                    name = f'w-{case}-{first}'
                    row = SimpleNamespace(harness='codex', session_id='sid-' + name, cwd=str(self.primary),
                                          runtime_name=name)
                    self.rows.append(row)
                    to = {'harness': 'codex', 'name': name, 'pane': '%' + name}
                    self.assertTrue(f.peer_message.grant_steward('claude', 'owner', to, 'start', f.TS,
                                                                 source='start', steward_seat=None)['written'])
                    check.register()
                    check.waiting_notice()
                    gone = [row] if case == 'start-ended' else [r for r in self.rows if r.session_id == 'owner']
                    for each in gone:
                        self.rows.remove(each)
                    if first == 'runner':
                        self.assertEqual(check.runner(100)['reason'], 'tidy-and-release')  # kept
                    self.assertEqual(check.delivered(), 1)
                    if case == 'own-row-unread':
                        self.rows.extend(gone)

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
    """Scene 9: after a /clear handed A1's role to A2, only A2 (the holder) can let it go."""

    def setUp(self):
        super().setUp()
        import dispatch_seat_handover as handover
        import session_tidy as tidy
        self.ho, self.tidy, self.ps = handover, tidy, f.peer_steward
        self.seat = tidy.Seat('pane', 'b1' * 8)
        for sid in ('a1', 'a2'):
            self.session(sid, self.primary)
        for sid in ('x', 'y'):
            self.watch(sid, self.seat)
        self.marker_path = f.peer_message.steward_marker_path('claude', 'a1')

    def watch(self, sid, seat):
        """A1 arms a watch on codex:<sid> from ``seat`` and gains (or extends) its role."""
        self.session(sid, self.primary, harness='codex')
        root = self.ps._watch_root()
        root.mkdir(parents=True, exist_ok=True)
        agent = {'harness': 'codex', 'session_id': sid, 'name': sid, 'pane': '%' + sid}
        (root / f'{sid * 16}.json').write_text(json.dumps({
            'schema_version': 1, 'watch_id': sid * 16, 'target': 'codex:' + sid,
            'server': 'default', 'armed_ts': f.TS, 'refs': [], 'until': ['idle'],
            'steward': {'harness': 'claude', 'session_id': 'a1'},
            'steward_seat': seat.as_dict(), 'agent': agent}))
        result = f.peer_message.grant_steward('claude', 'a1', agent, 'watch', f.TS,
                                              source='watch', steward_seat=seat)
        self.assertTrue(result['written'], result)

    def resumed(self):
        """After the handover A1 is resumed in another window (seat2) and watches z there."""
        self.hand_over()
        self.seat2 = self.tidy.Seat('pane', 'c2' * 8)
        self.watch('z', self.seat2)
        self.assertEqual(self.winners(), {'x': 'a2', 'y': 'a2', 'z': 'a1'})

    def snapshot(self):
        """A1's /clear booked: the seat snapshot carries its role and watches."""
        with self.tidy.seat_lock(self.seat.key):
            self.ho.write_snapshot_locked(self.seat, 'claude', 'a1', now=time.time() - 1)
        self.tidy._append_ledger_entry(self.seat, {'ts': time.time(), 'harness': 'claude',
                                                   'sid': 'a2', 'event': 'start', 'source': 'clear'})

    def commit(self, lock=None):
        """A2's start hook confirms the /clear under the seat lock and adopts what is held."""
        with (lock or self.tidy.seat_lock)(self.seat.key):
            return self.ho._record_locked(self.seat, 'claude', 'a2', 'start', 'clear', time.time())

    def hand_over(self):
        self.snapshot()
        row = self.commit()
        self.assertEqual(len(row['steward']['roles']), 1)
        self.assertEqual(len(row['steward']['watches']), 2)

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

    def test_old_id_off_leaves_the_holders_role_and_targets(self):
        self.hand_over()
        before = self.marker_path.read_bytes()
        self.assertEqual(self.off('a1'), (0, ['handed-over holder=claude:a2',
                                              'steward=handed-over holder=claude:a2']))
        self.assertEqual(self.open_roles(), [('a2', ('x', 'y'))])
        self.assertEqual(self.winners(), {'x': 'a2', 'y': 'a2'})
        self.assertEqual(self.marker_path.read_bytes(), before)
        self.assertEqual((self.receipts(), self.settled('a1')), ([], []))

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

    def test_the_holders_unwatch_and_off_work_as_before(self):
        self.hand_over()
        # Moving inherited targets is scene 5 (the next slice); the holder's unwatch is unchanged.
        self.assertEqual(self.unwatch('a2', 'codex:x'), (0, [
            'steward-target=none harness=codex session_id=x watches=0 marker=absent '
            'reason=not-supervised']))
        self.assertEqual(self.open_roles(), [('a2', ('x', 'y'))])
        self.assertEqual(self.off('a2'), (0, ['released', 'steward=off harness=claude session_id=a2']))
        self.assertEqual((self.open_roles(), self.winners()), ([], {}))
        self.assertEqual(len(self.settled('a2')), 1)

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


if __name__ == '__main__':
    unittest.main()
