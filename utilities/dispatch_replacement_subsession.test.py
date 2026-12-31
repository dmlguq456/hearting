#!/usr/bin/env python3
"""SD-157 replacement keeps declared sub-session cardinality and its scope."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import hashlib
import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import dispatch_replacement as R
import dispatch_replacement_subsession as RS


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(filename))
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    return module


SUBDIVISION = load('_replacement_subdivision_fixture', 'stage_session_subdivision.test.py')


def replace_row(jobs, route, original, *, status='done', note='completed-subsession'):
    lines = jobs.read_text().splitlines()
    fields, source = R._rows(lines)[original]
    fields[1] = 'done'; source['note'] = 'dead-exact-pid'; source['failure_class'] = 'contract'
    logical = {'root_route_id': route['route_id'], 'node': source['route_node']}
    family = R._digest(logical)
    target = 'att-'+hashlib.sha256(('replacement:'+family).encode()).hexdigest()[:48]
    record = {'schema': R.SCHEMA, 'family_id': family, 'logical_node': logical,
              'original_attempt_id': original, 'replacement_attempt_id': target, 'ordinal': 1}
    R._once(R._record_path(jobs, family), record)
    R._reserve_source(jobs, original, family)
    source.update(replacement_family_id=family, replacement_claim_digest=R._digest(record),
                  replacement_attempt_id=target, replacement_ordinal='1')
    fields[5] = ','.join(key+'='+value for key,value in source.items())
    for i,line in enumerate(lines):
        if R.DC.parse_registry_metadata(line.split('\t')[-1]).get('attempt_id') == original:
            lines[i] = '\t'.join(fields)
    candidate = dict(source, attempt_id=target, replacement_original_attempt_id=original,
                     automatic_retry_of=original, note=note, failure_class='pass',
                     launch_claimed='1', launch_started='1')
    candidate.pop('replacement_attempt_id')
    fresh = list(fields); fresh[1] = status
    fresh[5] = ','.join(key+'='+value for key,value in candidate.items())
    jobs.write_text('\n'.join([*lines, '\t'.join(fresh)])+'\n')
    return target, record


class ReplacementSubsessionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        fixture = SUBDIVISION.SubdivisionContractTest()
        _, self.route, node, path = fixture._fixture(self.root, session_count=3)
        self.manifest = SUBDIVISION.SSC.load_manifest(path, route=self.route, node=node)
        self.jobs = self.root / "jobs.log"
        fixture._write_jobs(self.jobs, self.route, self.manifest)

    def test_projection_follows_replaced_parent_and_route_hash(self):
        # The slot's own work binds the replacement. Who answers for the parent, the route file it runs
        # from and the harness it was launched under follow the lineage claim admission binds, so a
        # replacement differing only there projects.
        original = self.manifest['sessions'][0]['attempt_id']
        target, _record = replace_row(self.jobs, self.route, original)
        sealed = self.jobs.read_text().splitlines()
        meta = R.DC.parse_registry_metadata(sealed[-1].split('\t')[-1])

        def project(key, value):
            lines = list(sealed)
            lines[-1] = (lines[-1].replace(f"{key}={meta[key]}", f"{key}={value}") if key in meta
                         else lines[-1] + f",{key}={value}")
            self.jobs.write_text('\n'.join(lines)+'\n')
            rows = [{'fields': fields, 'metadata': metadata, 'status': fields[1]}
                    for fields, metadata in R._rows(lines).values()]
            return RS.project(self.jobs, self.manifest, rows)

        for key, value in {'harness': 'opencode', 'parent': 'replacement-owner-label',
                           'route_file': '/elsewhere/route.json'}.items():
            with self.subTest(key=key):
                _rows, mapping = project(key, value)
                self.assertEqual(mapping[original], target)
        # The slot's own work, inputs and purpose still bind it.
        for key in ('phase_brief_sha256', 'fixed_files_sha256', 'subsession_index', 'route_node'):
            with self.subTest(binding=key), self.assertRaises(R.DC.DispatchContractError) as refused:
                project(key, 'other')
            self.assertEqual(refused.exception.reason, 'replacement-subsession-scope-mismatch')

    def test_later_failed_slice_still_requires_its_own_launch_input(self):
        replace_row(self.jobs, self.route, self.manifest['sessions'][0]['attempt_id'])
        second = self.manifest['sessions'][1]['attempt_id']
        lines = self.jobs.read_text().splitlines()
        for i,line in enumerate(lines):
            fields=line.split('\t'); meta=R.DC.parse_registry_metadata(fields[-1])
            if meta.get('attempt_id') == second:
                meta.update(note='dead-exact-pid', failure_class='contract',
                            transport='headless', execution_surface='registered-headless',
                            registered_worker='1', fallback_hop='same-harness-headless')
                fields[5]=','.join(key+'='+value for key,value in meta.items())
                lines[i]='\t'.join(fields)
        self.jobs.write_text('\n'.join(lines)+'\n')
        with mock.patch.object(R, '_route', return_value=(self.root/'route.json', self.route)), \
             mock.patch.object(R, 'death_proof', return_value={'state':'quiescent','death_kind':'silent'}):
            with self.assertRaises(R.DC.DispatchContractError) as caught:
                R.claim(self.jobs, second)
        self.assertEqual(caught.exception.reason, 'replacement-input-unproven')

    def test_aggregation_uses_effective_pass_and_preserves_source_failure(self):
        fixture = SUBDIVISION.SubdivisionContractTest()
        for mode in ('serial', 'parallel'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as td:
                worktree, route, node, manifest_path = fixture._fixture(td, mode=mode)
                manifest = SUBDIVISION.SSC.load_manifest(manifest_path, route=route, node=node)
                jobs = Path(td)/'jobs.log'; fixture._write_jobs(jobs, route, manifest, mode=mode)
                original = manifest['sessions'][0]['attempt_id']
                target, _record = replace_row(jobs, route, original, note='completed-marker')
                evidence = Path(td)/'evidence.md'; evidence.write_text('complete\n')
                with mock.patch.dict(os.environ, {'AGENT_DISPATCH_JOBS': str(jobs)}):
                    fixture._admit(route, node, manifest)
                    marker, result = SUBDIVISION.CR.complete_subsession_stage(
                        route, node, 'execute', evidence, manifest_path, jobs)
                    self.assertEqual(result['sessions'], 2)
                    self.assertEqual(marker['session_chain_id'], manifest['chain_id'])
                    self.assertEqual(R._rows(jobs.read_text().splitlines())[original][1]['note'], 'dead-exact-pid')
                    # Repeating aggregation preserves the single stage gate.
                    repeated, status = SUBDIVISION.CR.complete_subsession_stage(
                        route, node, 'execute', evidence, manifest_path, jobs)
                    self.assertEqual(marker, repeated)
                    self.assertTrue(status['resumed'])


if __name__ == '__main__':
    unittest.main()
