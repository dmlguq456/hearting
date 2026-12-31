#!/usr/bin/env python3
"""Old-release adoption and auxiliary execution preserve the primary resource."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "tools" / "install"))
import fixture_env


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace('-', '_'), HERE / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


OBS = load('resource-observers')
FIX = load('workflow_supervisor.test')
SUP = FIX.SUP
R = OBS.load_tool('resource-runner')


class ObserverTest(FIX.WorkflowFixture):
    _resume_fixture = FIX.TestSupervisorAdvance._resume_fixture

    @contextlib.contextmanager
    def subfixture(self):
        with self.nested_base():
            yield

    def fixture(self):
        route, path, jobs, registry, output = self._resume_fixture(ordinary=True)
        row = json.loads(registry.read_text())['runs']['fixture-run']
        row.update(**SUP.RR.proc_identity(os.getpid()), status='running', exit_code=None)
        row.pop('ended_at', None)
        Path(row['sentinel']).unlink(missing_ok=True)
        registry.write_text(json.dumps({'schema_version': 1, 'runs': {'fixture-run': row}}))
        return route, path, jobs, registry, output, row

    def start_side(self, registry, route, path, jobs, command, *, run_id='score', log=None):
        args = SimpleNamespace(run_id=run_id, route=str(path), node='full-run', cwd=str(self.base),
                               log=str(log or (self.base / (run_id + '.log'))), jobs=str(jobs) if jobs else None)
        spawn = subprocess.Popen
        def launch(*a, **kw):
            proc = spawn(*a, **kw)
            self.addCleanup(self.cleanup_process, proc)
            return proc
        with mock.patch.object(R.subprocess, 'Popen', side_effect=launch), \
             mock.patch.object(R, 'observation_runtime', return_value=OBS), \
             mock.patch.object(OBS, 'ensure_resource', return_value={'started': True}), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            R.start_observer(registry, args, route, path, command)
        return json.loads(out.getvalue())

    def cleanup_process(self, proc):
        if proc.poll() is None:
            proc.terminate()
        proc.wait(timeout=3)

    def reap(self, registry, row):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.waitpid(row['pid'], os.WNOHANG)
            except ChildProcessError:
                pass
            current = json.loads(registry.read_text())['runs'][row['run_id']]
            if R.read_sentinel(row['sentinel']) is not None and SUP.RR.classify_identity(current)[0] == 'exited':
                return R.settle(registry, row['run_id'], current)[0]
            time.sleep(.01)
        self.fail('observer did not exit')

    def test_success_failure_and_replay_preserve_stage_and_deliver_to_each_harness(self):
        import resource_progress as progress
        import session_notice
        for harness, code in [('claude', 0), ('codex', 7), ('opencode', 0)]:
            with self.subTest(harness=harness), self.subfixture():
                route, path, jobs, registry, output, primary = self.fixture()
                primary.update(session={'harness': harness, 'id': 'owner'},
                               notify={'harness': harness, 'id': 'supervisor'})
                registry.write_text(json.dumps({'schema_version': 1, 'runs': {'fixture-run': primary}}))
                ledger = SUP.ledger_for(route, jobs)
                armed_before = SUP.read_armed(ledger)
                journal_before = ledger.journal_path.read_bytes()
                side = self.start_side(registry, route, path, None, ['/bin/sh', '-c', f'exit {code}'])
                self.assertEqual(side['jobs'], str(jobs))
                self.assertEqual(side['observer_of'], 'fixture-run')
                self.assertEqual(side['node'], primary['node'])
                self.assertNotEqual(side['sentinel'], primary['sentinel'])
                ended = self.reap(registry, side)
                self.assertEqual(ended['exit_code'], code)
                replay = self.start_side(registry, route, path, jobs, side['command'])
                self.assertTrue(replay['replayed'])
                self.assertFalse(replay['payload_spawned'])
                data = json.loads(registry.read_text())
                self.assertEqual(data['runs']['fixture-run'], primary)
                self.assertFalse(Path(primary['sentinel']).exists())
                self.assertEqual(SUP.read_armed(ledger), armed_before)
                self.assertEqual(ledger.journal_path.read_bytes(), journal_before)
                # A live side run cannot block admission of the next primary; evidence paths stay protected.
                candidate = {'log': str(self.base / 'next.log')}
                R.route_authority.require_resource_predecessors([side], candidate)
                with self.assertRaises(ValueError):
                    R.route_authority.require_resource_predecessors([side], {'log': side['log']})
                notices = []
                def receive(h, s, **kw):
                    notices.append((h, s, kw))
                    return {'status': 'accepted'}
                observe = SUP.RR.observe_run_if_due
                calls = []
                def transient(*a, **kw):
                    calls.append(True)
                    if len(calls) == 1:
                        raise OSError('transient observation failure')
                    return observe(*a, **kw)
                with mock.patch.object(session_notice, 'notify', side_effect=receive), \
                     mock.patch.object(SUP.RR, 'observe_run_if_due', side_effect=transient):
                    OBS.watch_resource(registry, side['run_id'], sleep=lambda _: None)
                self.assertEqual(len(calls), 2)
                self.assertEqual({(h, s) for h, s, _ in notices}, {(harness, 'owner'), (harness, 'supervisor')})
                self.assertIn(f'exit={code}', ' '.join(n['text'] for _, _, n in notices))
                record = progress.read_public_run_record(route['artifact_root'], side['run_id'])
                self.assertEqual(record['status'], 'succeeded' if code == 0 else 'failed')

    def test_missing_primary_and_primary_evidence_alias_are_refused(self):
        route, path, jobs, registry, output, primary = self.fixture()
        with self.assertRaisesRegex(ValueError, 'body-conflict'):
            self.start_side(registry, route, path, jobs, ['/bin/true'], log=primary['log'])
        registry.write_text(json.dumps({'runs': {}}))
        with self.assertRaisesRegex(ValueError, 'requires-live-resource'):
            self.start_side(registry, route, path, jobs, ['/bin/true'])
        self.assertFalse((self.base / 'score.log').exists())


class AdoptionTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)

    @contextlib.contextmanager
    def server(self, name, *opened, hosts=()):
        """One server: its own state, with the ledger the start hook of each session opened on it keeps there.
        The run root is the same folder on all of them."""
        import session_tidy as tidy
        compute = OBS.load_tool('compute-hosts')
        config = {'run_root': self.base / 'compute', 'hosts': {
            host: {'ssh_host': compute.LOCAL if host == name else host + '.example.test'} for host in hosts}}
        with mock.patch.dict(os.environ, {'XDG_STATE_HOME': str(self.base / name),
                                          'AGENT_RESOURCE_RUN_INDEX': str(self.base / name / 'index.json')}), \
             mock.patch.object(OBS, 'load_tool', return_value=compute), \
             mock.patch.object(compute, 'load_config', return_value=config), \
             mock.patch.object(compute, '_refuse_namespace_self'):
            for harness, sid in opened:
                tidy._append_ledger_entry(tidy.Seat('native', tidy._native_session_key(harness, sid)),
                                          {'event': 'start', 'source': 'startup', 'harness': harness, 'sid': sid, 'ts': 1.0})
            yield compute

    def run_folder(self, name, **meta):
        run = self.base / 'compute' / name
        run.mkdir(parents=True)
        (run / 'meta.json').write_text(json.dumps({'run_id': name, **meta}))
        return run

    def test_only_the_server_a_told_session_was_opened_on_watches_its_run(self):
        """12-30: each install attached an observer to every run on all four servers and one of them stayed, so
        a run's end was told on a server where its session was never opened."""
        on_a, on_b = {'harness': 'claude', 'id': 'on-a'}, {'harness': 'codex', 'id': 'on-b'}
        self.run_folder('told-on-a', host='b', provenance={'session': on_a, 'notify': on_a})
        self.run_folder('told-on-b', host='a', provenance={'session': on_b})
        self.run_folder('claimed-on-b', host='a', provenance={
            'session': on_b, 'notify': on_b, 'recipient_handovers': [{'from': on_a, 'to': on_b}]})
        self.run_folder('tells-nobody', host='a', provenance={'resource': {'contract': {}}})
        for server, opened, watched in (('a', ('claude', 'on-a'), ['tells-nobody', 'told-on-a']),
                                        ('b', ('codex', 'on-b'), ['claimed-on-b', 'told-on-b']),
                                        ('c', ('opencode', 'on-c'), [])):
            with self.subTest(server=server), self.server(server, opened, hosts=('a', 'b')) as compute, \
                 mock.patch.object(compute, '_spawn_completion_watch', return_value=True) as attach, \
                 mock.patch.object(OBS, 'retire_watch', return_value=1) as retire:
                result = OBS.reconcile()
                self.assertEqual(sorted(Path(call.args[0]).name for call in attach.call_args_list), watched, result)
                self.assertEqual(sorted(Path(call.args[0][-1]).name for call in retire.call_args_list), sorted(
                    {'told-on-a', 'told-on-b', 'claimed-on-b', 'tells-nobody'} - set(watched)))
                self.assertEqual(sorted(row['run_id'] for row in result['results']), watched)

    def test_an_end_nobody_watched_is_told_once_where_its_session_is(self):
        """12-30: a run that ended while the server was down was never told, and a window moved to another server
        must not hear again what the first one told it."""
        import session_notice
        written = time.time() - 2 * 3600
        for harness in ('claude', 'codex', 'opencode'):
            sid, first, second = harness + '-sid', harness + '-a', harness + '-b'
            def ended(name, at, session=sid):
                run = self.run_folder(f'{harness}-{name}', host='gone', provenance={
                    'session': {'harness': harness, 'id': session}})
                (run / 'exit_code').write_text('0\n')
                os.utime(run / 'exit_code', (at, at))
                return run.name
            missed = ended('missed', written)
            ended('long-ago', time.time() - 8 * 24 * 3600)
            ended('of-a-session-elsewhere', written, session='elsewhere')
            def reconcile(server):
                """The runs `server` attached to, each attached watcher run to its end here."""
                state = self.base / server
                state.mkdir(exist_ok=True)
                with self.server(server, (harness, sid)) as compute, \
                     mock.patch.dict(os.environ, {'HARNESS_STATE_ROOT': str(state),
                                                  'AGENT_DISPATCH_JOBS': str(state / 'jobs.log')}), \
                     mock.patch.object(compute, '_observe_compute_experiment', return_value=None) as look, \
                     mock.patch.object(compute, '_spawn_completion_watch', side_effect=lambda run, *_a, **_kw: not (
                         compute._watch_run(SimpleNamespace(run_dir=str(run)), sleep=self.fail))) as attach, \
                     mock.patch.object(OBS, 'retire_watch', side_effect=self.fail):
                    OBS.reconcile()
                    key = compute._run_end_key(missed, harness, sid)
                    return ([Path(call.args[0]).name for call in attach.call_args_list],
                            [call.args[2] for call in look.call_args_list], session_notice.kept(sid, key))
            with self.subTest(harness=harness):
                told, looks, kept = reconcile(first)
                self.assertEqual((told, kept), ([missed], True))
                self.assertEqual(looks, [written])     # it ended then, not when it was told
                self.assertEqual(reconcile(first)[0], [])
                self.assertEqual(reconcile(second), ([], [], False))
                # A notice this server holds is enough where the run has no line (one told by an older release).
                (self.base / 'compute' / missed / OBS.load_tool('compute-hosts').END_TOLD).unlink()
                self.assertEqual(reconcile(first)[0], [])

    def test_a_notice_that_cannot_be_read_holds_back_only_its_own_run(self):
        import dispatch_pending_delivery as pending
        import session_notice
        for name in ('a', 'broken', 'z'):
            run = self.run_folder(name, host='gone', provenance={'session': {'harness': 'claude', 'id': 'sid'}})
            (run / 'exit_code').write_text('0\n')
        def kept(session_id, key, jobs=None):
            if 'broken' in key:
                raise pending.PendingDeliveryError('delivery-persistence-refused: corrupt-record')
            return False
        with self.server('here', ('claude', 'sid')) as compute, \
             mock.patch.object(session_notice, 'kept', side_effect=kept), \
             mock.patch.object(compute, '_spawn_completion_watch', return_value=True) as attach:
            rows = OBS.reconcile()['results']
        self.assertEqual(sorted(Path(call.args[0]).name for call in attach.call_args_list), ['a', 'z'])
        self.assertEqual([row['run_id'] for row in rows if 'error' in row], ['broken'])

    def _contend(self, *, observer_at=None, work=0.5, delay=0.0, late_row=None, until=600):
        """A supervisor polls every second with the one-minute gate v4.78.2 has, from t=0, and reads
        first; the real observer loop starts at `observer_at` (if any) and spends `delay` seconds on its
        registry and process checks before each look and `work` seconds after it. Row 'a' is there from
        t=0; with `late_row`, row 'b' of the same run and jobs shows its progress file then. Both run the
        real `observe_run_if_due` on a virtual clock. Returns who looked at which row when ('full'
        looks judge, 'claim' looks only mark the claim, cached answers are left out), and when each
        row's metric files were read."""
        import resource_progress as progress
        import resource_metric_sources as sources
        import resource_run_registry as registry_api
        root = Path(tempfile.mkdtemp(dir=self.base))
        for name in ('a', 'b'):
            (root / name / 'logs').mkdir(parents=True)
            (root / name / 'logs' / 'epochs.jsonl').write_text(json.dumps({'epoch': 1}) + '\n')
        (root / 'artifact').mkdir()
        registry = root / 'index.json'
        row = {**registry_api.proc_identity(os.getpid()), 'run_id': 'lead-run', 'status': 'running',
               'started_at': 0, 'jobs': str(root / 'jobs.json'), 'artifact_root': str(root / 'artifact')}
        registry.write_text(json.dumps({'runs': {'lead-run': row}}))
        reads, metric_reads, clock, caller = [], [], [0.0], ['supervisor']
        next_tick = [0]
        class Done(BaseException):
            pass
        observe, real_observe, read_sources = (registry_api.observe_run_if_due,
                                               progress.observe_experiment, sources.read_sources)
        def look(*a, **kw):
            seen = real_observe(*a, **kw)
            marked = json.loads(Path(seen['state_path']).read_text()).get('last_observer_poll_at')
            if seen.get('metric_root') is not None or marked == clock[0]:
                reads.append((caller[0], kw['row_key'], clock[0],
                              'full' if seen.get('metric_root') is not None else 'claim'))
            return seen
        def counted(metric_root, *a, **kw):
            metric_reads.append((Path(metric_root).name, clock[0]))
            return read_sources(metric_root, *a, **kw)
        def advance(to):  # the supervisor's one-second polls up to `to`
            while next_tick[0] <= to:
                if next_tick[0] > until:
                    raise Done
                clock[0], caller[0] = float(next_tick[0]), 'supervisor'
                observe('lead-run', row, registry, now=clock[0])
                next_tick[0] += 1
            clock[0] = to
        def observer_turn(*a, **kw):
            advance(clock[0] + delay)
            caller[0] = 'observer'
            kw.pop('now', None)
            view = observe(*a, now=clock[0], **kw)
            advance(clock[0] + work)
            return view
        arm = lambda *_: {'directory': str(root / 'a'), 'arm': 'a', 'row_started_at': 0}
        late = lambda *_: ([{'directory': str(root / 'b'), 'arm': 'b', 'row_started_at': late_row}]
                           if late_row is not None and clock[0] >= late_row else [])
        with mock.patch.object(progress, '_observation_state_path',
                               side_effect=lambda _run, _registry, key, **_: root / f'state-{key}.json'), \
             mock.patch.object(progress, 'collect', side_effect=arm), \
             mock.patch.object(progress, 'remote_candidates', side_effect=late), \
             mock.patch.object(progress, 'observe_experiment', side_effect=look), \
             mock.patch.object(sources, 'read_sources', side_effect=counted):
            try:
                advance(observer_at if observer_at is not None else until + 1)
            except Done:
                return reads, metric_reads
            with mock.patch.object(registry_api, 'observe_run_if_due', side_effect=observer_turn), \
                 self.assertRaises(Done):
                OBS.watch_resource(registry, 'lead-run', sleep=lambda seconds: advance(clock[0] + seconds))
        return reads, metric_reads

    def _assert_observer_leads(self, reads, metric_reads, *, by, rows=('a',)):
        for key in rows:
            mine = [(who, at, kind) for who, row_key, at, kind in reads if row_key == key]
            first = next(at for who, at, _ in mine if who == 'observer')
            self.assertLessEqual(first, by, key)
            after = [entry for entry in mine if entry[1] >= first]
            # From then on every look is the installed observer's: a claim about every 20 s ...
            self.assertEqual({who for who, _, _ in after}, {'observer'}, key)
            self.assertGreaterEqual(len(after), (600 - first) // 32, key)
            # ... and a full look, with its metric read, once a minute as before.
            full = [at for _, at, kind in after if kind == 'full']
            files = [at for row_key, at in metric_reads if row_key == key and at >= first]
            self.assertEqual(files, full, key)
            self.assertTrue(all(60 <= b - a <= 60 + 32 for a, b in zip(full, full[1:])), (key, full))
            self.assertGreaterEqual(len(full), (600 - first) // 92, key)

    def test_the_installed_observer_takes_the_reads_within_one_lap_of_a_supervisor_that_read_first(self):
        for observer_at in (20.5, 40.5):
            for work in (0.5, 10):
                with self.subTest(observer_at=observer_at, work=work):
                    reads, metric_reads = self._contend(observer_at=observer_at, work=work)
                    self._assert_observer_leads(reads, metric_reads, by=observer_at + 20)
        # Without an observer, the supervisor still reads once a minute as before.
        reads, metric_reads = self._contend()
        self.assertEqual(reads, [('supervisor', 'a', float(at), 'full') for at in range(0, 601, 60)])
        self.assertEqual(metric_reads, [('a', at) for _, _, at, _ in reads])

    def test_the_observer_takes_every_row_of_a_run_on_its_first_lap(self):
        # Row 'a' was read by the supervisor at t=0; row 'b' shows its progress file at t=49.
        reads, metric_reads = self._contend(observer_at=49.5, work=0.5, late_row=49)
        self._assert_observer_leads(reads, metric_reads, by=49.5 + 20.5, rows=('a', 'b'))
        # The supervisor looked only before the observer started (each row once, as it appeared), so
        # no older rule judges or notifies either row after that.
        self.assertEqual([(key, at) for who, key, at, _ in reads if who == 'supervisor'], [('a', 0.0), ('b', 49.0)])

    def test_the_observer_keeps_the_reads_when_it_is_slow_to_get_ready_after_waking(self):
        reads, metric_reads = self._contend(observer_at=20.5, work=0.5, delay=10.5)
        self._assert_observer_leads(reads, metric_reads, by=20.5 + 10.5)

    def _watch_alone(self, run, *, world, until, interval=None, base=0.0):
        """The real observer loop alone on a virtual clock from `base` (the run's own start), no work
        time: `world(t)` sets the run's files before each look at `base + t`."""
        import resource_run_registry as registry_api
        root = Path(run['artifact_root']).parent
        registry = root / 'index.json'
        registry.write_text(json.dumps({'runs': {run['run_id']: run}}))
        clock, views = [0.0], {}
        class Done(BaseException):
            pass
        observe = registry_api.observe_run_if_due
        def turn(*a, **kw):
            if clock[0] > until:
                raise Done
            world(clock[0])
            kw.pop('now', None)
            views[clock[0]] = observe(*a, now=base + clock[0], **kw)
            return views[clock[0]]
        def sleep(seconds):
            clock[0] += seconds
        with mock.patch.object(registry_api, 'observe_run_if_due', side_effect=turn), \
             mock.patch.object(OBS, 'OBSERVE_SECONDS', interval or OBS.OBSERVE_SECONDS), \
             self.assertRaises(Done):
            OBS.watch_resource(registry, run['run_id'], sleep=sleep)
        return views

    def _live_run(self, name, **extra):
        """A live run row (this test process) and its start time, the clock's zero."""
        import resource_run_registry as registry_api
        root = Path(tempfile.mkdtemp(dir=self.base))
        (root / 'artifact').mkdir()
        (root / 'output').mkdir()
        run = {**registry_api.proc_identity(os.getpid()), 'run_id': name, 'status': 'running',
               'output_dir': str(root / 'output'), 'artifact_root': str(root / 'artifact'),
               'jobs': str(root / 'jobs.json'), **extra}
        return root, run, registry_api.normalize_run(name, run, root / 'index.json')['started_at']

    def test_a_progress_read_only_from_the_output_folder_stays_on_every_observer_turn(self):
        import resource_progress as progress
        for interval in (60.0, 20.0):  # main's pace, then this release's observer
            with self.subTest(interval=interval):
                root, run, start = self._live_run('progress-run')
                (root / 'output' / 'progress.json').write_text(json.dumps(
                    {'reached_epoch': 2, 'total_epochs': 10, 'updated_at': start}))
                shown, writes, write = [], [], progress.write_public_run_record
                def counted(*a, **kw):
                    writes.append(a)
                    return write(*a, **kw)
                def world(now):  # the record as the previous look left it; the first look knows no counter yet
                    if now > 60:
                        record = progress.read_public_run_record(run['artifact_root'], run['run_id'])
                        shown.append((now, record['progress']['reached'], record['stagnation']['state']))
                with mock.patch.object(progress, '_observation_state_path', return_value=root / 'state.json'), \
                     mock.patch.object(progress, 'write_public_run_record', side_effect=counted):
                    self._watch_alone(run, world=world, until=600, interval=interval, base=start)
                self.assertEqual({(reached, state) for _, reached, state in shown}, {(2, 'observing')}, shown)
                if interval == 60.0:
                    main_writes = len(writes)
                else:  # the 20 s claims write no public record
                    self.assertEqual(len(writes), main_writes)

    def _shown_by(self, interval, case, *, rises=(), until=300):
        """The real observer alone at `interval` s on a run whose progress is only in its output folder
        (2, plus one at each of `rises`), with `case`: 'bindings' (a valid source binding beside it),
        'status' (the process ends without exit evidence at t=30) or 'first-write' (the first public
        record write fails). Returns what the public record shows before each look, and the notices
        registered with when."""
        import resource_progress as progress
        import resource_run_registry as registry_api
        import session_notice
        process = None
        if case == 'status':
            process = subprocess.Popen(['sleep', '600'])
            self.addCleanup(lambda: (process.kill(), process.wait()))
            while registry_api.proc_identity(process.pid) is None:  # once the payload is exec'd
                time.sleep(0.01)
        root, run, start = self._live_run('shown-run', session={'harness': 'claude', 'id': 'owner'})
        if process is not None:
            run.update(registry_api.proc_identity(process.pid))
            start = registry_api.normalize_run('shown-run', run, root / 'index.json')['started_at']
        writer = root / 'writer.json'
        if case == 'bindings':
            proof = root / 'writer-proof.json'
            proof.write_text(json.dumps({'target': 'shown-run', 'writer': 'writer-run'}))
            run['observation'] = {'source_bindings': [{'target_run_id': 'shown-run', 'row_key': 'run',
                'path': str(writer), 'writer_run_id': 'writer-run', 'timestamp_pointer': '/observed_at',
                'scope': 'shared-results',
                'counters': [{'name': 'cells', 'pointer': '/cells', 'comparison_eligible': False}],
                'proofs': [{'path': str(proof), 'sha256': hashlib.sha256(proof.read_bytes()).hexdigest(),
                            'assertions': [{'pointer': '/target', 'equals': 'shown-run'},
                                           {'pointer': '/writer', 'equals': 'writer-run'}]}]}]}
        shown, registered, clock = {}, {}, [0.0]
        def world(now):
            clock[0] = now
            record = progress.read_public_run_record(run['artifact_root'], run['run_id'])
            shown[now] = record and (record['status'], record['progress']['reached'], record['eta'],
                                     (record['stagnation'] or {}).get('state'),
                                     [item.get('value') for item in record['progress']['observed_counters']])
            done = [at for at in rises if at <= now]
            changed = start + (done[-1] if done else 0)  # on the virtual clock, not this host's
            (root / 'output' / 'progress.json').write_text(json.dumps(
                {'reached_epoch': 2 + len(done), 'total_epochs': 10, 'updated_at': changed}))
            os.utime(root / 'output' / 'progress.json', (changed, changed))
            writer.write_text(json.dumps({'observed_at': start + now, 'cells': 21}))
            if process is not None and now >= 30 and process.poll() is None:
                process.kill(); process.wait()
        writes, write = [], progress.write_public_run_record
        def first_fails(*a, **kw):
            writes.append(clock[0])
            return None if case == 'first-write' and len(writes) == 1 else write(*a, **kw)
        def notify(_harness, _session, **kw):
            registered.setdefault(kw['key'], clock[0])
            return {'state': 'acked'}
        with mock.patch.object(progress, '_observation_state_path', return_value=root / 'state.json'), \
             mock.patch.object(progress, 'write_public_run_record', side_effect=first_fails), \
             mock.patch.object(session_notice, 'notify', side_effect=notify):
            self._watch_alone(run, world=world, until=until, interval=interval, base=start)
        return shown, registered

    def test_a_look_between_minute_reads_shows_the_progress_last_read_whatever_skips_its_claim(self):
        # A source binding, a failed first public write and a status change each made the observer's
        # 20 s look judge without reading the metric files, so its progress showed null/unknown until
        # the next minute read. Now a binding or an unwritten record only claims between minute looks:
        # before every 20 s look the public record shows what the one-minute observer's shows, so no
        # stale value is judged (the counter still for almost two hours that rises between two looks
        # raises no stop). A changed status is still told at once, with the files read for it.
        for case, rises, until in (('bindings', (25, 90, 7285), 7380),
                                   ('first-write', (25,), 300), ('status', (25,), 300)):
            with self.subTest(case=case):
                twenty, told = self._shown_by(20.0, case, rises=rises, until=until)
                minute, minute_told = self._shown_by(60.0, case, rises=rises, until=until)
                reached = [record[1] for _, record in sorted(twenty.items()) if record]
                self.assertTrue(reached and None not in reached, twenty)
                self.assertEqual(reached[-1], 2 + len(rises))
                self.assertNotIn('stagnant', {record[3] for record in twenty.values() if record})
                kinds = lambda notices: sorted((key.split(':')[2], at) for key, at in notices.items())
                if case == 'status':  # the process ended at t=30: the look at 40 tells it, with 3 read
                    self.assertEqual((twenty[40][0], twenty[60][:2]), ('working', ('unknown', 3)))
                    self.assertEqual([kind for kind, _ in kinds(told)], [kind for kind, _ in kinds(minute_told)])
                    continue
                for now, record in twenty.items():
                    if now:
                        self.assertEqual(record, minute[60 * ((int(now) - 1) // 60) + 60], now)
                self.assertEqual(kinds(told), kinds(minute_told))

    def test_an_ended_runs_last_look_publishes_it_when_the_first_record_failed_to_write(self):
        # The observer leaves at its look after the run ended, here inside the minute of the last
        # judgment. No record was published to differ from, so the status change since that
        # judgment is what makes this look judge and read rather than only mark its claim.
        import resource_progress as progress
        import resource_run_registry as registry_api
        import session_notice
        process = subprocess.Popen(['sleep', '600'])
        self.addCleanup(lambda: (process.kill(), process.wait()))
        while registry_api.proc_identity(process.pid) is None:  # once the payload is exec'd
            time.sleep(0.01)
        root, run, _ = self._live_run('last-run', session={'harness': 'claude', 'id': 'owner'})
        run.update(registry_api.proc_identity(process.pid))
        start = registry_api.normalize_run('last-run', run, root / 'index.json')['started_at']
        registry = root / 'index.json'
        registry.write_text(json.dumps({'runs': {'last-run': run}}))

        def reached(completed, at):
            path = root / 'output' / 'progress.json'
            path.write_text(json.dumps(
                {'reached_epoch': completed, 'total_epochs': 10, 'updated_at': start + at}))
            os.utime(path, (start + at, start + at))

        reached(2, 0)
        clock, looks = [0.0], []
        observe, write = registry_api.observe_run_if_due, progress.write_public_run_record

        def turn(*a, **kw):
            looks.append(clock[0])
            kw.pop('now', None)
            return observe(*a, now=start + clock[0], **kw)

        def sleep(seconds):
            clock[0] += seconds
            if clock[0] == 40:  # ended without exit evidence before the look at 40
                process.kill(); process.wait()
                reached(3, 30)
                registry.write_text(json.dumps(
                    {'runs': {'last-run': {**run, 'status': 'failed', 'ended_at': start + 30}}}))

        writes = []

        def first_fails(*a, **kw):
            writes.append(clock[0])
            return None if len(writes) == 1 else write(*a, **kw)

        with mock.patch.object(progress, '_observation_state_path', return_value=root / 'state.json'), \
             mock.patch.object(progress, 'write_public_run_record', side_effect=first_fails), \
             mock.patch.object(session_notice, 'notify', return_value={'state': 'acked'}), \
             mock.patch.object(registry_api, 'observe_run_if_due', side_effect=turn):
            OBS.watch_resource(registry, 'last-run', sleep=sleep)

        self.assertEqual((looks, writes), ([0.0, 20.0, 40.0], [0.0, 40.0]))
        record = progress.read_public_run_record(run['artifact_root'], 'last-run')
        self.assertIsNotNone(record)
        self.assertEqual((record['status'], record['progress']['reached']), ('unknown', 3))

    def test_a_rule_already_told_is_not_registered_again_under_twenty_second_looks(self):
        import resource_progress as progress
        import session_notice
        root, run, start = self._live_run('rule-run', node='train', progress_file=None,
                                   rules=[{'metric': 'loss', 'op': 'gt', 'threshold': 2}],
                                   observation={'keys': {'valid': ['loss']}},
                                   session={'harness': 'claude', 'id': 'owner'})
        run['progress_file'] = str(root / 'progress.json')
        (root / 'output' / 'logs').mkdir()
        (root / 'output' / 'logs' / 'epochs.jsonl').write_text(json.dumps(
            {'epoch': 1, 'split': 'valid', 'losses': {'loss': 3.0}}) + '\n')
        rises = (60, 420, 480, 1021, 1061)
        def world(now):
            done = [at for at in rises if at <= now]
            (root / 'progress.json').write_text(json.dumps(
                {'schema_version': 1, 'run_id': 'rule-run', 'node': 'train', 'completed': len(done),
                 'total': 70, 'unit': 'step', 'updated_at': start + (done[-1] if done else 0)}))
        registered = {}
        def notify(_harness, _session, **kw):
            registered.setdefault(kw['key'], self.clock_now[0])
            return {'state': 'acked'}  # every notice reaches the session and is acked
        self.clock_now = [0.0]
        def world_and_clock(now):
            self.clock_now[0] = now
            world(now)
        with mock.patch.object(progress, '_observation_state_path', return_value=root / 'state.json'), \
             mock.patch.object(session_notice, 'notify', side_effect=notify):
            self._watch_alone(run, world=world_and_clock, until=1300, base=start)
        told = sorted(set(registered.values()))
        self.assertTrue(told and told[0] == 0.0, registered)  # the rule is told at the start
        self.assertEqual([at for at in told if at > 480], [], registered)

    def test_the_last_observer_registers_a_final_notice_whose_first_save_failed(self):
        import errno
        import resource_progress as progress
        import resource_run_registry as registry_api
        import route_authority
        import session_notice
        for first in ('eio', 'registered', 'acked'):
            with self.subTest(first=first):
                root = Path(tempfile.mkdtemp(dir=self.base))
                (root / 'artifact').mkdir()
                payload = subprocess.Popen(['sleep', '30'])
                identity = None
                while identity is None:  # once the payload is exec'd
                    time.sleep(0.01)
                    identity = registry_api.proc_identity(payload.pid)
                payload.kill(); payload.wait()
                row = {**identity, 'run_id': 'done-run', 'status': 'succeeded', 'exit_code': 0,
                       'started_at': 0, 'ended_at': 0, 'sentinel': str(root / 'absent-sentinel'),
                       'artifact_root': str(root / 'artifact'), 'jobs': str(root / 'jobs.json'),
                       'session': {'harness': 'claude', 'id': 'owner'}}
                registry = root / 'index.json'
                registry.write_text(json.dumps({'runs': {'done-run': row}}))
                clock, calls, saved = [0.0], [], {}
                def notify(_harness, _session, **kw):
                    calls.append((clock[0], kw['key']))
                    if first == 'eio' and len(calls) == 1:
                        raise OSError(errno.EIO, 'first pending_delivery.create')
                    saved.setdefault(kw['key'], clock[0])  # an existing record is not made again
                    return {'state': 'acked' if first == 'acked' else 'queued'}
                observe = registry_api.observe_run_if_due
                def observer_turn(*a, **kw):
                    kw.pop('now', None)
                    return observe(*a, now=clock[0], **kw)
                with mock.patch.object(progress, '_observation_state_path', return_value=root / 'state.json'), \
                     mock.patch.object(route_authority, 'resource_predecessor_finished', return_value=True), \
                     mock.patch.object(session_notice, 'notify', side_effect=notify):
                    observe('done-run', row, registry, now=0.0)  # the older supervisor's final look, then it ends
                    clock[0] = 20.5
                    with mock.patch.object(registry_api, 'observe_run_if_due', side_effect=observer_turn):
                        self.assertEqual(OBS.watch_resource(registry, 'done-run',
                            sleep=lambda _: self.fail('the last look ends the observer')), 0)
                keys = {key for _, key in calls}
                self.assertEqual(len(keys), 1, calls)
                self.assertTrue(next(iter(keys)).startswith('experiment:done-run:final:'), keys)
                if first == 'eio':  # the observer's last look registers the same notice
                    self.assertEqual(saved, {next(iter(keys)): 20.5})
                elif first == 'registered':  # offered again under its key; nothing new is saved
                    self.assertEqual(saved, {next(iter(keys)): 0.0})
                else:  # received: not offered again
                    self.assertEqual([at for at, _ in calls], [0.0])

    def test_compute_adoption_does_not_inherit_installer_project_identity(self):
        import resource_progress as progress
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            compute = OBS.load_tool('compute-hosts')
            meta = {'run_id': 'legacy', 'artifact_root': str(root / 'original'),
                    'provenance': {'session': {'harness': 'claude', 'id': 'original-session'}}}
            with mock.patch.dict(os.environ, {'AGENT_ARTIFACT_ROOT': str(root / 'installer'),
                       'AGENT_ARTIFACT_CAMPAIGN_ID': 'installer-campaign', 'AGENT_ARTIFACT_CYCLE_ID': 'installer-cycle'}), \
                 mock.patch.object(progress, 'observe_experiment', side_effect=lambda record, *a, **kw: record):
                record = compute._observe_compute_experiment(meta, root, 100)
            self.assertEqual(record['artifact_root'], str(root / 'original'))
            self.assertIsNone(record['campaign_id'])
            self.assertIsNone(record['cycle_id'])
            self.assertEqual(record['session']['id'], 'original-session')

    def test_reconcile_adopts_both_registries_and_preserves_source_bytes(self):
        import resource_run_registry as registry_api
        root = self.base
        meta = self.run_folder('old-running', provenance={'session': {'harness': 'codex', 'id': 'old'}}) / 'meta.json'
        with self.server('here', ('codex', 'old')) as compute:
            registry = root / 'resource-runs.json'
            registry.write_text(json.dumps({'schema_version': 1, 'runs': {
                'live-resource': {'pid': os.getpid(), 'status': 'running'}}}))
            index = root / 'index.json'
            registry_api.register_registry(registry, index_path=index)
            before = meta.read_bytes(), registry.read_bytes()
            with mock.patch.dict(os.environ, {'AGENT_RESOURCE_RUN_INDEX': str(index), 'AGENT_DISPATCH_DEPTH': '1'}), \
                 mock.patch.object(compute, '_spawn_completion_watch', return_value=True) as attach, \
                 mock.patch.object(OBS, 'ensure_resource', return_value={'started': True}) as side:
                result = OBS.reconcile()
            self.assertEqual({row['kind'] for row in result['results']}, {'compute', 'resource'})
            self.assertEqual(attach.call_args.kwargs['environ']['AGENT_DISPATCH_DEPTH'], '0')
            side.assert_called_once_with(registry, 'live-resource')
            self.assertEqual(before, (meta.read_bytes(), registry.read_bytes()))

    def test_old_watcher_is_replaced_once_without_touching_payload(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scripts = []
            for release in ('old', 'new'):
                script = root / release / 'compute-hosts.py'
                script.parent.mkdir()
                script.write_text('import time\ntime.sleep(60)\n')
                scripts.append(script)
            source = root / 'run'
            source.mkdir()
            old = subprocess.Popen([sys.executable, str(scripts[0]), 'watch-run', str(source)])
            payload = subprocess.Popen(['/bin/sleep', '60'])
            children = [old, payload]
            def spawn(*a, **kw):
                proc = subprocess.Popen(*a, **kw)
                children.append(proc)
                return proc
            try:
                command = [sys.executable, str(scripts[1]), 'watch-run', str(source)]
                result = OBS.ensure_watch(command, source / '.watch.lock', spawn=spawn)
                self.assertTrue(result['started'])
                self.assertEqual(old.wait(timeout=3), -signal.SIGTERM)
                again = OBS.ensure_watch(command, source / '.watch.lock', spawn=spawn)
                self.assertTrue(again['reused'])
                self.assertEqual(result['pid'], again['pid'])
                self.assertIsNone(payload.poll())
            finally:
                for proc in children:
                    if proc.poll() is None:
                        proc.terminate()
                    proc.wait(timeout=3)

    def test_reconcile_stops_watching_a_quiet_run_and_reports_a_late_exit(self):
        with self.server('here', ('codex', 'old')) as compute:
            old = time.time() - compute.RUN_QUIET_SECONDS - 3600
            runs = {name: self.run_folder(name, provenance={'session': {'harness': 'codex', 'id': 'old'}})
                    for name in ('quiet', 'quiet-alive', 'active', 'late', 'finished')}
            (runs['late'] / compute.QUIET_RUN_MARKER).write_text('{}\n')
            for name in ('late', 'finished'):
                (runs[name] / 'exit_code').write_text('0\n')
            for name in ('quiet', 'quiet-alive', 'late', 'finished'):
                for path in runs[name].iterdir():
                    os.utime(path, (old, old))
            with mock.patch.object(compute, '_spawn_completion_watch', return_value=True) as attach, \
                 mock.patch.object(OBS, 'retire_watch', return_value=0) as retire, \
                 mock.patch.object(compute, '_run_session_alive',
                                   side_effect=lambda run: False if run.name == 'quiet' else None):
                result = OBS.reconcile()
            # The active run, a quiet run whose session may be alive, and the
            # late exit get an observer; a quiet run whose session is gone and
            # an ordinary finished run do not.
            self.assertEqual(sorted(Path(call.args[0]).name for call in attach.call_args_list),
                             ['active', 'late', 'quiet-alive'])
            quiet = next(row for row in result['results'] if row.get('run_id') == 'quiet')
            self.assertEqual((quiet['watching'], quiet['state']), (False, 'unknown'))
            self.assertTrue((runs['quiet'] / compute.QUIET_RUN_MARKER).is_file())
            self.assertFalse((runs['quiet'] / 'exit_code').exists())
            retire.assert_called_once()
            self.assertEqual(retire.call_args.args[0][2:], ['watch-run', str(runs['quiet'])])

    def test_retire_watch_stops_only_an_older_release_observer(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scripts = []
            for release in ('old', 'new'):
                script = root / release / 'compute-hosts.py'
                script.parent.mkdir()
                script.write_text('import time\ntime.sleep(60)\n')
                scripts.append(script)
            source = root / 'run'
            source.mkdir()
            old = subprocess.Popen([sys.executable, str(scripts[0]), 'watch-run', str(source)])
            current = subprocess.Popen([sys.executable, str(scripts[1]), 'watch-run', str(source)])
            try:
                command = [sys.executable, str(scripts[1]), 'watch-run', str(source)]
                self.assertEqual(OBS.retire_watch(command, source / '.watch.lock'), 1)
                self.assertEqual(old.wait(timeout=3), -signal.SIGTERM)
                self.assertIsNone(current.poll())     # this release's observer leaves by itself
            finally:
                for proc in (old, current):
                    if proc.poll() is None:
                        proc.terminate()
                    proc.wait(timeout=3)

    def test_installed_current_subprocess_observes_rootless_exact_source(self):
        import resource_progress

        source_bundle = self.base / "bundle-source"
        (source_bundle / "utilities").mkdir(parents=True)
        shutil.copytree(HERE, source_bundle / "utilities", dirs_exist_ok=True,
            ignore=shutil.ignore_patterns("__pycache__", "*.test.py", "*.test.sh"))
        install_root = self.base / "fixture-home" / ".local" / "share" / "hearting"
        release = install_root / "releases" / "fixture-release"
        install_root.mkdir(parents=True)
        shutil.copytree(source_bundle, release)
        current = install_root / "current"
        current.symlink_to(release, target_is_directory=True)
        self.assertEqual(current.resolve(), release.resolve())

        registry = self.base / "registry" / "resource-runs.json"
        registry.parent.mkdir()
        artifact = self.base / "artifacts"
        artifact.mkdir()
        source = self.base / "writer" / "observation.json"
        source.parent.mkdir()
        source.write_text(json.dumps({"observed_at": time.time() - 30,
                                     "sample_units": 21}))
        proof = self.base / "writer-proof.json"
        target_id, writer_id = "fixture-target-x4", "fixture-writer-p2"
        proof.write_text(json.dumps({"target": target_id, "writer": writer_id,
            "command": ["fixture", "--target", target_id]}))
        script_proof = self.base / "writer-proof.py"
        script_proof.write_bytes(b"def emit_sample():\n    return {'sample_units': 21}\n")
        binding = {"target_run_id": target_id, "row_key": "run",
            "path": str(source), "writer_run_id": writer_id,
            "timestamp_pointer": "/observed_at", "scope": "shared-results",
            "counters": [{"name": "sample_units", "pointer": "/sample_units",
                          "comparison_eligible": False}],
            "proofs": [{"path": str(proof),
                "sha256": hashlib.sha256(proof.read_bytes()).hexdigest(),
                "assertions": [{"pointer": "/target", "equals": target_id},
                               {"pointer": "/writer", "equals": writer_id},
                               {"pointer": "/command/2", "equals": target_id}]},
                {"path": str(script_proof),
                 "sha256": hashlib.sha256(script_proof.read_bytes()).hexdigest(),
                 "assertions": []}]}
        sentinel = self.base / "absent-sentinel"
        row = {"status": "failed", "workflow_state": "FAILED_RETRYABLE",
            "failure_class": "resource-launch-incomplete", "resource_policy": "supervised-owner",
            "exit_code": None, "sentinel": str(sentinel), "started_at": time.time() - 30,
            "artifact_root": str(artifact), "observation": {"source_bindings": [binding]}}
        registry_bytes = json.dumps({"schema_version": 1,
            "runs": {target_id: row}}, sort_keys=True).encode() + b"\n"
        registry.write_bytes(registry_bytes)
        source_before, proof_before = source.read_bytes(), proof.read_bytes()
        script_before = script_proof.read_bytes()
        env = fixture_env.build_environment(self.base / "fixture-env", current)
        env.pop("PYTHONPATH", None)
        command = [sys.executable, str(current / "utilities" / "resource-observers.py"),
                   "watch", str(registry), target_id]
        completed = subprocess.run(command, cwd=self.base, env=env,
            capture_output=True, text=True, timeout=20)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(registry.read_bytes(), registry_bytes)
        self.assertEqual((source.read_bytes(), proof.read_bytes(), script_proof.read_bytes()),
                         (source_before, proof_before, script_before))
        record = resource_progress.read_public_run_record(artifact, target_id)
        self.assertEqual(record["progress"]["observed_counters"][0]["value"], 21)
        self.assertEqual(record["progress"]["observed_counters"][0]["writer_run_id"],
                         writer_id)
        self.assertIsNone(record["progress"]["reached"])
        self.assertIsNone(record["eta"])

    def test_installed_current_subprocess_continues_persisted_stale_source(self):
        import resource_progress

        source_bundle = self.base / "stale-bundle-source"
        (source_bundle / "utilities").mkdir(parents=True)
        shutil.copytree(HERE, source_bundle / "utilities", dirs_exist_ok=True,
            ignore=shutil.ignore_patterns("__pycache__", "*.test.py", "*.test.sh"))
        install_root = self.base / "fixture-home-stale" / ".local" / "share" / "hearting"
        release = install_root / "releases" / "fixture-stale-release"
        install_root.mkdir(parents=True)
        shutil.copytree(source_bundle, release)
        current = install_root / "current"
        current.symlink_to(release, target_is_directory=True)

        registry = self.base / "stale-registry" / "resource-runs.json"
        registry.parent.mkdir()
        dispatch_jobs = self.base / "stale-dispatch" / "jobs.log"
        dispatch_jobs.parent.mkdir()
        dispatch_jobs.touch()
        artifact = self.base / "stale-artifacts"
        artifact.mkdir()
        route = artifact / "route.json"
        route.write_text(json.dumps({"route_id": "stale-route",
                                     "artifact_root": str(artifact)}))
        run_id, writer_id = "installed-stale-target", "installed-independent-writer"
        source = self.base / "stale-writer" / "observation.json"
        source.parent.mkdir()
        proof = self.base / "stale-writer-proof.json"
        proof.write_text(json.dumps({"target": run_id, "writer": writer_id,
            "command": ["writer", "--target", run_id]}))
        binding = {"target_run_id": run_id, "row_key": "run",
            "path": str(source), "writer_run_id": writer_id,
            "timestamp_pointer": "/observed_at", "scope": "shared-results",
            "counters": [{"name": "sample_units", "pointer": "/sample_units",
                          "comparison_eligible": False}],
            "proofs": [{"path": str(proof),
                "sha256": hashlib.sha256(proof.read_bytes()).hexdigest(),
                "assertions": [{"pointer": "/target", "equals": run_id},
                               {"pointer": "/writer", "equals": writer_id},
                               {"pointer": "/command/2", "equals": run_id}]}]}
        raw_row = {"run_id": run_id, "status": "running", "pid": 777,
            "starttime": "9", "command_hash": "d" * 64,
            "pid_namespace": "pid:[foreign-fixture]", "route": str(route),
            "route_id": "stale-route", "jobs": str(dispatch_jobs),
            "execution": {"kind": "local-resource", "run_id": "installed-execution"}}
        registry_bytes = json.dumps({"schema_version": 1,
            "runs": {run_id: raw_row}}, sort_keys=True).encode() + b"\n"
        registry.write_bytes(registry_bytes)
        seed_now = time.time() - 120
        source.write_text(json.dumps({"observed_at": seed_now - 10, "sample_units": 11}))
        accepted = {**raw_row, "artifact_root": str(artifact),
                    "observation": {"source_bindings": [binding]}}
        seeded = resource_progress.observe_experiment(accepted, registry, seed_now,
            row_key="run", started_at=None, status="stale", notify_events=False)
        self.assertEqual(seeded["observation"]["source_observations"][0]["value"], 11)

        source.write_text(json.dumps({"observed_at": time.time(), "sample_units": 22}))
        source_before, proof_before = source.read_bytes(), proof.read_bytes()
        env = fixture_env.build_environment(self.base / "fixture-env-stale", current)
        env.pop("PYTHONPATH", None)
        driver = self.base / "run-installed-observer-once.py"
        driver.write_text(
            "import importlib.util, sys\n"
            "from pathlib import Path\n"
            "utilities = Path(sys.argv[1])\n"
            "sys.path.insert(0, str(utilities))\n"
            "spec = importlib.util.spec_from_file_location('installed_observer', "
            "utilities / 'resource-observers.py')\n"
            "module = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(module)\n"
            "class StopAfterPoll(Exception): pass\n"
            "def stop(_seconds): raise StopAfterPoll()\n"
            "try: module.watch_resource(sys.argv[2], sys.argv[3], sleep=stop)\n"
            "except StopAfterPoll: pass\n")
        command = [sys.executable, "-B", str(driver), str(current / "utilities"),
                   str(registry), run_id]
        completed = subprocess.run(command, cwd=self.base, env=env,
            capture_output=True, text=True, timeout=20)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(registry.read_bytes(), registry_bytes)
        self.assertEqual((source.read_bytes(), proof.read_bytes()), (source_before, proof_before))

        state_path = resource_progress._observation_state_path(raw_row, registry, "run",
                                                                create=False)
        state = resource_progress._read_observation_state(state_path)
        record = resource_progress.read_public_run_record(artifact, run_id)
        self.assertEqual(state["source_bindings"], [binding])
        self.assertEqual(state["source_observations"][0]["value"], 22)
        self.assertEqual(record["status"], "stale")
        self.assertEqual(record["progress"]["observed_counters"][0]["value"], 22)
        self.assertIsNone(record["progress"]["reached"])
        self.assertIsNone(record["progress"]["total"])
        self.assertIsNone(record["progress"].get("eta_seconds"))
        self.assertIsNone(record["eta"])
        self.assertTrue(any("raw counter=sample_units:22" in event["text"]
                            for event in state["outbox"]))

    def test_hash_bound_request_discovery_and_invalid_digest(self):
        import resource_progress as progress
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / 'output'
            output.mkdir()
            request = root / 'request.json'
            request.write_text(json.dumps({'output': str(output)}))
            digest = hashlib.sha256(request.read_bytes()).hexdigest()
            run = {'cwd': str(root), 'command': ['python', 'train.py', '--request', str(request),
                                               '--request-sha256', digest]}
            self.assertEqual(progress.discover_output_binding(run)[0], str(output))
            request.write_text(json.dumps({'output': str(root)}))
            self.assertIsNone(progress.discover_output_binding(run)[0])


if __name__ == '__main__':
    unittest.main()
