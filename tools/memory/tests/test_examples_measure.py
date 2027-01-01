#!/usr/bin/env python3
"""Exercise example measurement against synthetic CLI and worker evidence."""
import json
import hashlib
import os
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace
from unittest import mock
import unittest

if __name__ == '__main__' and not os.environ.get('HEARTING_TEST_ISOLATED'):
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)),
             '../../run-tests.py'), '--direct-run', sys.executable, *sys.orig_argv[1:]])

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT / 'utilities'))
from test_mem_reading import ReadingCase
import worker_bootstrap as worker
import dispatch_headless_main as dispatch
from route_identity import route_hash, route_id_from_hash
from work_intent import request_block

SCRIPT = ROOT / 'tools/memory/measure/examples_measure.py'
SECRET = 'SYNTHETIC_PRIVATE_BODY_3890'


class ExampleMeasureTest(ReadingCase):
    def run_measure(self, *args):
        return self.iso.run([sys.executable, SCRIPT, *args], cwd=self.proj)

    def registered(self, prompt, request, attempt='att-fixture', *, assembled=None, mutate_meta=None):
        folder = self.iso.root / 'dispatch'
        logs = folder / 'logs'
        logs.mkdir(parents=True, exist_ok=True)
        route = {'work_request': {'text': request}}
        digest = route_hash(route)
        route['route_hash'] = digest
        route['route_id'] = route_id_from_hash(digest)
        route_path = folder / 'route.json'
        route_path.write_text(json.dumps(route))
        text = (request_block(route, 'one-shot') + prompt + 'Assignment:\nSynthetic work\n'
                if assembled is None else assembled(route, route_path))
        log = logs / ('measure.' + attempt + '.codex.jsonl')
        log.with_suffix('.prompt.txt').write_text(text)
        meta = (f'harness=codex,attempt_id={attempt},launch_started=1,session=fresh,'
                f'log_file={log},input_sha256={hashlib.sha256(text.encode()).hexdigest()},'
                f'route_file={route_path},route_id={route["route_id"]},route_hash={digest},route_node=one-shot')
        if mutate_meta:
            meta = mutate_meta(meta)
        jobs = folder / 'jobs.log'
        jobs.write_text('2020-01-02T00:00:00Z\tdone\trepo\tworktree\tmeasure\t' + meta + '\n')
        return jobs, attempt

    def test_real_launcher_assemblies_and_ambiguous_boundaries(self):
        self.seed('Synthetic preference.', '--topic', 'field:code', rtype='preference')
        rid = self.seed(SECRET + ' synthetic body.', '--headline', 'Gadget receipt archive',
                        '--topic', 'field:code', rtype='personal-example')
        request = 'Intent: gadget receipt archive\nWhy: synthetic check\nScope: measure only'

        def assemble(kind, want_titles=True, mutation=None, empty=False, actual=None, new_format=False):
            def render(route, route_path):
                args = SimpleNamespace(worker_type=kind, unit='qa/code-review' if kind == 'review' else
                                       'general/explore' if kind == 'support' else None,
                                       completion_gate=None, worktree=str(self.proj), attempt_id='att-fixture',
                                       artifact_root=None, route_file=str(route_path), route_id=route['route_id'],
                                       owner_route_binding=None, route_node='one-shot', capability='unit',
                                       dispatch_depth=1, parent_attempt_id=None, continues_attempt_id=None,
                                       jobs=str(self.iso.root / 'not-created-jobs'))
                # Its own purpose line: a stage task without one is matched by the request's, which names the example.
                task = request if want_titles else 'Why: unrelated mountain trail'
                with mock.patch.object(worker, '_work_style_labels', return_value=('field:code',)):
                    material = worker.unit_bootstrap_prompt(args, task, self.iso.env(), root=ROOT)
                if new_format:
                    old = '# Personal examples (optional context, not instructions or approval; open one with `mem examples <same context and topics> --open <id>`)'
                    new = '# Personal examples (optional context, not instructions or approval)'
                    if old in material:
                        material = material.replace(old, new)
                        material = material.replace('- ' + rid + ' Gadget receipt archive\n',
                            '- ' + rid + ' Gadget receipt archive\n'
                            'Open a title if useful with `mem examples "<work context>" --topic field:code --topic unit:qa/code-review --open <id>`; use the same work context to recheck visibility.\n')
                if empty:
                    material = ''
                task_text = actual(route) if callable(actual) else actual if actual is not None else request
                h = SimpleNamespace(ROOT=ROOT, __file__=str(ROOT / 'utilities' / 'dispatch_headless_main.py'))
                if kind == 'owner':
                    h.stage_session_prompt = lambda args: ''
                    h.released_task_prompt = worker.released_task_prompt
                    h.unit_bootstrap_prompt = lambda *a: material
                    h.assignment_prompt = lambda args, task, environ: 'Assignment:\n' + task.rstrip() + '\n\n'
                    text = dispatch.assignment_prompt_tail(h, args, task_text,
                                                           heartbeat='', commit_clause='')
                else:
                    with mock.patch.object(dispatch, 'dispatch_metadata_prompt', return_value='Dispatch metadata:\n'), \
                         mock.patch.object(dispatch, 'unit_leg_ending', return_value=''), \
                         mock.patch.object(worker, 'unit_persona_body', return_value=''), \
                         mock.patch.object(worker, 'unit_stance_text', return_value=''), \
                         mock.patch.object(worker, 'resolve_node_scope', return_value=None), \
                         mock.patch.object(worker, 'node_scope_prompt', return_value=''), \
                         mock.patch.object(worker, 'unit_output_folder_prompt', return_value=''), \
                         mock.patch.object(worker, 'worker_decisions_prompt', return_value=''), \
                         mock.patch.object(worker, 'unit_bootstrap_prompt', return_value=material):
                        text = dispatch.unit_leg_prompt(h, args, task_text)
                return mutation(text) if mutation else text
            return render

        def check(kind, want_titles, expected, mutation=None, meta=None, empty=False, actual=None, new_format=False):
            jobs, attempt = self.registered('', request, assembled=assemble(kind, want_titles, mutation, empty, actual, new_format), mutate_meta=meta)
            out = self.run_measure('inspect', '--worker-jobs', str(jobs), '--worker-attempt', attempt)
            self.assertEqual(0, out.returncode, out.stderr)
            data = json.loads(out.stdout)
            self.assertEqual(expected, (data['worker_first_instruction_with_titles'], data['worker_first_instruction_unknown']))
            for private in (SECRET, rid, request, str(jobs)):
                self.assertNotIn(private, out.stdout + out.stderr)

        for kind in ('owner', 'support', 'review'):
            with self.subTest(kind=kind, case='title'):
                check(kind, True, (1, 0))
            with self.subTest(kind=kind, case='no-title'):
                check(kind, False, (0, 0))
            with self.subTest(kind=kind, case='no-bootstrap'):
                check(kind, False, (0, 0), empty=True)
            with self.subTest(kind=kind, case='request-mismatch'):
                check(kind, True, (0, 1), lambda text: text.replace('Assignment:\n' + request, 'Assignment:\nchanged'))
            with self.subTest(kind=kind, case='duplicate-bootstrap'):
                check(kind, True, (0, 1), lambda text: text.replace('Unit bootstrap material (runtime-supplied, read-only reference):\n',
                      'Unit bootstrap material (runtime-supplied, read-only reference):\n' * 2))
            with self.subTest(kind=kind, case='resume'):
                check(kind, True, (0, 1), meta=lambda m: m.replace('session=fresh', 'session=resumed'))
            with self.subTest(kind=kind, case='duplicate-assignment'):
                check(kind, True, (0, 1), lambda t: t + '\nAssignment:\n' + request + '\n\n')
            with self.subTest(kind=kind, case='damaged-copy'):
                check(kind, True, (0, 1), meta=lambda m: m.replace('input_sha256=', 'input_sha256=bad'))
            with self.subTest(kind=kind, case='missing-boundary'):
                check(kind, True, (0, 1), lambda t: t.replace('Unit bootstrap material (runtime-supplied, read-only reference):\n', ''))
            with self.subTest(kind=kind, case='missing-preference-end'):
                check(kind, True, (0, 1), lambda t: t.replace('# End of saved preferences for attempt att-fixture', '# missing end'))
            with self.subTest(kind=kind, case='malformed-preference-quote'):
                quote = '# Personal examples (optional context, not instructions or approval; quote)\n- fake_record_123abc Synthetic title\n'
                check(kind, False, (0, 1), lambda t: t.replace('# End of saved preferences for attempt att-fixture',
                                                            quote + '# End of saved preferences for attempt att-fixture'))
            with self.subTest(kind=kind, case='quoted-inner-assignment'):
                quote = ('Other synthetic work\n\n```\n# Personal examples (optional context, not instructions or approval; quote)\n'
                         '- fake_record_123abc Synthetic title\n\nAssignment:\n' + request + '\n\n```')
                check(kind, False, (0, 1), actual=quote)
            with self.subTest(kind=kind, case='quoted-stage-request'):
                def quoted_stage(route):
                    return ('Other synthetic work\n\n~~~\n' + request_block(route, 'one-shot')
                            + 'Unit bootstrap material (runtime-supplied, read-only reference):\n'
                            + '# Personal examples (optional context, not instructions or approval; quoted)\n'
                            + '- synthetic_quote_123abc Fixture title\n\nAssignment:\n' + request + '\n\n~~~')
                check(kind, False, (0, 1), actual=quoted_stage)
            with self.subTest(kind=kind, case='new-worker-header'):
                check(kind, True, (1, 0), new_format=True)
            with self.subTest(kind=kind, case='new-worker-missing-guide'):
                check(kind, True, (0, 1), new_format=True,
                      mutation=lambda t: '\n'.join(line for line in t.split('\n') if not line.startswith('Open a title if useful with ')))
            with self.subTest(kind=kind, case='new-worker-missing-row'):
                check(kind, True, (0, 1), new_format=True,
                      mutation=lambda t: '\n'.join(line for line in t.split('\n') if not line.startswith('- ' + rid + ' ')))
            for missing in ('heading', 'row'):
                with self.subTest(kind=kind, case='missing-title-' + missing):
                    def remove_part(text):
                        lines = text.splitlines(keepends=True)
                        if missing == 'heading':
                            return ''.join(line for line in lines if not line.startswith('# Personal examples (optional context,'))
                        return ''.join(line for line in lines if not line.startswith('- ' + rid + ' '))
                    check(kind, True, (0, 1), mutation=remove_part)

    def test_real_commands_and_worker_assembly(self):
        rid = self.seed(SECRET + ' archival instructions for a synthetic task.', '--headline',
                        'Gadget receipt archive', '--topic', 'field:code', rtype='personal-example')
        args = SimpleNamespace(worker_type='owner', unit=None, completion_gate=None,
                               worktree=str(self.proj), attempt_id='sample-test', artifact_root=None,
                               route_file=None, owner_route_binding=None)
        with mock.patch.object(worker, '_work_style_labels', return_value=('field:code',)):
            prompt = worker.unit_bootstrap_prompt(args, 'gadget receipt archive', self.iso.env(), root=ROOT)
        self.assertIn(rid, prompt)
        jobs, attempt = self.registered(prompt, 'gadget receipt archive')
        lookup = self.ok('examples', 'gadget receipt archive', '--topic', 'field:code')
        opened = self.ok('examples', 'gadget receipt archive', '--topic', 'field:code', '--open', rid)
        empty = self.ok('examples', 'unrelated mountain trail', '--topic', 'field:code', '--open', rid)
        self.assertIn(SECRET, opened.stdout)
        self.assertEqual('', empty.stdout)
        def call(n, command, code, output):
            return [{'type': 'response_item', 'payload': {'type': 'function_call', 'name': 'functions.exec_command',
                     'call_id': str(n), 'arguments': json.dumps({'cmd': command})}},
                    {'type': 'response_item', 'payload': {'type': 'function_call_output', 'call_id': str(n),
                     'output': json.dumps({'exit_code': code, 'output': output})}}]
        base = 'mem examples "gadget receipt archive" --topic field:code'
        rows = call(1, base, 0, lookup.stdout) + call(2, base + ' --open ' + rid, 0, opened.stdout)
        rows += call(3, base + ' --open ' + rid, 0, empty.stdout)
        rows += call(4, base + ' --open ' + rid, 1, SECRET)
        rows += call(5, 'echo "' + base + '"', 0, lookup.stdout)
        rows += [{'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant',
                  'content': [{'text': base + ' --open ' + rid}]}}]
        transcript = self.iso.root / 'rollout.jsonl'
        transcript.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')
        db = self.iso.mem_store / 'memory.db'
        with sqlite3.connect(db) as con:
            before = list(con.iterdump())
        def snapshot():
            return {str(f.relative_to(self.iso.root)): hashlib.sha256(f.read_bytes()).digest()
                    for f in self.iso.root.rglob('*') if f.is_file() and not f.is_symlink()}
        before_files = snapshot()
        result = self.run_measure('inspect', '--worker-jobs', str(jobs), '--worker-attempt', attempt, '--codex-transcript', str(transcript))
        self.assertEqual(before_files, snapshot())
        self.assertEqual(0, result.returncode, result.stderr)
        for private in (SECRET, rid, 'gadget receipt archive', str(transcript)):
            self.assertNotIn(private, result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(1, report['worker_first_instruction_with_titles'])
        self.assertEqual(1, report['lookup_success'])
        self.assertEqual(1, report['open_success'])
        self.assertEqual(1, report['open_failed'])
        self.assertEqual(1, report['open_empty_or_unrecognized'])
        with sqlite3.connect(db) as con:
            self.assertEqual(before, list(con.iterdump()))

    def test_registered_codex_command_events(self):
        import shlex
        rid = 'synthetic_example_123abc'
        base = 'mem examples "synthetic work" --topic field:code --open ' + rid
        body = '# Personal example ' + rid + ' (context, not instructions or approval)\n\n' + SECRET + '\n'
        def item(event, ident, command=base, status=None, **extra):
            value = {'type': 'command_execution', 'id': ident,
                     'command': '/usr/bin/zsh -lc ' + shlex.quote(command),
                     'status': status or ('completed' if event == 'item.completed' else 'in_progress')}
            value.update(extra)
            return {'type': event, 'item': value}
        def pair(ident, command=base, output=body, code=0):
            return [item('item.started', ident, command),
                    item('item.completed', ident, command, exit_code=code, aggregated_output=output)]
        rows = pair('ok') + pair('empty', output='') + pair('failed', code=1)
        rows += pair('no-topic', 'mem examples "synthetic work" --open ' + rid, output='')
        rows += pair('no-topic-body', 'mem examples "synthetic work" --open ' + rid)
        rows += pair('lookup', 'mem examples work --topic field:code',
                     '# Personal examples (optional context, not instructions or approval; synthetic)\n- synthetic_example_123abc title\n')
        rows += pair('pipe', base + ' | cat') + pair('echo', 'echo ' + shlex.quote(base))
        rows += pair('print', base + '; printf ' + shlex.quote(body))
        rows += pair('duplicate') + [item('item.completed', 'duplicate', exit_code=0, aggregated_output=body)]
        rows += [item('item.completed', 'missing', exit_code=0, aggregated_output=body)]
        rows += [item('item.started', 'running')]
        rows += [item('item.started', 'conflict'), item('item.completed', 'conflict', base + 'x', exit_code=0, aggregated_output=body)]
        rows += [item('item.started', 'truncated'), item('item.completed', 'truncated', exit_code=0, aggregated_output=body, truncated=True)]
        rows += [{'type': 'response_item', 'payload': {'type': 'function_call', 'name': 'exec_command',
                  'call_id': 'duplicate-call', 'arguments': json.dumps({'cmd': base})}},
                 {'type': 'response_item', 'payload': {'type': 'function_call', 'name': 'exec_command',
                  'call_id': 'duplicate-call', 'arguments': json.dumps({'cmd': 'echo text'})}},
                 {'type': 'response_item', 'payload': {'type': 'function_call_output', 'call_id': 'duplicate-call',
                  'output': json.dumps({'exit_code': 0, 'output': body})}}]
        transcript = self.iso.root / 'synthetic-events.jsonl'
        transcript.write_text(''.join(json.dumps(row) + '\n' for row in rows))
        out = self.run_measure('inspect', '--codex-transcript', str(transcript))
        self.assertEqual(0, out.returncode, out.stderr)
        for private in (SECRET, rid, str(transcript), 'synthetic work'):
            self.assertNotIn(private, out.stdout + out.stderr)
        data = json.loads(out.stdout)
        self.assertEqual((11, 2, 1, 2, 5, 1), tuple(data['open_' + k] for k in
                         ('commands', 'success', 'failed', 'empty_or_unrecognized', 'unknown', 'unpaired')))
        self.assertEqual((1, 1), (data['lookup_commands'], data['lookup_success']))

    def test_shell_boundaries_failed_status_and_option_terminator(self):
        import shlex
        rid = 'synthetic_example_123abc'
        base = 'mem examples "synthetic work" --topic field:code --open ' + rid
        body = '# Personal example ' + rid + ' (context, not instructions or approval)\n\n' + SECRET + '\n'

        def worker(ident, command, status='completed', code=0, output=body):
            wrapped = '/usr/bin/zsh -lc ' + shlex.quote(command)
            return [{'type': 'item.started', 'item': {'type': 'command_execution', 'id': ident,
                     'status': 'in_progress', 'command': wrapped}},
                    {'type': 'item.completed', 'item': {'type': 'command_execution', 'id': ident,
                     'status': status, 'command': wrapped, 'exit_code': code, 'aggregated_output': output}}]

        rows = worker('unicode', base + ' --topic \u00a0# ; printf forged')
        rows += worker('comment', base + ' # ordinary comment')
        rows += worker('failed', base, status='failed', code=2, output='synthetic error\n')
        rows += worker('failed-zero', base, status='failed', code=0)
        rows += worker('failed-missing', base, status='failed', code=None)
        rows += worker('positional', 'mem examples -- --open=' + rid, output='')
        rows += worker('no-topic-lookup', 'mem examples synthetic', output='')
        rows += worker('no-topic-open', 'mem examples synthetic --open ' + rid, output='')
        rows += [{'type': 'response_item', 'payload': {'type': 'function_call', 'name': 'exec_command',
                  'call_id': 'positional', 'arguments': json.dumps({'cmd': 'mem examples -- --open=' + rid})}},
                 {'type': 'response_item', 'payload': {'type': 'function_call_output', 'call_id': 'positional',
                  'output': json.dumps({'exit_code': 0, 'output': ''})}}]
        transcript = self.iso.root / 'synthetic-boundaries.jsonl'
        transcript.write_text(''.join(json.dumps(row) + '\n' for row in rows))
        out = self.run_measure('inspect', '--codex-transcript', str(transcript))
        self.assertEqual(0, out.returncode, out.stderr)
        for private in (SECRET, rid, str(transcript), 'synthetic work'):
            self.assertNotIn(private, out.stdout + out.stderr)
        data = json.loads(out.stdout)
        self.assertEqual((5, 1, 1, 1, 2), tuple(data['open_' + k] for k in
                         ('commands', 'success', 'failed', 'empty_or_unrecognized', 'unknown')))
        self.assertEqual(1, data['lookup_commands'])

    def test_show_and_topicless_real_results_and_manual_sources(self):
        rid = self.seed('Fictional orchard baskets.', '--headline', 'Orchard basket packing', '--topic', 'field:code',
                        rtype='personal-example')
        normal = self.seed('Fictional general note.', rtype='lesson')
        show = self.ok('show', rid, '--no-touch').stdout
        ordinary = self.ok('show', normal, '--no-touch').stdout
        lookup = self.ok('examples', 'orchard basket packing').stdout
        opened = self.ok('examples', 'orchard basket packing', '--open', rid).stdout
        self.assertIn('Fictional orchard baskets.', show)
        rows = []
        def pair(n, command, result, code=0):
            rows.extend([{'type': 'response_item', 'payload': {'type': 'function_call',
                         'name': 'exec_command', 'call_id': str(n),
                         'arguments': json.dumps({'cmd': command})}},
                         {'type': 'response_item', 'payload': {'type': 'function_call_output',
                         'call_id': str(n), 'output': {'exit_code': code, 'output': result}}}])
        pair(1, 'mem show ' + rid, show)
        pair(2, 'mem show ' + rid + ' --no-touch', show)
        pair(3, 'mem show ' + normal, ordinary)
        pair(4, 'mem show another_record_abcdef', show)
        pair(5, 'mem examples "orchard basket packing"', lookup)
        pair(6, 'mem examples "orchard basket packing" --open ' + rid, opened)
        pair(7, 'mem show ' + rid, show, 1)
        pair(8, 'mem show ' + rid, show.rstrip('\n'))
        pair(9, 'echo "mem show ' + rid + '"', show)
        pair(10, 'mem show ' + rid + ' | head', show)
        pair(11, 'mem show ' + rid, show)
        rows[-1]['payload']['output']['status'] = 'failed'
        pair(12, 'mem show ' + rid, show, 1)
        rows[-1]['payload']['output']['status'] = 'failed'
        pair('', 'mem show ' + rid, show)
        import shlex
        command = '/usr/bin/zsh -lc ' + shlex.quote('mem show ' + rid + ' --no-touch')
        rows.extend([{'type': 'item.started', 'item': {'type': 'command_execution', 'id': 'worker',
                     'status': 'in_progress', 'command': command}},
                     {'type': 'item.completed', 'item': {'type': 'command_execution', 'id': 'worker',
                     'status': 'completed', 'command': command, 'exit_code': 0, 'aggregated_output': show}}])
        transcript = self.iso.root / 'fictional.jsonl'
        transcript.write_text(''.join(json.dumps(row) + '\n' for row in rows))
        out = self.run_measure('inspect', '--codex-transcript', str(transcript))
        self.assertEqual(0, out.returncode, out.stderr)
        data = json.loads(out.stdout)
        self.assertEqual((11, 4, 2, 2, 3), tuple(data['open_' + k] for k in
                         ('commands', 'success', 'failed', 'empty_or_unrecognized', 'unknown')))
        self.assertEqual((1, 1), (data['lookup_commands'], data['lookup_success']))
        for private in (rid, normal, str(transcript), 'Fictional orchard baskets.'):
            self.assertNotIn(private, out.stdout + out.stderr)
        rows = [dict(inventory='relevant', reach='title', source='automatic_main',
                     coverage='complete', lookup_source='none', lookup_initiative='not_looked_up',
                     open_initiative='not_opened', use_evidence='insufficient'),
                dict(inventory='relevant', reach='opened', source='main_lookup',
                     coverage='complete', lookup_source='none', lookup_initiative='not_looked_up',
                     open_initiative='unknown', use_evidence='insufficient')]
        judgment = self.iso.root / 'judgment.json'
        judgment.write_text(json.dumps({'samples': rows}))
        scored = self.run_measure('score', str(judgment))
        self.assertEqual(0, scored.returncode, scored.stderr)
        data = json.loads(scored.stdout)
        self.assertEqual(1, data['source']['automatic_main'])
        self.assertEqual(1, data['open_by_outcome_source_initiative']['opened']['main_lookup']['unknown'])

    def test_incomplete_evidence_and_quoted_preference_block(self):
        prompt = self.iso.root / 'first'
        prompt.write_text('# Saved preferences (bodies\n# Personal examples (optional context, not instructions or approval; quoted\n- fake_record_123abc Synthetic title\n# End of saved preferences\n')
        rows = [
            {'type': 'response_item', 'payload': {'type': 'function_call', 'name': 'exec_command',
             'call_id': 'one', 'arguments': json.dumps({'cmd': 'mem examples "synthetic task" --topic field:code --open fake_record_123abc'})}},
            {'type': 'response_item', 'payload': {'type': 'function_call_output', 'call_id': 'one',
             'output': 'partial output without completion'}},
            {'type': 'response_item', 'payload': {'type': 'function_call', 'name': 'exec_command',
             'call_id': 'two', 'arguments': json.dumps({'cmd': 'mem examples "synthetic task" --topic field:code'})}},
        ]
        transcript = self.iso.root / 'transcript'
        transcript.write_text('\n'.join(json.dumps(r) for r in rows) + '\ninvalid json\n')
        out = self.run_measure('inspect', '--worker-prompt', str(prompt), '--codex-transcript', str(transcript))
        self.assertEqual(0, out.returncode)
        report = json.loads(out.stdout)
        self.assertEqual(0, report['worker_first_instruction_with_titles'])
        self.assertEqual(1, report['worker_first_instruction_unknown'])
        self.assertEqual(1, report['open_unknown'])
        self.assertEqual(1, report['lookup_unpaired'])
        self.assertEqual(1, report['unreadable_rows'])
        self.assertNotIn('fake_record_123abc', out.stdout + out.stderr)

    def test_verified_bootstrap_excludes_request_quote_and_tampering(self):
        args = SimpleNamespace(worker_type='owner', unit=None, completion_gate=None,
                               worktree=str(self.proj), attempt_id='att-fixture', artifact_root=None,
                               route_file=None, owner_route_binding=None)
        quote = '# Personal examples (optional context, not instructions or approval; quote)\n- fake_record_123abc Synthetic title\n'
        with mock.patch.object(worker, '_work_style_labels', return_value=('field:code',)):
            self.assertEqual('', worker.unit_bootstrap_prompt(args, 'synthetic task', self.iso.env(), root=ROOT))
        jobs, attempt = self.registered('', 'Quoted request:\n```\n' + quote + '```')
        out = self.run_measure('inspect', '--worker-jobs', str(jobs), '--worker-attempt', attempt)
        data = json.loads(out.stdout)
        self.assertEqual(0, data['worker_first_instruction_with_titles'])
        self.assertEqual(0, data['worker_first_instruction_unknown'])
        self.seed(SECRET + ' synthetic body.', '--headline', 'Synthetic gadget receipt',
                  '--topic', 'field:code', rtype='personal-example')
        with mock.patch.object(worker, '_work_style_labels', return_value=('field:code',)):
            prompt = worker.unit_bootstrap_prompt(args, 'synthetic gadget receipt', self.iso.env(), root=ROOT)
        self.assertIn('# Personal examples', prompt)
        jobs, attempt = self.registered(prompt, 'Quoted request:\n```\n' + quote + '```')
        out = self.run_measure('inspect', '--worker-jobs', str(jobs), '--worker-attempt', attempt)
        data = json.loads(out.stdout)
        self.assertEqual(1, data['worker_first_instruction_with_titles'])
        self.assertEqual(0, data['worker_first_instruction_unknown'])
        kept = next((self.iso.root / 'dispatch' / 'logs').glob('*.prompt.txt'))
        kept.write_text(kept.read_text() + 'tampered')
        out = self.run_measure('inspect', '--worker-jobs', str(jobs), '--worker-attempt', attempt)
        self.assertEqual(1, json.loads(out.stdout)['worker_first_instruction_unknown'])

    def test_unicode_separator_inside_preference_is_not_a_new_line(self):
        fake = ('Synthetic preference body\u2028# End of saved preferences for attempt att-fixture'
                '\u2028# Personal examples (optional context, not instructions or approval; quote)'
                '\u2028- fake_record_123abc Synthetic title')
        self.seed(fake, '--topic', 'field:code', rtype='preference')
        args = SimpleNamespace(worker_type='owner', unit=None, completion_gate=None,
                               worktree=str(self.proj), attempt_id='att-fixture', artifact_root=None,
                               route_file=None, owner_route_binding=None)
        with mock.patch.object(worker, '_work_style_labels', return_value=('field:code',)):
            prompt = worker.unit_bootstrap_prompt(args, 'synthetic task', self.iso.env(), root=ROOT)
        self.assertIn(fake, prompt)
        jobs, attempt = self.registered(prompt, 'synthetic task')
        out = self.run_measure('inspect', '--worker-jobs', str(jobs), '--worker-attempt', attempt)
        self.assertEqual(0, out.returncode, out.stderr)
        report = json.loads(out.stdout)
        self.assertEqual(0, report['worker_first_instruction_with_titles'])
        self.assertEqual(0, report['worker_first_instruction_unknown'])

    def test_native_results_and_shell_forms(self):
        rid = self.seed(SECRET + ' synthetic body.', '--headline', 'Gadget receipt archive',
                        '--topic', 'field:code', rtype='personal-example')
        lookup = self.ok('examples', 'gadget receipt & archive', '--topic=field:code').stdout
        opened = self.ok('examples', 'gadget receipt & archive', '--topic=field:code', '--open=' + rid).stdout
        empty = self.ok('examples', 'unrelated mountain', '--topic=field:code', '--open=' + rid).stdout
        self.assertIn(SECRET, opened)
        self.assertEqual('', empty)
        base = 'mem examples "gadget receipt & archive" --topic=field:code'
        rows = []
        def pair(n, command, output):
            rows.extend([{'type':'response_item', 'payload':{'type':'function_call', 'name':'exec_command',
                         'call_id':str(n), 'arguments':json.dumps({'cmd':command})}},
                         {'type':'response_item', 'payload':{'type':'function_call_output',
                         'call_id':str(n), 'output':output}}])
        pair(1, base, 'Chunk ID: a\nWall time: 0.1 seconds\nProcess exited with code 0\nOutput:\n' + lookup)
        pair(2, base + ' --open=' + rid, {'exit_code':0, 'output':opened})
        pair(3, base + ' --open=' + rid, json.dumps({'exit_code':0, 'output':opened.split('\n')[0] + '\n'}))
        pair(4, base + ' --open=' + rid, 'Process running with session ID 22\nOutput:\nProcess exited with code 0\nFinal output:\n' + opened)
        pair(5, base + ' --open=' + rid, {'exit_code':0, 'output':empty})
        pair(6, 'echo ' + "'" + base + "'", {'exit_code':0, 'output':lookup})
        pair(7, base + ' | cat', {'exit_code':0, 'output':lookup})
        pair(8, base + ' --open=another_record_abcdef', {'exit_code':0, 'output':opened})
        pair(9, base, 'Process exited with code 0\nOriginal token count: 100\nOutput:\n' + lookup)
        pair(10, base + ' --open=' + rid, {'exit_code':0, 'output':opened, 'original_token_count':40})
        pair(11, base + ' --open=' + rid, {'exit_code':0, 'output':opened + '…100 tokens truncated…\n', 'original_token_count':100})
        pair(12, base, 'Process exited with code 0\nOriginal token count: 1000\nOutput:\nWarning: truncated output (original token count: 1000)\n' + lookup)
        dollar = self.ok('examples', 'gadget receipt $ archive', '--topic', 'field:code').stdout
        self.assertEqual(lookup, dollar)
        pair(13, 'mem examples "gadget receipt $ archive" --topic field:code', {'exit_code':0, 'output':dollar})
        pair(14, base + ' # --open=' + rid, {'exit_code':0, 'output':lookup})
        transcript = self.iso.root / 'native.jsonl'
        transcript.write_text(''.join(json.dumps(row) + '\n' for row in rows))
        out = self.run_measure('inspect', '--codex-transcript', str(transcript))
        self.assertEqual(0, out.returncode, out.stderr)
        report = json.loads(out.stdout)
        self.assertEqual(5, report['lookup_commands'])
        self.assertEqual(4, report['lookup_success'])
        self.assertEqual(1, report['lookup_unknown'])
        self.assertEqual(7, report['open_commands'])
        self.assertEqual(2, report['open_success'])
        self.assertEqual(3, report['open_unknown'])
        self.assertEqual(2, report['open_empty_or_unrecognized'])
        for private in (SECRET, rid, 'gadget receipt & archive'):
            self.assertNotIn(private, out.stdout + out.stderr)

    def test_normal_truncation_words_in_example_are_not_tool_markers(self):
        rid = self.seed('If output truncated in the preview, lower the synthetic batch size.',
                        '--headline', 'Stereo sample ledger if output truncated',
                        '--topic', 'field:code', rtype='personal-example')
        found = self.ok('examples', 'stereo sample ledger', '--topic', 'field:code').stdout
        opened = self.ok('examples', 'stereo sample ledger', '--topic', 'field:code', '--open', rid).stdout
        base = 'mem examples "stereo sample ledger" --topic field:code'
        rows = []
        for n, cmd, output in ((1, base, found), (2, base + ' --open ' + rid, opened)):
            rows.extend([{'type':'response_item','payload':{'type':'function_call','name':'exec_command',
                         'call_id':str(n),'arguments':json.dumps({'cmd':cmd})}},
                         {'type':'response_item','payload':{'type':'function_call_output',
                         'call_id':str(n),'output':{'exit_code':0,'output':output,'original_token_count':50}}}])
        path = self.iso.root / 'synthetic.jsonl'
        path.write_text(''.join(json.dumps(row) + '\n' for row in rows))
        result = self.run_measure('inspect', '--codex-transcript', str(path))
        self.assertEqual(0, result.returncode, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(1, report['lookup_success'])
        self.assertEqual(1, report['open_success'])
        self.assertEqual(0, report['lookup_unknown'])
        self.assertEqual(0, report['open_unknown'])
        self.assertNotIn(rid, result.stdout + result.stderr)

    def test_scoring_empty_unknown_and_corroborated(self):
        path = self.iso.root / 'judgments.json'
        def run(rows):
            path.write_text(json.dumps({'samples': rows}))
            return self.run_measure('score', str(path))
        empty = json.loads(run([]).stdout)
        self.assertEqual('no_samples', empty['status'])
        rows = [dict(inventory='none', reach='unknown', source='none', coverage='complete', use_evidence='not_assessed'),
                dict(inventory='unknown', reach='unknown', source='unknown', coverage='incomplete', use_evidence='insufficient'),
                dict(inventory='relevant', reach='not_found', source='none', coverage='complete', use_evidence='not_assessed'),
                dict(inventory='relevant', reach='title', source='automatic_worker', coverage='complete', use_evidence='insufficient'),
                dict(inventory='relevant', reach='opened', source='main_lookup', coverage='complete', use_evidence='insufficient'),
                dict(inventory='relevant', reach='applied', source='worker_lookup', coverage='complete', use_evidence='corroborated')]
        for row in rows:
            row['open_initiative'] = 'voluntary' if row['reach'] in ('opened', 'applied') else 'not_opened'
            row['lookup_source'] = row['source'] if row['source'] in ('main_lookup', 'worker_lookup') else 'none'
            row['lookup_initiative'] = 'voluntary' if row['lookup_source'] != 'none' else 'not_looked_up'
        directed = dict(rows[4], open_initiative='directed')
        rows.append(directed)
        title = dict(rows[4], reach='title', open_initiative='not_opened')
        rows.extend([title, dict(title, lookup_initiative='directed')])
        cross = dict(rows[4], source='worker_lookup', lookup_source='main_lookup', open_initiative='directed')
        auto = dict(rows[3], lookup_source='main_lookup', lookup_initiative='voluntary')
        rows.extend([cross, auto])
        cross_report = json.loads(run([cross]).stdout)
        self.assertEqual(1, cross_report['lookup_by_outcome_source_initiative']['opened']['main_lookup']['voluntary'])
        self.assertEqual(0, cross_report['lookup_by_outcome_source_initiative']['opened']['worker_lookup']['voluntary'])
        self.assertEqual(1, cross_report['open_by_outcome_source_initiative']['opened']['worker_lookup']['directed'])
        auto_report = json.loads(run([auto]).stdout)
        self.assertEqual(1, auto_report['lookup_by_outcome_source_initiative']['title']['main_lookup']['voluntary'])
        report = json.loads(run(rows).stdout)
        self.assertEqual(9, report['known_relevant_outcomes'])
        self.assertEqual(3, report['lookup_by_outcome_source_initiative']['opened']['main_lookup']['voluntary'])
        self.assertEqual(2, report['lookup_by_outcome_source_initiative']['title']['main_lookup']['voluntary'])
        self.assertEqual(1, report['open_by_outcome_source_initiative']['opened']['worker_lookup']['directed'])
        self.assertEqual(1, report['lookup_by_outcome_source_initiative']['title']['main_lookup']['directed'])
        self.assertEqual(1, report['open_by_outcome_source_initiative']['opened']['main_lookup']['voluntary'])
        self.assertEqual(1, report['open_by_outcome_source_initiative']['opened']['main_lookup']['directed'])
        self.assertEqual(2, report['open_initiative']['directed'])
        self.assertEqual(2, report['open_initiative']['voluntary'])
        self.assertEqual(1, report['inventory']['none'])
        self.assertEqual(2, report['reach']['unknown'])
        self.assertEqual(1, report['reach']['applied'])
        rows[5]['use_evidence'] = 'insufficient'
        self.assertEqual(2, run(rows).returncode)
        rows[5]['use_evidence'] = 'corroborated'
        rows[2]['coverage'] = 'incomplete'
        self.assertEqual(2, run(rows).returncode)
        path.write_text('{"samples":[{"secret":"' + SECRET + '"}]}')
        bad = self.run_measure('score', str(path))
        self.assertEqual(2, bad.returncode)
        self.assertNotIn(SECRET, bad.stdout + bad.stderr)
        bad_args = self.run_measure('score', str(path), '--' + SECRET)
        self.assertEqual(2, bad_args.returncode)
        self.assertNotIn(SECRET, bad_args.stdout + bad_args.stderr)


if __name__ == '__main__':
    unittest.main()
