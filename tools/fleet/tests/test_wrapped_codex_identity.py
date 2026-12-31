"""Fleet reuses the native pane proof when a wrapper owns the outer foreground."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import copy
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / 'tools'), str(ROOT / 'utilities')]
from fleet.collectors import codex, herdr, procscan
from fleet.model import Session
import pane_ownership
import session_shell
import session_tidy

spec = importlib.util.spec_from_file_location('wrapped_fleet_fixture',
    ROOT / 'utilities/pane_ownership_wrapped.test.py')
f = importlib.util.module_from_spec(spec)
spec.loader.exec_module(f)


class WrappedFleetIdentityTest(unittest.TestCase):
    close_children = f.WrappedTidyTest.close_children
    publish = f.WrappedTidyTest.publish

    def setUp(self):
        f.WrappedTidyTest.setUp(self)
        self.row = Session(harness='codex', pid=self.native['pid'],
                           proc_start=self.native['start'], cwd='/inner/project')
        self.panes = [{'pane_id': self.pane, 'agent': 'codex', 'cwd': '/outer/project',
                       'agent_session': {'agent': 'codex',
                                         'value': '01000000-0000-7000-8000-000000000002'}}]
        self.observation = SimpleNamespace(endpoint='default', socket_path=self.socket)
        mock.patch.object(procscan, 'read_proc_start',
                          side_effect=lambda pid: self.native['start'] if pid == self.row.pid else None).start()

    def runner(self, argv, **kwargs):
        self.assertEqual(argv[-3:], ['process-info', '--pane', self.pane])
        return SimpleNamespace(returncode=0, stdout=json.dumps({'result': {'process_info': self.info}}))

    def collect(self, **kwargs):
        return herdr.codex_pane_sessions([self.row], panes=self.panes, runner=self.runner,
                                         observation=self.observation, force_current=True, **kwargs)

    def test_wrapped_inner_pid_is_proved_without_inventing_outer_foreground_membership(self):
        original = copy.deepcopy(self.info)
        self.assertEqual(self.collect(), {self.row.pid: self.sid})
        self.assertNotIn(self.row.pid, [p['pid'] for p in self.info['foreground_processes']])
        self.assertEqual(self.info, original)

    def window(self, sid):
        """One more wrapped window: an owner of its own with a host and a native TUI."""
        start = ('import sys,subprocess as s;k=[s.Popen([sys.executable,"-c","import sys;sys.stdin.read()"],'
                 'stdin=s.PIPE) for _ in "hn"];print(*[c.pid for c in k],flush=True);sys.stdin.read();'
                 '[c.communicate() for c in k]')
        owner = subprocess.Popen([sys.executable, '-c', start], stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, text=True)
        self.addCleanup(owner.communicate)
        host, native = [session_shell.process(int(pid)) for pid in owner.stdout.readline().split()]
        broker = session_shell.process(owner.pid)
        self.publish('codex', sid=sid, host_pid=host['pid'], host_start=host['start'],
                     native_pid=native['pid'], native_start=native['start'],
                     broker_pid=broker['pid'], broker_start=broker['start'])
        info = {'foreground_process_group_id': broker['pid'],
                'foreground_processes': [{'pid': broker['pid']}]}
        return broker, native, info

    def test_two_windows_started_at_one_pane_number_each_keep_their_own(self):
        # A moved window keeps its first pane number; another window now sits at that
        # number and carries it too. Each is placed by the owner it runs under now.
        sids = ['01000000-0000-7000-8000-00000000000%d' % n for n in (3, 4)]
        (broker_a, moved, info_a), (broker_b, stayed, info_b) = [self.window(sid) for sid in sids]
        infos = {'private:p2': {**info_a, 'pane_id': 'private:p2'},
                 self.pane: {**info_b, 'pane_id': self.pane}}
        self.panes.append({'pane_id': 'private:p2', 'agent': 'codex', 'cwd': '/outer/project'})
        natives = {moved['pid']: sids[0], stayed['pid']: sids[1]}
        rows = [Session(harness='codex', pid=row['pid'], proc_start=row['start'], cwd='/inner/project')
                for row in (moved, stayed)]
        starts = {row['pid']: row['start'] for row in (moved, stayed)}
        records = {native['pid']: (native['pid'], broker['pid'], native['pid'], 123,
                                   native['pid'], native['start'])
                   for broker, native in ((broker_a, moved), (broker_b, stayed))}

        def runner(argv, **kwargs):
            return SimpleNamespace(returncode=0, stdout=json.dumps(
                {'result': {'process_info': infos[argv[-1]]}}))

        with mock.patch.object(procscan, 'read_proc_start', side_effect=starts.get), \
             mock.patch.object(pane_ownership, '_process', side_effect=records.get), \
             mock.patch.object(pane_ownership, '_runtime', side_effect=lambda pid:
                               ('codex', False) if pid in natives else (None, False)), \
             mock.patch.object(pane_ownership, '_pane_process_info',
                               side_effect=lambda pane, **kwargs: infos[pane]), \
             mock.patch('fleet.collectors.codex.session_id_of_process',
                        side_effect=lambda pid, *a, **kw: natives.get(pid)):
            found = herdr.codex_pane_sessions(rows, panes=self.panes, runner=runner,
                                              observation=self.observation, force_current=True)

            # By session alone too: Herdr answers the shared number with one window only.
            listed = SimpleNamespace(returncode=0, stdout=json.dumps({'result': {'panes': self.panes}}))

            def bound(sid, hint=None):
                return [row['pane'] for row in pane_ownership.codex_tui_process_bindings(
                    sid, pane_hint=hint, executable='/fixture/herdr', pids=list(natives))]

            with mock.patch.object(pane_ownership.subprocess, 'run', return_value=listed):
                self.assertEqual([bound(sid) for sid in sids], [['private:p2'], [self.pane]])
                # A named pane that does not hold the session stays unanswered.
                self.assertEqual([bound(sids[0], self.pane), bound(sids[1], 'private:p2')], [[], []])
        self.assertEqual(found, natives)

    def test_bare_current_native_proof_still_works(self):
        self.panes[0]['cwd'] = self.row.cwd
        self.info = {**self.info, 'foreground_process_group_id': self.row.pid,
                     'foreground_processes': [{'pid': self.row.pid, 'name': 'codex'}]}
        with mock.patch.object(pane_ownership, '_native_session', return_value=self.sid):
            self.assertEqual(self.collect(), {self.row.pid: self.sid})

    def test_prepare_and_enrich_recover_the_exact_rollout_model(self):
        home = Path(self.home.name) / 'codex'
        path = home / 'sessions' / ('rollout-test-' + self.sid + '.jsonl')
        path.parent.mkdir(parents=True)
        path.write_text('\n'.join(json.dumps(r) for r in (
            {'type': 'session_meta', 'payload': {'id': self.sid, 'cwd': self.row.cwd}},
            {'type': 'turn_context', 'payload': {'model': 'fixture-model', 'effort': 'medium'}},
        )) + '\n')
        original = herdr.codex_pane_sessions
        def current(rows, **kwargs):
            return original(rows, panes=self.panes, runner=self.runner, observation=self.observation,
                            force_current=kwargs.get('force_current', False))
        with mock.patch.object(codex, '_home', return_value=str(home)), \
             mock.patch.object(codex, 'process_rollouts', return_value=({}, set())), \
             mock.patch.object(codex, '_transfer_managed_rollouts'), \
             mock.patch.object(codex, '_tick_subagents'), \
             mock.patch.object(herdr, 'codex_pane_sessions', side_effect=current):
            tick = codex.prepare_tick([self.row])
            codex.enrich(self.row, tick=tick)
        self.assertEqual((self.row.session_id, self.row.model), (self.sid, 'fixture-model'))

    def test_changed_birth_unknown_root_and_proven_other_sid_remain_unresolved(self):
        with mock.patch.object(procscan, 'read_proc_start', side_effect=[self.native['start'], 'reused']):
            self.assertEqual(self.collect(), {})
        for current in (None, '', '01000000-0000-7000-8000-000000000002'):
            with self.subTest(current_root=current), mock.patch(
                    'fleet.collectors.codex.session_id_of_process', return_value=current):
                self.assertEqual(self.collect(), {})
        with mock.patch('fleet.process_identity.process_identity', return_value=SimpleNamespace(
                confidence='proven', session_id='01000000-0000-7000-8000-000000000002')):
            self.assertEqual(self.collect(), {})

    def test_competing_attachment_and_foreign_endpoint_remain_unresolved(self):
        self.observation.socket_path = self.socket + '.foreign'
        self.assertEqual(self.collect(), {})
        self.observation.socket_path = self.socket
        self.publish('codex', sid='01000000-0000-7000-8000-000000000002',
                     host_pid=self.native['pid'], host_start=self.native['start'],
                     native_pid=self.host['pid'], native_start=self.host['start'])
        self.assertEqual(self.collect(), {})

    def test_unobserved_hint_does_not_start_another_pane_query(self):
        with mock.patch.object(herdr, 'pane_evidence', return_value=herdr.PaneEvidence((set(), set(), {}))), \
             mock.patch.object(pane_ownership, 'current_codex_thread') as reader:
            self.assertEqual(self.collect(), {})
        reader.assert_not_called()

    def test_warm_identity_cannot_be_borrowed_by_a_different_observation_endpoint(self):
        original = herdr.pane_evidence
        def evidence(panes, **kwargs):
            return original(panes, runner=self.runner, bindings=kwargs.get('bindings'),
                            observation=kwargs.get('observation'))
        foreign = SimpleNamespace(endpoint='other', socket_path=self.socket + '.other',
                                  panes=tuple(self.panes))
        with mock.patch.object(herdr, 'list_panes', return_value=(self.panes, self.observation)), \
             mock.patch.object(herdr, 'pane_evidence', side_effect=evidence):
            self.assertEqual(herdr.codex_pane_sessions([self.row], force_current=True),
                             {self.row.pid: self.sid})
            self.assertEqual(herdr.codex_pane_sessions([self.row], observation=foreign), {})

    def test_cli_default_reuses_the_existing_server_reported_endpoint(self):
        original = herdr.pane_evidence
        def evidence(panes, **kwargs):
            return original(panes, runner=self.runner, bindings=kwargs.get('bindings'))
        with mock.patch.dict(os.environ, {'HERDR_SOCKET_PATH': ''}), \
             mock.patch.object(herdr, 'list_panes', return_value=(self.panes, None)), \
             mock.patch.object(herdr, 'pane_evidence', side_effect=evidence), \
             mock.patch.object(session_tidy, '_herdr_endpoint_socket', return_value=self.socket) as endpoint:
            self.assertEqual(herdr.codex_pane_sessions([self.row], force_current=True),
                             {self.row.pid: self.sid})
        endpoint.assert_called_once_with('')
        with mock.patch.dict(os.environ, {'HERDR_SOCKET_PATH': ''}), \
             mock.patch.object(herdr, 'list_panes', return_value=(self.panes, None)), \
             mock.patch.object(herdr, 'pane_evidence', side_effect=evidence), \
             mock.patch.object(session_tidy, '_herdr_endpoint_socket', return_value=''), \
             mock.patch.object(pane_ownership, 'current_codex_thread') as reader:
            self.assertEqual(herdr.codex_pane_sessions([self.row], force_current=True), {})
        reader.assert_not_called()


if __name__ == '__main__':
    unittest.main()
