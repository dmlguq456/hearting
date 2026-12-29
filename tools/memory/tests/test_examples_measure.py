#!/usr/bin/env python3
"""Exercise example measurement against synthetic CLI and worker evidence."""
import json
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

SCRIPT = ROOT / 'tools/memory/measure/examples_measure.py'
SECRET = 'SYNTHETIC_PRIVATE_BODY_3890'


class ExampleMeasureTest(ReadingCase):
    def run_measure(self, *args):
        return self.iso.run([sys.executable, SCRIPT, *args], cwd=self.proj)

    def test_real_commands_and_worker_assembly(self):
        rid = self.seed(SECRET + ' archival instructions for a synthetic task.', '--headline',
                        'Gadget receipt archive', '--topic', 'field:code', rtype='personal-example')
        args = SimpleNamespace(worker_type='owner', unit=None, completion_gate=None,
                               worktree=str(self.proj), attempt_id='sample-test', artifact_root=None,
                               route_file=None, owner_route_binding=None)
        with mock.patch.object(worker, '_work_style_labels', return_value=('field:code',)):
            prompt = worker.unit_bootstrap_prompt(args, 'gadget receipt archive', self.iso.env(), root=ROOT)
        self.assertIn(rid, prompt)
        prompt_path = self.iso.root / 'prompt'
        prompt_path.write_text(prompt, encoding='utf-8')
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
        result = self.run_measure('inspect', '--worker-prompt', str(prompt_path), '--codex-transcript', str(transcript))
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
        self.assertEqual(1, report['open_unknown'])
        self.assertEqual(1, report['lookup_unpaired'])
        self.assertEqual(1, report['unreadable_rows'])
        self.assertNotIn('fake_record_123abc', out.stdout + out.stderr)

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
        report = json.loads(run(rows).stdout)
        self.assertEqual(4, report['known_relevant_outcomes'])
        self.assertEqual(1, report['inventory']['none'])
        self.assertEqual(2, report['reach']['unknown'])
        self.assertEqual(1, report['reach']['applied'])
        rows[-1]['use_evidence'] = 'insufficient'
        self.assertEqual(2, run(rows).returncode)
        rows[-1]['use_evidence'] = 'corroborated'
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
