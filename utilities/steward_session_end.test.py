#!/usr/bin/env python3
"""Session closure preserves history and releases repository capacity."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import importlib.util
import json
from pathlib import Path
import unittest
from unittest import mock

spec = importlib.util.spec_from_file_location('cap_end_fixture', Path(__file__).with_name('peer_steward_cap.test.py'))
f = importlib.util.module_from_spec(spec)
spec.loader.exec_module(f)

class SessionEndTest(f.GrantFixture):
    def test_end_and_resume_preserve_history_for_three_harnesses(self):
        for harness in ('claude', 'codex', 'opencode'):
            with self.subTest(harness=harness):
                sid = harness + '-owner'
                self.session(sid, self.primary, harness)
                f.peer_message.grant_steward(harness, sid, f.EXPLICIT_TO, 'explicit', f.TS,
                                             source='explicit', steward_seat=None)
                path = f.peer_message.steward_marker_path(harness, sid)
                original = json.loads(path.read_text())
                f.peer_message.observe_steward_end(harness, sid, reason='logout')
                self.assertTrue(path.exists())
                self.assertEqual(json.loads(path.read_text())['targets'], original['targets'])
                self.assertEqual(f.fleet_steward.session_liveness(harness, sid, agents=()), 'ended')
                self.assertFalse(f.fleet_steward.role_flag(harness, sid, sessions=self.rows))
                with mock.patch.object(f.peer_message, '_steward_process_evidence', return_value=None):
                    f.peer_message.observe_steward_resume(harness, sid)
                self.assertNotIn('session_end', json.loads(path.read_text()))
                self.assertTrue(f.fleet_steward.role_flag(harness, sid, sessions=self.rows))
                f.peer_message.observe_steward_end(harness, sid, reason='logout')

    def test_live_role_without_receipt_never_scans_processes(self):
        from fleet.collectors import procscan
        for harness in ('claude', 'codex', 'opencode'):
            with self.subTest(harness=harness):
                sid = harness + '-live'
                self.session(sid, self.primary, harness)
                f.peer_message.grant_steward(harness, sid, f.EXPLICIT_TO, 'explicit', f.TS,
                                             source='explicit', steward_seat=None)
                path = f.peer_message.steward_marker_path(harness, sid)
                marker = json.loads(path.read_text())
                marker['session_process'] = dict(f.peer_message._steward_process_context(),
                    pid=os.getpid(), pid_start=procscan.read_proc_start(os.getpid()))
                self.assertNotIn('session_end', marker)
                path.write_text(json.dumps(marker))
                with mock.patch.object(f.fleet_steward, '_peer_message_module', return_value=f.peer_message), \
                     mock.patch.object(f.peer_message, '_fleet_steward', return_value=f.fleet_steward), \
                     mock.patch.object(f.fleet_steward, 'other_session_process_live') as other, \
                     mock.patch.object(f.fleet_steward, '_process_proof') as census, \
                     mock.patch.object(procscan, '_visible_pids') as scan:
                    self.assertTrue(f.fleet_steward.role_flag(harness, sid, sessions=self.rows))
                self.assertEqual((other.call_count, census.call_count, scan.call_count), (0, 0, 0))
                f.peer_message.observe_steward_end(harness, sid, reason='logout')

    def test_exit_evidence_still_checks_other_holder_with_shared_observation(self):
        from fleet.collectors import procscan
        import dispatch_contract
        self.session('owner', self.primary)
        self.grant('owner')
        path = f.peer_message.steward_marker_path('claude', 'owner')
        marker = json.loads(path.read_text())
        process = dict(f.peer_message._steward_process_context(), pid=os.getpid(),
                       pid_start=procscan.read_proc_start(os.getpid()))
        observation = f.fleet_steward.end_observation()
        for kind in ('receipt', 'dead', 'boot'):
            for has_other in (False, True):
                with self.subTest(kind=kind, has_other=has_other):
                    marker.pop('session_end', None)
                    marker['session_process'] = dict(process)
                    if kind == 'receipt':
                        marker['session_end'] = {'process': process}
                    elif kind == 'boot':
                        marker['session_process']['boot_id'] = 'previous-boot'
                    path.write_text(json.dumps(marker))
                    with mock.patch.object(f.peer_message, '_fleet_steward', return_value=f.fleet_steward), \
                         mock.patch.object(f.fleet_steward, '_peer_message_module', return_value=f.peer_message), \
                         mock.patch.object(dispatch_contract, 'process_identity_disposition', return_value='dead'), \
                         mock.patch.object(f.fleet_steward, 'other_session_process_live', return_value=has_other) as other:
                        self.assertEqual(f.fleet_steward.role_flag('claude', 'owner',
                            sessions=self.rows, observation=observation), has_other)
                    other.assert_called_once_with('claude', 'owner',
                        process if kind == 'receipt' else marker['session_process'], observation=observation)

    def test_checks_of_one_round_share_one_process_table_census(self):
        import claude_process_identity
        import peer_obligations
        sc = f._load('steward_check_round_census', 'steward_check.py')
        store = peer_obligations.ObligationStore(f.peer_message.peer_state_root())
        duties = []
        for number in range(3):
            sid = 'round-%d' % number
            self.session(sid, self.primary)
            f.peer_message.grant_steward('claude', sid, f.EXPLICIT_TO, 'explicit', f.TS,
                                         source='explicit', steward_seat=None)
            duties.append((sid, sc.register('claude', sid, store=store, ensure_runner=False)))

        holders = {sid for sid, _duty in duties}

        def release_all(observation):
            with mock.patch.object(f.fleet_steward, '_peer_message_module', return_value=f.peer_message), \
                 mock.patch.object(f.fleet_steward, '_registry_record', return_value=None), \
                 mock.patch.object(claude_process_identity, 'claude_session_census',
                                   return_value=(True, holders, set())) as census:
                released = [sc._release_if_window_closed(duty, store, 'claude', sid, 1e10, observation)
                            for sid, duty in duties]
            self.assertEqual(released, [False] * len(duties))
            return census.call_count

        # Each check taking its own reading walks the process table every time ...
        alone = release_all(None)
        self.assertGreaterEqual(alone, 3)
        # ... while one reading shared by the round's checks walks it once. (Only a
        # release the shared reading points to reads the table again; see below.)
        self.assertEqual(release_all(f.fleet_steward.end_observation()), 1)

    def _round_release(self, sid, readings):
        """One steward check of a granted Claude session against the round's shared
        reading; ``readings`` answers each process-table census in order. The session
        has native history, so a complete census that misses it reads as ended."""
        import claude_process_identity
        import peer_obligations
        import recipient_lifetime
        sc = f._load('steward_check_round_recheck', 'steward_check.py')
        store = peer_obligations.ObligationStore(f.peer_message.peer_state_root())
        self.session(sid, self.primary)
        f.peer_message.grant_steward('claude', sid, f.EXPLICIT_TO, 'explicit', f.TS,
                                     source='explicit', steward_seat=None)
        duty = sc.register('claude', sid, store=store, ensure_runner=False)
        answers = iter(readings)

        def census():
            answer = next(answers)
            if isinstance(answer, BaseException):
                raise answer
            return answer

        with mock.patch.object(f.fleet_steward, '_peer_message_module', return_value=f.peer_message), \
             mock.patch.object(f.fleet_steward, '_registry_record', return_value=None), \
             mock.patch.object(claude_process_identity, 'claude_session_census', side_effect=census), \
             mock.patch.object(recipient_lifetime, '_has_native_existence_evidence', return_value=True), \
             mock.patch.object(f.peer_message, 'release_closed_session',
                               wraps=f.peer_message.release_closed_session) as release:
            released = sc._release_if_window_closed(duty, store, 'claude', sid, 1e10,
                                                    f.fleet_steward.end_observation())
        return released, release.call_count

    def test_a_session_still_ended_on_the_fresh_reading_is_released(self):
        self.assertEqual(self._round_release('round-ended', [(True, set(), set())] * 2), (True, 1))

    def test_a_session_reopened_after_the_round_reading_keeps_its_role(self):
        # The round read the process table before this same session id came back in a
        # new process; the release it pointed to is decided on a fresh reading.
        sid = 'round-reopened'
        self.assertEqual(self._round_release(sid, [(True, set(), set()), (True, {sid}, set())]),
                         (False, 0))

    def test_an_unreadable_fresh_reading_is_unknown_not_ended(self):
        self.assertEqual(self._round_release('round-unreadable',
                                             [(True, set(), set()), OSError('proc')]), (False, 0))

    # A holder that comes back after the round's first reading of the session holders,
    # through the real `_reconcile_obligations` with a round `PeerReadContext`: the shared
    # reading only nominates a release, which acts on a fresh reading (as the message
    # cancel re-checks lifetime afresh), so the holder keeps its duty and its watches.
    RESUME_SIDS = {
        'claude': ('aaaaaaaa-0000-4000-8000-000000000001', 'bbbbbbbb-0000-4000-8000-000000000002'),
        'codex': ('aaaaaaaa-1111-4000-8000-000000000001', 'bbbbbbbb-1111-4000-8000-000000000002'),
        'opencode': ('ses_gone000000000000000000', 'ses_resumed000000000000000'),
    }
    LIVE_SID = 'cccccccc-0000-4000-8000-000000000003'
    NEW_SID = 'dddddddd-0000-4000-8000-000000000004'

    def round_with_resume(self, harness, resume):
        """``resume``: None (the holder stays gone), 'same' (the same id comes back in a
        new process after the first holder's check), or 'new' (Claude only: a new id
        resumes the old transcript and names the old id only in its launch argument)."""
        import claude_process_identity
        import dispatch_seat_handover as handover
        import peer_obligations
        from types import SimpleNamespace
        from fleet import session_registry
        from fleet.collectors import codex, opencode, procscan
        from peer_read_context import PeerReadContext
        sc = f._load('steward_check_round_resume', 'steward_check.py')
        store = peer_obligations.ObligationStore(f.peer_message.peer_state_root())
        gone, resumed = self.RESUME_SIDS[harness]
        # With 'new', the first holder is live, so no earlier question fills the round's
        # registry snapshot: the stale process reading alone decides.
        first = self.LIVE_SID if resume == 'new' else gone
        home = Path(os.environ['CLAUDE_CONFIG_DIR'])
        (home / 'projects' / 'p').mkdir(parents=True, exist_ok=True)
        regdir = Path(session_registry._dir_for('claude'))
        regdir.mkdir(parents=True, exist_ok=True)
        for sid in (first, resumed):
            self.session(sid, self.primary, harness)
            f.peer_message.grant_steward(harness, sid, f.EXPLICIT_TO, 'explicit', f.TS,
                                         source='explicit', steward_seat=None)
            (home / 'projects' / 'p' / (sid + '.jsonl')).write_text('{}\n')
            sc.register(harness, sid, store=store, ensure_runner=False)
        birth = procscan.read_proc_start(os.getpid())
        process = dict(f.peer_message._steward_process_context(), pid=os.getpid(), pid_start=birth)
        # The old window's process ended: its recorded birth is gone (never this test's
        # own ancestry, which a run inside an agent session would otherwise record).
        with mock.patch.object(f.peer_message, '_steward_ending_process',
                               return_value=dict(process, pid_start='0')):
            f.peer_message.observe_steward_end(harness, resumed, reason='logout')
        live = {first} if resume == 'new' else set()

        def come_back():
            if resume is None or resumed in live:
                return
            live.add(resumed)
            if harness == 'claude':
                (regdir / ('%d.json' % os.getpid())).write_text(json.dumps(dict(
                    pid=os.getpid(), procStart=birth,
                    sessionId=self.NEW_SID if resume == 'new' else resumed,
                    cwd=str(self.primary), kind='interactive', status='idle')))
            if resume == 'new':
                live.add(self.NEW_SID)
                return
            with mock.patch.object(f.peer_message, '_steward_process_evidence', return_value=dict(process)):
                f.peer_message.observe_steward_resume(harness, resumed)

        settled = []
        steward_module = SimpleNamespace(settle_steward_exited_watch=lambda wid: settled.append(wid) or True)

        def watches(harness=None, sid=None, **_kwargs):
            if sid == resumed:
                return [{'watch_id': 'resumed-watch', 'storage_root': str(f.peer_message.peer_state_root())}]
            return []

        ordered = [store.get(sc.duty_id(harness, sid)) for sid in (first, resumed)]
        with mock.patch.object(f.fleet_steward, '_peer_message_module', return_value=f.peer_message), \
             mock.patch.object(f.peer_message, '_fleet_steward', return_value=f.fleet_steward), \
             mock.patch.object(claude_process_identity, 'claude_session_census',
                               side_effect=lambda *a, **k: (True, set(live), set())), \
             mock.patch.object(codex, 'open_rollout_sessions',
                               side_effect=lambda *a, **k: {'complete': True, 'open': frozenset(live)}), \
             mock.patch.object(codex, 'rollout_exists_for_session_id',
                               side_effect=lambda sid, homes=None: True), \
             mock.patch.object(opencode, 'session_visibility', side_effect=lambda *a, **k: {
                 'complete': True, 'visible': frozenset(live), 'earliest_start_ms': 5_000}), \
             mock.patch.object(opencode, 'session_activity', return_value=(4_000, None)), \
             mock.patch.object(handover, 'resolved_watch_references', side_effect=watches), \
             mock.patch.object(f.peer_message, '_peer_steward_module', return_value=steward_module), \
             mock.patch.object(f.peer_steward, '_steward_check_module', return_value=sc), \
             mock.patch.object(f.peer_steward, '_release_freed_memory', side_effect=come_back), \
             mock.patch.dict(sys.modules, {'steward_check': sc}):  # memory is released after each duty
            f.peer_steward._reconcile_obligations(store, ordered,
                                                  read_context=PeerReadContext(registry_append_only=True))
        duty = store.get(sc.duty_id(harness, resumed))
        return duty['state'], (duty.get('observation') or {}).get('reason'), settled

    def test_a_holder_that_stays_gone_is_released_in_the_round(self):
        for harness in self.RESUME_SIDS:
            with self.subTest(harness=harness):
                self.assertEqual(self.round_with_resume(harness, None),
                                 ('complete', 'session-ended', ['resumed-watch']))

    def test_a_holder_resumed_after_the_round_reading_keeps_duty_and_watch(self):
        for harness in self.RESUME_SIDS:
            with self.subTest(harness=harness):
                state, _reason, settled = self.round_with_resume(harness, 'same')
                self.assertEqual((state, settled), ('pending', []))

    def test_a_claude_holder_resumed_under_a_new_id_keeps_duty_and_watch(self):
        state, _reason, settled = self.round_with_resume('claude', 'new')
        self.assertEqual((state, settled), ('pending', []))

    def test_other_registry_process_keeps_watch_for_three_harnesses(self):
        import subprocess
        from types import SimpleNamespace
        from fleet import session_registry
        from fleet.collectors import procscan, codex
        import dispatch_seat_handover as handover
        import peer_obligations
        sc = f._load('steward_check_duplicate_end', 'steward_check.py')
        store = peer_obligations.ObligationStore(f.peer_message.peer_state_root())
        for harness in ('claude', 'opencode', 'codex'):
            with self.subTest(harness=harness):
                sid = harness + '-duplicate'
                self.session(sid, self.primary, harness)
                f.peer_message.grant_steward(harness, sid, f.EXPLICIT_TO, 'explicit', f.TS,
                                             source='explicit', steward_seat=None)
                second = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
                try:
                    birth = procscan.read_proc_start(second.pid)
                    directory = Path(session_registry._dir_for(harness))
                    directory.mkdir(parents=True, exist_ok=True)
                    record = directory / (str(second.pid) + '.json')
                    record.write_text(json.dumps(dict(pid=second.pid, procStart=birth,
                        sessionId=sid, cwd=str(self.primary), kind='interactive')))
                    duty = sc.register(harness, sid, store=store, ensure_runner=False)
                    if harness == 'codex':
                        # Codex already rejects a delayed unload while a new TUI owns it.
                        hook = f._load('codex_duplicate_end', '../adapters/codex/hooks/sessionend-lifecycle.py')
                        with mock.patch.object(hook, 'load_payload', return_value={'session_id':sid}), \
                             mock.patch.object(codex, 'process_for_thread', return_value=(second.pid, birth)), \
                             mock.patch('session_summary_trigger.launch_trigger'):
                            self.assertEqual(hook.main(), 0)
                    else:
                        f.peer_message.observe_steward_end(harness, sid, reason='logout')
                    settled = []
                    fake = SimpleNamespace(settle_steward_exited_watch=lambda wid: settled.append(wid) or True)
                    with mock.patch.object(handover, 'resolved_watch_references', return_value=[
                            {'watch_id':'duplicate-watch', 'storage_root':str(f.peer_message.peer_state_root())}]), \
                         mock.patch.object(f.peer_message, '_peer_steward_module', return_value=fake), \
                         mock.patch.object(f.fleet_steward, '_peer_message_module', return_value=f.peer_message):
                        released = sc._release_if_window_closed(duty, store, harness, sid, 1e10)
                    actual = (f.fleet_steward.session_liveness(harness, sid, agents=()),
                              released, len(settled), store.get(duty['id'])['state'])
                    print('duplicate-process', harness, actual, flush=True)
                    self.assertEqual(actual, ('live', False, 0, 'pending'))
                    self.assertTrue(f.fleet_steward.role_flag(harness, sid, sessions=self.rows))
                finally:
                    second.kill(); second.wait()
                    record.unlink(missing_ok=True)
                    f.peer_message.observe_steward_end(harness, sid, reason='logout')

    def test_end_receipt_records_exact_shell_process(self):
        import session_shell
        from fleet.collectors import procscan
        self.session('owner', self.primary)
        self.grant('owner')
        birth = procscan.read_proc_start(os.getpid())
        binding = {'native_pid':os.getpid(), 'native_start':birth}
        # Run from inside a Claude window, that window's own process would answer before the binding.
        with mock.patch('pane_ownership._native_user_tui', return_value=False), \
             mock.patch.object(session_shell, 'exact_binding', return_value=(binding, '')):
            f.peer_message.observe_steward_end('claude', 'owner', reason='logout')
        end = json.loads(f.peer_message.steward_marker_path('claude', 'owner').read_text())['session_end']
        self.assertEqual((end['process']['pid'], end['process']['pid_start']), (os.getpid(), birth))

    def test_same_process_stale_record_does_not_resurrect_ended_session(self):
        from fleet.collectors import procscan
        self.session('owner', self.primary)
        self.grant('owner')
        process = dict(f.peer_message._steward_process_context(), pid=os.getpid(),
                       pid_start=procscan.read_proc_start(os.getpid()))
        with mock.patch.object(f.peer_message, '_steward_ending_process', return_value=process):
            f.peer_message.observe_steward_end('claude', 'owner', reason='logout')
        record = dict(pid=process['pid'], procStart=process['pid_start'], sessionId='owner')
        with mock.patch.object(f.fleet_steward, '_registry_records', return_value=[record]), \
             mock.patch.object(f.fleet_steward, '_process_proof', return_value='live'), \
             mock.patch.object(procscan, '_visible_pids', return_value={os.getpid()}):
            self.assertEqual(f.peer_message.steward_session_end_proof('claude', 'owner'), 'ended')

    def test_native_holders_override_only_outside_ending_process(self):
        from fleet.collectors import procscan, opencode
        import claude_process_identity as identity
        process = dict(f.peer_message._steward_process_context(), pid=os.getpid(),
                       pid_start=procscan.read_proc_start(os.getpid()))
        other = os.getpid() + 100000
        claim = dict(pid=other, proc_start='123', kind='runtime', argv=['claude', '--resume', 'owner'])
        for harness in ('claude', 'opencode'):
            for has_other in (False, True):
                with self.subTest(harness=harness, has_other=has_other), \
                     mock.patch.object(f.fleet_steward, '_registry_records', return_value=[]), \
                     mock.patch.object(f.fleet_steward, '_process_proof', return_value='live'), \
                     mock.patch.object(procscan, '_visible_pids', return_value={os.getpid(), other}), \
                     mock.patch.object(procscan, 'read_proc_start', side_effect=lambda pid: process['pid_start'] if pid == os.getpid() else '123'), \
                     mock.patch.object(procscan, 'read_environ', return_value={'HOME':str(self.base)}), \
                     mock.patch.object(identity, 'observe_process', side_effect=lambda pid: claim if pid == other and has_other else None), \
                     mock.patch.object(identity, '_native_session_claim', return_value=(None, True)), \
                     mock.patch.object(identity, 'tap_sids_by_pid', return_value=set()), \
                     mock.patch.object(identity, '_argument_sessions', return_value={'owner'}), \
                     mock.patch.object(opencode, 'session_visibility', side_effect=lambda pids: {'visible':{'owner'} if other in pids and has_other else set()}):
                    self.assertEqual(f.fleet_steward.other_session_process_live(harness, 'owner', process), has_other)

    def test_end_hooks_finish_existing_work_before_steward_import_failure(self):
        import builtins
        import io
        from fleet import interaction
        for harness, filename in (
                ('claude', '../hooks/fleet-interaction-state.py'),
                ('codex', '../adapters/codex/hooks/sessionend-lifecycle.py')):
            with self.subTest(harness=harness):
                hook = f._load(harness + '_end_order', filename)
                calls = []
                real_import = builtins.__import__
                def failing_import(name, *args, **kwargs):
                    if name == 'peer_steward_base':
                        calls.append('steward')
                        raise ImportError('fixture')
                    return real_import(name, *args, **kwargs)
                payload = json.dumps({'session_id':'order', 'hook_event_name':'SessionEnd'})
                with mock.patch.object(sys, 'stdin', io.StringIO(payload)), \
                     mock.patch.object(sys, 'argv', ['hook', 'clear']), \
                     mock.patch.object(interaction, 'clear_wait', side_effect=lambda *a, **k: calls.append('clear')), \
                     mock.patch('session_summary_trigger.launch_trigger', side_effect=lambda *a: calls.append('summary')), \
                     mock.patch('builtins.__import__', side_effect=failing_import):
                    self.assertEqual(hook.main(), 0)
                self.assertEqual(calls, ['clear', 'steward'] if harness == 'claude'
                                 else ['clear', 'summary', 'steward'])

    def test_clear_and_compact_leave_role_and_watch_untouched(self):
        self.session('owner', self.primary)
        self.grant('owner')
        path = f.peer_message.steward_marker_path('claude', 'owner')
        original = path.read_bytes()
        for reason in ('clear', 'compact'):
            with mock.patch.object(f.peer_message, 'release_closed_session') as release:
                f.peer_message.observe_steward_end('claude', 'owner', reason=reason)
            release.assert_not_called()
            self.assertEqual(path.read_bytes(), original)

    def test_natural_exit_settles_watches_without_revoking_resumable_role(self):
        import dispatch_seat_handover as handover
        self.session('owner', self.primary)
        self.grant('owner')
        settle = mock.Mock(return_value=True)
        root = str(f.peer_message.peer_state_root())
        with mock.patch.object(handover, 'resolved_watch_references', return_value=[
                {'watch_id':'watch', 'storage_root':root}]), mock.patch.object(
                f.peer_message, '_release_role_relations') as revoke:
            result = f.peer_message.release_closed_session('claude', 'owner',
                        reason='session-ended', settle_watch=settle)
        revoke.assert_not_called()
        settle.assert_called_once_with('watch')
        self.assertEqual(result['watches'], 1)
        self.assertTrue(self.marker_exists('owner'))

    def test_native_end_hooks_are_short_silent_and_preserve_clear(self):
        import subprocess
        hook = Path(__file__).resolve().parents[1] / 'hooks/fleet-interaction-state.py'
        for harness in ('claude', 'opencode'):
            sid = harness + '-hook'
            self.session(sid, self.primary, harness)
            f.peer_message.grant_steward(harness, sid, f.EXPLICIT_TO, 'explicit', f.TS,
                                         source='explicit', steward_seat=None)
            for reason in ('clear', 'logout'):
                result = subprocess.run([sys.executable, str(hook), 'clear', '--harness', harness],
                    input=json.dumps({'session_id': sid, 'scope': 'session',
                        'hook_event_name': 'SessionEnd', 'reason': reason}),
                    text=True, capture_output=True, timeout=10)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (0, '', ''))
                marker = json.loads(f.peer_message.steward_marker_path(harness, sid).read_text())
                self.assertEqual('session_end' in marker, reason != 'clear')

    def test_inherited_holder_without_own_marker_can_record_end(self):
        import peer_obligations
        sc = f._load('steward_check_inherited_end', 'steward_check.py')
        store = peer_obligations.ObligationStore(f.peer_message.peer_state_root())
        sid = 'clear-successor'
        self.assertFalse(self.marker_exists(sid))
        sc.register('claude', sid, store=store, ensure_runner=False)
        f.peer_message.observe_steward_end('claude', sid, reason='logout')
        marker = json.loads(f.peer_message.steward_marker_path('claude', sid).read_text())
        self.assertEqual(marker['session_end']['reason'], 'logout')
        self.assertEqual(marker['targets'], {})  # lifecycle receipt is never new role evidence
        self.assertFalse(f.peer_message.is_steward_marker(marker))
        f.peer_message.observe_steward_end('claude', 'ordinary-session', reason='logout')
        self.assertFalse(self.marker_exists('ordinary-session'))

    def test_boot_change_is_end_but_foreign_host_and_unreadable_are_unknown(self):
        self.session('owner', self.primary)
        self.grant('owner')
        path = f.peer_message.steward_marker_path('claude', 'owner')
        data = json.loads(path.read_text())
        context = f.peer_message._steward_process_context()
        data['session_process'] = dict(context, pid=123, pid_start='1', boot_id='prior-boot')
        path.write_text(json.dumps(data))
        self.assertEqual(f.peer_message.steward_session_end_proof('claude', 'owner'), 'ended')
        data['session_process']['host'] = 'other-host'
        path.write_text(json.dumps(data))
        self.assertEqual(f.peer_message.steward_session_end_proof('claude', 'owner'), 'unknown')
        with mock.patch.object(f.peer_message, '_steward_process_context', side_effect=OSError):
            self.assertEqual(f.peer_message.steward_session_end_proof('claude', 'owner'), 'unknown')

    def test_killed_native_process_is_settled_by_normal_check_and_resume_reactivates(self):
        import subprocess
        import session_shell
        import peer_obligations
        from types import SimpleNamespace
        from fleet.collectors import procscan
        sc = f._load('steward_check_end_integration', 'steward_check.py')
        store = peer_obligations.ObligationStore(f.peer_message.peer_state_root())
        for harness in ('claude', 'codex', 'opencode'):
            sid = harness + '-killed'
            self.session(sid, self.primary, harness)
            child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
            try:
                birth = procscan.read_proc_start(child.pid)
                row = {'harness':harness, 'sid':sid, 'native_pid':child.pid, 'native_start':birth}
                with mock.patch.object(session_shell, 'exact_binding', return_value=(row, '')):
                    result = f.peer_message.grant_steward(harness, sid, f.EXPLICIT_TO,
                        'explicit', f.TS, source='explicit', steward_seat=None)
                self.assertTrue(result['written'], result)
                marker = f.peer_message.steward_marker_path(harness, sid)
                self.assertEqual(json.loads(marker.read_text())['session_process']['pid'], child.pid)
                duty = sc.register(harness, sid, store=store, ensure_runner=False)
                child.kill(); child.wait()
                self.assertEqual(f.fleet_steward.session_liveness(harness, sid, agents=()), 'ended')
                self.assertTrue(sc._release_if_window_closed(duty, store, harness, sid, 123))
                self.assertEqual(store.get(duty['id'])['state'], 'complete')
                self.assertTrue(marker.exists())
                with mock.patch.object(session_shell, 'exact_binding', return_value=(None, 'attachment-unavailable')):
                    sc.reconcile_self(store=store, identity=SimpleNamespace(harness=harness, session_id=sid))
                self.assertEqual(store.get(duty['id'])['state'], 'pending')
                f.peer_message.observe_steward_end(harness, sid, reason='logout')
            finally:
                if child.poll() is None: child.kill()
                child.wait()

    def test_process_birth_evidence_survives_missing_native_records(self):
        import subprocess
        from fleet.collectors import procscan
        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
        try:
            evidence = f.peer_message._steward_process_context()
            evidence.update(pid=child.pid, pid_start=procscan.read_proc_start(child.pid))
            self.session('owner', self.primary)
            self.grant('owner')
            path = f.peer_message.steward_marker_path('claude', 'owner')
            data = json.loads(path.read_text()); data['session_process'] = evidence
            path.write_text(json.dumps(data))
            child.kill(); child.wait()
            self.assertEqual(f.peer_message.steward_session_end_proof('claude', 'owner'), 'ended')
            data['session_process']['pid_namespace'] = 'foreign-namespace'
            path.write_text(json.dumps(data))
            self.assertEqual(f.peer_message.steward_session_end_proof('claude', 'owner'), 'unknown')
        finally:
            if child.poll() is None: child.kill()
            child.wait()


class OpenAgainTest(f.GrantFixture):
    """What was written about a session's last window says nothing once a window shows it again (12-30: one of 23 open
    windows, a Codex one, read as ended for 39 hours by the word its earlier window left)."""

    HARNESSES = ('claude', 'codex', 'opencode')

    def setUp(self):
        super().setUp()
        from fleet.collectors import codex
        import session_shell
        self.shown, self.tuis, self.held = {}, {}, set()   # Hearting windows, threads Codex names a TUI for, rollouts
        self.looks = []
        for patch in (
                mock.patch.object(session_shell, 'bindings', side_effect=self.bindings),
                mock.patch.object(codex, 'process_for_thread', side_effect=self.owner),
                mock.patch.object(codex, 'open_rollout_sessions', side_effect=lambda pids=None: {
                    'complete': True, 'open': frozenset(self.held)}),
                mock.patch.object(codex, 'rollout_exists_for_session_id', return_value=True),
                mock.patch.object(f.fleet_steward, '_peer_message_module', return_value=f.peer_message)):
            patch.start()
            self.addCleanup(patch.stop)

    def bindings(self, *, harness=None, sid=None, **_how):
        self.looks.append('windows')
        return [{'harness': h, 'sid': s, 'native_pid': pid} for pid, (h, s) in self.shown.items()
                if harness in (None, h) and sid in (None, s)]

    def owner(self, sid, *_env, **_how):
        self.looks.append(sid)
        return (self.tuis[sid], '1') if sid in self.tuis else None

    def holder(self, harness, sid):
        """A session that holds the role, as its grant left it."""
        self.session(sid, self.primary, harness)
        f.peer_message.grant_steward(harness, sid, f.EXPLICIT_TO, 'explicit', f.TS, source='explicit', steward_seat=None)
        return f.peer_message.steward_marker_path(harness, sid)

    def leaves(self, path, **left):
        marker = {key: value for key, value in json.loads(path.read_text()).items()
                  if key not in ('session_end', 'session_process')}
        path.write_text(json.dumps({**marker, **left}))

    def ends(self):
        """Every word an earlier window may have left, by the way the session came back."""
        gone = dict(f.peer_message._steward_process_context(), pid=2 ** 22 + 1, pid_start='1')
        return (('opened again after it was closed', {'session_end': {'reason': 'thread-unloaded', 'at': 1.0}}),
                ('opened again in another window', {'session_end': {'reason': 'tui-exited', 'at': 1.0, 'process': gone}}),
                ('recovered after a reboot', {'session_process': dict(gone, boot_id='previous-boot')}),
                ('attached again after its window died', {'session_process': gone}))

    def verdicts(self, harness, sid):
        return (f.fleet_steward.session_liveness(harness, sid, agents=()),
                f.peer_message.steward_session_end_proof(harness, sid),
                f.fleet_steward.role_flag(harness, sid, sessions=self.rows))

    def test_a_session_its_window_shows_has_not_ended_whatever_was_written_before(self):
        for harness in self.HARNESSES:
            for way, left in self.ends():
                with self.subTest(harness=harness, way=way):
                    sid = harness + '-back'
                    path = self.holder(harness, sid)
                    self.leaves(path, **left)
                    self.assertEqual(self.verdicts(harness, sid), ('ended', 'ended', False))
                    self.shown = {4242: (harness, sid)}
                    self.assertEqual(self.verdicts(harness, sid), ('live', 'live', True))
                    self.shown = {4242: (harness, '-')}         # the window is there and shows none
                    self.assertEqual(self.verdicts(harness, sid), ('ended', 'ended', False))
                    self.shown = {}

    def test_nor_by_the_registry_record_of_its_last_process(self):
        """No role and no marker: the record its last process left, or no record at all."""
        from fleet import session_registry
        for harness in ('codex', 'opencode'):
            for record in (None, {'pid': 2 ** 22 + 1, 'procStart': '1', 'sessionId': 'plain', 'status': 'exited'}):
                with self.subTest(harness=harness, record=bool(record)), \
                     mock.patch.object(f.fleet_steward, '_process_proof', return_value='ended'), \
                     mock.patch.object(f.fleet_steward, '_registry_record', return_value=record):
                    self.shown = {}
                    self.assertEqual(f.fleet_steward.session_liveness(harness, 'plain', agents=()), 'ended')
                    self.shown = {4242: (harness, 'plain')}
                    self.assertEqual(f.fleet_steward.session_liveness(harness, 'plain', agents=()), 'live')

    def test_a_codex_window_outside_hearting_counts_too(self):
        path = self.holder('codex', 'thread')
        for _way, left in self.ends():
            self.leaves(path, **left)
            self.tuis = {'thread': 99}
            self.assertEqual(self.verdicts('codex', 'thread'), ('live', 'live', True))
            self.tuis = {}
        from fleet.collectors import codex, procscan
        with mock.patch.object(procscan, '_visible_pids', return_value=[99]), \
             mock.patch.object(codex, '_live_tui_start', return_value='1'), \
             mock.patch.object(codex, 'threads_of_process', return_value={'thread'}):   # one with no app-server
            self.held = {'thread'}
            self.assertEqual(self.verdicts('codex', 'thread'), ('live', 'live', True))

    def test_a_conversation_the_codex_service_still_holds_stays_ended(self):
        path = self.holder('codex', 'old')
        self.leaves(path, session_end={'reason': 'tui-exited', 'at': 1.0})
        self.held = {'old'}
        self.assertEqual(self.verdicts('codex', 'old'), ('ended', 'ended', False), 'its window is closed')
        # ``/new``: the TUI is named for the one it left too.
        self.tuis = {'old': 99, 'new': 99}
        self.held = {'old', 'new'}
        self.shown = {99: ('codex', 'new')}
        self.assertEqual(self.verdicts('codex', 'old'), ('ended', 'ended', False), 'its window shows another')
        self.shown = {}
        import dispatch_seat_handover as handover
        with mock.patch.object(handover, 'chain_end', return_value=('new', 'successor')):
            self.assertEqual(self.verdicts('codex', 'old'), ('ended', 'ended', False), 'outside Hearting: it was replaced')
        self.assertEqual(self.verdicts('codex', 'old'), ('live', 'live', True), 'opened again beside another one')

    def test_a_claude_window_whose_conversation_went_on_does_not_bring_the_old_one_back(self):
        import claude_process_identity
        import recipient_lifetime
        path = self.holder('claude', 'old')
        self.leaves(path, session_end={'reason': 'resume', 'at': 1.0})
        self.shown = {4242: ('claude', 'old')}
        with mock.patch.object(claude_process_identity, 'claude_session_census', return_value=(True, {'new'}, set())), \
             mock.patch.object(recipient_lifetime, '_has_native_existence_evidence', return_value=True):
            self.assertEqual(self.verdicts('claude', 'old'), ('ended', 'ended', False))

    def test_the_start_hook_of_a_session_opened_again_still_takes_the_old_word_off(self):
        for harness in self.HARNESSES:
            for way, left in self.ends():
                if way == 'recovered after a reboot':
                    continue                    # another boot was always written anew
                with self.subTest(harness=harness, way=way):
                    path = self.holder(harness, harness + '-hook')
                    self.leaves(path, **left)
                    self.shown = {4242: (harness, harness + '-hook')}
                    here = dict(f.peer_message._steward_process_context(), pid=os.getpid(), pid_start='7')
                    with mock.patch.object(f.peer_message, '_steward_process_evidence', return_value=here):
                        f.peer_message.observe_steward_resume(harness, harness + '-hook')
                    marker = json.loads(path.read_text())
                    self.assertNotIn('session_end', marker)
                    self.assertEqual(marker['session_process'], here)

    def test_one_round_reads_the_windows_once(self):
        sids = ['gone-%d' % n for n in range(5)]
        for sid in sids:
            self.leaves(self.holder('codex', sid), session_end={'reason': 'thread-unloaded', 'at': 1.0})
        self.looks.clear()
        round_ = f.fleet_steward.end_observation()
        for _again in range(3):
            self.assertEqual({f.fleet_steward.session_liveness('codex', sid, agents=(), observation=round_)
                              for sid in sids}, {'ended'})
        self.assertEqual(sorted(self.looks), sorted(['windows', *sids]))


if __name__ == '__main__':
    unittest.main()
