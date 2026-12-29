#!/usr/bin/env python3
"""No-model regressions for SD-157's sealed one-leg replay and round identity."""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dispatch_replacement as R
import dispatch_replacement_batch as RB
import review_round_cap as ROUND
from split_module_fixture import patch_split


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(filename))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


FIXTURE = load('_replacement_batch_fixture', 'dispatch-batch.test.py')
BATCH = FIXTURE.BATCH


class ReplacementBatchTest(unittest.TestCase):
    legs = FIXTURE.DispatchBatchTest.legs
    argv = FIXTURE.DispatchBatchTest.argv
    common_patches = FIXTURE.DispatchBatchTest.common_patches
    write_existing = FIXTURE.DispatchBatchTest.write_existing
    partial_continuation = FIXTURE.DispatchBatchTest.partial_continuation

    def setUp(self):
        FIXTURE.DispatchBatchTest.setUp(self)
        self.route['parallel_groups'] = [{'id': 'plan', 'width': 2, 'join_policy': 'all',
                                         'members': ['plan', 'plan-replica']}]
        self.route_path.write_text(json.dumps(self.route))
        self.peer, self.gap = self.legs()
        self.manifest, _continuation, self.partial = self.partial_continuation(self.legs())
        self.write_existing(self.peer, status='done', note='completed-marker')
        self.write_existing(self.gap, status='done', note='dead-exact-pid', live_identity=False)
        self.fields, self.source = R._rows(self.jobs.read_text().splitlines())[self.gap['attempt_id']]
        self.options = SimpleNamespace(route=self.route_path, parallel_group='plan',
            slug_prefix='fixture', parent='owner', prompt_text=BATCH.DEFAULT_PROMPT,
            qa=None, log_dir=None, allow_degraded_independence=False,
            subdivision_manifest=None, continuation=None)
        RB.seal_launch_input(self.jobs, self.options, self.route, self.manifest,
                             self.source['batch_manifest_sha256'])
        logical = {'root_route_id': self.route['route_id'], 'node': self.gap['node']}
        family = R._digest(logical)
        self.record = {'schema': R.SCHEMA, 'family_id': family, 'logical_node': logical,
            'original_attempt_id': self.gap['attempt_id'],
            'replacement_attempt_id': 'att-'+hashlib.sha256(('replacement:'+family).encode()).hexdigest()[:48],
            'ordinal': 1, 'route_file': str(self.route_path),
            'route_id': self.route['route_id'], 'route_hash': self.route['route_hash']}
        R._once(R._record_path(self.jobs, family), self.record)
        self.replay = {'task': BATCH.DEFAULT_PROMPT+'\nOriginal round protocol\n'}
        proof = mock.patch.object(R, 'validate_claim_source',
                                 return_value=(self.fields, self.source, self.replay))
        self.validate = proof.start()
        self.addCleanup(proof.stop)
        evidence = patch_split(BATCH.ROUTE_MODULE, '_continuation_reused_evidence',
                                    return_value=(self.partial['realized_peer_set'][0], None))
        evidence.start(); self.addCleanup(evidence.stop)

    def test_launch_input_keeps_its_first_label_and_refuses_a_changed_input(self):
        path = RB._input_path(self.jobs, self.source['batch_manifest_sha256'])
        sealed = path.read_bytes()
        self.options.slug_prefix = 'a-later-label'
        RB.seal_launch_input(self.jobs, self.options, self.route, self.manifest,
                             self.source['batch_manifest_sha256'])
        self.assertEqual(path.read_bytes(), sealed)
        self.options.prompt_text = 'another task'
        with self.assertRaisesRegex(R.DC.DispatchContractError, 'replacement-batch-input-conflict'):
            RB.seal_launch_input(self.jobs, self.options, self.route, self.manifest,
                                 self.source['batch_manifest_sha256'])

    def test_a_group_member_death_gets_no_runtime_replacement_while_a_single_node_keeps_it(self):
        self.assertIsNone(R.death_kind(self.fields, self.source, jobs=self.jobs))
        single = {key: value for key, value in self.source.items() if not key.startswith('batch_')}
        self.assertEqual(R.death_kind(self.fields, single, jobs=self.jobs), 'silent')

    def test_the_supervisor_join_starts_nothing_for_a_late_death_beside_a_passed_peer(self):
        # Every supervisor's join checkpoint (`advance_batch`) leaves the member to the
        # owner's next group start: no claim, no launch, no row.
        R._record_path(self.jobs, self.record['family_id']).unlink()
        before = self.jobs.read_bytes()
        run = mock.Mock()
        self.assertEqual(R.advance(self.jobs, self.gap['attempt_id'], run=run, authority_check=lambda *_: True),
                         {'state': 'not-applicable'})
        _effective, _lineage, attention = R.advance_batch(
            self.jobs, {self.gap['attempt_id']}, run=run, authority_check=lambda *_: True)
        self.assertEqual(attention, [])
        run.assert_not_called()
        self.assertEqual(self.jobs.read_bytes(), before)
        self.assertFalse(R._record_path(self.jobs, self.record['family_id']).exists())

    def test_node_replays_original_round_task_without_recounting(self):
        node = BATCH.DISPATCH_NODE
        R._reserve_source(self.jobs, self.gap['attempt_id'], self.record['family_id'])
        args = SimpleNamespace(adapter_args=['--', '--automatic-retry-of', self.gap['attempt_id']],
                               attempt_id=self.record['replacement_attempt_id'],
                               adapter=self.source['harness'], parent='owner')
        self.assertEqual(node.replacement_task(args, self.route, self.route['nodes'][1], self.jobs), self.replay['task'])
        args.attempt_id = 'att-unclaimed'
        with self.assertRaises(R.DC.DispatchContractError):
            node.replacement_task(args, self.route, self.route['nodes'][1], self.jobs)

    def test_round_census_keeps_one_canonical_family_at_original_position(self):
        family = self.record['family_id']; digest = R._digest(self.record)
        R._reserve_source(self.jobs, self.gap['attempt_id'], family)
        original = dict(self.source, replacement_family_id=family,
                        replacement_claim_digest=digest, replacement_ordinal='1',
                        replacement_attempt_id=self.record['replacement_attempt_id'])
        replacement = dict(original, attempt_id=self.record['replacement_attempt_id'],
                           replacement_original_attempt_id=self.gap['attempt_id'],
                           automatic_retry_of=self.gap['attempt_id'], note='completed-marker')
        replacement.pop('replacement_attempt_id')
        later = (list(self.fields), dict(self.source, attempt_id='att-later'))
        rows = [(list(self.fields), original), later, (list(self.fields), replacement)]
        effective = ROUND.logical_round_records(rows, jobs=self.jobs)
        self.assertEqual([m['attempt_id'] for _, m in effective], [replacement['attempt_id'], 'att-later'])
        self.assertEqual(ROUND.logical_round_records(rows), rows)
        path = R._record_path(self.jobs, family)
        changed = dict(self.record, ordinal=2)
        path.write_text(json.dumps(changed))
        self.assertEqual(ROUND.logical_round_records(rows, jobs=self.jobs), rows)


if __name__ == '__main__':
    unittest.main()
