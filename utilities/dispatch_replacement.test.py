#!/usr/bin/env python3
"""Proof, race and crash falsifiers for automatic replacement (no model calls)."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import concurrent.futures
import contextlib
import copy
import hashlib
import importlib.util
import io
import json
import shutil
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock
import dispatch_replacement as R
import dispatch_contract as D
import route_identity
from split_module_fixture import patch_split
import opencode_enabled_fixture
os.environ.setdefault("HEARTING_CAPACITY_PROBE_CLI", os.devnull)  # never ask a real Claude login


# Relevant technical lines from the saved exit-64 receipt; no spawn proof or model ID.
HEADLESS_MODEL_REFUSAL = (
    'trace.1=cascade=explicit>hard-eligibility>quality-band>capacity>recent-attempt-balance\n'
    'trace.2=explicit=none;authorized=0\n'
    'trace.3=eligibility=claude:ok,codex:ok,opencode:ok\n'
    'trace.4=configured=codex,claude,opencode;selected=codex;source=configured-balanced;deviation_reason=none\n'
    'route_defaults=--capability,--capability-mode,--intensity,--model-profile,--dispatch-depth,--worker-type,--owner,--assigned-contract\n'
    'check=failed\n'
    'reason=headless-main-session-only-model\n'
    'detail=model selected by profile:deep is interactive dispatch-depth-0 main-session only\n'
)
# The final blocks of the two exit-73 refusals a launcher returns before the payload starts.
ADMISSION_BUSY_REFUSAL = (
    'check=failed\n'
    'reason=admission-busy\n'
    'detail=admission lock held past 120s; nothing started; run start again later\n'
    'child_spawned=0\n'
)
HANDOVER_UNREADABLE_REFUSAL = (
    'check=failed\n'
    'reason=handover-unreadable\n'
    'detail=handover-unreadable:registered parent parent: lineage-observation-changed\n'
    'attempt_id={attempt_id}\n'
    'child_spawned=0\n'
)


_STATE_TMP = None
_STATE_OLD = None
_spec = importlib.util.spec_from_file_location(
    "replacement_fixture_processes", Path(__file__).resolve().parents[1] / "tools/fixture_processes.py")
fixture_processes = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fixture_processes)


def setUpModule():
    # The hard usage reader now consults Fleet's shared gauge cache; keep this
    # module off the developer's live ~/.local/state store.
    global _STATE_TMP, _STATE_OLD
    _STATE_TMP = tempfile.TemporaryDirectory()
    _STATE_OLD = os.environ.get("FLEET_USAGE_STATE_DIR")
    os.environ["FLEET_USAGE_STATE_DIR"] = _STATE_TMP.name


def tearDownModule():
    if _STATE_OLD is None:
        os.environ.pop("FLEET_USAGE_STATE_DIR", None)
    else:
        os.environ["FLEET_USAGE_STATE_DIR"] = _STATE_OLD
    # A replacement start can leave human_wait_state.py's detached cache refresh
    # running with this module's state root; stop it before the root goes.
    fixture_processes.reap(_STATE_TMP.name)
    _STATE_TMP.cleanup()


def rewrite(jobs, text):
    """Put ``text`` in as a new file, as the registry does it: a second text of the same length written
    over the first within one clock tick looks unchanged to the registry reader."""
    following = jobs.with_name('jobs.next')
    following.write_text(text)
    os.replace(following, jobs)


class ReplacementTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        # Cleanups run LIFO: detached helpers started under this root stop first.
        self.addCleanup(fixture_processes.reap, self.tmp.name)
        self.root=Path(self.tmp.name);self.jobs=self.root/'jobs.log';self.jobs.touch()
        seat_state=mock.patch('session_tidy.state_root',return_value=self.root/'seat-state')
        seat_state.start();self.addCleanup(seat_state.stop)
        self.route={'route_id':'rt-test','route_hash':'sha256:test','artifact_root':str(self.root),
                    'cwd':str(self.root),'capability':'autopilot-code','nodes':[]}
        self.path=self.root/'route.json';self.path.write_text(json.dumps(self.route))
        self.route_mock=mock.patch.object(R,'_route',return_value=(self.path,self.route));self.route_mock.start();self.addCleanup(self.route_mock.stop)
        self.logical=mock.patch.object(R,'_logical_key',side_effect=lambda r,m:{'root_route_id':'rt-root','node':'__owner__' if m.get('worker_type')=='owner' else m['route_node']});self.logical.start();self.addCleanup(self.logical.stop)
        self.reuse=mock.patch.object(R,'_reuse_snapshot',return_value={'completed':[],'cycle_id':'cyc-test','producer_id':'prod-test','gate_releases':[]});self.reuse.start();self.addCleanup(self.reuse.stop)
        self.quiet=patch_split(D,'attempt_process_quiescence',return_value=SimpleNamespace(state='quiescent',reason='process-absent'));self.quiet.start();self.addCleanup(self.quiet.stop)
        self.meta={'attempt_schema_version':'2','dispatch_depth':'1','transport':'headless',
             'execution_surface':'registered-headless','registered_worker':'1','fallback_hop':'same-harness-headless',
             'attempt_id':'att-source','route_id':'rt-test','route_hash':'sha256:test','route_node':'frame',
             'worker_type':'frame','parent_sid':'parent','harness':'codex','note':'dead-exact-pid',
             'failure_class':'contract','launch_outcome':'never-launched'}
        self.args=args=SimpleNamespace(attempt_id='att-source',jobs_path=self.jobs,worktree=str(self.root),route_id='rt-test',route_node='frame',launch_lifecycle='detached',replacement_input_argv=['--start','--attempt-id','att-source','--prompt-text','the raw task'])
        fragment=R.seal_launch_input(args,'codex','the raw task')
        self.meta.update(D.parse_registry_metadata(fragment));self.write(self.meta)

    def write(self,meta,status='done',append=False,stamp='now',worktree=None):
        line=stamp+'\t'+status+'\t'+str(self.root)+'\t'+str(worktree or self.root)+'\ttask\t'+','.join(k+'='+v for k,v in meta.items())+'\n'
        if append:
            with self.jobs.open('a') as f:f.write(line)
        else:rewrite(self.jobs,line)

    def claim(self):return R.claim(self.jobs,'att-source')

    def test_advance_batch_skips_replacement_rescan_for_live_exact_attempt(self):
        import dispatch_registry_cache as cache

        live = {**self.meta, **D.process_launch_identity(os.getpid()),
                "note": "", "launch_outcome": "spawned"}
        self.write(live, status="running")
        with self.jobs.open("a", encoding="utf-8") as handle:
            for index in range(4000):
                handle.write(
                    f"now\tdone\t{self.root}\t{self.root}\thistory-{index}\t"
                    f"attempt_schema_version=2,dispatch_depth=2,transport=headless,"
                    "execution_surface=registered-headless,registered_worker=1,"
                    f"attempt_id=att-history-{index:05d},parent_attempt_id=att-foreign,"
                    "worker_type=stage,note=old\n")
        cache.clear_cache()
        cache.reset_metrics()
        with mock.patch.object(R, "advance",
                               side_effect=AssertionError("live attempt reached launcher")), \
             mock.patch.object(R, "effective_attempts",
                               side_effect=AssertionError("live attempt rescanned history")):
            effective, lineage, attention = R.advance_batch(self.jobs, {"att-source"})
        self.assertEqual(effective, {"att-source"})
        self.assertEqual(lineage, [])
        self.assertEqual(attention, [])
        metrics = cache.metrics_snapshot()
        self.assertEqual(metrics["full_metadata_parses"], 1)
        cache.clear_cache()

    def bind_fixture_route(self):
        """Publish the fixture's final draft with the production hash/identity before its first claim."""
        import route_lineage
        self.assertFalse((R._directory(self.jobs)/'claims').exists())
        self.route['route_hash']=route_identity.route_hash(self.route)
        self.route['route_id']=route_identity.route_id_from_hash(self.route['route_hash'])
        self.path.write_text(json.dumps(self.route))
        self.assertEqual(route_lineage.verified_route_lineage(self.route),[self.route])
        self.meta.update(route_id=self.route['route_id'],route_hash=self.route['route_hash'],route_file=str(self.path))
        self.args.route_id=self.route['route_id'];self.args.route_hash=self.route['route_hash'];self.args.route_file=str(self.path)

    def bind_source_parent(self, *, carrier=False, harness='codex', worker='codex'):
        self.args.dispatch_depth=1
        self.args.execution_surface='registered-headless';self.args.registered_worker=True
        R.route_authority.bind_runtime_parent(self.args,environ=self.parent_env('parent', harness))
        if carrier:
            from harness_capabilities import parent_completion
            self.args.parent_completion_delivery=parent_completion(harness)['carrier']
        self.meta.update(parent_harness=harness, harness=worker)
        # Replace the original temporary fixture before it has any claim or launch.
        (R._directory(self.jobs)/'inputs/att-source.json').unlink()
        self.meta.update(D.parse_registry_metadata(R.seal_launch_input(self.args,worker,'the raw task')))
        self.write(self.meta)

    def parent_env(self, parent, harness):
        from harness_capabilities import CARRIER_ENV, parent_completion
        variable={'claude':'CLAUDE_SESSION_ID','codex':'CODEX_THREAD_ID','opencode':'OPENCODE_SESSION_ID'}[harness]
        # Without the runner's bytecode folder a child writes into the checkout's __pycache__.
        return {'PYTHONPYCACHEPREFIX':sys.pycache_prefix or '',variable:parent,'AGENT_DISPATCH_CALLER_HARNESS':harness,
                CARRIER_ENV:f"{parent_completion(harness)['carrier']}:{parent}"}

    def handover(self, successor='successor', harness='claude', **binding_changes):
        import dispatch_seat_handover as H
        import session_tidy as S
        seat=S.Seat('pane','replacement-test-seat','wY:p5')
        binding={**H.binding_of(self.jobs,self.meta),**binding_changes}
        snapshot={'schema':H.SCHEMA,'seat':{'kind':'pane','key':seat.key,'pane':seat.pane},
                  'from':{'sid':self.meta['parent_sid']},'bindings':[binding]}
        S.atomic_write_json(H._snapshot_path(seat.key),snapshot)
        path=S._ledger_path(seat);path.parent.mkdir(parents=True,exist_ok=True)
        path.write_text(json.dumps({'event':'handover','from':self.meta['parent_sid'],
                                   'sid':successor,'harness':harness,'ts':1,'bindings':[binding]})+'\n')

    def replacement_candidate(self, record, parent='successor', harness='claude'):
        source=R._rows(self.jobs.read_text().splitlines())['att-source'][1]
        replay=R.launch_input(self.jobs,'att-source',source)
        args=SimpleNamespace(**vars(self.args));args.attempt_id=record['replacement_attempt_id']
        args.replacement_input_argv=R._replacement_argv(record,source,replay)
        if hasattr(args,'parent_session_id'):
            with mock.patch.dict(os.environ,self.parent_env(parent,harness),clear=True):
                R.route_authority.bind_runtime_parent(args)
                if hasattr(args,'parent_completion_delivery'):
                    from dispatch_parent_completion import resolve_parent_completion_delivery
                    args.action='start';args.parent_completion_delivery=resolve_parent_completion_delivery(args)
        candidate={**self.meta,'attempt_id':record['replacement_attempt_id'],
                   'automatic_retry_of':'att-source','parent_sid':parent,'parent_harness':harness}
        candidate.update(D.parse_registry_metadata(R.seal_launch_input(args,'codex','the raw task')))
        return candidate

    def test_handover_replacement_lineage_waits_while_the_seat_lineage_cannot_be_read(self):
        # A launched replacement registered by the /clear successor: whether that successor still
        # answers for the source is unknown, so the lineage projection waits for the same command
        # instead of "replacement-lineage-unproven".
        import dispatch_seat_handover as H
        self.meta.update(worker_type='owner',owner_route_id='rt-test',owner_route_hash='sha256:test')
        self.bind_source_parent()
        self.handover()
        record=self.claim();candidate=self.replacement_candidate(record)
        row='now\topen\t'+str(self.root)+'\t'+str(self.root)+'\treplacement\t'+','.join(k+'='+v for k,v in candidate.items())
        self.assertTrue(D.claim_attempt_row(self.jobs,candidate['attempt_id'],row,launch=False))
        self.assertTrue(D.claim_attempt_row(self.jobs,candidate['attempt_id'],row,launch=True))
        lines=self.jobs.read_text().splitlines()
        for index,line in enumerate(lines):
            fields=line.split('\t')
            if D.row_has_attempt(fields[5], candidate['attempt_id']):
                fields[5]=D._updated_attempt_metadata(fields[5], {'launch_started':'1'})
                lines[index]='\t'.join(fields)
        D._atomic_registry_replace(self.jobs, lines)
        expected=R.effective_attempts(self.jobs,{'att-source'})
        self.assertEqual(expected[0],{candidate['attempt_id']})
        with mock.patch.object(H,'_readable_lineage_signature',side_effect=OSError('lineage-directory-changed')):
            with self.assertRaises(D.DispatchContractError) as waiting:
                R.effective_attempts(self.jobs,{'att-source'})
        self.assertEqual((waiting.exception.reason,waiting.exception.next_action),
                         ('handover-unreadable','same-command'))
        self.assertEqual(R.effective_attempts(self.jobs,{'att-source'}),expected)

    def test_handover_owner_replacement_registers_and_lineage_reuses_the_same_claim(self):
        import review_round_cap as ROUND
        self.meta.update(worker_type='owner',owner_route_id='rt-test',owner_route_hash='sha256:test')
        self.bind_source_parent()
        self.handover()
        record=self.claim();candidate=self.replacement_candidate(record)
        before=R._rows(self.jobs.read_text().splitlines())['att-source'][1]
        lines=self.jobs.read_text().splitlines()
        self.assertEqual(R.admission(self.jobs,lines,candidate),record)
        row='now\topen\t'+str(self.root)+'\t'+str(self.root)+'\treplacement\t'+','.join(k+'='+v for k,v in candidate.items())
        self.assertTrue(D.claim_attempt_row(self.jobs,candidate['attempt_id'],row,launch=False))
        self.assertFalse(D.claim_attempt_row(self.jobs,candidate['attempt_id'],row,launch=False))
        registered=R._rows(self.jobs.read_text().splitlines())
        self.assertEqual(registered['att-source'][1],before)
        self.assertEqual(R.admission(self.jobs,self.jobs.read_text().splitlines(),registered[candidate['attempt_id']][1]),record)
        effective,mapping=R.effective_attempts(self.jobs,{'att-source'})
        self.assertEqual(effective, {'att-source'})
        self.assertEqual(mapping, [])  # Registration alone is not execution.
        self.assertTrue(D.claim_attempt_row(self.jobs,candidate['attempt_id'],row,launch=True))
        lines=self.jobs.read_text().splitlines()
        for index,line in enumerate(lines):
            fields=line.split('\t')
            if D.row_has_attempt(fields[5], candidate['attempt_id']):
                fields[5]=D._updated_attempt_metadata(fields[5], {'launch_started':'1'})
                lines[index]='\t'.join(fields)
        D._atomic_registry_replace(self.jobs, lines)
        registered=R._rows(self.jobs.read_text().splitlines())
        effective,mapping=R.effective_attempts(self.jobs,{'att-source'})
        self.assertEqual(effective,{candidate['attempt_id']})
        self.assertEqual(mapping[0]['replacement_attempt_id'],record['replacement_attempt_id'])
        projected=ROUND.logical_round_records(list(registered.values()),jobs=self.jobs)
        self.assertEqual([meta['attempt_id'] for _,meta in projected],[candidate['attempt_id']])
        self.assertEqual(projected[0][1]['logical_round_attempt_ids'],
                         frozenset(('att-source', candidate['attempt_id'])))
        self.assertNotIn('logical_round_attempt_ids', registered[candidate['attempt_id']][1])
        self.assertEqual(self.claim(),record)
        self.assertEqual(len(list((R._directory(self.jobs)/'claims').glob('*.json'))),1)
        # B's registered edge survives B -> C; B no longer admits a fresh launch.
        import dispatch_seat_handover as H
        import session_tidy as S
        ledger=S._ledger_path(S.Seat('pane','replacement-test-seat','wY:p5'))
        with ledger.open('a') as handle:
            handle.write(json.dumps({'event':'handover','from':'successor','sid':'next-successor',
                                     'harness':'opencode','ts':2,
                                     'bindings':[H.binding_of(self.jobs,registered[candidate['attempt_id']][1])]})+'\n')
        self.assertEqual(R.effective_attempts(self.jobs,{'att-source'}),(effective,mapping))
        projected=ROUND.logical_round_records(list(registered.values()),jobs=self.jobs)
        self.assertEqual([meta['attempt_id'] for _,meta in projected],[candidate['attempt_id']])
        self.assertFalse(R.route_authority.replacement_parent_matches(registered['att-source'][1],candidate,self.jobs))
        self.assertEqual(self.claim(),record)

    def test_confirmed_clear_refreshes_a_permitted_retry_registered_after_snapshot(self):
        import dispatch_seat_handover as H
        import session_tidy as S

        self.bind_fixture_route()
        self.bind_source_parent()
        seat = S.Seat("pane", "replacement-race-seat", "wY:p5")
        now = S.now_epoch()
        with mock.patch.object(S, "resolve_seat", return_value=seat):
            with S.seat_lock(seat.key):
                S.record_event(seat, "codex", "parent", "start", cwd=str(self.root), now=now - 10)
                self.assertEqual(H.write_snapshot_locked(
                    seat, "codex", "parent", now=now - 5, jobs=self.jobs), 1)

            # This follows the real replacement claim/admission/registry path and
            # occurs strictly between the snapshot and the confirmed start hook.
            record = self.claim()
            candidate = self.replacement_candidate(record, parent="parent", harness="codex")
            with mock.patch.dict(os.environ, self.parent_env("parent", "codex"), clear=True):
                self.assertEqual(R.admission(self.jobs, self.jobs.read_text().splitlines(), candidate), record)
            row = "now\topen\t" + str(self.root) + "\t" + str(self.root) + "\treplacement\t" + \
                ",".join(k + "=" + v for k, v in candidate.items())
            self.assertTrue(D.claim_attempt_row(self.jobs, candidate["attempt_id"], row, launch=False))

            S.run_hook("codex", "start", "successor", source="clear", cwd=str(self.root), env={})

        snapshot = H.read_snapshot(seat.key)
        ledger = H.handover_rows(seat)
        self.assertEqual(len(ledger), 1)
        expected = {("att-source", "parent"), (candidate["attempt_id"], "parent")}
        self.assertEqual({(b["attempt"], b["parent"]) for b in snapshot["bindings"]}, expected)
        self.assertEqual({(b["attempt"], b["parent"]) for b in ledger[0]["bindings"]}, expected)
        self.assertEqual(R._rows(self.jobs.read_text().splitlines())[candidate["attempt_id"]][1]["parent_sid"],
                         "parent")

    def test_handover_replacement_admission_is_shared_by_all_parent_harnesses(self):
        self.bind_source_parent(carrier=True)
        record=self.claim()
        for harness in ('claude','codex','opencode'):
            with self.subTest(harness=harness):
                (R._directory(self.jobs)/'inputs'/(record['replacement_attempt_id']+'.json')).unlink(missing_ok=True)
                self.handover(harness=harness)
                candidate=self.replacement_candidate(record,harness=harness)
                from harness_capabilities import parent_completion
                sealed=R.launch_input(self.jobs,candidate['attempt_id'],candidate)
                self.assertEqual(sealed['resolved']['parent_completion_delivery'],parent_completion(harness)['carrier'])
                with mock.patch.dict(os.environ,self.parent_env('successor',harness),clear=True):
                    self.assertEqual(R.admission(self.jobs,self.jobs.read_text().splitlines(),candidate),record)

    def test_handover_launch_input_changes_only_the_confirmed_parent_values(self):
        self.bind_source_parent();self.handover()
        record=self.claim();candidate=self.replacement_candidate(record)
        path=R._directory(self.jobs)/'inputs'/(candidate['attempt_id']+'.json')
        original=json.loads(path.read_text())
        mutations=[('resolved',{key:'foreign'}) for key in
                   ('parent_session_id','parent_harness','parent_attempt_id','parent_transport','parent_sandbox','sandbox')]
        mutations += [('argv',R._canonical_argv(R._replace_options(original['argv'],{'--parent-session-id':'foreign'}))),
                      ('applied_permissions',{'execution_access':{'request_sha256':'foreign'}})]
        for field,value in mutations:
            with self.subTest(field=field,value=value):
                payload=json.loads(json.dumps(original))
                if field=='resolved':payload[field].update(value)
                else:payload[field]=value
                path.write_text(json.dumps(payload))
                changed={**candidate,'replacement_input_digest':R._digest(payload)}
                with self.assertRaises(D.DispatchContractError) as refused:
                    R.admission(self.jobs,self.jobs.read_text().splitlines(),changed)
                self.assertEqual(refused.exception.reason,
                                 'replacement-argv-mismatch' if field=='argv' else 'replacement-input-tuple-mismatch')
        path.write_text(json.dumps(original))
        self.assertEqual(R.admission(self.jobs,self.jobs.read_text().splitlines(),candidate),record)

    def test_handover_admission_keeps_unrelated_parents_and_other_bindings_strict(self):
        self.bind_source_parent()
        self.handover()
        record=self.claim();candidate=self.replacement_candidate(record)
        lines=self.jobs.read_text().splitlines()
        for change in ({'parent_sid':'foreign'},{'parent_attempt_id':'foreign-attempt'},
                       {'route_hash':'sha256:other'},{'route_node':'other'},{'dispatch_depth':'2'},
                       {'subsession_id':'other'},{'phase_brief_sha256':'other'},
                       {'fixed_inputs_sha256':'other'},{'narrow_verify_sha256':'other'}):
            with self.subTest(change=change),self.assertRaises(D.DispatchContractError) as refused:
                R.admission(self.jobs,lines,{**candidate,**change})
            self.assertEqual(refused.exception.reason,'replacement-launch-binding-mismatch')
        self.assertFalse(any(fields[1]=='open' for fields,_ in R._rows(lines).values()))

    def test_handover_admission_waits_when_the_lineage_cannot_be_read(self):
        # RV-1142 M1: an unreadable seat record during the parent check is a wait for the same
        # command (the recipient judgment), not a definitive binding mismatch.
        import dispatch_seat_handover as H
        self.bind_source_parent()
        self.handover()
        record=self.claim();candidate=self.replacement_candidate(record)
        lines=self.jobs.read_text().splitlines()
        self.assertEqual(R.admission(self.jobs,lines,candidate),record)
        with mock.patch.object(H,'_readable_lineage_signature',side_effect=OSError('lineage-directory-changed')):
            with self.assertRaises(D.DispatchContractError) as waiting:
                R.admission(self.jobs,lines,candidate)
        self.assertEqual((waiting.exception.reason,waiting.exception.next_action),
                         ('handover-unreadable','same-command'))

    def test_handover_for_a_different_route_node_or_registry_does_not_authorize(self):
        self.bind_source_parent()
        record=self.claim();candidate=self.replacement_candidate(record)
        for change in ({},{'route':'rt-other'},{'hash':'sha256:other'},{'node':'other'},
                       {'jobs':str(self.root/'foreign-jobs.log')}):
            with self.subTest(change=change):
                if change:self.handover(**change)
                with self.assertRaises(D.DispatchContractError) as refused:
                    R.admission(self.jobs,self.jobs.read_text().splitlines(),candidate)
                self.assertEqual(refused.exception.reason,'replacement-launch-binding-mismatch')

    def test_node_replay_accepts_only_the_recorded_depth1_parent_when_its_label_changes(self):
        spec=importlib.util.spec_from_file_location('replacement_handover_node',Path(__file__).with_name('dispatch-node.py'))
        node_module=importlib.util.module_from_spec(spec);spec.loader.exec_module(node_module)
        self.meta['parent']='old-parent-label';self.write(self.meta)
        self.handover()
        record=self.claim()
        args=SimpleNamespace(adapter_args=['--','--automatic-retry-of','att-source'],
                             attempt_id=record['replacement_attempt_id'],adapter='codex',parent='new-parent-label')
        for session in ('parent','successor'):
            with self.subTest(session=session),mock.patch.object(node_module.ROUTE_AUTHORITY,'default_parent_session_id',return_value=session):
                self.assertEqual(node_module.replacement_task(args,self.route,{'id':'frame'},self.jobs),'the raw task')
        with mock.patch.object(node_module.ROUTE_AUTHORITY,'default_parent_session_id',return_value='foreign'):
            with self.assertRaises(D.DispatchContractError) as refused:
                node_module.replacement_task(args,self.route,{'id':'frame'},self.jobs)
            self.assertEqual(refused.exception.reason,'replacement-launch-binding-mismatch')
        # The same ledger is never authority to change a depth-2 owner's attempt; its label is a
        # name, and the parent attempt binding follows the replacement lineage instead.
        self.meta.update(dispatch_depth='2',parent_attempt_id='att-owner');self.write(self.meta)
        source={**self.meta}
        with mock.patch.object(R,'validate_claim_source',return_value=([],source,{'task':'the raw task'})), \
                mock.patch.object(node_module.ROUTE_AUTHORITY,'default_parent_session_id',return_value='parent'):
            self.assertEqual(node_module.replacement_task(args,self.route,{'id':'frame'},self.jobs),'the raw task')

    def test_depth1_replacement_is_authorized_for_the_launching_session_or_its_same_seat_successor(self):
        import work_start
        meta={**self.meta,'dispatch_depth':'1'}
        with mock.patch.object(work_start,'_current_parent_session_id',return_value='parent'):
            R._authorized(self.jobs,{},meta)
        self.handover(successor='successor', harness='codex')
        with mock.patch.object(work_start,'_current_parent_session_id',return_value='parent'):
            with self.assertRaises(D.DispatchContractError) as refused:
                R._authorized(self.jobs,{},meta)
            self.assertEqual(refused.exception.reason,'replacement-parent-identity-unproven')
        with mock.patch.object(work_start,'_current_parent_session_id',return_value='successor'):
            R._authorized(self.jobs,{},meta)

    def test_concurrent_consumers_share_one_claim_and_original_failure(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            records=list(pool.map(lambda _:self.claim(),range(16)))
        self.assertEqual(len({r['replacement_attempt_id'] for r in records}),1)
        self.assertEqual(len(list((R._directory(self.jobs)/'claims').glob('*.json'))),1)
        meta=R._rows(self.jobs.read_text().splitlines())['att-source'][1]
        self.assertEqual((meta['note'],meta['failure_class']),('dead-exact-pid','contract'))
        self.assertEqual(len(self.jobs.read_text().splitlines()),1)

    def test_crash_after_record_before_annotation_reuses_claim(self):
        with mock.patch.object(R,'_bind_source',side_effect=RuntimeError('crash')):
            with self.assertRaises(RuntimeError):self.claim()
        self.assertNotIn('replacement_family_id',self.jobs.read_text())
        saved=next((R._directory(self.jobs)/'claims').glob('*.json')).read_text()
        result=self.claim()
        self.assertEqual(json.loads(saved),result)
        self.assertIn('replacement_family_id',self.jobs.read_text())

    def test_live_or_unknown_never_claims(self):
        for state in ['live','unverifiable']:
            with self.subTest(state=state),patch_split(D,'attempt_process_quiescence',return_value=SimpleNamespace(state=state,reason='proof')):
                with self.assertRaisesRegex(D.DispatchContractError,'proof'):self.claim()
        self.assertFalse((R._directory(self.jobs)/'claims').exists())

    def test_semantic_result_and_invalid_handoff_never_replace(self):
        for terminal in ({'state':'valid','verdict':'FAIL'}, {'state':'invalid','failure_class':'contract'}):
            with self.subTest(terminal=terminal),mock.patch.object(R,'terminal_observation',return_value=terminal):
                with self.assertRaises(D.DispatchContractError) as caught:self.claim()
            self.assertEqual(caught.exception.reason,'replacement-result-settlement-required')
        for note in ['dead-worker-fail','completed-review-blocking','dead-invalid-envelope','cancelled-by-user']:
            self.write({**self.meta,'note':note})
            with self.subTest(note=note),self.assertRaises(D.DispatchContractError):self.claim()
        self.assertFalse((R._directory(self.jobs)/'claims').exists())

    def test_owner_open_child_vetoes_even_if_process_seems_quiet(self):
        self.write({**self.meta,'worker_type':'owner'})
        self.write({**self.meta,'attempt_id':'att-child','parent_attempt_id':'att-source',
                    'worker_type':'stage','subsession_id':'ss-chain-a','stage_authority':'0',
                    'chain_id':'ssc-execute-a'},'open',append=True)
        with self.assertRaises(D.DispatchContractError) as caught:self.claim()
        self.assertEqual(caught.exception.reason,'replacement-owner-child-unsettled')

    def test_owner_child_lineage_distinguishes_open_live_unknown_and_quiescent_slice_rows(self):
        owner = {**self.meta, 'worker_type': 'owner'}
        child = {**self.meta, 'attempt_id': 'att-slice', 'parent_attempt_id': 'att-source',
                 'worker_type': 'stage', 'subsession_id': 'ss-chain-a', 'stage_authority': '0',
                 'session_chain_id': 'ssc-execute-a', 'launch_started': '1'}
        for status, state, blocked in (
            ('open', 'quiescent', True),
            ('done', 'live', True),
            ('done', 'unverifiable', True),
            ('done', 'quiescent', False),
        ):
            with self.subTest(status=status, process_state=state):
                self.write(owner, status='done')
                self.write(child, status=status, append=True)
                rows = R._rows(self.jobs.read_text(encoding='utf-8').splitlines())
                with patch_split(D, 'attempt_process_quiescence',
                                       return_value=SimpleNamespace(state=state, reason='fixture-state')):
                    if blocked:
                        with self.assertRaises(D.DispatchContractError) as caught:
                            R._children_quiescent(rows, 'att-source')
                        self.assertEqual(caught.exception.reason, 'replacement-owner-child-unsettled')
                    else:
                        self.assertIsNone(R._children_quiescent(rows, 'att-source'))

    def test_legacy_and_new_unstarted_slice_rows_do_not_block_replacement(self):
        # setUp patches the process verdict for every test; this one reads the real rows.
        self.quiet.stop()
        owner = {**self.meta, 'worker_type': 'owner'}
        base = {k: v for k, v in self.meta.items()
                if k not in {'launch_outcome', 'failure_class'} and not k.startswith('pid')}
        slice_row = {**base, 'attempt_id': 'att-slice', 'parent_attempt_id': 'att-source',
                     'worker_type': 'stage', 'subsession_id': 'ss-chain-a', 'stage_authority': '0',
                     'route_node': 'execute', 'session_chain_id': 'ssc-execute-a',
                     'subsession_mode': 'parallel', 'launch_claimed': '0'}
        # A slice row closed before the close also wrote launch_outcome (note only), and the
        # same close as it is written now.
        legacy = {**slice_row, 'note': 'subsession-batch-start-failed'}
        legacy_registration = {**slice_row, 'note': 'subsession-batch-registration-incomplete'}
        current = {**legacy, 'launch_outcome': 'never-launched', 'failure_class': 'cancelled',
                   'reconcile_reason': 'subsession-batch-start-failed'}
        for name, row in (('legacy-start-failed', legacy), ('legacy-registration-incomplete', legacy_registration),
                          ('current', current)):
            with self.subTest(settled=name):
                self.write(owner, status='done')
                self.write(row, status='done', append=True)
                rows = R._rows(self.jobs.read_text(encoding='utf-8').splitlines())
                self.assertIsNone(R._children_quiescent(rows, 'att-source'))
        lookalikes = {
            'launch-cleanup-unverified': {**legacy, 'launch_outcome': 'launch-cleanup-unverified'},
            'launch-started': {**legacy, 'launch_started': '1'},
            'claimed': {**legacy, 'launch_claimed': '1'},
            # above the kernel's largest process number: one that exists reads as reused, which is an answer
            'pid-recorded': {**legacy, 'pid': str(2 ** 22 + 1), 'pid_start': '77'},
            'other-note': {**legacy, 'note': 'completed'},
        }
        for name, row in lookalikes.items():
            with self.subTest(unsettled=name):
                self.write(owner, status='done')
                self.write(row, status='done', append=True)
                rows = R._rows(self.jobs.read_text(encoding='utf-8').splitlines())
                with self.assertRaises(D.DispatchContractError) as caught:
                    R._children_quiescent(rows, 'att-source')
                self.assertEqual(caught.exception.reason, 'replacement-owner-child-unsettled')

    def test_terminal_fence_vetoes_claim(self):
        with mock.patch.object(D,'ensure_terminal_claim_absent',side_effect=D.DispatchContractError('terminal-claim-pending')):
            with self.assertRaises(D.DispatchContractError):self.claim()
        self.assertFalse((R._directory(self.jobs)/'claims').exists())

    def test_missing_or_changed_input_never_claims(self):
        path=R._directory(self.jobs)/'inputs/att-source.json';path.write_text('{}')
        with self.assertRaises(D.DispatchContractError) as caught:self.claim()
        self.assertEqual(caught.exception.reason,'replacement-input-unproven')
        self.assertFalse((R._directory(self.jobs)/'claims').exists())

    def test_malformed_incoming_family_cannot_claim_a_successor(self):
        record=self.claim();self.write({**self.meta,'attempt_id':record['replacement_attempt_id'],
             'automatic_retry_of':'att-source','replacement_family_id':record['family_id']},append=True)
        with self.assertRaises(D.DispatchContractError) as caught:R.claim(self.jobs,record['replacement_attempt_id'])
        self.assertEqual(caught.exception.reason,'replacement-lineage-unproven')
        self.assertEqual(len(list((R._directory(self.jobs)/'claims').glob('*.json'))),1)

    def test_registration_admission_requires_exact_claim_and_fresh_death(self):
        record=self.claim();candidate={**self.meta,'attempt_id':record['replacement_attempt_id'],'automatic_retry_of':'att-source'}
        source=R._rows(self.jobs.read_text().splitlines())['att-source'][1]
        replay=R.launch_input(self.jobs,'att-source',source)
        args=SimpleNamespace(**vars(self.args));args.attempt_id=record['replacement_attempt_id']
        args.replacement_input_argv=R._replacement_argv(record,source,replay)
        candidate.update(D.parse_registry_metadata(R.seal_launch_input(args,'codex','the raw task')))
        lines=self.jobs.read_text().splitlines()
        self.assertEqual(R.admission(self.jobs,lines,candidate),record)
        for change in [{'attempt_id':'att-invented'},{'parent_sid':'other'},{'route_hash':'sha256:other'}]:
            with self.subTest(change=change),self.assertRaises(D.DispatchContractError):R.admission(self.jobs,lines,{**candidate,**change})
        with patch_split(D,'attempt_process_quiescence',return_value=SimpleNamespace(state='live',reason='live-now')):
            with self.assertRaises(D.DispatchContractError):R.admission(self.jobs,lines,candidate)

    def test_round_membership_needs_reciprocal_rows_and_the_canonical_claim(self):
        import review_round_cap as ROUND
        self.meta.update(worker_type='owner',owner_route_id='rt-test',owner_route_hash='sha256:test')
        self.bind_source_parent();self.handover()
        record=self.claim();candidate=self.replacement_candidate(record)
        row='now\topen\t'+str(self.root)+'\t'+str(self.root)+'\treplacement\t'+','.join(k+'='+v for k,v in candidate.items())
        self.assertTrue(D.claim_attempt_row(self.jobs,candidate['attempt_id'],row,launch=False))
        rows=list(R._rows(self.jobs.read_text().splitlines()).values())
        self.assertEqual(len(ROUND.logical_round_records(rows,jobs=self.jobs)),1)
        for key in ('automatic_retry_of','replacement_original_attempt_id','replacement_claim_digest'):
            altered=[(fields,{k:v for k,v in meta.items() if not (
                meta['attempt_id']==candidate['attempt_id'] and k==key)}) for fields,meta in rows]
            projected=ROUND.logical_round_records(altered,jobs=self.jobs)
            self.assertEqual(len(projected),2,key)
            self.assertTrue(all('logical_round_attempt_ids' not in meta for _,meta in projected))
        path=R._record_path(self.jobs,record['family_id']);original=path.read_bytes()
        for data in (b'{',json.dumps({**record,'original_attempt_id':'att-arbitrary-hidden'}).encode()):
            path.write_bytes(data)
            self.assertEqual(len(ROUND.logical_round_records(rows,jobs=self.jobs)),2)
        path.write_bytes(original)
        self.assertEqual(len(ROUND.logical_round_records(rows,jobs=self.jobs)),1)

    def test_sd161_first_replacement_claim_keeps_semantic_round_at_bound(self):
        import review_input
        node={'id':'frame','kind':'review-worker','unit':'qa/plan-review','depends_on':[]}
        self.route.update(nodes=[node],effective_intensity='standard')
        self.bind_fixture_route()
        evidence=self.root/'plan.md';evidence.write_text('sealed review input')
        self.meta.update(unit='qa/plan-review',route_file=str(self.path))
        candidate_input=review_input.resolve_input(self.route,node,self.jobs,evidence)
        self.meta[review_input.KEY]=review_input.seal_binding(self.jobs,self.meta,candidate_input)
        # This fixture's original launch predates the test-specific review tuple.
        (R._directory(self.jobs)/'inputs/att-source.json').unlink()
        self.args.reviewed_evidence=str(evidence)
        self.meta.update(D.parse_registry_metadata(R.seal_launch_input(self.args,'codex','the raw task')))
        self.write(self.meta)
        crashed=dict(self.meta,attempt_id='att-prior-crash')
        crashed[review_input.KEY]=review_input.seal_binding(self.jobs,crashed,candidate_input)
        self.write(crashed,'done',append=True)
        (self.root/'review-input-revisions').mkdir()
        record=self.claim();aid=record['replacement_attempt_id']
        source=R._rows(self.jobs.read_text().splitlines())['att-source'][1]
        replay=R.launch_input(self.jobs,'att-source',source)
        args=SimpleNamespace(**vars(self.args));args.attempt_id=aid
        args.replacement_input_argv=R._replacement_argv(record,source,replay)
        candidate={**self.meta,'attempt_id':aid,'automatic_retry_of':'att-source'}
        for key in ('note','failure_class','launch_outcome'):candidate.pop(key,None)
        candidate[review_input.KEY]=review_input.seal_binding(self.jobs,candidate,candidate_input,
            source={'attempt_id':'att-source','binding_digest':source[review_input.KEY]})
        candidate.update(D.parse_registry_metadata(R.seal_launch_input(args,'codex','the raw task')))
        rows=[(['now','done'],meta) for _,meta in R._rows(self.jobs.read_text().splitlines()).values()]
        route_module=review_input._dispatch_node_module().ROUTE
        patches=[patch_split(route_module,'review_lineage_routes',side_effect=lambda route,node:[route]),
                 patch_split(route_module,'review_round_records',side_effect=lambda *args,**kw:rows),
                 patch_split(route_module,'_dependency_revisions',side_effect=lambda *args,**kw:[])]
        with contextlib.ExitStack() as stack:
            for patch in patches: stack.enter_context(patch)
            with self.assertRaises(D.DispatchContractError) as failure:
                review_input.validate_revision_admission(self.jobs,candidate,candidate_input)
            self.assertEqual(failure.exception.reason,'reviewed-evidence-revision-not-admitted')
            row='now\topen\t'+str(self.root)+'\t'+str(self.root)+'\treview\t'+','.join(k+'='+v for k,v in candidate.items())
            self.assertTrue(D.claim_attempt_row(self.jobs,aid,row,launch=False))
            self.assertFalse(D.claim_attempt_row(self.jobs,aid,row,launch=False))
        registered=R._rows(self.jobs.read_text().splitlines())[aid][1]
        self.assertEqual(registered['replacement_family_id'],record['family_id'])
        self.assertEqual(registered['launch_claimed'],'0')
        self.assertEqual(R._rows(self.jobs.read_text().splitlines())['att-source'][1]['note'],'dead-exact-pid')

    def test_legacy_retry_label_does_not_consume_a_node_budget(self):
        self.write({**self.meta,'automatic_retry_of':'att-earlier'})
        record = self.claim()
        self.assertEqual(record['original_attempt_id'], 'att-source')
        self.assertEqual(self.claim(), record)

    def test_register_then_start_has_same_sealed_input(self):
        args=SimpleNamespace(**vars(self.args))
        args.replacement_input_argv=['--register','--attempt-id','att-source',
                                     '--prompt-file','irrelevant-input-path']
        self.assertEqual(R.seal_launch_input(args,'codex','the raw task'),
                         ',replacement_input_digest='+self.meta['replacement_input_digest'])
        args.replacement_input_argv=['--start','--worktree',str(self.root),
                                     '--jobs',str(self.jobs),'--prompt-text','the raw task']
        self.assertEqual(R.seal_launch_input(args,'codex','the raw task'),
                         ',replacement_input_digest='+self.meta['replacement_input_digest'])
        with self.assertRaises(D.DispatchContractError):R.seal_launch_input(args,'codex','changed')

    def test_a_never_started_attempt_reseals_its_input_from_a_newer_release(self):
        # The first launcher sealed the input, registered the row and stopped before
        # its claim. The next launcher runs from a newer release.
        args=SimpleNamespace(**vars(self.args));args.attempt_id='att-next'
        args.replacement_input_argv=['--start','--attempt-id','att-next','--prompt-text','the raw task']
        # The launcher holds the allow-list as a tuple; the sealed file reads it back as a list.
        args.resolved_permission_posture={'mode':'bypass','mode_flag':'bypassPermissions',
                 'allowed_tools':('Bash(git status)','Read'),'inherited_default_mode':'default'}
        first=R.seal_launch_input(args,'codex','the raw task')
        self.write({**self.meta,'attempt_id':'att-next','launch_claimed':'0',
                    **D.parse_registry_metadata(first)},'open',append=True)
        with patch_split(R,'ROOT',Path('/newer/release')):
            second=R.seal_launch_input(args,'codex','the raw task')
        self.assertNotEqual(first,second)
        saved=json.loads((R._directory(self.jobs)/'inputs'/'att-next.json').read_text())
        self.assertEqual(saved['launch_home'],'/newer/release')
        self.assertEqual(',replacement_input_digest='+R._digest(saved),second)
        # Different work, or an attempt that already started, still conflicts.
        with patch_split(R,'ROOT',Path('/third/release')):
            with self.assertRaises(D.DispatchContractError) as caught:
                R.seal_launch_input(args,'codex','changed task')
        self.assertEqual(caught.exception.reason,'replacement-record-conflict')
        self.write({**self.meta,'attempt_id':'att-next','launch_claimed':'1'},'open',append=True)
        with patch_split(R,'ROOT',Path('/third/release')):
            with self.assertRaises(D.DispatchContractError) as caught:
                R.seal_launch_input(args,'codex','the raw task')
        self.assertEqual(caught.exception.reason,'replacement-record-conflict')

    def test_a_launcher_elsewhere_reseals_never_started_work_but_not_other_permissions(self):
        # BC rt-96bab699 (DIAG-1007): a Codex owner's tool shell sealed serial-chain phase G2 as
        # foreground-scoped / danger-full-access inside its own sandbox; the host-side session
        # supervisor advancing the chain seals the same work detached / workspace-write.
        args=SimpleNamespace(**vars(self.args));args.attempt_id='att-g2'
        args.replacement_input_argv=['--start','--attempt-id','att-g2','--sandbox','workspace-write',
                                     '--prompt-text','phase g2']
        args.dispatch_depth=1;args.sandbox='workspace-write'
        args.parent_session_id='codex-owner-session';args.parent_harness='codex'
        args.parent_transport='app-server';args.parent_sandbox='workspace-write'
        args.launch_authority='parent-session'
        args.launch_lifecycle='foreground-scoped';args.nested_headless_network=False
        args.replacement_runtime_sandbox='danger-full-access'
        first=R.seal_launch_input(args,'codex','phase g2')
        self.write({**self.meta,'attempt_id':'att-g2','launch_claimed':'0',
                    **D.parse_registry_metadata(first)},'open',append=True)
        host=SimpleNamespace(**vars(args));host.launch_lifecycle='detached'
        host.replacement_runtime_sandbox='workspace-write'
        second=R.seal_launch_input(host,'codex','phase g2')
        saved=json.loads((R._directory(self.jobs)/'inputs'/'att-g2.json').read_text())
        self.assertEqual((saved['applied_permissions']['launch_lifecycle'],saved['applied_permissions']['runtime_sandbox']),
                         ('detached','workspace-write'))
        self.assertEqual(',replacement_input_digest='+R._digest(saved),second)
        # A granted permission, the work or the sandbox it asks for still conflicts.
        for changes in ({'nested_headless_network':True},
                        {'resolved_permission_posture':{'mode':'bypass','mode_flag':'bypassPermissions',
                                                        'allowed_tools':('Read',),'inherited_default_mode':'default'}},
                        {'replacement_runtime_sandbox':'danger-full-access'},
                        {'replacement_runtime_sandbox':'read-only'},
                        {'sandbox':'danger-full-access',
                         'replacement_input_argv':['--start','--attempt-id','att-g2','--sandbox','danger-full-access',
                                                   '--prompt-text','phase g2']}):
            with self.subTest(changed=sorted(changes)):
                with self.assertRaises(D.DispatchContractError) as caught:
                    R.seal_launch_input(SimpleNamespace(**{**vars(host),**changes}),'codex','phase g2')
                if 'sandbox' in changes:
                    self.assertEqual(caught.exception.reason,'replacement-record-conflict')
                else:
                    self.assertEqual(caught.exception.reason,'replacement-input-tuple-mismatch')
                    self.assertIn('child_spawned=0', caught.exception.detail)
        for changed_parent in ({'parent_sandbox':'read-only'}, {'parent_sandbox':'unknown'},
                               {'parent_transport':'unknown'}):
            with self.subTest(changed_parent=changed_parent):
                changed=SimpleNamespace(**{**vars(host),**changed_parent})
                with self.assertRaises(D.DispatchContractError) as caught:
                    R.seal_launch_input(changed,'codex','phase g2')
                self.assertEqual(caught.exception.reason,'replacement-record-conflict')
        missing_parent=SimpleNamespace(**vars(host))
        for field in ('parent_session_id','parent_harness','parent_transport','parent_sandbox','launch_authority'):
            delattr(missing_parent,field)
        with self.assertRaises(D.DispatchContractError) as caught:
            R.seal_launch_input(missing_parent,'codex','phase g2')
        self.assertEqual(caught.exception.reason,'replacement-record-conflict')
        with self.assertRaises(D.DispatchContractError):R.seal_launch_input(host,'codex','another phase')
        # Once claimed, even the launcher's location may not reseal it.
        self.write({**self.meta,'attempt_id':'att-g2','launch_claimed':'1'},'open',append=True)
        with self.assertRaises(D.DispatchContractError) as caught:
            R.seal_launch_input(args,'codex','phase g2')
        self.assertEqual(caught.exception.reason,'replacement-record-conflict')

    # -- U8b-1: a never-started attempt may be resealed for the same work inside the approval ----------
    def _unlaunched_seal(self, aid='att-reseal', **changes):
        """Seal an attempt's input under a verified route and register it unstarted."""
        import execution_access as EA
        self.bind_fixture_route()
        verify=patch_split(D._route_module(),'verify_route',side_effect=lambda route,*a,**k:dict(route))
        verify.start();self.addCleanup(verify.stop)
        work=self.root/'work';work.mkdir(exist_ok=True)
        (self.root/'work2').mkdir(exist_ok=True)
        args=SimpleNamespace(**vars(self.args));args.attempt_id=aid
        args.route_id=self.route['route_id'];args.route_file=str(self.path)
        args.replacement_input_argv=['--start','--attempt-id',aid,'--route-file',str(self.path),
                                     '--model','model-one','--prompt-text','phase']
        args.execution_access_grant=EA.ExecutionAccessGrant(
            request_sha256='r'*64,writable_roots=(work,self.root/'work2'),read_roots=(),
            additional_writable_roots=(work,self.root/'work2'),absorbed_writable_roots=(),
            network='none',file_enforcement='none',network_enforcement='none',unmet=())
        args.launch_lifecycle='detached';args.nested_headless_network=False
        for key,value in changes.items():setattr(args,key,value)
        first=R.seal_launch_input(args,'codex','phase')
        self.write({**self.meta,'attempt_id':aid,'launch_claimed':'0','launch_outcome':'never-launched',
                    **D.parse_registry_metadata(first)},'open',append=True)
        return args

    def _reseal(self, args, **changes):
        second=SimpleNamespace(**{**vars(args),**changes})
        return R.seal_launch_input(second,'codex','phase')

    def test_unlaunched_reseal_accepts_selection_and_narrowed_grants(self):
        import execution_access as EA
        args=self._unlaunched_seal()
        def saved():
            return json.loads((R._directory(self.jobs)/'inputs'/'att-reseal.json').read_text())
        # A selection option and the retry brief follow the current launch.
        argv=['--start','--attempt-id','att-reseal','--route-file',str(self.path),'--model','model-two',
              '--prompt-text','phase']
        digest=self._reseal(args,replacement_input_argv=argv,replacement_retry_brief='continue from step 2')
        self.assertEqual(saved()['retry_brief'],'continue from step 2')
        self.assertIn('model-two',saved()['argv'])
        self.assertEqual(',replacement_input_digest='+R._digest(saved()),digest)
        # A grant narrowed to a sub-root of the sealed one is inside the approved addresses.
        work=self.root/'work'
        narrowed=EA.ExecutionAccessGrant(
            request_sha256='r'*64,writable_roots=(work,),read_roots=(),additional_writable_roots=(work,),
            absorbed_writable_roots=(),network='none',file_enforcement='none',
            network_enforcement='none',unmet=())
        self._reseal(args,execution_access_grant=narrowed)
        self.assertEqual(saved()['applied_permissions']['execution_access']['writable_roots'],[str(work)])

    def test_unlaunched_reseal_judges_opencode_narrowing_by_approved_addresses(self):
        # The file rules of an OpenCode policy are the part the address check reads; a narrower
        # edit root inside the approved worktree passes, a root outside it does not.
        work=str(self.root/'work')
        def sealed(aid, edit_root, other=None):
            config={"permission":{"read":"allow","external_directory":{"*":"deny",work+"/**":"allow"},
                                  "edit":{"*":"deny",edit_root+"/**":"allow"},**(other or {})}}
            args=SimpleNamespace(**vars(self.args));args.attempt_id=aid;args.route_id=''
            args.agent='build';args.opencode_config_content=json.dumps(config,separators=(',',':'))
            args.replacement_input_argv=['--start','--attempt-id',aid,'--agent','build','--prompt-text','phase']
            fragment=R.seal_launch_input(args,'opencode','phase')
            return R.launch_input(self.jobs,aid,D.parse_registry_metadata(fragment))
        within=R.route_authority._grants_within_approval
        previous=sealed('att-oc-wide',work)
        self.assertTrue(within(previous,sealed('att-oc-same',work),None))
        self.assertTrue(within(previous,sealed('att-oc-narrow',work+'/sub'),None))
        self.assertFalse(within(previous,sealed('att-oc-outside','/nonexistent-outside-root'),None))
        # A non-file rule that changes is not an address difference.
        self.assertFalse(within(previous,sealed('att-oc-bash',work,{"bash":"allow"}),None))

    def test_subsession_successor_register_replay_reseals(self):
        # E4-S3b: the supervisor registers the same sub-session successor again; the second argv
        # differs only in the selection (model) the current launcher resolved.
        base=['--start','--attempt-id','att-reseal','--route-file',str(self.path),'--session-chain-id','ssc-1',
              '--subsession-id','ss-2','--subsession-index','2','--prompt-text','phase']
        args=self._unlaunched_seal(replacement_input_argv=[*base,'--model','model-one'])
        self._reseal(args,replacement_input_argv=[*base,'--model','model-two'])   # replay, selection only
        self.assertIn('model-two',json.loads((R._directory(self.jobs)/'inputs'/'att-reseal.json').read_text())['argv'])
        # A different sub-session is different work.
        with self.assertRaises(D.DispatchContractError) as caught:
            self._reseal(args,replacement_input_argv=[*base[:-3],'ss-3','--prompt-text','phase'])
        self.assertEqual(caught.exception.reason,'replacement-record-conflict')

    def test_reseal_never_touches_started_attempt(self):
        args=self._unlaunched_seal()
        original=self.jobs.read_bytes()
        for change in ({'launch_started':'1'},{'launch_claimed':'1'},{'pid':'4242'}):
            self.jobs.write_bytes(original)
            row={**R._rows(self.jobs.read_text().splitlines())['att-reseal'][1],**change}
            kept=[l for l in self.jobs.read_text().splitlines()
                  if not D.row_has_attempt(l.split('\t')[5],'att-reseal')]
            self.jobs.write_text('\n'.join(kept)+'\n');self.write(row,'open',append=True)
            with self.subTest(change=change),self.assertRaises(D.DispatchContractError) as caught:
                self._reseal(args,replacement_retry_brief='different')
            self.assertEqual(caught.exception.reason,'replacement-record-conflict')
        self.jobs.write_bytes(original)
        self.write({**R._rows(self.jobs.read_text().splitlines())['att-reseal'][1]},'open',append=True)
        with self.assertRaises(D.DispatchContractError) as caught:
            self._reseal(args,replacement_retry_brief='different')   # two rows for the attempt
        self.assertEqual(caught.exception.reason,'replacement-record-conflict')

    def test_reseal_refuses_other_work_or_unapproved_grant(self):
        import execution_access as EA
        args=self._unlaunched_seal()
        def refused(reasons=('replacement-record-conflict','replacement-input-tuple-mismatch'),**changes):
            with self.assertRaises(D.DispatchContractError) as caught:
                self._reseal(args,**changes)
            self.assertIn(caught.exception.reason,reasons)
        base=['--start','--attempt-id','att-reseal','--route-file',str(self.path),'--model','model-one',
              '--prompt-text','phase']
        # Other work: node, worktree, a work option.
        refused(route_node='other')
        refused(worktree=str(self.root/'elsewhere'))
        refused(replacement_input_argv=[*base,'--unit','dev/other'])
        # A write root outside the approved addresses.
        outside=EA.ExecutionAccessGrant(
            request_sha256='r'*64,writable_roots=(Path('/nonexistent-outside-root'),),read_roots=(),
            additional_writable_roots=(Path('/nonexistent-outside-root'),),absorbed_writable_roots=(),
            network='none',file_enforcement='none',network_enforcement='none',unmet=())
        refused(execution_access_grant=outside)
        # The sandbox a Codex input asks for, an unknown grant, network.
        refused(replacement_runtime_sandbox='danger-full-access')
        refused(replacement_runtime_sandbox='read-only')
        refused(nested_headless_network=True)
        refused(approval='never')
        refused(resolved_permission_posture={'mode':'bypass','mode_flag':'bypassPermissions',
                                             'allowed_tools':('Bash(rm:*)',),'inherited_default_mode':'default'})
        refused(replacement_input_argv=[*base,'--sandbox','danger-full-access'])
        # A sealed route that cannot be read is not observable: wait, do not guess.
        self.path.unlink()
        refused(replacement_retry_brief='x',execution_access_grant=EA.ExecutionAccessGrant(
            request_sha256='r'*64,writable_roots=(self.root/'work',),read_roots=(),
            additional_writable_roots=(self.root/'work',),absorbed_writable_roots=(),
            network='none',file_enforcement='none',network_enforcement='none',unmet=()))

    def test_the_registry_and_the_replacement_tuple_read_the_same_definition(self):
        import route_authority
        self.assertIs(D._RELAUNCH_STABLE_KEYS,route_authority.RELAUNCH_STABLE_KEYS)
        self.assertIs(R._RESEAL_STABLE_KEYS,route_authority.RESEAL_STABLE_KEYS)
        base=['2026-10-07T00:00:00Z','open','/repo','/wt','phase-g2']
        row={'attempt_id':'att-g2','parent_attempt_id':'att-owner','route_id':'rt-1','route_node':'test',
             'launch_claimed':'0','launch_lifecycle':'foreground-scoped','replacement_input_digest':'a'*64}
        relaunch={**row,'launch_lifecycle':'detached','replacement_input_digest':'b'*64,'launch_home':'/host'}
        self.assertTrue(D._never_launched_same_work(base,row,base,relaunch))
        self.assertFalse(D._never_launched_same_work(base,row,base,{**relaunch,'parent_attempt_id':'att-other'}))
        replay=R.launch_input(self.jobs,'att-source',R._rows(self.jobs.read_text().splitlines())['att-source'][1])
        shell={**replay,'applied_permissions':{'launch_lifecycle':'foreground-scoped','runtime_sandbox':'danger-full-access',
                                               'nested_headless_network':False}}
        with self.assertRaises(D.DispatchContractError) as sandbox_change:
            R.route_authority.require_recovery_work({**shell,'applied_permissions':{'launch_lifecycle':'detached','runtime_sandbox':'workspace-write',
                                                           'nested_headless_network':False}},shell)
        self.assertIn('axis=file', sandbox_change.exception.detail)
        self.assertIn("predecessor='danger-full-access'", sandbox_change.exception.detail)
        self.assertIn("candidate='workspace-write'", sandbox_change.exception.detail)
        with self.assertRaises(D.DispatchContractError) as caught:
            R.route_authority.require_recovery_work({**shell,'applied_permissions':{**shell['applied_permissions'],'nested_headless_network':True}},shell)
        self.assertEqual(caught.exception.reason,'replacement-input-tuple-mismatch')
        self.assertIn('axis=network', caught.exception.detail)
        self.assertIn('predecessor=False', caught.exception.detail)
        self.assertIn('candidate=True', caught.exception.detail)

    def test_claim_publication_crash_blocks_legacy_retry(self):
        for fail_before_record in [True,False]:
            with self.subTest(before_record=fail_before_record):
                if fail_before_record:
                    real_once=R._once
                    def crash(path,value):
                        if path.parent.name=='claims':raise RuntimeError('crash')
                        return real_once(path,value)
                    patch=mock.patch.object(R,'_once',side_effect=crash)
                else:patch=mock.patch.object(R,'_bind_source',side_effect=RuntimeError('crash'))
                with patch,self.assertRaises(RuntimeError):self.claim()
                lines=self.jobs.read_text().splitlines()
                for key in ['automatic_retry_of','prior_attempt_id']:
                    with self.assertRaises(D.DispatchContractError) as caught:
                        R.admission(self.jobs,lines,{**self.meta,'attempt_id':'att-other',key:'att-source'})
                    self.assertEqual(caught.exception.reason,'replacement-claim-pending')
        self.assertEqual(self.claim()['replacement_attempt_id'],self.claim()['replacement_attempt_id'])

    def test_candidate_task_and_resolved_permissions_are_bound(self):
        record=self.claim();source=R._rows(self.jobs.read_text().splitlines())['att-source'][1]
        replay=R.launch_input(self.jobs,'att-source',source)
        candidate={**self.meta,'attempt_id':record['replacement_attempt_id'],'automatic_retry_of':'att-source'}
        args=SimpleNamespace(**vars(self.args));args.attempt_id=candidate['attempt_id']
        args.replacement_input_argv=R._replacement_argv(record,source,replay)
        candidate.update(D.parse_registry_metadata(R.seal_launch_input(args,'codex','other task')))
        with self.assertRaises(D.DispatchContractError) as caught:
            R.admission(self.jobs,self.jobs.read_text().splitlines(),candidate)
        self.assertEqual(caught.exception.reason,'replacement-task-mismatch')

    def test_changed_reused_evidence_refuses_actual_spawn(self):
        record=self.claim()
        with mock.patch.object(R,'_reuse_snapshot',return_value={'changed':'gate'}):
            with self.assertRaises(D.DispatchContractError) as caught:
                R.validate_claim_source(self.jobs,self.jobs.read_text().splitlines(),record)
        self.assertEqual(caught.exception.reason,'replacement-reuse-evidence-drift')

    def test_quick_owner_uses_explicit_route_without_owner_environment(self):
        self.write({**self.meta,'worker_type':'owner','launch_started':'1','route_file':str(self.path)})
        record=self.claim();source=R._rows(self.jobs.read_text().splitlines())['att-source'][1]
        cmd=R._command(self.jobs,record,source,R.launch_input(self.jobs,'att-source',source))
        self.assertEqual(cmd[cmd.index('--route-file')+1],str(self.path))
        with mock.patch.object(R,'_authorized'):
            result=R.advance(self.jobs,'att-source',run=lambda command,**kw: (
                self.assertFalse(any(k.startswith('AGENT_OWNER_ROUTE_') for k in kw['env']))
                or SimpleNamespace(returncode=0)))
        self.assertEqual(result['reason'],'replacement-launch-pending')

    def test_a_plain_retry_already_continues_the_source_so_advance_claims_nothing(self):
        # A fallback-hop retry has its own row with no replacement family; a claim would only
        # compete with it, so a parked owner's checkpoint observes instead of looping on an error.
        retry={k:v for k,v in self.meta.items() if k not in {'note','launch_outcome'}}
        self.write({**retry,'attempt_id':'att-retry','automatic_retry_of':'att-source','harness':'claude',
                    'failure_class':'pass'},append=True)
        run=mock.Mock(side_effect=AssertionError('no replacement launch'))
        with mock.patch.object(R,'_authorized'):
            self.assertEqual(R.advance(self.jobs,'att-source',run=run),{'state':'not-applicable'})
            effective,mapping,attention=R.advance_batch(self.jobs,{'att-source','att-retry'},run=run)
        self.assertEqual((effective,mapping,attention),({'att-source','att-retry'},[],[]))
        run.assert_not_called()
        self.assertFalse((R._directory(self.jobs)/'claims').exists())

    def _launch_env(self,worker_type,prepare):
        self.write({**self.meta,'worker_type':worker_type,'launch_started':'1','route_file':str(self.path)}
                   if worker_type=='owner' else {**self.meta,'worker_type':worker_type})
        seen={}
        def run(command,**kw):
            seen.update(kw['env']);return SimpleNamespace(returncode=0)
        stale={'AGENT_ARTIFACT_CYCLE_ID':'cyc-stale','AGENT_ARTIFACT_OUTPUT_DIR':'/stale/out'}
        with mock.patch.dict(os.environ,stale),mock.patch.object(R,'_authorized'),\
                mock.patch('artifact_producer.prepare_route_artifact_env',side_effect=prepare) as prep:
            R.advance(self.jobs,'att-source',run=run)
        return seen,prep

    def test_owner_replacement_launch_gets_the_routes_own_cycle_env(self):
        route_env={'AGENT_ARTIFACT_ROOT':str(self.root),'AGENT_ARTIFACT_CYCLE_ID':'cyc-route','AGENT_ARTIFACT_OUTPUT_DIR':'/route/out'}
        env,prep=self._launch_env('owner',lambda *a,**k:route_env)
        prep.assert_called_once_with(self.path,start=False,jobs=self.jobs)
        self.assertEqual((env['AGENT_ARTIFACT_CYCLE_ID'],env['AGENT_ARTIFACT_OUTPUT_DIR']),('cyc-route','/route/out'))

    def test_owner_replacement_launch_survives_a_failed_cycle_lookup(self):
        import artifact_producer
        for error in (artifact_producer.ProducerError('route-artifact-root-missing'),OSError('gone'),ValueError('bad')):
            env,_=self._launch_env('owner',mock.Mock(side_effect=error))
            self.assertEqual(env['AGENT_ARTIFACT_CYCLE_ID'],'cyc-stale')

    def test_owner_replacement_launch_drops_a_stale_parent_output_dir(self):
        stale={'AGENT_ARTIFACT_PARENT_OUTPUT_DIR':'/stale/parent'}
        with mock.patch.dict(os.environ,stale):
            env,_=self._launch_env('owner',lambda *a,**k:{'AGENT_ARTIFACT_CYCLE_ID':'cyc-route'})
        self.assertNotIn('AGENT_ARTIFACT_PARENT_OUTPUT_DIR',env)
        with mock.patch.dict(os.environ,stale):
            env,_=self._launch_env('owner',lambda *a,**k:{'AGENT_ARTIFACT_PARENT_OUTPUT_DIR':'/route/parent'})
        self.assertEqual(env['AGENT_ARTIFACT_PARENT_OUTPUT_DIR'],'/route/parent')

    def test_stage_replacement_launch_env_is_not_touched_by_the_route_cycle(self):
        env,prep=self._launch_env('frame',lambda *a,**k:{'AGENT_ARTIFACT_CYCLE_ID':'cyc-route'})
        prep.assert_not_called()
        self.assertEqual(env['AGENT_ARTIFACT_CYCLE_ID'],'cyc-stale')

    def _existing_recovery_attention(self, attempt_id, recovery_id, reason):
        # The two files an SD-106 recovery exhaustion recorded, by-source index
        # first; its writer is retired and replacement still reads them.
        base = self.jobs.parent / 'recovery-attention'
        R._once(base / 'by-source' / (R._id(attempt_id) + '.json'),
                {'original_attempt_id': attempt_id, 'recovery_id': recovery_id})
        R._once(base / (hashlib.sha256(recovery_id.encode()).hexdigest() + '.json'),
                {'schema': 'recovery-attention-v1', 'original_attempt_id': attempt_id,
                 'recovery_id': recovery_id, 'state': 'needs-attention', 'reason': reason})

    def test_exhausted_sd106_budget_cannot_start_new_family(self):
        for addition in [{'recovery_exhausted':'1'}, {'start_permitted':'0'},
                         {'recovery_id':'rid-dead'}]:
            self.write({**self.meta,**addition})
            if addition.get('recovery_id'):
                self._existing_recovery_attention('att-source','rid-dead','exhausted')
            with self.subTest(addition=addition),self.assertRaises(D.DispatchContractError) as caught:self.claim()
            self.assertEqual(caught.exception.reason,'automatic-replacement-exhausted')
        self.assertFalse((R._directory(self.jobs)/'claims').exists())

    def test_sd106_attention_before_row_publication_already_consumes_budget(self):
        self._existing_recovery_attention('att-source','rid-dead','exhausted')
        self.assertNotIn('recovery_id',self.jobs.read_text())
        with self.assertRaises(D.DispatchContractError) as caught:self.claim()
        self.assertEqual(caught.exception.reason,'automatic-replacement-exhausted')

    def test_success_addition_and_same_gate_release_are_monotonic(self):
        old={'cycle_id':'cyc','producer_id':'prod','completed':[{'node':'done','marker_digest':'a'}],
             'gates':[{'gate':'frame-review','status':'blocked','epoch':1,'raised_at':'t','artifact':'brief'}]}
        new={**old,'completed':old['completed']+[{'node':'sibling','marker_digest':'b'}],
             'gates':[{**old['gates'][0],'status':'proceed','answers':{'direction':'yes'}}]}
        self.assertTrue(R._reuse_preserved(old,new))
        self.assertFalse(R._reuse_preserved(old,{**new,'completed':[]}))
        self.assertFalse(R._reuse_preserved(old,{**new,'gates':[{**new['gates'][0],'epoch':2}]}))
        self.assertFalse(R._reuse_preserved(new,{**new,'gates':[{**new['gates'][0],'answers':{'direction':'no'}}]}))

    def test_gate_authority_comes_from_journal_not_sidecar(self):
        import workflow_state as WS
        route={**self.route,'human_gate_bindings':[{'gate':'frame-review'}]}
        ledger=WS.WorkflowLedger(route['route_id'],route['route_hash'],jobs=self.jobs)
        ledger.journal_path.parent.mkdir(parents=True)
        def entry(state,evidence):return {'route_id':route['route_id'],'route_hash':route['route_hash'],
                                          'workflow_state':state,'evidence':evidence}
        raised=entry('BLOCKED_HUMAN_GATE',{'gate':'frame-review'})
        ledger.journal_path.write_text(json.dumps(raised)+'\n')
        self.assertEqual(R._gate_snapshot(self.jobs,route)[0]['status'],'blocked')
        released=entry('RUNNING',{'released_gate':'frame-review','decision':'proceed','answers':{'direction':'yes'}})
        with ledger.journal_path.open('a') as f:f.write(json.dumps(released)+'\n')
        self.assertEqual(R._gate_snapshot(self.jobs,route)[0]['status'],'proceed')
        for decision in ['revise','stop']:
            event=entry('CANCELLED',{'gate':'frame-review','abandon_reason':'operator-decision'}) if decision=='stop' else entry('RUNNING',{'released_gate':'frame-review','decision':'revise'})
            ledger.journal_path.write_text(json.dumps(raised)+'\n'+json.dumps(event)+'\n')
            with self.subTest(decision=decision),self.assertRaises(D.DispatchContractError):R._gate_snapshot(self.jobs,route)
        ledger.journal_path.write_text('{torn')
        with self.assertRaises(D.DispatchContractError):R._gate_snapshot(self.jobs,route)

    def test_registered_only_successor_resumes_original_transaction(self):
        record=self.claim()
        self.write({**self.meta,'attempt_id':record['replacement_attempt_id'],
                    'replacement_original_attempt_id':'att-source','note':'registered','launch_claimed':'0'},
                   'open',append=True)
        calls=[]
        def crashed_launcher(command,**kwargs):
            calls.append(command);return SimpleNamespace(returncode=75)
        with mock.patch.object(R,'_authorized'):
            result=R.advance(self.jobs,record['replacement_attempt_id'],run=crashed_launcher)
        self.assertEqual(len(calls),1)
        self.assertEqual(calls[0][calls[0].index('--attempt-id')+1],record['replacement_attempt_id'])
        self.assertEqual(result['reason'],'replacement-launch-pending')
        self.assertEqual(len(list((R._directory(self.jobs)/'claims').glob('*.json'))),1)

    def test_returned_headless_model_refusal_is_not_launch_pending(self):
        record = self.claim()
        source_before = R._rows(self.jobs.read_text().splitlines())['att-source']
        claim_path = R._record_path(self.jobs, record['family_id'])
        claim_before = claim_path.read_bytes()
        self.assertEqual(R.recovery_delivery_state(self.jobs, 'att-source'), 'accepted')
        # Older/noisy output must neither supply detail nor escape the diagnostic bound.
        output = ('check=failed\nreason=old-refusal\ndetail=old-detail\n'
                  + 'selection-noise\n' * 25 + HEADLESS_MODEL_REFUSAL)
        for stream in ('stdout', 'stderr'):
            with self.subTest(stream=stream):
                runner = mock.Mock(return_value=subprocess.CompletedProcess(
                    ['launcher'], 64, output if stream == 'stdout' else '',
                    output if stream == 'stderr' else ''))
                result = R.advance(self.jobs, 'att-source', run=runner,
                                   authority_check=lambda *_: True)
                runner.assert_called_once()
                command = runner.call_args.args[0]
                self.assertEqual(command[command.index('--attempt-id') + 1], record['replacement_attempt_id'])
                self.assertEqual((result['state'], result['reason'], result['launcher_exit']),
                                 ('needs-attention', 'headless-main-session-only-model', 64))
                self.assertEqual((result['source_attempt_id'], result['attempt_id'], result['node']),
                                 ('att-source', record['replacement_attempt_id'], 'frame'))
                self.assertEqual(result['record'], record)
                self.assertEqual(result['detail'],
                                 'model selected by profile:deep is interactive dispatch-depth-0 main-session only')
                combined = '\n'.join((output, '') if stream == 'stdout' else ('', output))
                self.assertEqual(result['launcher_diagnostic'], '\n'.join(combined.splitlines()[-20:]))
                self.assertIn('parent/controller', result['next_step'])
                self.assertIn('model-eligibility restriction', result['next_step'])
                self.assertIn('same replacement claim', result['next_step'])
                self.assertNotIn('pending', result['next_step'])
                self.assertNotIn('Retry', result['next_step'])
                self.assertNotIn('retry_when', result)
                self.assertNotIn('next_action', result)
                self.assertEqual(R.effective_attempts(self.jobs, {'att-source'}), ({'att-source'}, []))
                self.assertNotIn(record['replacement_attempt_id'], R._rows(self.jobs.read_text().splitlines()))
                self.assertEqual(R.recovery_delivery_state(self.jobs, 'att-source'), 'accepted')
                self.assertEqual(R._rows(self.jobs.read_text().splitlines())['att-source'], source_before)
                self.assertEqual(claim_path.read_bytes(), claim_before)

    def test_untyped_or_incomplete_launcher_result_remains_pending(self):
        cases = [
            ('no-registration', 0, ''),
            ('untyped-exit75', 75, 'launcher unavailable\n'),
            ('unstructured-exit64', 64, 'headless-main-session-only-model\n'),
            ('missing-check', 64, 'reason=headless-main-session-only-model\n'),
            ('missing-reason', 64, 'check=failed\ndetail=incomplete\n'),
            ('different-exit', 65, HEADLESS_MODEL_REFUSAL),
            ('success-exit', 0, HEADLESS_MODEL_REFUSAL),
            ('later-incomplete', 64, HEADLESS_MODEL_REFUSAL + 'check=failed\n'),
            ('later-success', 64, HEADLESS_MODEL_REFUSAL + 'check=ok\n'),
            ('later-unknown', 64, HEADLESS_MODEL_REFUSAL + 'check=\n'),
            ('different-reason', 64, 'check=failed\nreason=unknown-refusal\n'),
        ]
        record = self.claim()
        for name, exit_code, output in cases:
            with self.subTest(name=name):
                result = R.advance(self.jobs, 'att-source', authority_check=lambda *_: True,
                    run=lambda *args, **kwargs: subprocess.CompletedProcess(args[0], exit_code, output, ''))
                self.assertEqual((result['state'], result['reason'], result['launcher_exit']),
                                 ('needs-attention', 'replacement-launch-pending', exit_code))
                self.assertEqual(result['attempt_id'], record['replacement_attempt_id'])
                self.assertNotIn('detail', result)
                self.assertNotIn('next_step', result)
                self.assertEqual(R.effective_attempts(self.jobs, {'att-source'}), ({'att-source'}, []))
                self.assertNotIn(record['replacement_attempt_id'], R._rows(self.jobs.read_text().splitlines()))
                self.assertEqual(R.recovery_delivery_state(self.jobs, 'att-source'), 'accepted')

    def test_a_typed_wait_keeps_the_detail_its_error_already_carries(self):
        # An unreadable seat lineage names its record and cause; the receipt used to drop that detail.
        import dispatch_seat_handover as H
        self.claim()

        def unreadable(jobs, _aid, source):
            with mock.patch.object(H, '_readable_lineage_signature',
                                   side_effect=OSError('lineage-directory-changed')):
                return R.route_authority.require_known(None, source, jobs)
        result = R.advance(self.jobs, 'att-source', authority_check=unreadable,
                           run=lambda *_args, **_kwargs: self.fail('launched'))
        wait = R.route_authority.LINEAGE_UNREADABLE_WAIT
        self.assertEqual((result['state'], result['reason'], result['next_action'], result['retry_when']),
                         ('needs-attention', wait.reason, 'same-command', wait.retry_when), result)
        self.assertEqual(result['detail'], 'handover-unreadable:attempt att-source, registered parent parent: '
                                           'lineage-directory-changed')
        # A replacement wait that already carried its detail keeps that one value.
        waiting = R._completion_unobservable({'id': 'eval-spec'}, 'once the completion records read again')

        def unobservable(*_args):
            raise waiting
        result = R.advance(self.jobs, 'att-source', authority_check=unobservable,
                           run=lambda *_args, **_kwargs: self.fail('launched'))
        self.assertEqual((result['reason'], result['detail'], result['next_action'], result['retry_when']),
                         ('replacement-completion-unobservable', 'eval-spec', 'same-command',
                          'once the completion records read again'))

    def test_registered_successor_wins_over_launcher_refusal(self):
        record = self.claim()
        def register_then_refuse(command, **_kwargs):
            self._successor(record, self.meta, 'open', launch_started='1')
            return subprocess.CompletedProcess(command, 64, HEADLESS_MODEL_REFUSAL, '')
        runner = mock.Mock(side_effect=register_then_refuse)
        first = R.advance(self.jobs, 'att-source', run=runner, authority_check=lambda *_: True)
        replay = R.advance(self.jobs, 'att-source', run=runner, authority_check=lambda *_: True)
        for result in (first, replay):
            self.assertEqual((result['state'], result['attempt_id']),
                             ('running', record['replacement_attempt_id']))
            self.assertNotIn('launcher_exit', result)
        runner.assert_called_once()
        effective, lineage = R.effective_attempts(self.jobs, {'att-source'})
        self.assertEqual(effective, {record['replacement_attempt_id']})
        self.assertEqual(lineage[0]['replacement_attempt_id'], record['replacement_attempt_id'])

    # -- the controller reads the shared registry index, not a parse of its own --------------------
    def _controller_run(self):
        """A dead source and a finished bystander through claim, launch, re-read and delivery."""
        self.write({**self.meta, 'delivery_intent': '1'})
        self.write({**self.meta, 'attempt_id': 'att-plain', 'note': 'completed-marker', 'failure_class': 'pass',
                    'launch_outcome': 'spawned', 'launch_started': '1'}, append=True)
        both, commands, answers = {'att-source', 'att-plain'}, [], []

        def launcher(command, **_kwargs):
            commands.append(command)
            record = R._read(next((R._directory(self.jobs)/'claims').glob('*.json')))
            self._successor(record, self.meta, 'open', launch_started='1')
            return SimpleNamespace(returncode=0, stdout='', stderr='')

        def ask():
            answers.append(copy.deepcopy(R.advance_batch(
                self.jobs, both, authority_check=lambda *_: True, run=launcher)))
            answers.append([R.recovery_delivery_state(self.jobs, aid) for aid in sorted(both)])
            answers.append(sorted(R.verified_replacement_history(self.jobs, 'att-source')))

        answers.append([R.recovery_delivery_state(self.jobs, aid) for aid in sorted(both)])
        answers.append([copy.deepcopy(R.accept_terminal_delivery_duty(self.jobs, aid)) for aid in sorted(both)])
        ask()   # launches the one successor
        ask()   # finds it running
        lines = self.jobs.read_text().splitlines()
        D._atomic_registry_replace(self.jobs, [
            line.replace('\topen\t', '\tdone\t') + ',failure_class=pass,note=completed-marker'
            if '\topen\t' in line else line for line in lines])
        ask()   # and finished
        return answers, commands

    def _recorded(self):
        # The lineage sidecar holds inode numbers and times; every other file is a decision.
        return {str(path.relative_to(self.root)): path.read_bytes() for path in sorted(self.root.rglob('*'))
                if path.is_file() and path.name != 'jobs.log.lineage.json'}

    def test_shared_rows_give_the_same_answers_and_records_as_a_parse_of_its_own(self):
        import dispatch_registry_cache as cache
        with tempfile.TemporaryDirectory() as kept:
            shutil.copytree(self.root, Path(kept)/'root')
            with mock.patch.object(R, 'registry_rows', side_effect=lambda jobs: R._parse_rows(
                    Path(jobs).read_text().splitlines())):
                expected, expected_commands = self._controller_run()
            recorded = self._recorded()
            for path in self.root.iterdir():
                shutil.rmtree(path) if path.is_dir() else path.unlink()
            shutil.copytree(Path(kept)/'root', self.root, dirs_exist_ok=True)
        cache.clear_cache()
        answers, commands = self._controller_run()
        self.assertEqual(answers, expected)
        self.assertEqual(commands, expected_commands)
        self.assertEqual(self._recorded(), recorded)
        # What was compared is the whole write path: one claim, one launch, one projected successor.
        self.assertEqual(len(commands), 1)
        successor = commands[0][commands[0].index('--attempt-id') + 1]
        self.assertEqual(answers[-3][0], {'att-plain', successor})
        self.assertEqual([edge['replacement_attempt_id'] for edge in answers[-3][1]], [successor])
        self.assertTrue([name for name in recorded if '/claims/' in name])

    def test_the_controller_leaves_the_shared_rows_as_they_were(self):
        seen, real = [], R.registry_rows

        def watched(jobs):
            rows = real(jobs)
            if not any(rows is held for held, _ in seen):
                seen.append((rows, copy.deepcopy(rows)))
            return rows
        with mock.patch.object(R, 'registry_rows', side_effect=watched):
            self._controller_run()
        self.assertGreater(len(seen), 2)   # one per registry generation the run read
        for rows, before in seen:
            self.assertEqual(rows, before)
        self.assertEqual(R.registry_rows(self.jobs), R._parse_rows(self.jobs.read_text().splitlines()))

    def test_a_finished_attempt_is_answered_from_the_shared_rows_alone(self):
        self._controller_run()
        with mock.patch.object(R, '_rows', side_effect=AssertionError('took its own copy of the registry')):
            self.assertEqual(R.advance_batch(self.jobs, {'att-plain'}, authority_check=lambda *_: True),
                             ({'att-plain'}, [], []))
            self.assertIsNone(R.accept_terminal_delivery_duty(self.jobs, 'att-plain'))
            self.assertEqual(R.recovery_delivery_state(self.jobs, 'att-plain'), 'none')
            self.assertEqual(len(R.effective_attempts(self.jobs, {'att-source'})[1]), 1)

    def test_the_controller_sees_a_registry_written_between_two_calls(self):
        record = self.claim()
        successor = record['replacement_attempt_id']
        refused = lambda command, **_kw: SimpleNamespace(returncode=1, stdout='', stderr='')
        batch = lambda **kw: R.advance_batch(self.jobs, {'att-source'}, authority_check=lambda *_: True, **kw)
        effective, lineage, attention = batch(run=refused)
        self.assertEqual((effective, lineage, attention[0]['reason']),
                         ({'att-source'}, [], 'replacement-launch-pending'))
        no_launch = mock.Mock(side_effect=AssertionError('launched twice'))
        self._successor(record, self.meta, 'open', launch_started='1')          # appended in place
        effective, lineage, attention = batch(run=no_launch)
        self.assertEqual((effective, lineage[0]['replacement_attempt_id'], attention), ({successor}, successor, []))
        kept = [line for line in self.jobs.read_text().splitlines() if successor not in line.split('attempt_id=')[1]]
        D._atomic_registry_replace(self.jobs, kept)                              # replaced by a new file
        self.assertEqual(R.effective_attempts(self.jobs, {'att-source'}), ({'att-source'}, []))
        self.assertEqual(R._advance(self.jobs, successor), {
            'state': 'unavailable', 'reason': 'replacement-source-missing'})

    def test_slow_launcher_is_named_and_the_same_attempt_relaunches(self):
        import dispatch_lifecycle as L
        seen=[]
        def slow(command,**kwargs):
            seen.append((command,kwargs['timeout']))
            raise subprocess.TimeoutExpired(command,kwargs['timeout'],output='waiting on disk',stderr=b'')
        with mock.patch.object(R,'_authorized'), \
             mock.patch('dispatch_lifecycle.reconcile_launch_lifecycle',
                        return_value=SimpleNamespace(effective='detached')):
            first=R.advance(self.jobs,'att-source',run=slow)
        self.assertEqual(first['reason'],'replacement-launch-timeout')
        self.assertIn('waiting on disk',first['launcher_diagnostic'])
        self.assertEqual(seen[0][1],R.LAUNCHER_TIMEOUT_SECONDS)
        self.write({**self.meta,'attempt_id':first['attempt_id'],'replacement_original_attempt_id':'att-source',
                    'note':'registered','launch_claimed':'0'},'open',append=True)
        with mock.patch.object(R,'_authorized'), \
             mock.patch('dispatch_lifecycle.reconcile_launch_lifecycle',
                        return_value=SimpleNamespace(effective='detached')):
            R.advance(self.jobs,'att-source',run=slow)
        self.assertEqual(seen[1][0][seen[1][0].index('--attempt-id')+1],first['attempt_id'])

    def test_foreground_601_seconds_is_not_killed_by_detached_admission_budget(self):
        import dispatch_lifecycle as L
        seen=[]
        command=['wrapper','--launch-lifecycle','foreground-scoped','--foreground-timeout','3600']
        def finished(argv,**kw):
            seen.append(kw['timeout']);self.assertGreater(kw['timeout'],601)
            return SimpleNamespace(returncode=0,stdout='',stderr='')
        with mock.patch.object(R,'_command',return_value=command),mock.patch.object(R,'_authorized'):
            R.advance(self.jobs,'att-source',run=finished)
        self.assertEqual(seen,[600+3600+L.FORWARDED_TERMINATION_GRACE])
        with mock.patch.object(L,'reconcile_launch_lifecycle',return_value=SimpleNamespace(effective='detached')):
            self.assertEqual(R._launcher_budget(['wrapper','--launch-lifecycle=detached'],self.meta),(False,600))

    def test_foreground_launch_uses_existing_forwarder_and_claimed_timeout_never_relaunches(self):
        import dispatch_lifecycle as L
        record=self.claim();aid=record['replacement_attempt_id']
        command=['wrapper','--launch-lifecycle','foreground-scoped','--foreground-timeout','3600']
        def interrupted(*args,**kw):
            self.assertTrue(kw['terminate_on_timeout'])
            self._successor(record,self.meta,'open')
            return L.ForwardedRun(0,'','',15,True,True)
        with mock.patch.object(R,'_command',return_value=command),mock.patch.object(R,'_authorized'), \
             mock.patch.object(L,'run_forwarding_termination',side_effect=interrupted) as forward:
            result=R.advance(self.jobs,'att-source')
            self.assertEqual(result['reason'],'replacement-launch-timeout')
            self.assertTrue(result['cleanup_incomplete'])
            replay=R.advance(self.jobs,'att-source')
            self.assertEqual((replay['state'],replay['attempt_id']),('running',aid))
            self.assertEqual(forward.call_count,1)

    def test_post_exit_output_cleanup_is_explicit_and_preserves_exact_streams(self):
        import dispatch_lifecycle as L
        record=self.claim()
        command=['wrapper','--launch-lifecycle','foreground-scoped','--foreground-timeout','3600']
        stdout='check=ok\nterminal_verdict=PASS\n'
        stderr='fixture-stderr\n'
        def incomplete(*_args,**_kwargs):
            self._successor(record,self.meta,'open')
            return L.ForwardedRun(0,stdout,stderr,cleanup_incomplete=True)
        with mock.patch.object(R,'_command',return_value=command),mock.patch.object(R,'_authorized'), \
             mock.patch.object(L,'run_forwarding_termination',side_effect=incomplete) as forward:
            result=R.advance(self.jobs,'att-source')
            self.assertEqual(result['state'],'needs-attention')
            self.assertEqual(result['reason'],'replacement-launch-output-incomplete',result)
            self.assertTrue(result['cleanup_incomplete'])
            self.assertEqual(result['launcher_stdout'],stdout)
            self.assertEqual(result['launcher_stderr'],stderr)
            replay=R.advance(self.jobs,'att-source')
            self.assertEqual(replay['state'],'running')
            self.assertEqual(forward.call_count,1)

    def test_soft_gate_uses_sealed_profile_policy_and_preserves_unknown_all_gated(self):
        capacity=R._capacity_reader()
        self.route['dispatch_allocation']={'strategy':'balanced','window':30,'usage_gate_used_percent':85,
                                          'harness_order':['claude','codex','opencode']}
        self.route['nodes']=[{'id':'frame','harness_policy':{'primary':['claude','codex'],
                             'relief':[],'last_resort':[],'promote_relief_below':0}}]
        source={**self.meta,'harness':'claude'}
        def report(claude,codex):return {'scores':{'claude':claude,'codex':codex,'opencode':None},
                                        'sources':{'claude':'taps','codex':'fixture','opencode':'unknown'}}
        with mock.patch.object(R,'_capacity_reader',return_value=capacity), \
             mock.patch('dispatch_capacity_evidence.harness_hold',return_value=None), \
             mock.patch('dispatch_capacity_evidence.usage_states',return_value=dict.fromkeys(['claude','codex','opencode'],'ok')), \
             mock.patch.object(capacity,'capacity_report',return_value=report(1,80)):
            hold=R._capacity_hold(self.jobs,source)
            self.assertEqual((hold['label'],hold['headroom'],hold['usage_gate_used_percent']),('allocation-usage-gate',1,85))
            self.write(source);before=self.jobs.read_bytes()
            with mock.patch.object(R,'_authorized'),mock.patch.object(R,'claim') as claim:
                result=R.advance(self.jobs,'att-source',run=mock.Mock(side_effect=AssertionError('spawn')))
            self.assertEqual(result['reason'],'replacement-capacity-wait');claim.assert_not_called()
            self.assertEqual(self.jobs.read_bytes(),before)
            for scores in (report(None,80),report(10,1)):
                with mock.patch.object(capacity,'capacity_report',return_value=scores):
                    self.assertIsNone(R._capacity_hold(self.jobs,source))
            self.route['nodes'][0]['harness_policy']['primary']=['claude']
            with mock.patch.object(capacity,'capacity_report',return_value=report(1,80)):
                self.assertIsNone(R._capacity_hold(self.jobs,source))

    def test_a_sealed_pin_moves_only_for_a_real_limit_and_an_unpinned_gate_says_when_it_lifts(self):
        # BC rt-96bab699 (`--pin owner=codex --pin worker=codex`): an owner replacement after
        # `correct` was held by the soft allocation gate, although the route's first launch
        # started on the pin with the same headroom.
        capacity=R._capacity_reader()
        policy={'primary':['claude','codex'],'relief':[],'last_resort':[],'promote_relief_below':0}
        self.route['dispatch_allocation']={'strategy':'balanced','window':30,'usage_gate_used_percent':85,
                                          'harness_order':['claude','codex','opencode']}
        self.route['owner_harness_policy']=policy
        self.route['nodes']=[{'id':'test','harness_policy':policy}]
        owner={**self.meta,'worker_type':'owner','route_node':'','harness':'codex'}
        stage={**self.meta,'worker_type':'stage','route_node':'test','dispatch_depth':'2','harness':'codex'}
        report={'scores':{'claude':80,'codex':10,'opencode':None},
                'sources':{'claude':'taps','codex':'live','opencode':'unknown'}}
        limited={'until_epoch':4102444800,'label':'2100-01-01T00:00:00Z'}
        with mock.patch.object(R,'_capacity_reader',return_value=capacity), \
             mock.patch('dispatch_capacity_evidence.usage_states',return_value=dict.fromkeys(['claude','codex','opencode'],'ok')), \
             mock.patch.object(capacity,'capacity_report',return_value=report), \
             mock.patch.object(capacity,'gate_release_epoch',return_value=None):
            with mock.patch('dispatch_capacity_evidence.harness_hold',return_value=None):
                for source in (stage,):
                    hold=R._capacity_hold(self.jobs,source)
                    self.assertEqual((hold['label'],hold['until_epoch'],hold['usage_gate_used_percent']),
                                     ('allocation-usage-gate',None,85))
                    self.assertNotIn('retry_at',R._capacity_wait(self.jobs,'att-source',source))
                self.route['selection_pins']={'owner':{'harness':'codex'},'worker':{'harness':'codex'}}
                for source in (owner,stage):                 # the pin starts despite the soft gate
                    self.assertIsNone(R._capacity_hold(self.jobs,source))
                self.route['selection_pins']={'owner':{'harness':'claude'}}
                self.assertIsNone(R._capacity_hold(self.jobs,owner))  # the ordinary selector honours the Claude pin
            self.route['selection_pins']={'owner':{'harness':'codex'},'worker':{'harness':'codex'}}
            with mock.patch('dispatch_capacity_evidence.harness_hold',return_value=limited):
                for source in (owner,stage):                 # a real usage limit still holds the pin
                    self.assertEqual(R._capacity_hold(self.jobs,source),limited)
            del self.route['selection_pins']
            with mock.patch('dispatch_capacity_evidence.harness_hold',return_value=None), \
                 mock.patch.object(capacity,'gate_release_epoch',return_value=4102444800) as release:
                self.assertIsNone(R._capacity_hold(self.jobs,owner))
                self.assertEqual(R._capacity_hold(self.jobs,stage)['until_epoch'],4102444800)
                release.assert_called_with('codex','live',usage_gate_used_percent=85)
                self.assertEqual(R._capacity_wait(self.jobs,'att-source',stage)['retry_at'],'2100-01-01T00:00:00Z')

    def test_an_io_failure_keeps_its_cause(self):
        with mock.patch.object(R,'_authorized'),mock.patch.object(R,'claim',side_effect=OSError('disk gone')):
            result=R.advance(self.jobs,'att-source',run=mock.Mock())
        self.assertEqual(result['reason'],'replacement-observation-unavailable')
        self.assertEqual(result['detail'],'OSError: disk gone')

    def test_concurrent_actual_spawn_releases_one_fenced_process(self):
        record=self.claim();aid=record['replacement_attempt_id']
        source=R._rows(self.jobs.read_text().splitlines())['att-source'][1]
        replay=R.launch_input(self.jobs,'att-source',source)
        args=SimpleNamespace(**vars(self.args));args.attempt_id=aid
        args.replacement_input_argv=R._replacement_argv(record,source,replay)
        candidate={**self.meta,'attempt_id':aid,'automatic_retry_of':'att-source'}
        for key in ('note','failure_class','launch_outcome'):candidate.pop(key,None)
        candidate.update(D.parse_registry_metadata(R.seal_launch_input(args,'codex','the raw task')))
        row='now\topen\t'+str(self.root)+'\t'+str(self.root)+'\ttask\t'+','.join(k+'='+v for k,v in candidate.items())
        self.assertTrue(D.claim_attempt_row(self.jobs,aid,row,launch=False))
        counter=self.root/'spawned';children=[]
        def spawn(fd):
            child=subprocess.Popen([sys.executable,str(Path(__file__).with_name('launch-fence.py')),
                    '--parent-pid',str(os.getpid()),'--gate-fd',str(fd),'--',sys.executable,'-c',
                    'from pathlib import Path; Path('+repr(str(counter))+').open("a").write("started\\n")'],
                    pass_fds=(fd,),start_new_session=True)
            children.append(child);return child
        def attempt(_):
            try:return D.spawn_claimed_attempt(self.jobs,aid,parent_binding=None,spawn=spawn,
                        launch_metadata={'launch_lifecycle':'detached'})
            except D.DispatchContractError:return None
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(attempt,range(12)))
        for child in children:child.wait(timeout=10)
        self.assertEqual(len(children),1)
        self.assertEqual(counter.read_text().splitlines(),['started'])
        self.assertEqual(R._rows(self.jobs.read_text().splitlines())['att-source'][1]['note'],'dead-exact-pid')

    def test_quick_and_advanced_owner_route_lookup(self):
        current=self.root/'current.json';current.write_text(json.dumps(self.route))
        self.route_mock.stop()
        with patch_split(D,'_route_module',return_value=SimpleNamespace(verify_route=lambda route:None)):
            with mock.patch('owner_route_binding.resolve_owner_route_lifecycle',return_value=(None,None)):
                path,_=R._route(self.jobs,'att-source',{**self.meta,'worker_type':'owner','route_file':str(self.path)})
                self.assertEqual(path,self.path)
            with mock.patch('owner_route_binding.resolve_owner_route_lifecycle',return_value=(SimpleNamespace(route_file=str(current)),None)):
                path,_=R._route(self.jobs,'att-source',{**self.meta,'worker_type':'owner','owner_route_file':str(self.path)})
                self.assertEqual(path,current)

    def test_default_tuple_and_option_order_are_normalized_for_replay(self):
        args=SimpleNamespace(attempt_id='att-defaults',jobs_path=self.jobs,worktree=str(self.root),
                  route_id='rt-test',route_node='frame',parent_session_id='parent',sandbox='workspace-write',
                  replacement_input_argv=['--start','--slug','task','--route-file',str(self.path)])
        fragment=R.seal_launch_input(args,'codex','task')
        source={**self.meta,'attempt_id':args.attempt_id,'route_file':str(self.path),**D.parse_registry_metadata(fragment)}
        replay=R.launch_input(self.jobs,args.attempt_id,source)
        record={'route_file':str(self.path),'route_id':'rt-test','route_hash':'sha256:test',
                'replacement_attempt_id':'att-defaults-new','original_attempt_id':args.attempt_id}
        argv=R._replacement_argv(record,source,replay)
        args.attempt_id=record['replacement_attempt_id'];args.replacement_input_argv=argv
        fragment=R.seal_launch_input(args,'codex','task')
        candidate=R.launch_input(self.jobs,args.attempt_id,D.parse_registry_metadata(fragment))
        self.assertEqual(candidate['argv'],argv)
        self.assertEqual(candidate['resolved'],replay['resolved'])

    def test_config_permission_escalation_changes_sealed_authority(self):
        args=SimpleNamespace(**vars(self.args));args.attempt_id='att-permission';args.permission_mode='config'
        args.resolved_permission_posture={'mode':'allowlist','mode_flag':'acceptEdits',
                 'allowed_tools':['Read'],'inherited_default_mode':'default','reason':'config'}
        fragment=R.seal_launch_input(args,'claude','task')
        original=R.launch_input(self.jobs,args.attempt_id,D.parse_registry_metadata(fragment))
        args.resolved_permission_posture['reason']='diagnostic-only'
        self.assertEqual(R.seal_launch_input(args,'claude','task'),fragment)
        args.resolved_permission_posture.update(mode='bypass',mode_flag='bypassPermissions')
        with self.assertRaises(D.DispatchContractError):R.seal_launch_input(args,'claude','task')
        source={**self.meta,'attempt_id':'att-permission','harness':'claude',
                **D.parse_registry_metadata(fragment)}
        self.write(source)
        record=R.claim(self.jobs,'att-permission')
        args.attempt_id=record['replacement_attempt_id']
        args.replacement_input_argv=R._replacement_argv(record,source,original)
        candidate_fragment=R.seal_launch_input(args,'claude','task')
        candidate=R.launch_input(self.jobs,args.attempt_id,D.parse_registry_metadata(candidate_fragment))
        self.assertEqual(original['resolved'],candidate['resolved'])
        self.assertNotEqual(original['applied_permissions'],candidate['applied_permissions'])
        metadata={**source,'attempt_id':args.attempt_id,'automatic_retry_of':'att-permission',
                  **D.parse_registry_metadata(candidate_fragment)}
        with self.assertRaises(D.DispatchContractError) as caught:
            R.admission(self.jobs,self.jobs.read_text().splitlines(),metadata)
        self.assertEqual(caught.exception.reason,'replacement-input-tuple-mismatch')
        self.assertIn('axis=adapter-permission', caught.exception.detail)
        self.assertIn('predecessor=', caught.exception.detail)
        self.assertIn('candidate=', caught.exception.detail)

    def test_opencode_v1_v2_actual_recorder_and_ordered_seal_round_trip(self):
        import opencode_runtime

        configs = (
            {"permission": {
                "read": "allow",
                "edit": {"*": "deny", "/approved/**": "allow"},
                "external_directory": {"*": "deny", "/approved/**": "allow"},
            }, "agent": {"build": {"permission": {
                "edit": {"*": "deny", "/approved/private/**": "allow"},
            }}}},
            {"permissions": [
                {"action": "read", "resource": "*", "effect": "allow"},
                {"action": "edit", "resource": "*", "effect": "deny"},
                {"action": "edit", "resource": "/approved/**", "effect": "allow"},
                {"action": "external_directory", "resource": "*", "effect": "deny"},
                {"action": "external_directory", "resource": "/approved/**", "effect": "allow"},
            ], "agents": {"build": {"permissions": [
                {"action": "edit", "resource": "*", "effect": "deny"},
                {"action": "edit", "resource": "/approved/private/**", "effect": "allow"},
            ]}}},
        )
        sealed = []
        for index, config in enumerate(configs):
            aid = f"att-opencode-policy-{index}"
            args = SimpleNamespace(**vars(self.args))
            args.attempt_id = aid
            args.agent = "build"
            args.opencode_config_content = json.dumps(config, separators=(",", ":"))
            args.replacement_input_argv = ["--start", "--attempt-id", aid,
                                           "--agent", args.agent, "--prompt-text", "the raw task"]
            fragment = R.seal_launch_input(args, "opencode", "the raw task")
            value = R.launch_input(self.jobs, aid, D.parse_registry_metadata(fragment))
            permission = value["applied_permissions"]["opencode_permission"]
            self.assertTrue(opencode_runtime.opencode_permission_ordered_view(permission))
            self.assertEqual(
                value["applied_permissions"]["opencode_selected_agent_permission"]["agent"],
                "build")
            sealed.append(value)
        before, after = sealed
        old_permission = before["applied_permissions"]["opencode_permission"]
        new_permission = after["applied_permissions"]["opencode_permission"]
        self.assertTrue(old_permission)
        self.assertTrue(new_permission)
        self.assertEqual(R.route_authority.granted_permissions(before["applied_permissions"]),
                         R.route_authority.granted_permissions(after["applied_permissions"]))
        self.assertEqual(R.route_authority._granted_permission_pair(
            {"harness": "opencode", "applied_permissions": before["applied_permissions"]},
            {"harness": "opencode", "applied_permissions": after["applied_permissions"]})[0],
            R.route_authority._granted_permission_pair(
                {"harness": "opencode", "applied_permissions": before["applied_permissions"]},
                {"harness": "opencode", "applied_permissions": after["applied_permissions"]})[1])

        changed_config = json.loads(json.dumps(configs[1]))
        changed_config["agents"]["build"]["permissions"][0]["effect"] = "allow"
        changed_args = SimpleNamespace(**vars(self.args))
        changed_args.attempt_id = "att-opencode-selected-agent-changed"
        changed_args.agent = "build"
        changed_args.opencode_config_content = json.dumps(changed_config, separators=(",", ":"))
        changed_args.replacement_input_argv = ["--start", "--attempt-id", changed_args.attempt_id,
                                               "--agent", changed_args.agent,
                                               "--prompt-text", "the raw task"]
        changed_fragment = R.seal_launch_input(changed_args, "opencode", "the raw task")
        changed = R.launch_input(self.jobs, changed_args.attempt_id,
                                 D.parse_registry_metadata(changed_fragment))
        self.assertEqual(
            opencode_runtime.opencode_permission_ordered_view(
                before["applied_permissions"]["opencode_permission"]),
            opencode_runtime.opencode_permission_ordered_view(
                changed["applied_permissions"]["opencode_permission"]))
        pair = R.route_authority._granted_permission_pair(
            {"harness": "opencode", "applied_permissions": before["applied_permissions"]},
            {"harness": "opencode", "applied_permissions": changed["applied_permissions"]})
        self.assertNotEqual(*pair)
        self.assertFalse(R.route_authority.same_sealed_work(before, changed))

        reordered = json.loads(json.dumps(before))
        edit = reordered["applied_permissions"]["opencode_permission"]["edit"]
        reordered["applied_permissions"]["opencode_permission"]["edit"] = dict(reversed(
            list(edit.items())))
        self.assertNotEqual(R._digest(before), R._digest(reordered))
        pair = R.route_authority._granted_permission_pair(
            {"harness": "opencode", "applied_permissions": before["applied_permissions"]},
            {"harness": "opencode", "applied_permissions": reordered["applied_permissions"]})
        self.assertNotEqual(*pair)

        historical = {"applied_permissions": {"opencode_permission": {
            "edit": {"*": "deny", "/approved/**": "allow"}, "read": "allow"}}}
        old_sorted_bytes = (json.dumps(historical, sort_keys=True, ensure_ascii=False,
                                       separators=(",", ":")) + "\n").encode()
        self.assertEqual(R._bytes(json.loads(old_sorted_bytes)), old_sorted_bytes)

        missing = {"harness": "opencode", "applied_permissions": {}}
        empty = {"harness": "opencode", "applied_permissions": {"opencode_permission": {}}}
        self.assertNotEqual(*R.route_authority._granted_permission_pair(missing, empty))

    def test_selected_permission_legacy_reseal_is_bounded_and_name_independent(self):
        def launch(attempt, agent, config):
            args = SimpleNamespace(**vars(self.args))
            args.attempt_id = attempt
            args.agent = agent
            args.opencode_config_content = json.dumps(config, separators=(",", ":"))
            args.replacement_input_argv = ["--start", "--attempt-id", attempt,
                                           "--agent", agent, "--prompt-text", "the raw task"]
            fragment = R.seal_launch_input(args, "opencode", "the raw task")
            return args, fragment

        def open_row(attempt):
            self.write({"attempt_id": attempt, "launch_claimed": "0",
                        "launch_started": "0"}, status="open", append=True)

        def remove_historical_selected_field(attempt):
            path = R._directory(self.jobs) / "inputs" / (attempt + ".json")
            record = json.loads(path.read_text(encoding="utf-8"))
            record["applied_permissions"].pop("opencode_selected_agent_permission", None)
            R._replace_record(path, record)

        same_policy = {"permission": {"bash": "ask", "edit": {"*": "deny"}}}
        rename_config = {"permission": {"read": "allow", "bash": "ask"},
                         "agent": {"build": same_policy, "builder": same_policy}}
        attempt = "att-selected-agent-reseal"
        _args, _fragment = launch(attempt, "build", rename_config)
        open_row(attempt)
        renamed_args, renamed_fragment = launch(attempt, "builder", rename_config)
        self.assertTrue(renamed_fragment)
        renamed = R.launch_input(self.jobs, attempt, D.parse_registry_metadata(renamed_fragment))
        self.assertEqual(renamed["applied_permissions"]["opencode_selected_agent_permission"]["agent"],
                         "builder")

        changed_config = json.loads(json.dumps(rename_config))
        changed_config["agent"]["builder"]["permission"]["bash"] = "allow"
        renamed_args.opencode_config_content = json.dumps(changed_config, separators=(",", ":"))
        with self.assertRaises(D.DispatchContractError):
            R.seal_launch_input(renamed_args, "opencode", "the raw task")

        # Old immutable input without the optional field admits a current
        # selected definition with no policy, without fabricating old rules.
        legacy_config = {"permission": {"read": "allow", "edit": {"*": "deny"}}}
        legacy_attempt = "att-selected-agent-legacy-empty"
        legacy_args, _legacy_fragment = launch(legacy_attempt, "build", legacy_config)
        open_row(legacy_attempt)
        remove_historical_selected_field(legacy_attempt)
        no_policy = {**legacy_config, "agent": {"build": {"mode": "primary"}}}
        self.assertTrue(launch(legacy_attempt, "build", no_policy)[1])

        # A candidate allow is checked against the sealed worktree even when
        # the historical selected-policy record is absent.
        bounded_attempt = "att-selected-agent-legacy-bounded"
        _bounded_args, _bounded_fragment = launch(bounded_attempt, "build", legacy_config)
        open_row(bounded_attempt)
        remove_historical_selected_field(bounded_attempt)
        inside = {**legacy_config, "agent": {"build": {"permission": {
            "edit": {str(self.root) + "/**": "allow"}}}}}
        self.assertTrue(launch(bounded_attempt, "build", inside)[1])

        outside_attempt = "att-selected-agent-legacy-outside"
        _outside_args, _outside_fragment = launch(outside_attempt, "build", legacy_config)
        open_row(outside_attempt)
        remove_historical_selected_field(outside_attempt)
        outside = {**legacy_config, "agent": {"build": {"permission": {
            "edit": {str(self.root.parent / "outside") + "/**": "allow"}}}}}
        with self.assertRaises(D.DispatchContractError):
            launch(outside_attempt, "build", outside)

    def test_equivalent_and_conflicting_opencode_policies_after_sealed_readback(self):
        cases = (
            ([("*", "deny"), ("/root/**", "deny")],
             [("/root/**", "deny"), ("*", "deny")], True),
            ([("*", "deny")],
             [("*", "deny"), ("/root/**", "allow"), ("*", "deny")], True),
            ([("*", "deny"), ("/root/**", "allow"), ("/root/private/**", "deny")],
             [("*", "deny"), ("/root/**", "allow")], False),
            ([("*", "deny"), ("/root/**", "allow")],
             [("/root/**", "allow"), ("*", "deny")], False),
        )
        for index, (legacy_rules, native_rules, equivalent) in enumerate(cases):
            with self.subTest(index=index, equivalent=equivalent):
                configs = ({"permission": {"edit": dict(legacy_rules)}}, {
                    "permissions": [{"action": "edit", "resource": resource, "effect": effect}
                                    for resource, effect in native_rules],
                })
                self.assertIsInstance(configs[1]["permissions"], list)
                self.assertNotIn("permission", configs[1])
                sealed = []
                for side, config in enumerate(configs):
                    args = SimpleNamespace(**vars(self.args))
                    args.attempt_id = f"att-equivalent-policy-{index}-{side}"
                    args.opencode_config_content = json.dumps(config)
                    args.replacement_input_argv = ["--start", "--attempt-id", args.attempt_id,
                                                   "--prompt-text", "the raw task"]
                    fragment = R.seal_launch_input(args, "opencode", "the raw task")
                    value = R.launch_input(self.jobs, args.attempt_id,
                                           D.parse_registry_metadata(fragment))
                    self.assertTrue(value["applied_permissions"]["opencode_permission"])
                    sealed.append(value)
                before, after = sealed
                grants = [R.route_authority.granted_permissions(value["applied_permissions"])
                          for value in sealed]
                self.assertEqual(grants[0] == grants[1], equivalent)
                # The same work/attempt with its grant projected by either config generation.
                candidate = {**before, "applied_permissions": after["applied_permissions"]}
                self.assertEqual(R.route_authority.same_sealed_work(before, candidate), equivalent)

    def test_replay_uses_raw_task_and_new_identity(self):
        record=self.claim();source=R._rows(self.jobs.read_text().splitlines())['att-source'][1]
        cmd=R._command(self.jobs,record,source,R.launch_input(self.jobs,'att-source',source))
        self.assertEqual(cmd[cmd.index('--attempt-id')+1],record['replacement_attempt_id'])
        self.assertEqual(cmd[cmd.index('--automatic-retry-of')+1],'att-source')
        self.assertNotIn('--prompt-text',cmd)
        self.assertEqual(Path(cmd[cmd.index('--prompt-file')+1]).read_text(),'the raw task')
        self.assertEqual(cmd.count('--start'),1)

    def test_automatic_replacement_preserves_later_round_recovery_guidance(self):
        brief = 'Recover the failed leg only.\n## Round protocol\nReview only the prior blocking findings.'
        (R._directory(self.jobs)/'inputs/att-source.json').unlink()
        with mock.patch.dict(os.environ, {'AGENT_DISPATCH_RETRY_BRIEF': brief}):
            self.assertIn(brief, R.recovery_instructions(self.args))
            self.meta.update(D.parse_registry_metadata(R.seal_launch_input(self.args, 'codex', 'the raw task')))
        self.write(self.meta)
        record = self.claim()
        source = R._rows(self.jobs.read_text().splitlines())['att-source'][1]
        replay = R.launch_input(self.jobs, 'att-source', source)
        self.assertEqual(replay['task'], 'the raw task')
        command = R._command(self.jobs, record, source, replay)
        self.assertEqual(Path(command[command.index('--prompt-file')+1]).read_text(), 'the raw task')
        successor = SimpleNamespace(**{**vars(self.args), 'attempt_id': record['replacement_attempt_id'],
                                      'automatic_retry_of': 'att-source', 'worker_type': 'stage',
                                      'replacement_input_argv': R._replacement_argv(record, source, replay)})
        del successor.replacement_retry_brief
        with mock.patch.dict(os.environ, {}, clear=True):
            guidance = R.recovery_instructions(successor)
        self.assertIn(brief, guidance)
        self.assertEqual(guidance.count('## Round protocol'), 1)
        fragment = R.seal_launch_input(successor, 'codex', 'the raw task')
        sealed = R.launch_input(self.jobs, successor.attempt_id, D.parse_registry_metadata(fragment))
        self.assertEqual(sealed['retry_brief'], brief)
        self.assertEqual(sealed['task'], 'the raw task')

    def test_unstarted_attempt_cannot_reseal_changed_recovery_guidance(self):
        self.args.replacement_retry_brief = 'Review only prior blocking findings.'
        (R._directory(self.jobs)/'inputs/att-source.json').unlink()
        R.seal_launch_input(self.args, 'codex', 'the raw task')
        self.args.replacement_retry_brief = 'Review a different scope.'
        with self.assertRaises(D.DispatchContractError):
            R.seal_launch_input(self.args, 'codex', 'the raw task')

    # SD106 writes retry_attempt_id on the original row only. These fixtures
    # deliberately retain that production shape, with no automatic_retry_of.
    def _legacy_real_route(self, name, parent=None):
        import route_lineage
        self.logical.stop()  # Exercise the real hash-verified family key.
        route = {'artifact_root': str(self.root), 'cwd': str(self.root),
                 'capability': 'autopilot-code', 'nodes': [], 'fixture_name': name}
        if parent is not None:
            route.update(continuation_contract_version=1,
                         source_route_id=parent['route_id'],
                         source_route_hash=parent['route_hash'])
        route['route_hash'] = route_identity.route_hash(route)
        route['route_id'] = route_identity.route_id_from_hash(route['route_hash'])
        path = route_lineage.canonical_route_path(self.root, route['route_id'])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(route))
        lineage = route_lineage.verified_route_lineage(route)
        self.assertEqual(lineage[0]['route_id'], route['route_id'])
        if parent is not None:
            self.assertEqual(lineage[1]['route_id'], parent['route_id'])
        return route, path

    def _legacy_row(self, aid, route, path, node='frame'):
        meta = {key: value for key, value in self.meta.items()
                if key != 'replacement_input_digest'}
        meta.update(attempt_id=aid, route_id=route['route_id'],
                    route_hash=route['route_hash'], route_file=str(path), route_node=node,
                    cancellation_quiescence_receipt=D.ATTEMPT_CANCELLATION_QUIESCENCE_RECEIPT,
                    quiescence_pgid_proof=D.GROUP_REAP_PROOF,
                    quiescence_descendant_proof=D.ATTEMPT_DESCENDANT_PROOF,
                    cancellation_receipt_digest='sha256:' + 'b' * 64)
        args = SimpleNamespace(attempt_id=aid, jobs_path=self.jobs,
                               worktree=str(self.root), route_id=route['route_id'],
                               route_node=node, replacement_input_argv=[
                                   '--start', '--attempt-id', aid, '--prompt-text', 'the raw task'])
        meta.update(D.parse_registry_metadata(R.seal_launch_input(args, 'codex', 'the raw task')))
        return meta

    def _legacy_recovery_id(self, meta):
        identity = {'source_route_id': meta['route_id'],
                    'source_route_hash': meta['route_hash'],
                    'node_or_group_leg': meta['route_node'],
                    'original_attempt_id': meta['attempt_id'],
                    'cancellation_receipt_digest': meta['cancellation_receipt_digest']}
        return 'rec-' + hashlib.sha256(json.dumps(
            identity, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()

    def _legacy_retry_claim(self, meta):
        # The row an existing SD-106 recovery claim left; its writer is retired,
        # and replacement still reads such rows as a spent budget.
        recovery = self._legacy_recovery_id(meta)
        claim = SimpleNamespace(recovery_id=recovery, retry_ordinal=1,
                                retry_attempt_id=D._stable_recovery_attempt_id(recovery))
        self.assertTrue(D.annotate_attempt_row(self.jobs, meta['attempt_id'], {
            'recovery_id': recovery, 'retry_ordinal': '1',
            'retry_attempt_id': claim.retry_attempt_id,
            'retry_claimed_at': '2026-09-01T00:00:00Z'}))
        return claim

    def _legacy_claimed_pair(self):
        route, path = self._legacy_real_route('legacy-root')
        original = self._legacy_row('att-legacy-original', route, path)
        self.write(original)
        first = self._legacy_retry_claim(original)
        original = R._rows(self.jobs.read_text().splitlines())[original['attempt_id']][1]
        target = self._legacy_row(first.retry_attempt_id, route, path)
        self.assertNotIn('automatic_retry_of', target)
        self.assertNotIn('retry_ordinal', target)
        self.write(target, append=True)
        R._route.return_value = (path, route)
        return route, path, original, target

    def _legacy_assert_exhausted(self, callback):
        before = self.jobs.read_text()
        with self.assertRaises(D.DispatchContractError) as caught:
            callback()
        self.assertEqual(caught.exception.reason, 'automatic-replacement-exhausted')
        self.assertEqual(self.jobs.read_text(), before)

    def test_sd106_stable_target_cannot_claim_automatic_replacement(self):
        _, _, original, target = self._legacy_claimed_pair()
        self._legacy_assert_exhausted(lambda: R.claim(self.jobs, target['attempt_id']))
        self.assertFalse((R._directory(self.jobs) / 'claims').exists())
        self.assertEqual(R._rows(self.jobs.read_text().splitlines())[original['attempt_id']][1]['note'],
                         'dead-exact-pid')

    def test_sd106_stable_target_cannot_admit_another_successor(self):
        _, _, _, target = self._legacy_claimed_pair()
        for predecessor_key in ('automatic_retry_of', 'prior_attempt_id'):
            with self.subTest(predecessor_key=predecessor_key):
                self._legacy_assert_exhausted(lambda: R.admission(
                    self.jobs, self.jobs.read_text().splitlines(),
                    {**target, 'attempt_id': 'att-second-retry', predecessor_key: target['attempt_id']}))

    def test_legacy_automatic_retry_still_protects_its_exact_predecessor(self):
        route, path = self._legacy_real_route('automatic-root')
        R._route.return_value = (path, route)
        original = self._legacy_row('att-auto-original', route, path)
        successor = {**self._legacy_row('att-auto-successor', route, path),
                     'automatic_retry_of': original['attempt_id'],
                     'note': 'dead-exit-1', 'failure_class': 'runtime'}
        self.write(original); self.write(successor, append=True)
        self.assertFalse(R.legacy_budget_exhausted(
            self.jobs, self.jobs.read_text().splitlines(), original, route=route))
        before = self.jobs.read_bytes()
        with self.assertRaises(D.DispatchContractError) as refused:
            R.claim(self.jobs, original['attempt_id'])
        self.assertEqual(refused.exception.reason, 'automatic-replacement-exhausted')
        self.assertEqual(self.jobs.read_bytes(), before)
        # A separate proven-dead successor continues; only duplicating the
        # exact original predecessor is refused, not its logical node count.
        current = self._legacy_row('att-current', route, path)
        self.write(current, append=True)
        self.assertEqual(R.claim(self.jobs, current['attempt_id'])['original_attempt_id'], current['attempt_id'])

    def test_automatic_retry_backlink_mismatch_fails_without_writes(self):
        route, path = self._legacy_real_route('automatic-negative')
        original = self._legacy_row('att-auto-original', route, path)
        successor = {**self._legacy_row('att-auto-successor', route, path),
                     'automatic_retry_of': original['attempt_id']}
        for change in ({'parent_sid': 'foreign'}, {'route_node': 'other-frame'},
                       {'route_hash': 'sha256:foreign'}):
            with self.subTest(change=change):
                self.write(original); self.write({**successor, **change}, append=True)
                before = self.jobs.read_bytes()
                with self.assertRaises(D.DispatchContractError) as caught:
                    R.legacy_budget_exhausted(self.jobs, before.decode().splitlines(),
                                              original, route=route)
                self.assertEqual(caught.exception.reason, 'replacement-legacy-budget-link-unproven')
                self.assertEqual(self.jobs.read_bytes(), before)

    def test_sd106_malformed_exact_backlink_fails_closed(self):
        route, _, original, target = self._legacy_claimed_pair()
        mutations = ({'retry_ordinal': '0'}, {'recovery_id': 'wrong-recovery'},
                     {'parent_sid': 'foreign-parent'}, {'route_node': 'foreign-node'})
        for mutation in mutations:
            with self.subTest(mutation=mutation):
                self.write({**original, **mutation}); self.write(target, append=True)
                before = self.jobs.read_text()
                with self.assertRaises(D.DispatchContractError) as caught:
                    R.legacy_budget_exhausted(self.jobs, before.splitlines(), target, route=route)
                self.assertEqual(caught.exception.reason, 'replacement-legacy-budget-link-unproven')
                self.assertEqual(self.jobs.read_text(), before)

    def test_sd106_duplicate_exact_backlink_fails_closed(self):
        route, _, original, target = self._legacy_claimed_pair()
        self.write({**original, 'attempt_id': 'att-duplicate-original'}, append=True)
        with self.assertRaises(D.DispatchContractError) as caught:
            R.legacy_budget_exhausted(self.jobs, self.jobs.read_text().splitlines(), target, route=route)
        self.assertEqual(caught.exception.reason, 'replacement-legacy-budget-ambiguous')

    def test_sd106_verified_continuation_same_node_is_exhausted(self):
        root, _, _, _ = self._legacy_claimed_pair()
        route, path = self._legacy_real_route('continuation', root)
        current = self._legacy_row('att-continuation-frame', route, path)
        self.write(current, append=True); R._route.return_value = (path, route)
        self.assertTrue(R.legacy_budget_exhausted(
            self.jobs, self.jobs.read_text().splitlines(), current, route=route))
        self._legacy_assert_exhausted(lambda: R.claim(self.jobs, current['attempt_id']))

    def test_sd106_other_node_in_verified_continuation_has_own_budget(self):
        root, _, _, _ = self._legacy_claimed_pair()
        route, path = self._legacy_real_route('other-node-continuation', root)
        current = self._legacy_row('att-other-node', route, path, node='other-frame')
        self.write(current, append=True); R._route.return_value = (path, route)
        self.assertFalse(R.legacy_budget_exhausted(
            self.jobs, self.jobs.read_text().splitlines(), current, route=route))
        self.assertEqual(R.claim(self.jobs, current['attempt_id'])['original_attempt_id'], current['attempt_id'])

    def test_sd106_same_named_node_on_other_root_has_own_budget(self):
        self._legacy_claimed_pair()
        route, path = self._legacy_real_route('unrelated-root')
        current = self._legacy_row('att-other-root', route, path)
        self.write(current, append=True); R._route.return_value = (path, route)
        self.assertFalse(R.legacy_budget_exhausted(
            self.jobs, self.jobs.read_text().splitlines(), current, route=route))
        self.assertEqual(R.claim(self.jobs, current['attempt_id'])['original_attempt_id'], current['attempt_id'])

    def test_sd106_attention_index_without_row_annotation_consumes_continuation_budget(self):
        # An SD-106 exhaustion that stopped after its first durable write left
        # only the by-source attention index; the source row carries nothing.
        root, path = self._legacy_real_route('attention-root')
        original = self._legacy_row('att-attention-original', root, path)
        self.write(original)
        R._once(self.jobs.parent / 'recovery-attention' / 'by-source'
                / (R._id(original['attempt_id']) + '.json'),
                {'original_attempt_id': original['attempt_id'],
                 'recovery_id': self._legacy_recovery_id(original)})
        self.assertNotIn('recovery_exhausted', self.jobs.read_text())
        route, path = self._legacy_real_route('attention-continuation', root)
        current = self._legacy_row('att-after-attention-crash', route, path)
        self.write(current, append=True); R._route.return_value = (path, route)
        self._legacy_assert_exhausted(lambda: R.claim(self.jobs, current['attempt_id']))

    def test_sd157_unresolved_reservation_protects_continuation(self):
        root, path = self._legacy_real_route('reservation-root')
        original = self._legacy_row('att-reserved-original', root, path)
        self.write(original); R._route.return_value = (path, root)
        real_once = R._once
        def crash_before_record(path, value):
            if path.parent.name == 'claims':
                raise RuntimeError('crash before family record')
            return real_once(path, value)
        with mock.patch.object(R, '_once', side_effect=crash_before_record):
            with self.assertRaisesRegex(RuntimeError, 'crash before'):
                R.claim(self.jobs, original['attempt_id'])
        self.assertIsNotNone(R.source_reservation(self.jobs, original['attempt_id']))
        self.assertNotIn('replacement_family_id', self.jobs.read_text())
        self.assertFalse(list((R._directory(self.jobs) / 'claims').glob('*.json')))
        route, path = self._legacy_real_route('reservation-continuation', root)
        current = self._legacy_row('att-after-reservation-crash', route, path)
        self.write(current, append=True); R._route.return_value = (path, route)
        with self.assertRaises(D.DispatchContractError) as refused:
            R.claim(self.jobs, current['attempt_id'])
        self.assertEqual(refused.exception.reason, 'replacement-legacy-budget-link-unproven')

    def test_unrelated_corrupt_historical_route_does_not_block_healthy_stream(self):
        _, foreign_path, _, _ = self._legacy_claimed_pair()
        foreign = json.loads(foreign_path.read_text()); foreign['fixture_name'] = 'tampered'
        foreign_path.write_text(json.dumps(foreign))
        route, path = self._legacy_real_route('healthy-other-root')
        current = self._legacy_row('att-healthy', route, path)
        self.write(current, append=True); R._route.return_value = (path, route)
        self.assertFalse(R.legacy_budget_exhausted(
            self.jobs, self.jobs.read_text().splitlines(), current, route=route))
        self.assertEqual(R.claim(self.jobs, current['attempt_id'])['original_attempt_id'], current['attempt_id'])


    # -- an owner that stopped BLOCKED at a human gate is waiting, not dead ------------
    GATE='full-run-authorization'
    OWNER_STAMP='2026-09-29T00:00:00Z'
    RAISED_AT='2026-09-29T01:00:00Z'

    def _parked_route(self,raiser_type=None):
        raiser={'id':'smoke','continuation':{'kind':'human-gate','gate':self.GATE}}
        if raiser_type:raiser['worker_type']=raiser_type
        self.route['nodes']=[raiser,{'id':'full-run','depends_on':['smoke']}]
        self.route['human_gate_bindings']=[{'gate':self.GATE,'node':'full-run','position':'entry'}]

    def _journal(self,*entries):
        import workflow_state as WS
        ledger=WS.WorkflowLedger(self.route['route_id'],self.route['route_hash'],jobs=self.jobs)
        ledger.journal_path.parent.mkdir(parents=True,exist_ok=True)
        with ledger.journal_path.open('a') as f:
            for state,evidence,at in entries:
                f.write(json.dumps({'workflow_state':state,'evidence':evidence,'at':at})+'\n')
        return ledger

    def _raise(self,at=None):return ('BLOCKED_HUMAN_GATE',{'gate':self.GATE,'artifact':'/tmp/gate.md'},at or self.RAISED_AT)
    def _proceed(self):return ('RUNNING',{'released_gate':self.GATE,'decision':'proceed'},'2026-09-29T02:00:00Z')

    def _parked_owner(self,*journal,raiser_type=None,**changes):
        self._parked_route(raiser_type)
        self.owner={**self.meta,'worker_type':'owner','launch_started':'1',
                    'note':'dead-worker-blocked','failure_class':'blocked',**changes}
        self.write(self.owner,stamp=self.OWNER_STAMP)
        self._journal(*journal)

    def test_parked_owner_at_blocked_gate_is_not_replaced(self):
        self._parked_owner(self._raise())
        found=R.owner_parked_gate(self.jobs,'att-source')
        self.assertEqual((found['gate'],found['status'],found['epoch'],found['gated_nodes']),(self.GATE,'blocked',1,['full-run']))
        with self.assertRaises(D.DispatchContractError) as caught:self.claim()
        self.assertEqual(caught.exception.reason,'replacement-not-silent-death')
        result=R.advance(self.jobs,'att-source',authority_check=lambda *_:True)
        self.assertEqual((result['state'],result['parked_gate']['gate']),('not-applicable',self.GATE))
        self.assertFalse((R._directory(self.jobs)/'claims').exists())

    def test_released_parked_owner_is_replaced_once_with_gate_proof(self):
        self._parked_owner(self._raise(),self._proceed())
        with mock.patch.object(R,'terminal_observation',return_value={'state':'valid','verdict':'BLOCKED'}):
            record=self.claim()
            self.assertEqual((record['proof']['parked_gate'],record['proof']['gate_epoch']),(self.GATE,1))
            self.assertEqual(self.claim(),record)
            lines=self.jobs.read_text().splitlines()
            R.validate_claim_source(self.jobs,lines,record)

    def test_parked_proof_requires_owner_raise_and_unstarted_gated_node(self):
        def completion():
            marker=D.dispatch_state_root(self.jobs)/'completion'/'rt-test'/'full-run.json'
            marker.parent.mkdir(parents=True);marker.write_text('{}')
        def stage_row():
            self.write({**self.meta,'attempt_id':'att-stage','route_node':'full-run','worker_type':'stage'},append=True)
        cases={
            'raise-before-owner-start':lambda:self._parked_owner(self._raise('2026-08-01T00:00:00Z')),
            'frame-raiser':lambda:self._parked_owner(self._raise(),raiser_type='frame'),
            'gated-node-completed':lambda:(self._parked_owner(self._raise()),completion()),
            'gated-node-started':lambda:(self._parked_owner(self._raise()),stage_row()),
            'ordinary-failure-note':lambda:self._parked_owner(self._raise(),note='dead-worker-fail'),
            'owner-still-open':lambda:self._parked_owner(self._raise()) or self.write(self.owner,'open',stamp=self.OWNER_STAMP),
        }
        for name,build in cases.items():
            with self.subTest(case=name):
                self.tearDown_case()
                build()
                self.assertIsNone(R.owner_parked_gate(self.jobs,'att-source'))
                with self.assertRaises(D.DispatchContractError):self.claim()

    def tearDown_case(self):
        import shutil
        for name in ('completion','rt-test'):
            shutil.rmtree(D.dispatch_state_root(self.jobs)/name,ignore_errors=True)
        for child in R._directory(self.jobs).iterdir():
            if child.name!='inputs':shutil.rmtree(child,ignore_errors=True)
        (self.jobs.parent/'recovery-attention').exists() and shutil.rmtree(self.jobs.parent/'recovery-attention')
        self.write(self.meta)

    def test_revise_or_stop_parked_owner_never_replaces(self):
        cases={'revise':('RUNNING',{'released_gate':self.GATE,'decision':'revise'},'2026-09-29T02:00:00Z'),
               'stop':('CANCELLED',{'gate':self.GATE,'abandon_reason':'operator-decision'},'2026-09-29T02:00:00Z')}
        for decision,event in cases.items():
            with self.subTest(decision=decision):
                self.tearDown_case()
                self._parked_owner(self._raise(),event)
                self.assertEqual(R.owner_parked_gate(self.jobs,'att-source')['status'],decision)
                self.assertEqual(R.advance(self.jobs,'att-source',authority_check=lambda *_:True)['state'],'not-applicable')
                with self.assertRaises(D.DispatchContractError):self.claim()
                self.assertFalse((R._directory(self.jobs)/'claims').exists())

    def test_parked_recovery_instructions_forbid_reraising_the_gate(self):
        self._parked_owner(self._raise(),self._proceed())
        with mock.patch.object(R,'terminal_observation',return_value={'state':'valid','verdict':'BLOCKED'}):record=self.claim()
        text=R.recovery_instructions(SimpleNamespace(automatic_retry_of='att-source',worker_type='owner',
                                     jobs_path=self.jobs,attempt_id=record['replacement_attempt_id']))
        for expected in (f'Do not raise {self.GATE} again','await-release','--max 0','--answers-out',R.CONTINUATION_WAIT_NOTE):
            self.assertIn(expected,text)

    def test_every_replacement_owner_is_told_to_wait_live_at_a_later_gate(self):
        def parked_record():
            self._parked_owner(self._raise(),self._proceed())
            with mock.patch.object(R,'terminal_observation',return_value={'state':'valid','verdict':'BLOCKED'}):return self.claim()
        def silent_record():
            self.write({**self.meta,'worker_type':'owner'});return self.claim()
        for name,build,parked in (('parked-original',parked_record,True),('silent-death-original',silent_record,False)):
            with self.subTest(origin=name):
                self.tearDown_case()
                record=build()
                args=SimpleNamespace(automatic_retry_of='att-source',worker_type='owner',jobs_path=self.jobs,
                                     attempt_id=record['replacement_attempt_id'])
                text=R.recovery_instructions(args)
                for expected in (R.CONTINUATION_WAIT_NOTE,'await-release','do not end the turn at the gate',
                                 'Verified recovery context','report any second failure as needs-attention'):
                    self.assertIn(expected,text)
                self.assertEqual('Do not raise' in text,parked)
                self.assertEqual(R.recovery_instructions(SimpleNamespace(**{**vars(args),'worker_type':'stage'})),'')

    def _passed_owner(self,*journal,owner_executed=True,**changes):
        """An owner whose terminal result was PASS while the gate it should have waited at is raised."""
        self._parked_route()
        if owner_executed:
            self.route['nodes'][1].update(kind='capability-owner',unit='_kernel/owner',dispatch_depth=1,terminal=True)
        self.owner={**self.meta,'worker_type':'owner','launch_started':'1',
                    'note':'completed-supervisor','failure_class':'pass',
                    'workflow_completion':'runtime-v1',**changes}
        self.write(self.owner,stamp=self.OWNER_STAMP)
        self._journal(*journal)

    def test_a_passed_owner_before_its_own_gated_operation_is_recognised_as_waiting_and_never_replaced(self):
        for name,journal,status in (('raised-unreleased',(self._raise(),),'blocked'),
                                    ('released',(self._raise(),self._proceed()),'proceed'),
                                    ('revise',(self._raise(),('RUNNING',{'released_gate':self.GATE,'decision':'revise'},'2026-09-29T02:00:00Z')),'revise'),
                                    ('stop',(self._raise(),('CANCELLED',{'gate':self.GATE,'abandon_reason':'operator-decision'},'2026-09-29T02:00:00Z')),'stop')):
            with self.subTest(case=name):
                self.tearDown_case()
                self._passed_owner(*journal)
                found=R.owner_parked_gate(self.jobs,'att-source')
                self.assertEqual((found['gate'],found['status'],found['gated_nodes']),(self.GATE,status,['full-run']))
                # a passed owner is never a death: no claim, no replacement, whatever the gate says
                self.assertIsNone(R.death_kind(self.write_fields(),self.owner,jobs=self.jobs))
                with self.assertRaises(D.DispatchContractError):self.claim()
                self.assertEqual(R.advance(self.jobs,'att-source',authority_check=lambda *_:True)['state'],'not-applicable')
                self.assertFalse((R._directory(self.jobs)/'claims').exists())

    def write_fields(self):
        return self.jobs.read_text().splitlines()[-1].split('\t')

    def test_a_passed_owner_with_no_owner_executed_gated_node_is_not_a_park(self):
        self._passed_owner(self._raise(),owner_executed=False)
        self.assertIsNone(R.owner_parked_gate(self.jobs,'att-source'))

    def test_a_passed_owner_whose_gate_was_never_raised_is_not_a_park(self):
        self._passed_owner()
        self.assertIsNone(R.owner_parked_gate(self.jobs,'att-source'))

    def test_owner_parked_gate_is_read_only(self):
        self._parked_owner(self._raise(),self._proceed())
        def snapshot():return (self.jobs.read_bytes(),sorted(p.relative_to(self.root).as_posix() for p in self.root.rglob('*')))
        before=snapshot()
        self.assertEqual(R.owner_parked_gate(self.jobs,'att-source')['status'],'proceed')
        self.assertEqual(snapshot(),before)
        self.assertFalse(any(p.name=='state.json' for p in self.root.rglob('*')))

    def test_first_automatic_retry_is_admitted_at_spawn_with_its_own_row(self):
        route,path=self._legacy_real_route('spawn-self')
        R._route.return_value=(path,route)
        original={**self._legacy_row('att-f-original',route,path),'note':'dead-invalid-envelope'}
        retry={**self._legacy_row('att-f-retry',route,path),'automatic_retry_of':'att-f-original'}
        self.write(original);before=self.jobs.read_text().splitlines()
        self.assertIsNone(R.admission(self.jobs,before,retry))    # registration: own row not yet present
        row='now\topen\t'+str(self.root)+'\t'+str(self.root)+'\ttask\t'+','.join(k+'='+v for k,v in retry.items())
        self.assertTrue(D.claim_attempt_row(self.jobs,retry['attempt_id'],row,launch=False))
        registered=self.jobs.read_text().splitlines()
        self.assertIsNone(R.admission(self.jobs,registered,retry))
        second={**retry,'attempt_id':'att-f-second'}
        self.assertIsNone(R.admission(self.jobs,registered,second))  # neither candidate has claimed a launch
        self.assertTrue(D.claim_attempt_row(self.jobs,retry['attempt_id'],row,launch=True))
        spawned=self.jobs.read_text().splitlines()
        self.assertEqual(R._rows(spawned)[retry['attempt_id']][1]['launch_claimed'],'1')
        self.assertIsNone(R.admission(self.jobs,spawned,retry))   # spawn: own claimed row is admitted
        with self.assertRaises(D.DispatchContractError) as caught:R.admission(self.jobs,spawned,second)
        self.assertEqual(caught.exception.reason,'retry-already-claimed')

    def _sr_child_retry(self, **successor_changes):
        # Real owner rows bind through owner_route_*, not the child's route_id.
        self.meta.update(worker_type='owner', route_id='', route_hash='', route_node='',
                         owner_route_file=str(self.path), owner_route_id='rt-test',
                         owner_route_hash='sha256:test')
        self._owner()
        owner=R._rows(self.jobs.read_text().splitlines())['att-source'][1]
        successor=self._successor(self.claim(), owner, status='open', launch_started='1',
                                  **successor_changes)
        child={
            'attempt_schema_version':'2', 'dispatch_depth':'2', 'transport':'headless',
            'execution_surface':'registered-headless', 'registered_worker':'1',
            'fallback_hop':'same-harness-headless', 'worker_type':'stage', 'harness':'codex',
            'attempt_id':'att-child', 'parent_attempt_id':'att-source',
            'route_id':'rt-test', 'route_hash':'sha256:test', 'route_node':'execute',
            'note':'dead-parent-terminated', 'failure_class':'runtime',
            'launch_started':'1',
        }
        self.write(child, append=True)
        candidate={k:v for k,v in child.items() if k not in {'note','failure_class','launch_started'}}
        candidate.update(attempt_id='att-child-next', automatic_retry_of='att-child',
                         parent_attempt_id=successor['attempt_id'])
        return child, candidate, successor

    def _sr_retry_admission(self, candidate):
        before=self.jobs.read_bytes()
        try:
            return D._automatic_retry_admission(
                self.jobs.read_text().splitlines(), candidate, jobs=self.jobs)
        finally:
            self.assertEqual(self.jobs.read_bytes(), before)

    def test_sr_child_retry_registers_once_under_launched_owner_successor(self):
        child, candidate, _=self._sr_child_retry()
        before=self.jobs.read_bytes()
        claims={p:p.read_bytes() for p in R._directory(self.jobs).rglob('*.json')}
        # The real registration boundary holds the jobs lock during lineage reads.
        row='now\topen\t'+str(self.root)+'\t'+str(self.root)+'\tchild-next\t'+','.join(
            k+'='+v for k,v in candidate.items())
        self.assertTrue(D.claim_attempt_row(self.jobs, candidate['attempt_id'], row, launch=True))
        self.assertFalse(D.claim_attempt_row(self.jobs, candidate['attempt_id'], row, launch=True))
        self.assertTrue(self.jobs.read_bytes().startswith(before))
        self.assertEqual({p:p.read_bytes() for p in claims}, claims)
        with self.assertRaises(D.DispatchContractError) as caught:
            self._sr_retry_admission({**candidate, 'attempt_id':'att-child-duplicate'})
        self.assertEqual(caught.exception.reason, 'retry-already-claimed')

    def _one_shot_owners(self, successor):
        """Both owners launched on the route's own `one-shot` node: the route is on their
        rows, with no launch binding (a `solo` route at quick or with declared reviews)."""
        self.route['nodes']=[{'id':'one-shot','worker_type':'owner','unit':'_kernel/owner','dispatch_depth':1}]
        self.path.write_text(json.dumps(self.route))
        rows=R._rows(self.jobs.read_text().splitlines())
        for aid in ('att-source', successor['attempt_id']):
            fields, meta=rows[aid]
            fields[5]=','.join(k+'='+v for k,v in {
                **{k:v for k,v in meta.items() if not k.startswith('owner_route_')},
                'route_file':str(self.path), 'route_id':'rt-test', 'route_hash':'sha256:test',
                'route_node':'one-shot'}.items())
        self.jobs.write_text(''.join('\t'.join(fields)+'\n' for fields,_ in rows.values()))

    def test_a_restarted_one_shot_owner_starts_the_review_the_reboot_ended_and_the_next_stage(self):
        # 2026-12-22, rt-e0b73ae3706b37fa: a reboot ended the owner and its running review. The
        # replacement owner finished the work, and its start of that review was refused as
        # `retry-predecessor-binding-mismatch`: only a launch binding was read as an owner's route.
        _, candidate, successor=self._sr_child_retry()
        self._one_shot_owners(successor)
        original=self.jobs.read_bytes()
        for changes in ({'parent_attempt_id':'att-unrelated'}, {'route_node':'test'},
                        {'route_hash':'sha256:other'}, {'route_id':'rt-other'}):
            with self.subTest(changes=changes), self.assertRaises(D.DispatchContractError) as caught:
                self._sr_retry_admission({**candidate, **changes})
            self.assertEqual(caught.exception.reason, 'retry-predecessor-binding-mismatch')
        # A row whose route file no longer holds that route proves no relation.
        self.path.write_text(json.dumps({**self.route, 'route_hash':'sha256:rewritten'}))
        with self.assertRaises(D.DispatchContractError):
            self._sr_retry_admission(candidate)
        self.path.write_text(json.dumps(self.route))
        self.assertEqual(self.jobs.read_bytes(), original)
        following={k:v for k,v in candidate.items() if k!='automatic_retry_of'}
        following.update(attempt_id='att-following', route_node='test')
        for meta in (candidate, following):
            row='now\topen\t'+str(self.root)+'\t'+str(self.root)+'\t'+meta['route_node']+'\t'+','.join(
                k+'='+v for k,v in meta.items())
            self.assertTrue(D.claim_attempt_row(self.jobs, meta['attempt_id'], row, launch=True))
            self.assertEqual(R._rows(self.jobs.read_text().splitlines())[meta['attempt_id']][1]['launch_claimed'], '1')

    def test_sr_child_retry_keeps_same_parent_and_follows_multiple_owner_generations(self):
        child, candidate, successor=self._sr_child_retry()
        self._sr_retry_admission({**candidate, 'parent_attempt_id':child['parent_attempt_id']})
        source=self._die(successor, note='dead-exact-pid', failure_class='contract',
                         launch_outcome='never-launched')
        final=self._successor(R.claim(self.jobs, source['attempt_id']), source,
                              status='open', launch_started='1')
        self._sr_retry_admission({**candidate, 'parent_attempt_id':final['attempt_id']})
        with self.assertRaises(D.DispatchContractError):
            self._sr_retry_admission(candidate)  # An intermediate owner is no longer current.

    def _sr_child_retry_after_clear(self):
        """The owner's replacement was registered by its /clear successor (another parent session)."""
        child, candidate, successor=self._sr_child_retry(parent_sid='successor', parent_harness='claude')
        self.assertEqual(successor['parent_sid'], 'successor')
        self.handover()
        return child, candidate, successor

    def _unreadable_seat_lineage(self):
        import dispatch_seat_handover as H
        return mock.patch.object(H,'_readable_lineage_signature',side_effect=OSError('lineage-directory-changed'))

    def assert_lineage_wait(self, caught):
        self.assertEqual((caught.exception.reason,caught.exception.next_action),('handover-unreadable','same-command'))
        self.assertIn('att-source', str(caught.exception))  # names the record whose lineage could not be read

    def test_parent_attempt_answer_after_a_clear_waits_while_the_seat_lineage_cannot_be_read(self):
        # RV-1151 L2: following the owner's replacement registered by the /clear successor needs the
        # seat lineage; unreadable is unknown (the recipient wait), not "not the parent attempt".
        _, _, successor=self._sr_child_retry_after_clear()
        self.assertTrue(R.route_authority.parent_attempt_succeeded(self.jobs,'att-source',successor['attempt_id']))
        with self._unreadable_seat_lineage(), self.assertRaises(D.DispatchContractError) as caught:
            R.route_authority.parent_attempt_succeeded(self.jobs,'att-source',successor['attempt_id'])
        self.assert_lineage_wait(caught)
        self.assertFalse(R.route_authority.parent_attempt_succeeded(self.jobs,'att-source','att-unrelated'))
        self.assertFalse(R.route_authority.parent_attempt_succeeded(self.root/'missing-jobs.log','att-source',successor['attempt_id']))

    def test_sr_child_retry_after_a_clear_waits_instead_of_binding_mismatch(self):
        # dispatch_contract._retry_parent_matches: registering the child's retry under the
        # successor-registered owner waits while the seat lineage cannot be read.
        _, candidate, _=self._sr_child_retry_after_clear()
        with self._unreadable_seat_lineage(), self.assertRaises(D.DispatchContractError) as caught:
            self._sr_retry_admission(candidate)
        self.assert_lineage_wait(caught)
        self._sr_retry_admission(candidate)
        with self.assertRaises(D.DispatchContractError) as refused:
            self._sr_retry_admission({**candidate,'parent_attempt_id':'att-unrelated'})
        self.assertEqual(refused.exception.reason,'retry-predecessor-binding-mismatch')

    def test_depth2_replacement_parent_after_a_clear_waits_instead_of_identity_refusal(self):
        # route_authority.require_replacement_parent (depth 2) and replacement_parent_matches:
        # the caller is the successor-registered owner replacement.
        child, candidate, successor=self._sr_child_retry_after_clear()
        rows=R._rows(self.jobs.read_text().splitlines())
        with mock.patch.dict(os.environ,{'AGENT_DISPATCH_ATTEMPT_ID':successor['attempt_id']}), \
                self._unreadable_seat_lineage(), self.assertRaises(D.DispatchContractError) as caught:
            R.route_authority.require_replacement_parent(self.jobs,rows,child,current_session=lambda: '')
        self.assert_lineage_wait(caught)
        with self._unreadable_seat_lineage(), self.assertRaises(D.DispatchContractError) as caught:
            R.route_authority.replacement_parent_matches(child,candidate,self.jobs)
        self.assert_lineage_wait(caught)
        self.assertTrue(R.route_authority.replacement_parent_matches(child,candidate,self.jobs))
        with mock.patch.dict(os.environ,{'AGENT_DISPATCH_ATTEMPT_ID':'att-unrelated'}), \
                self.assertRaises(D.DispatchContractError) as refused:
            R.route_authority.require_replacement_parent(self.jobs,rows,child,current_session=lambda: '')
        self.assertEqual(refused.exception.reason,'replacement-parent-identity-unproven')

    def test_a_stages_replacement_follows_its_owners_new_session(self):
        # A stage registers its owner's session. After a hand-off the owner's replacement registers the
        # receiver, so the stage it continues names another session than the attempt it replaces.
        child, candidate, _=self._sr_child_retry_after_clear()
        child={**child,'parent_sid':self.meta['parent_sid']}
        matches=lambda **changes: R.route_authority.replacement_parent_matches(
            child,{**candidate,'parent_sid':'successor',**changes},self.jobs,lineage=True)
        self.assertTrue(matches())
        self.assertFalse(matches(parent_sid='someone-else'))
        self.assertFalse(matches(parent_attempt_id='att-unrelated'))

    def test_sr_child_retry_rejects_foreign_route_node_parent_and_non_owner(self):
        child, candidate, successor=self._sr_child_retry()
        for changes in ({'parent_attempt_id':'att-unrelated'}, {'route_id':'rt-other'},
                        {'route_hash':'sha256:other'}, {'route_node':'test'},
                        {'dispatch_depth':'1'}):
            with self.subTest(changes=changes), self.assertRaises(D.DispatchContractError) as caught:
                self._sr_retry_admission({**candidate, **changes})
            self.assertEqual(caught.exception.reason, 'retry-predecessor-binding-mismatch')
        original=self.jobs.read_bytes()
        for changes in ({'owner_route_id':'rt-other'}, {'owner_route_hash':'sha256:other'},
                        {'worker_type':'frame'}, {'registered_worker':'0'}):
            self.jobs.write_bytes(original)
            self._die(successor, **changes)
            with self.subTest(changes=changes), self.assertRaises(D.DispatchContractError) as caught:
                self._sr_retry_admission(candidate)
            self.assertEqual(caught.exception.reason, 'retry-predecessor-binding-mismatch')
        self.jobs.write_bytes(original)
        self._die(child, route_node='')
        with self.assertRaises(D.DispatchContractError) as caught:
            self._sr_retry_admission({**candidate, 'route_node':''})
        self.assertEqual(caught.exception.reason, 'retry-predecessor-binding-mismatch')

    def test_sr_child_retry_rejects_unlaunched_damaged_and_competing_owner_claims(self):
        _, candidate, successor=self._sr_child_retry()
        original=self.jobs.read_bytes()
        for changes in ({'launch_started':'0', 'launch_claimed':'0',
                         'launch_outcome':'never-launched'},
                        {'replacement_claim_digest':'wrong-digest'}):
            self.jobs.write_bytes(original)
            self._die(successor, **changes)
            with self.subTest(changes=changes), self.assertRaises(D.DispatchContractError):
                self._sr_retry_admission(candidate)
        self.jobs.write_bytes(original)
        self.write({**successor, 'attempt_id':'att-competing-owner'}, status='open', append=True)
        with self.assertRaises(D.DispatchContractError):
            self._sr_retry_admission(candidate)

    # -- U1: a depth-2 child's parent attempt follows the owner's replacement lineage ---------------
    def _authorized_as(self, caller, *, live=True, child='att-child'):
        rows=R._rows(self.jobs.read_text().splitlines())
        with mock.patch.dict(os.environ,{'AGENT_DISPATCH_ATTEMPT_ID':caller}), \
                patch_split(D,'_parent_liveness_evidence',return_value=(live,'fixture')):
            R._authorized(self.jobs,rows,rows[child][1])

    def test_depth2_replacement_parent_follows_launched_owner_lineage(self):
        child, candidate, successor=self._sr_child_retry()
        self._authorized_as(successor['attempt_id'])      # the recorded parent's final launched replacement
        # The ended recorded parent is the lineage's start, not a live caller.
        with self.assertRaises(D.DispatchContractError) as ended:
            self._authorized_as('att-source')
        self.assertEqual(ended.exception.reason,'replacement-parent-not-live')

    def test_depth2_replacement_parent_refuses_intermediate_claim_only_or_dead_owner(self):
        child, candidate, successor=self._sr_child_retry()
        original=self.jobs.read_bytes()
        def refused(caller, reason, **kwargs):
            with self.subTest(caller=caller,reason=reason), self.assertRaises(D.DispatchContractError) as caught:
                self._authorized_as(caller, **kwargs)
            self.assertEqual(caught.exception.reason, reason)
        refused('att-unrelated','replacement-parent-identity-unproven')
        refused('','replacement-parent-identity-unproven')
        # The launched owner's row ended: still the lineage, no longer live.
        refused(successor['attempt_id'],'replacement-parent-not-live',live=False)
        # An intermediate owner is not the parent once a later one launched.
        dead=self._die(successor, note='dead-exact-pid', failure_class='contract')
        final=self._successor(R.claim(self.jobs, dead['attempt_id']), dead, status='open', launch_started='1')
        refused(successor['attempt_id'],'replacement-parent-identity-unproven')
        self._authorized_as(final['attempt_id'])
        # A claim-only reservation, or a registered row that never launched, is not the owner.
        self.jobs.write_bytes(original)
        reserved=self._die(successor, note='dead-exact-pid', failure_class='contract')
        record=R.claim(self.jobs, reserved['attempt_id'])
        refused(record['replacement_attempt_id'],'replacement-parent-identity-unproven')
        pending=self._successor(record, reserved, status='open', launch_started='0', launch_claimed='0')
        refused(pending['attempt_id'],'replacement-parent-identity-unproven')
        # Unreadable lineage is "not proven", the existing refusal.
        self.jobs.write_bytes(original)
        with mock.patch.object(R,'effective_attempts',side_effect=D.DispatchContractError('replacement-lineage-unproven')):
            refused(successor['attempt_id'],'replacement-parent-identity-unproven')

    def test_recovery_binding_ignores_parent_slug_but_keeps_work_scope(self):
        child, candidate, successor=self._sr_child_retry()
        record=self.claim() if False else None
        source={**child,'parent':'old-owner-label','parent_sid':'parent'}
        later={**source,'attempt_id':'att-child-next','parent':'new-owner-label',
               'parent_attempt_id':successor['attempt_id']}
        route={'route_id':'rt-test','route_hash':'sha256:test'}
        rec={'route_id':'rt-test','route_hash':'sha256:test'}
        RA=R.route_authority
        RA.require_recovery_binding(rec,source,later,self.jobs)
        for key in RA.RECOVERY_SCOPE_KEYS:
            with self.subTest(key=key),self.assertRaises(D.DispatchContractError) as caught:
                RA.require_recovery_binding(rec,source,{**later,key:'other'},self.jobs)
            self.assertEqual(caught.exception.reason,'replacement-launch-binding-mismatch')

    def test_retry_across_verified_continuation_route_same_node_is_admitted(self):
        child, candidate, successor=self._sr_child_retry()
        import route_identity
        ancestor={'route_id':'rt-test','route_hash':'sha256:test'}
        # The successor route seals its source route, as a pin-handoff continuation does.
        base={'artifact_root':str(self.root),'cwd':str(self.root),'capability':'autopilot-code',
              'continuation_contract_version':1,'source_route_id':'rt-test','source_route_hash':'sha256:test',
              'nodes':[]}
        child_route=dict(base);child_route['route_hash']=route_identity.route_hash(child_route)
        child_route['route_id']=route_identity.route_id_from_hash(child_route['route_hash'])
        route_dir=self.root/'.runtime'/'routes';route_dir.mkdir(parents=True,exist_ok=True)
        # The ancestor's file and hash must verify as well.
        anc=dict(self.route,route_hash='x');anc['route_hash']=route_identity.route_hash(anc)
        anc['route_id']=route_identity.route_id_from_hash(anc['route_hash'])
        child_route['source_route_id']=anc['route_id'];child_route['source_route_hash']=anc['route_hash']
        child_route['route_hash']=route_identity.route_hash(child_route)
        child_route['route_id']=route_identity.route_id_from_hash(child_route['route_hash'])
        (route_dir/(anc['route_id']+'.json')).write_text(json.dumps(anc))
        child_file=route_dir/(child_route['route_id']+'.json');child_file.write_text(json.dumps(child_route))
        source_row={**child,'route_id':anc['route_id'],'route_hash':anc['route_hash']}
        cand={**candidate,'route_id':child_route['route_id'],'route_hash':child_route['route_hash'],
              'route_file':str(child_file)}
        rows=R._rows(self.jobs.read_text().splitlines())
        # Bind both owners to their routes: the previous owner to the ancestor, the current to the child.
        (route_dir/(anc['route_id']+'.json')).write_text(json.dumps(anc))
        self._die(rows['att-source'][1],owner_route_id=anc['route_id'],owner_route_hash=anc['route_hash'],
                  owner_route_file=str(route_dir/(anc['route_id']+'.json')))
        self._die(successor,owner_route_id=child_route['route_id'],owner_route_hash=child_route['route_hash'],
                  owner_route_file=str(child_file))
        self._die(child,route_id=anc['route_id'],route_hash=anc['route_hash'])
        # The continuation route's child retries its predecessor on the ancestor route, same node.
        self._sr_retry_admission(cand)
        for change in ({'route_node':'test'},{'route_id':'rt-foreign'},{'route_hash':'sha256:other'},
                       {'route_file':str(self.root/'missing.json')},{'parent_attempt_id':'att-unrelated'}):
            with self.subTest(change=change),self.assertRaises(D.DispatchContractError) as caught:
                self._sr_retry_admission({**cand,**change})
            self.assertEqual(caught.exception.reason,'retry-predecessor-binding-mismatch')
        self.assertTrue(D._retry_route_related(source_row,cand))
        self.assertFalse(D._retry_route_related(source_row,{**cand,'route_hash':'sha256:other'}))
        self.assertFalse(D._retry_route_related(source_row,{**cand,'route_file':str(self.root/'missing.json')}))
        self.assertFalse(D._retry_route_related({**source_row,'route_id':'rt-foreign'},cand))
        self.assertFalse(D._retry_route_related({**source_row,'route_hash':'sha256:forged'},cand))

    def test_sr_child_retry_preserves_process_and_semantic_result_refusals(self):
        child, candidate, _=self._sr_child_retry()
        for state in ('live', 'unverifiable'):
            with self.subTest(state=state), patch_split(
                    D, 'attempt_process_quiescence',
                    return_value=SimpleNamespace(state=state, reason='fixture')):
                with self.assertRaises(D.DispatchContractError) as caught:
                    self._sr_retry_admission(candidate)
                self.assertEqual(caught.exception.reason, 'retry-predecessor-not-retryable')
        for verdict in ('fail', 'blocked'):
            self._die(child, note='dead-worker-'+verdict, failure_class=verdict)
            with self.subTest(verdict=verdict), self.assertRaises(D.DispatchContractError) as caught:
                self._sr_retry_admission(candidate)
            self.assertEqual(caught.exception.reason, 'retry-predecessor-not-retryable')

    # -- an owner stopped at a usage limit: a pause with its own family, never the silent budget ----
    def _owner(self,**changes):
        self.write({**self.meta,'worker_type':'owner','launch_started':'1',**changes})

    def _capacity_owner(self):
        self._owner(note='dead-capacity',failure_class='capacity')

    def _successor(self,record,parent,status='done',*, worktree=None, seal_harness='codex',**changes):
        """The registered replacement row of `record`, sealed like the adapter seals it."""
        aid=record['replacement_attempt_id']
        source=R._rows(self.jobs.read_text().splitlines())[record['original_attempt_id']][1]
        replay=R.launch_input(self.jobs,record['original_attempt_id'],source)
        args=SimpleNamespace(**vars(self.args));args.attempt_id=aid
        args.replacement_input_argv=R._replacement_argv(record,source,replay)
        terminal_keys={'note','failure_class','launch_outcome','replacement_input_digest',
                       'delivery_intent','delivery_id','delivery_recipient_digest',
                       'delivery_recipient_kind','delivery_receipt_digest','delivery_receipt_b64',
                       'delivery_row_revision','delivery_persistence_refused'}
        meta={k:v for k,v in parent.items() if k not in terminal_keys}
        meta.update({
            'attempt_id':aid, 'automatic_retry_of':record['original_attempt_id'], 'launch_claimed':'1',
            'replacement_family_id':record['family_id'],
            'replacement_original_attempt_id':record['original_attempt_id'],
            'replacement_ordinal':'1', 'replacement_claim_digest':R._digest(record), **changes,
        })
        meta.update(D.parse_registry_metadata(R.seal_launch_input(args,seal_harness,'the raw task')))
        self.write(meta,status,append=True,worktree=worktree)
        return meta

    def _die(self,meta,**changes):
        """Rewrite a successor row as terminal with the given death."""
        rows=[l for l in self.jobs.read_text().splitlines()
              if not D.row_has_attempt(l.split('\t')[5],meta['attempt_id'])]
        self.jobs.write_text('\n'.join(rows)+'\n')
        meta={**meta,**changes};self.write(meta,append=True);return meta

    def test_death_kind_names_why_a_row_may_be_replaced(self):
        row=lambda note='',status='done',**m:([ 'now',status],{**self.meta,'worker_type':'owner',
            'launch_started':'1','note':note,**m})
        self.assertEqual(R.death_kind(*row('dead-exact-pid')),'silent')
        self.assertEqual(R.death_kind(*row('dead-capacity',failure_class='capacity')),'capacity')
        self.assertEqual(R.death_kind(*row('dead-worker-fail',failure_class='capacity')),'capacity')
        for case in (row('dead-capacity',status='cancelled'),row('dead-capacity',status='killed'),
                     row('cancelled-by-user'),row('dead-worker-fail'),
                     (['now','done'],{**self.meta,'worker_type':'frame','note':'dead-capacity'}),
                     (['now','done'],{**self.meta,'worker_type':'stage','dispatch_depth':'2','note':'dead-capacity'})):
            self.assertIsNone(R.death_kind(*case),case)
        # a runtime death (the process exited, or the runtime returned an error envelope) is the owner's alone
        for note in ('dead-runtime-exit','dead-runtime-error'):
            self.assertEqual(R.death_kind(*row(note,failure_class='runtime')),'runtime',note)
        self.assertIsNone(R.death_kind(*row('dead-runtime-error',status='cancelled')))
        self.assertIsNone(R.death_kind(['now','done'],{**self.meta,'worker_type':'stage','dispatch_depth':'2','note':'dead-runtime-error'}))

    def test_capacity_death_with_invalid_capacity_terminal_is_settled_absent(self):
        def settle(state,failure_class):
            return mock.patch('codex_dispatch_terminal.inspect_terminal_attempt',
                              return_value={'state':state,'failure_class':failure_class})
        self._capacity_owner()
        with settle('invalid','capacity'):
            self.assertEqual(self.claim()['proof']['death_kind'],'capacity')
        for state,failure in (('invalid','contract-violation'),('valid','pass')):
            with self.subTest(state=state),settle(state,failure):
                with self.assertRaises(D.DispatchContractError) as caught:
                    R.death_proof(*R._rows(self.jobs.read_text().splitlines())['att-source'])
                self.assertEqual(caught.exception.reason,'replacement-result-settlement-required')
        # a silent death is settled only by an absent result, capacity evidence does not help it
        self._owner(note='dead-exact-pid')
        with settle('invalid','capacity'),self.assertRaises(D.DispatchContractError) as caught:
            self.claim()
        self.assertEqual(caught.exception.reason,'replacement-result-settlement-required')

    def test_capacity_replacement_death_opens_a_new_capacity_family_not_exhaustion(self):
        self._capacity_owner()
        first=self.claim()
        self.assertIn('after_capacity',first['logical_node'])
        one=self._successor(first,self.meta|{'worker_type':'owner'})
        # the replacement stops at a limit too: a new family for a new pause
        one=self._die(one,note='dead-capacity',failure_class='capacity')
        second=R.claim(self.jobs,one['attempt_id'])
        self.assertNotEqual(second['family_id'],first['family_id'])
        self.assertEqual(second['logical_node']['after_capacity'],one['attempt_id'])
        self.assertEqual(second['original_attempt_id'],one['attempt_id'])
        self.assertEqual(R.claim(self.jobs,one['attempt_id']),second)  # replay, not a third claim
        self.assertEqual(len(list((R._directory(self.jobs)/'claims').glob('*.json'))),2)

    def test_silent_and_capacity_generations_have_no_node_count_cutoff(self):
        self._capacity_owner()
        current = self.meta | {'worker_type': 'owner', 'note': 'dead-capacity', 'failure_class': 'capacity'}
        records = []
        for note, failure in [('dead-capacity','capacity'), ('dead-exact-pid','contract'),
                              ('dead-exact-pid','contract'), ('dead-capacity','capacity'),
                              ('dead-exact-pid','contract')]:
            record = R.claim(self.jobs, current['attempt_id'])
            records.append(record)
            self.assertEqual(R.claim(self.jobs, current['attempt_id']), record)
            current = self._die(self._successor(record,current), note=note, failure_class=failure)
        last = R.claim(self.jobs, current['attempt_id'])
        self.assertEqual(last['original_attempt_id'], current['attempt_id'])
        self.assertEqual(len({record['family_id'] for record in records + [last]}), 6)

    def test_multigeneration_projection_is_bounded_and_only_the_final_result_is_delivered(self):
        import dispatch_completion_join as JOIN
        import dispatch_pending_delivery as PD

        self.meta.update(parent_sid='parent', parent_attempt_id='att-parent',
                         parent_completion_delivery='claude-parent-runtime')
        (R._directory(self.jobs)/'inputs/att-source.json').unlink()
        self.meta.update(D.parse_registry_metadata(R.seal_launch_input(self.args,'codex','the raw task')))
        self.write(self.meta, status='open')
        self.assertTrue(D.close_attempt_row(self.jobs, 'att-source', 'dead-exact-pid',
                                            evidence={'failure_class':'contract'}))
        original_path=JOIN.materialize_after_terminal_close(self.jobs, 'att-source')
        self.assertIsNotNone(original_path)
        original_record=PD.read(self.root, 'parent', original_path.stem)
        self.assertEqual(original_record['receipt']['job_registry'], '')
        import dispatch_session_sweep as SWEEP
        with mock.patch.dict(os.environ, {'AGENT_DISPATCH_JOBS':str(self.jobs)}):
            early, early_count=SWEEP.sweep_deliver(self.root, 'claude-parent-runtime', 'parent')
        self.assertEqual((early, early_count), ([], 1))
        self.assertEqual(PD.read(self.root, 'parent', original_record['delivery_id'])['state'], 'pending')
        self.assertEqual(PD.read(self.root, 'parent', original_record['delivery_id'])['attempts'], 0)

        current=self.meta
        records=[original_record]
        for index in range(3):
            claim=R.claim(self.jobs, current['attempt_id'])
            final=index == 2
            current=self._successor(claim, current, status='running', launch_started='1')
            note='completed-marker' if final else 'dead-exact-pid'
            evidence={'failure_class':'pass'} if final else {'failure_class':'contract'}
            self.assertTrue(D.close_attempt_row(self.jobs, current['attempt_id'], note, evidence=evidence))
            path=JOIN.materialize_after_terminal_close(self.jobs, current['attempt_id'])
            self.assertIsNotNone(path)
            records.append(PD.read(self.root, 'parent', path.stem))

        effective, lineage=R.effective_attempts(self.jobs, {'att-source'})
        self.assertEqual(effective, {current['attempt_id']})
        self.assertEqual(len(lineage), 1)
        self.assertEqual((lineage[0]['original_attempt_id'], lineage[0]['replacement_attempt_id']),
                         ('att-source', current['attempt_id']))
        self.assertLessEqual(len(json.dumps(lineage)), 8192)
        foreign_jobs=self.root/'foreign'/'jobs.log'
        foreign_jobs.parent.mkdir();foreign_jobs.touch()
        self.assertEqual(PD._replacement_disposition(self.root, 'parent',
            {'attempt_ids':['att-source'], 'receipt':original_record['receipt']}, jobs=foreign_jobs), 'defer')

        # Whether B's own notice was ever read does not matter to A's: D owes the result.
        old_intermediate=records[1]
        PD.claim(self.root, 'parent', old_intermediate['delivery_id'],
                 claim_owner='legacy-fixture', lease_seconds=30)
        PD.ack(self.root, 'parent', old_intermediate['delivery_id'], acked_by='legacy-fixture')
        self.assertEqual(PD._replacement_disposition(self.root, 'parent', original_record,
                                                     jobs=self.jobs), 'launched')

        final_record=records[-1]
        with mock.patch.dict(os.environ, {'AGENT_DISPATCH_JOBS':str(self.jobs)}):
            delivered, count=SWEEP.sweep_deliver(self.root, 'claude-parent-runtime', 'parent')
        self.assertEqual(count, 4)
        self.assertEqual(len(delivered), 1)
        self.assertEqual(delivered[0]['attempt_ids'], [current['attempt_id']])
        context=SWEEP.delivery_context([(self.root, delivered)])
        self.assertIn(current['attempt_id'], context)
        self.assertNotIn('att-source', context)
        for intermediate in (records[0], records[2]):
            closed=PD.read(self.root, 'parent', intermediate['delivery_id'])
            self.assertEqual((closed['state'], closed['expiry_reason']),
                             ('rejected', PD.REPLACEMENT_LAUNCHED))
        self.assertEqual(SWEEP.ack_delivered(self.root, 'parent', delivered, acked_by='fixture-receiver'), 1)
        self.assertEqual(PD.read(self.root, 'parent', final_record['delivery_id'])['state'], 'acked')
        self.assertEqual(PD.read(self.root, 'parent', old_intermediate['delivery_id'])['state'], 'acked')
        self.assertEqual(delivered[0]['state'], 'claimed')

    def test_an_opencode_parent_gets_the_death_notice_instead_of_a_silent_reservation(self):
        """C-#1153: the OpenCode turn carrier delivers notices but launches nothing, so
        a reservation at the terminal commit only deferred the notice and left the
        parent with nothing until a person ran `start`."""
        import dispatch_completion_join as JOIN
        import dispatch_pending_delivery as PD

        self.meta.update(parent_sid='parent', parent_attempt_id='att-parent',
                         parent_completion_delivery='opencode-turn')
        (R._directory(self.jobs)/'inputs/att-source.json').unlink()
        self.meta.update(D.parse_registry_metadata(R.seal_launch_input(self.args,'codex','the raw task')))
        self.write(self.meta, status='open')
        self.assertTrue(D.close_attempt_row(self.jobs, 'att-source', 'dead-exact-pid',
                                            evidence={'failure_class':'contract'}))
        path=JOIN.materialize_after_terminal_close(self.jobs, 'att-source')
        self.assertEqual(R.recovery_delivery_state(self.jobs, 'att-source'), 'none')
        original=PD.read(self.root, 'parent', path.stem)
        claimed=PD.claim(self.root, 'parent', original['delivery_id'],
                         claim_owner='fixture', lease_seconds=30, jobs=self.jobs)
        self.assertEqual(claimed['state'], 'claimed')
        # The parent's `start` still reserves and launches the same replacement.
        record=R.claim(self.jobs, 'att-source')
        self.assertEqual(record['original_attempt_id'], 'att-source')
        for carrier, expected in (('claude-parent-runtime', True), ('codex-native-queue', True),
                                  ('opencode-turn', False), ('session-resume-supervised', True),
                                  ('', True)):
            with self.subTest(carrier=carrier):
                self.assertIs(R._parent_carrier_replaces(
                    {'parent_completion_delivery': carrier}), expected)

    def test_a_successor_launched_from_the_handed_over_seat_ends_the_old_seat_notice(self):
        """rt-a87cfd349fd0aada: the source's failure notice is stored under the seat of
        its terminal commit; the successor reports to the seat that seat handed over to.
        The old-seat notice (and its registered-batch duty) stayed `replacement-defer`
        forever."""
        import dispatch_completion_join as JOIN
        import dispatch_pending_delivery as PD
        import dispatch_seat_handover as SEAT

        self.meta.update(parent_sid='seat-old', parent_attempt_id='att-parent',
                         parent_completion_delivery='claude-parent-runtime')
        (R._directory(self.jobs)/'inputs/att-source.json').unlink()
        self.meta.update(D.parse_registry_metadata(R.seal_launch_input(self.args,'codex','the raw task')))
        self.write(self.meta, status='open')
        self.assertTrue(D.close_attempt_row(self.jobs, 'att-source', 'dead-exact-pid',
                                            evidence={'failure_class':'contract'}))
        original=PD.read(self.root, 'seat-old',
                         JOIN.materialize_after_terminal_close(self.jobs, 'att-source').stem)
        claim=R.claim(self.jobs, 'att-source')
        self._successor(claim, self.meta, status='running', launch_started='1',
                        parent_sid='seat-new')

        def graph(*edges):
            return SEAT.LineageGraph(edges=tuple(edges), unresolved=frozenset(), ledger_keys=(),
                                     ledger_rows={}, binding_rows={}, generation=(),
                                     seat_edges=(), seat_unresolved=frozenset())

        # No confirmed handover (or a different seat): the deferral is kept.
        for edges in ((), (('claude', 'seat-old', 'seat-other'),),
                      (('codex', 'seat-old', 'seat-new'),)):
            with self.subTest(edges=edges), \
                    mock.patch.object(SEAT, 'lineage_graph', return_value=graph(*edges)):
                with self.assertRaises(PD.PendingDeliveryError) as refused:
                    PD.claim(self.root, 'seat-old', original['delivery_id'],
                             claim_owner='fixture', lease_seconds=30, jobs=self.jobs)
                self.assertIn('replacement-defer', refused.exception.detail)
                self.assertEqual(PD.read(self.root, 'seat-old', original['delivery_id'])['state'],
                                 'pending')
        # The confirmed seat handover makes the running successor the one that owes the result.
        with mock.patch.object(SEAT, 'lineage_graph',
                               return_value=graph(('claude', 'seat-old', 'seat-new'))):
            with self.assertRaises(PD.PendingDeliveryError) as refused:
                PD.claim(self.root, 'seat-old', original['delivery_id'],
                         claim_owner='fixture', lease_seconds=30, jobs=self.jobs)
        self.assertIn('replacement-launched', refused.exception.detail)
        retired=PD.read(self.root, 'seat-old', original['delivery_id'])
        self.assertEqual((retired['state'], retired['expiry_reason']),
                         ('rejected', PD.REPLACEMENT_LAUNCHED))

    def test_launching_the_replacement_closes_the_source_notice_where_it_starts(self):
        """2026-12-22: 21 failure notices of replaced executions were still pending. The launch
        itself ends the notice, so no carrier has to look at it again."""
        import dispatch_completion_join as JOIN
        import dispatch_pending_delivery as PD

        source=self._materialize_parent_failure()
        read=lambda: PD.read(self.root, 'parent', source['delivery_id'])
        record=R.claim(self.jobs, 'att-source')
        failed=SimpleNamespace(returncode=1, stdout='', stderr='')
        with mock.patch.object(R, '_command', return_value=['launcher']):
            pending=R.advance(self.jobs, 'att-source', authority_check=lambda *_: True,
                              run=lambda *args, **kwargs: failed)
        self.assertEqual(pending['reason'], 'replacement-launch-pending')
        self.assertEqual(read()['state'], 'pending')  # nothing runs: the failure is all there is

        launched=[]
        def launch(*_args, **_kwargs):
            launched.append(self._successor(record, self.meta, status='running', launch_started='1'))
            return SimpleNamespace(returncode=0, stdout='', stderr='')
        with mock.patch.object(R, '_command', return_value=['launcher']):
            for _ in range(2):  # a repeated checkpoint finds the notice closed already
                self.assertEqual(R.advance(self.jobs, 'att-source', authority_check=lambda *_: True,
                                           run=launch)['state'], 'running')
                self.assertEqual((read()['state'], read()['expiry_reason']),
                                 ('rejected', PD.REPLACEMENT_LAUNCHED))
        self.assertEqual(len(launched), 1)
        self.assertEqual(read()['receipt'], source['receipt'])

        aid=launched[0]['attempt_id']
        self.assertTrue(D.close_attempt_row(self.jobs, aid, 'completed-marker',
                                            evidence={'failure_class':'pass'}))
        self.assertIsNotNone(JOIN.materialize_after_terminal_close(self.jobs, aid))
        self._sweep_and_ack_one(aid)  # one completion reaches the parent, the successor's

    def test_terminal_delivery_is_deferred_before_successor_registration(self):
        import dispatch_completion_join as JOIN
        import dispatch_pending_delivery as PD

        self.meta.update(parent_sid='parent', parent_attempt_id='att-parent',
                         parent_completion_delivery='claude-parent-runtime')
        (R._directory(self.jobs)/'inputs/att-source.json').unlink()
        self.meta.update(D.parse_registry_metadata(R.seal_launch_input(self.args,'codex','the raw task')))
        self.write(self.meta, status='open')
        self.assertTrue(D.close_attempt_row(self.jobs, 'att-source', 'dead-exact-pid',
                                            evidence={'failure_class':'contract'}))
        path=JOIN.materialize_after_terminal_close(self.jobs, 'att-source')
        original=PD.read(self.root, 'parent', path.stem)
        claim=R.claim(self.jobs, 'att-source')
        with self.assertRaises(PD.PendingDeliveryError) as refused:
            PD.claim(self.root, 'parent', original['delivery_id'],
                     claim_owner='fixture', lease_seconds=30, jobs=self.jobs)
        self.assertIn('replacement-defer', refused.exception.detail)
        self.assertEqual(PD.read(self.root, 'parent', original['delivery_id'])['state'], 'pending')
        self._successor(claim, self.meta, status='open', launch_claimed='0',
                        launch_outcome='never-launched')

        effective, lineage=R.effective_attempts(self.jobs, {'att-source'})
        self.assertEqual(effective, {'att-source'})
        self.assertEqual(lineage, [])
        with self.assertRaises(PD.PendingDeliveryError) as still_waiting:
            PD.claim(self.root, 'parent', original['delivery_id'],
                     claim_owner='fixture', lease_seconds=30, jobs=self.jobs)
        self.assertIn('replacement-defer', still_waiting.exception.detail)
        self.assertEqual(PD.read(self.root, 'parent', original['delivery_id'])['receipt']['job_registry'], '')

    def _materialize_parent_failure(self):
        import dispatch_completion_join as JOIN
        import dispatch_pending_delivery as PD
        self.meta.update(parent_sid='parent', parent_attempt_id='att-parent',
                         parent_completion_delivery='claude-parent-runtime')
        (R._directory(self.jobs)/'inputs/att-source.json').unlink()
        self.meta.update(D.parse_registry_metadata(R.seal_launch_input(self.args, 'codex', 'the raw task')))
        self.write(self.meta, status='open')
        self.assertTrue(D.close_attempt_row(self.jobs, 'att-source', 'dead-exact-pid',
                                            evidence={'failure_class':'contract'}))
        path=JOIN.materialize_after_terminal_close(self.jobs, 'att-source')
        self.assertIsNotNone(path)
        return PD.read(self.root, 'parent', path.stem)

    def _sweep_and_ack_one(self, expected_attempt):
        import dispatch_pending_delivery as PD
        import dispatch_session_sweep as SWEEP
        with mock.patch.dict(os.environ, {'AGENT_DISPATCH_JOBS':str(self.jobs)}):
            delivered, count=SWEEP.sweep_deliver(self.root, 'claude-parent-runtime', 'parent')
        self.assertGreaterEqual(count, 1)
        pending_rows=sorted((path.stem, PD.read(self.root, 'parent', path.stem)['state'])
                            for path in PD.record_directory(self.root, 'parent').glob('delivery-*.json'))
        self.assertEqual(len(delivered), 1, (count, pending_rows))
        self.assertEqual(delivered[0]['attempt_ids'], [expected_attempt])
        receiver=SWEEP.delivery_context([(self.root, delivered)])
        self.assertIn(expected_attempt, receiver)
        self.assertEqual(SWEEP.ack_delivered(self.root, 'parent', delivered, acked_by='fixture-receiver'), 1)
        self.assertEqual(PD.read(self.root, 'parent', delivered[0]['delivery_id'])['state'], 'acked')
        return delivered[0], receiver

    def test_registration_refusal_and_unlaunched_successor_settle_to_one_source_failure(self):
        import dispatch_completion_join as JOIN
        import dispatch_pending_delivery as PD

        source=self._materialize_parent_failure()
        record=R.claim(self.jobs, 'att-source')
        refused=SimpleNamespace(returncode=1, stdout='reason=replacement-registration-refused\n', stderr='')
        with mock.patch.object(R, '_command', return_value=['launcher']):
            outcome=R.advance(self.jobs, 'att-source', authority_check=lambda *_: True,
                              run=lambda *args, **kwargs: refused)
        self.assertEqual(outcome['reason'], 'replacement-launch-pending')
        self.assertEqual(R.recovery_delivery_state(self.jobs, 'att-source'), 'settled')

        unstarted=self._successor(record, self.meta, status='open', launch_claimed='0',
                                  launch_started='0', launch_outcome='never-launched')
        self.assertTrue(D.close_attempt_row(self.jobs, unstarted['attempt_id'], 'dead-exact-pid',
                                            evidence={'failure_class':'contract'}))
        successor_path=JOIN.materialize_after_terminal_close(self.jobs, unstarted['attempt_id'])
        self.assertIsNotNone(successor_path)
        successor=PD.read(self.root, 'parent', successor_path.stem)

        delivered, _receiver=self._sweep_and_ack_one('att-source')
        self.assertEqual(delivered['delivery_id'], source['delivery_id'])
        settled_source=PD.read(self.root, 'parent', source['delivery_id'])
        self.assertEqual(settled_source['receipt'], source['receipt'])
        self.assertEqual(settled_source['receipt_digest'], source['receipt_digest'])
        source_row=R._rows(self.jobs.read_text().splitlines())['att-source'][1]
        self.assertEqual((source_row['note'], source_row['failure_class']),
                         ('dead-exact-pid', 'contract'))
        self.assertEqual(PD.read(self.root, 'parent', successor['delivery_id'])['state'], 'rejected')
        self.assertEqual(PD.read(self.root, 'parent', successor['delivery_id'])['expiry_reason'],
                         'replacement-successor-not-launched')

    def test_launched_successor_launch_refusal_delivers_only_its_final_notice(self):
        import dispatch_completion_join as JOIN
        import dispatch_pending_delivery as PD

        source=self._materialize_parent_failure()
        first=R.claim(self.jobs, 'att-source')
        launched=self._successor(first, self.meta, status='open', launch_claimed='1', launch_started='1')
        self.assertTrue(D.close_attempt_row(self.jobs, launched['attempt_id'], 'dead-exact-pid',
                                            evidence={'failure_class':'contract'}))
        path=JOIN.materialize_after_terminal_close(self.jobs, launched['attempt_id'])
        final=PD.read(self.root, 'parent', path.stem)
        self.assertEqual(R.recovery_delivery_state(self.jobs, launched['attempt_id']), 'accepted')

        refused=SimpleNamespace(returncode=1, stdout='reason=replacement-launch-refused\n', stderr='')
        with mock.patch.object(R, '_command', return_value=['launcher']):
            outcome=R.advance(self.jobs, launched['attempt_id'], authority_check=lambda *_: True,
                              run=lambda *args, **kwargs: refused)
        self.assertEqual(outcome['reason'], 'replacement-launch-pending')
        self.assertEqual(R.recovery_delivery_state(self.jobs, launched['attempt_id']), 'settled')

        delivered, _receiver=self._sweep_and_ack_one(launched['attempt_id'])
        self.assertEqual(delivered['delivery_id'], final['delivery_id'])
        with self.assertRaises(PD.PendingDeliveryError):
            PD.claim(self.root, 'parent', source['delivery_id'], claim_owner='after-final',
                     lease_seconds=30, jobs=self.jobs)
        self.assertEqual(PD.read(self.root, 'parent', source['delivery_id'])['state'], 'rejected')

    def test_identity_refusal_does_not_settle_or_spawn_the_existing_duty(self):
        import dispatch_completion_join as JOIN
        import dispatch_pending_delivery as PD

        source=self._materialize_parent_failure()
        no_spawn=mock.Mock(side_effect=AssertionError('unauthorized spawn'))
        result=R.advance(self.jobs, 'att-source', authority_check=lambda *_: False, run=no_spawn)
        self.assertEqual(result['reason'], 'replacement-parent-identity-unproven')
        no_spawn.assert_not_called()
        self.assertEqual(R.recovery_delivery_state(self.jobs, 'att-source'), 'accepted')
        replay=R.advance(self.jobs, 'att-source', run=no_spawn)
        self.assertEqual(replay['reason'], 'replacement-parent-identity-unproven')
        no_spawn.assert_not_called()
        self.assertEqual(PD.read(self.root, 'parent', source['delivery_id'])['state'], 'pending')

    def test_unknown_registry_reenters_same_duty_without_false_ack_or_spawn(self):
        import dispatch_completion_join as JOIN
        import dispatch_pending_delivery as PD

        source=self._materialize_parent_failure()
        attention_path=R._directory(self.jobs)/'attention/by-source/att-source.json'
        attention_path.parent.mkdir(parents=True, exist_ok=True)
        attention_path.write_text(json.dumps({
            'attention': {'source_attempt_id':'att-source','state':'needs-attention',
                          'reason':'replacement-parent-identity-unproven','node':'frame',
                          'failure':'dead-exact-pid'},
            'proof': {'family_id':R.source_reservation(self.jobs,'att-source')['family_id'],
                      'claim_digest':'tampered'},
        }))
        self.assertEqual(R.recovery_delivery_state(self.jobs, 'att-source'), 'unknown')
        with self.assertRaises(PD.PendingDeliveryError):
            PD.claim(self.root, 'parent', source['delivery_id'], claim_owner='tampered-settlement',
                     lease_seconds=30, jobs=self.jobs)
        attention_path.unlink()
        missing=self.root/'jobs-shadow.log'
        missing.write_text('')
        with self.assertRaises(PD.PendingDeliveryError) as unknown:
            PD.claim(self.root, 'parent', source['delivery_id'], claim_owner='unknown-registry',
                     lease_seconds=30, jobs=missing)
        self.assertIn('replacement-defer', unknown.exception.detail)
        self.assertEqual(PD.read(self.root, 'parent', source['delivery_id'])['state'], 'pending')
        slow=lambda command, **kwargs: (_ for _ in ()).throw(
            subprocess.TimeoutExpired(command, kwargs['timeout'], output='uncertain', stderr=''))
        with mock.patch.object(R, '_authorized'), \
             mock.patch('dispatch_lifecycle.reconcile_launch_lifecycle',
                        return_value=SimpleNamespace(effective='detached')):
            first=R.advance(self.jobs, 'att-source', run=slow)
        self.assertEqual(first['reason'], 'replacement-launch-timeout')
        self.assertEqual(R.recovery_delivery_state(self.jobs, 'att-source'), 'accepted')
        with self.assertRaises(PD.PendingDeliveryError):
            PD.claim(self.root, 'parent', source['delivery_id'], claim_owner='reentry-check',
                     lease_seconds=30, jobs=self.jobs)
        same=self._successor(first['record'], self.meta, status='open', launch_claimed='1',
                             launch_started='1')
        with mock.patch.object(R, '_authorized'):
            resumed=R.advance(self.jobs, 'att-source', run=mock.Mock(side_effect=AssertionError('duplicate spawn')))
        self.assertEqual((resumed['state'], resumed['attempt_id']), ('running', same['attempt_id']))
        self.assertEqual(len(list((R._directory(self.jobs)/'claims').glob('*.json'))), 1)

        self.assertTrue(D.close_attempt_row(self.jobs, same['attempt_id'], 'completed-marker',
                                            evidence={'failure_class':'pass'}))
        final_path=JOIN.materialize_after_terminal_close(self.jobs, same['attempt_id'])
        final=PD.read(self.root, 'parent', final_path.stem)
        delivered, _receiver=self._sweep_and_ack_one(same['attempt_id'])
        self.assertEqual(delivered['delivery_id'], final['delivery_id'])

    def test_replacement_row_as_source_binds_through_index_not_row(self):
        self._capacity_owner()
        first=self.claim()
        one=self._die(self._successor(first,self.meta|{'worker_type':'owner'}),note='dead-capacity',failure_class='capacity')
        second=R.claim(self.jobs,one['attempt_id'])
        row=R._rows(self.jobs.read_text().splitlines())[one['attempt_id']][1]
        self.assertEqual(row['replacement_family_id'],first['family_id'])       # its own creation, untouched
        self.assertEqual(R.source_reservation(self.jobs,one['attempt_id'])['family_id'],second['family_id'])
        self.assertEqual(R.source_binding(self.jobs,row),
                         (second['family_id'],second['replacement_attempt_id'],R._digest(second)))
        source=R._rows(self.jobs.read_text().splitlines())['att-source'][1]
        self.assertEqual(R.source_binding(self.jobs,source),
                         (first['family_id'],first['replacement_attempt_id'],R._digest(first)))
        self.assertIsNone(R.source_binding(self.jobs,{**row,'attempt_id':'att-never-a-source'}))

    def test_capacity_wait_writes_nothing(self):
        self._capacity_owner()
        self.route['selection_pins'] = {'owner': {'harness': 'codex'}}
        def files():return sorted(str(p.relative_to(R._directory(self.jobs))) for p in R._directory(self.jobs).rglob('*') if p.is_file())
        before=(files(),self.jobs.read_bytes())
        result=R.advance(self.jobs,'att-source',authority_check=lambda *_:True)
        self.assertEqual((result['state'],result['reason'],result['source_attempt_id']),
                         ('needs-attention','replacement-capacity-wait','att-source'))
        hold={'until_epoch':4102444800,'label':'2100-01-01T00:00:00Z'}
        with mock.patch('dispatch_capacity_evidence.harness_hold',return_value=hold):
            result=R.advance(self.jobs,'att-source',authority_check=lambda *_:True,resume_capacity=True)
        self.assertEqual((result['reason'],result['retry_at']),('replacement-capacity-wait','2100-01-01T00:00:00Z'))
        # the hold also stops an ordinary silent replacement before any claim
        self._owner(note='dead-exact-pid');before=(files(),self.jobs.read_bytes())
        with mock.patch('dispatch_capacity_evidence.harness_hold',return_value=hold):
            result=R.advance(self.jobs,'att-source',authority_check=lambda *_:True)
        self.assertEqual(result['reason'],'replacement-capacity-wait')
        self.assertEqual((files(),self.jobs.read_bytes()),before)
        self.assertFalse((R._directory(self.jobs)/'claims').exists())
        # the wait stays a valid supervisor attention item
        self.assertEqual(R.validate_attention(self.jobs,[result])[0]['reason'],'replacement-capacity-wait')

    def test_cap_start_while_still_limited_creates_no_row_and_rearms(self):
        """The longest-wait `start` re-asks the usage gate: still limited, it launches nothing and the pause re-arms."""
        import capacity_auto_resume as CAP
        import work_start
        self._capacity_owner()
        self.route['selection_pins'] = {'owner': {'harness': 'codex'}}
        files = lambda: sorted(str(p.relative_to(R._directory(self.jobs))) for p in R._directory(self.jobs).rglob('*') if p.is_file())
        before = (files(), self.jobs.read_bytes())
        hold = {'until_epoch': 4102444800, 'label': '2100-01-01T00:00:00Z'}
        spawned, clock = [], [1_800_000_000.0]
        arm = lambda result: CAP.arm(result, self.path, self.jobs, environ={}, now=lambda: clock[0],
                                     spawn=lambda *a, **k: spawned.append(a))
        with mock.patch('dispatch_capacity_evidence.harness_hold', return_value=hold):
            attention = R.advance(self.jobs, 'att-source', authority_check=lambda *_: True, resume_capacity=True)
        self.assertEqual((files(), self.jobs.read_bytes()), before)   # no row, no claim, no process
        pause = work_start._capacity_pause({'route_id': 'rt-test'}, {**attention, 'retry_at': None, 'harness': 'codex'}, 'resume')
        first = arm(pause)
        self.assertEqual(first['state'], 'armed')
        import json as _json
        record = Path(first['record'])
        moved = record.with_name(record.stem + '.resumed-1.json')
        record.replace(moved)   # what `run` does at the longest wait before it starts the route
        self.assertEqual(arm(pause)['state'], 'armed')   # the limited start paused again: the same wait re-arms
        self.assertEqual(len(spawned), 2)

    def test_a_launched_replacement_is_not_disturbed_by_a_later_hold_or_release_change(self):
        self._owner(note='dead-exact-pid')
        record=self.claim()
        self._successor(record,self.meta|{'worker_type':'owner'},'open')
        hold={'until_epoch':4102444800,'label':'2100-01-01T00:00:00Z'}
        with mock.patch('dispatch_capacity_evidence.harness_hold',return_value=hold), \
             patch_split(R,'ROOT',self.root/'newer-release'):
            result=R.advance(self.jobs,'att-source',authority_check=lambda *_:True)
        self.assertEqual(result.get('state'),'running',result)
        self.assertEqual(result['attempt_id'],record['replacement_attempt_id'])

    # -- an owner its launcher closed before spawning: a pause the next `start` resumes ----------
    def _unlaunched_owner(self,**changes):
        self._owner(note='dead-producer-binding-failed',launch_outcome='never-launched',launch_claimed='0',
                    launch_started='0',log_file=str(self.root/'never-written.log'),**changes)

    def test_owner_closed_before_spawn_is_an_unlaunched_pause(self):
        self._unlaunched_owner()
        fields,meta=R._rows(self.jobs.read_text().splitlines())['att-source']
        self.assertEqual(R.death_kind(fields,meta),'unlaunched')
        record=self.claim()
        self.assertIn('after_capacity',record['logical_node'])
        self.assertEqual(record['proof']['death_kind'],'unlaunched')

    def test_unlaunched_owner_is_relaunched_only_by_start(self):
        self._unlaunched_owner()
        def files():return sorted(str(p) for p in R._directory(self.jobs).rglob('*') if p.is_file())
        before=(files(),self.jobs.read_bytes())
        result=R.advance(self.jobs,'att-source',authority_check=lambda *_:True,run=lambda *a,**k:self.fail('launched'))
        self.assertEqual(result,{'state':'not-applicable'})
        self.assertEqual((files(),self.jobs.read_bytes()),before)
        self.assertFalse((R._directory(self.jobs)/'claims').exists())
        commands=[]
        with mock.patch('dispatch_capacity_evidence.harness_hold',return_value=None):
            result=R.advance(self.jobs,'att-source',authority_check=lambda *_:True,resume_capacity=True,
                             run=lambda command,**kw:commands.append(command) or SimpleNamespace(returncode=0,stdout='',stderr=''))
        self.assertEqual(len(commands),1)
        self.assertEqual(result['reason'],'replacement-launch-pending')
        self.assertEqual(len(list((R._directory(self.jobs)/'claims').glob('*.json'))),1)

    def test_unlaunched_replacement_that_again_never_started_opens_a_new_pause_family(self):
        self._unlaunched_owner()
        first=self.claim()
        one=self._die(self._successor(first,self.meta|{'worker_type':'owner'}),
                      note='dead-producer-binding-failed',launch_outcome='never-launched',launch_claimed='0')
        with mock.patch('dispatch_capacity_evidence.harness_hold',return_value=None):
            result=R.advance(self.jobs,'att-source',authority_check=lambda *_:True,resume_capacity=True,
                             run=lambda *a,**k:SimpleNamespace(returncode=0,stdout='',stderr=''))
        self.assertNotEqual(result.get('reason'),'automatic-replacement-exhausted')
        second=R.claim(self.jobs,one['attempt_id'])
        self.assertNotEqual(second['family_id'],first['family_id'])
        self.assertEqual(second['logical_node']['after_capacity'],one['attempt_id'])

    # -- a replacement launch refused before its payload started keeps the wait its refusal names ------
    def _claimed_owner(self):
        """A dead owner's replacement claim, and the registry as it stands before that replacement launches."""
        self._owner(note='dead-exact-pid')
        return self.claim(), self.jobs.read_text()

    def _closed_before_start(self, record, before, **row):
        """The row the launcher of `record` closes before spawning (`done / never-launched / launch_claimed=0`);
        the registry is left as `before` until that launch writes the row."""
        self.jobs.write_text(before)
        self._successor(record, self.meta | {'worker_type': 'owner'}, 'done',
                        **{'note': 'dead-launch-error', 'launch_outcome': 'never-launched',
                           'launch_claimed': '0', **row})
        closed = self.jobs.read_text()[len(before):]
        self.jobs.write_text(before)
        return closed

    def _launch_refused(self, record, closed, output, code=73, after_launch=None):
        """One start of that replacement: the launcher writes `closed`, then returns `output` and `code`."""
        def launcher(command, **_kwargs):
            self.assertEqual(command[command.index('--attempt-id') + 1], record['replacement_attempt_id'])
            with self.jobs.open('a') as handle:
                handle.write(closed)
            if after_launch:
                after_launch()
            return subprocess.CompletedProcess(command, code, output, '')
        with mock.patch('dispatch_capacity_evidence.harness_hold', return_value=None):
            return R.advance(self.jobs, 'att-source', authority_check=lambda *_: True,
                             resume_capacity=True, run=launcher)

    def test_replacement_refused_admission_busy_before_start_is_the_owner_start_wait(self):
        import capacity_auto_resume as CAP
        record, before = self._claimed_owner()
        closed = self._closed_before_start(record, before)
        result = self._launch_refused(record, closed, ADMISSION_BUSY_REFUSAL)
        self.assertEqual((result['state'], result['reason'], result['required_action'], result['launch_reason']),
                         ('needs-attention', 'owner-launch-not-started', 'resume-later', 'admission-busy'), result)
        self.assertEqual((result['attempt_id'], result['source_attempt_id'], result['launcher_exit']),
                         (record['replacement_attempt_id'], 'att-source', 73))
        self.assertIn('did not start (admission-busy); nothing ran', result['next_step'])
        self.assertIn('reason=admission-busy', result['launcher_diagnostic'])
        self.assertNotIn('retry_when', result)
        # The automatic resume reads it as the existing "the owner did not start" wait.
        self.assertEqual(CAP._pause(result, lambda: 0.0)[1], 'launch-not-started')

    def test_replacement_refused_handover_unreadable_with_a_stable_lineage_is_the_lineage_wait(self):
        record, before = self._claimed_owner()
        closed = self._closed_before_start(record, before)
        aid = record['replacement_attempt_id']
        result = self._launch_refused(record, closed, HANDOVER_UNREADABLE_REFUSAL.format(attempt_id=aid))
        wait = R.route_authority.LINEAGE_UNREADABLE_WAIT
        self.assertEqual((result['state'], result['reason'], result['next_action'], result['retry_when']),
                         ('needs-attention', 'handover-unreadable', 'same-command', wait.retry_when), result)
        # Judged again after the launch: the lineage reads now, so the same command is the way on.
        self.assertEqual(result['detail'], f'attempt {aid}, registered parent parent: readable again now')
        self.assertEqual((result['attempt_id'], result['launcher_exit']), (aid, 73))
        self.assertIn('lineage-observation-changed', result['launcher_diagnostic'])
        self.assertNotIn('required_action', result)

    def test_replacement_refused_handover_unreadable_while_the_lineage_stays_unclear_names_why(self):
        import dispatch_seat_handover as H
        record, before = self._claimed_owner()
        closed = self._closed_before_start(record, before)
        aid = record['replacement_attempt_id']
        unreadable = mock.patch.object(H, '_readable_lineage_signature',
                                       side_effect=OSError('lineage-directory-changed'))
        try:
            result = self._launch_refused(record, closed, HANDOVER_UNREADABLE_REFUSAL.format(attempt_id=aid),
                                          after_launch=unreadable.start)
        finally:
            unreadable.stop()
        self.assertEqual((result['state'], result['reason'], result['next_action']),
                         ('needs-attention', 'handover-unreadable', 'same-command'), result)
        self.assertEqual(result['retry_when'], R.route_authority.LINEAGE_UNREADABLE_WAIT.retry_when)
        self.assertEqual(result['detail'], f'attempt {aid}, registered parent parent: lineage-directory-changed')
        self.assertNotIn('required_action', result)

    def test_a_refusal_not_proven_for_this_attempt_and_parent_stays_launch_pending(self):
        handover = HANDOVER_UNREADABLE_REFUSAL
        cases = [  # (name, launcher output, exit, closed-row changes, the launcher closes a row)
            ('missing-reason', 'check=failed\ndetail=x\nchild_spawned=0\n', 73, {}, True),
            ('other-shape', ADMISSION_BUSY_REFUSAL.replace('=admission-busy', '=admission-busy:held'), 73, {}, True),
            ('other-reason', ADMISSION_BUSY_REFUSAL.replace('admission-busy', 'producer-binding-mismatch'),
             73, {}, True),
            ('unstructured', 'admission-busy\nhandover-unreadable\n', 73, {}, True),
            ('later-check', ADMISSION_BUSY_REFUSAL + 'check=ok\n', 73, {}, True),
            ('exit-code-alone', 'check=failed\nreason=launch-error\n', 73, {}, True),
            ('other-exit', ADMISSION_BUSY_REFUSAL, 75, {}, True),
            ('exit-64', ADMISSION_BUSY_REFUSAL, 64, {}, True),
            ('other-attempt', handover.format(attempt_id='att-another-launch'), 73, {}, True),
            ('no-row', ADMISSION_BUSY_REFUSAL, 73, {}, False),
            ('row-not-closed-before-start', ADMISSION_BUSY_REFUSAL, 73, {'launch_outcome': 'spawned'}, True),
            ('parent-attempt-changed', ADMISSION_BUSY_REFUSAL, 73, {'parent_attempt_id': 'att-other-parent'}, True),
            ('parent-session-changed', handover, 73, {'parent_sid': 'foreign'}, True),
            # A successor session's replacement whose parent cannot be read after the launch (the last value).
            ('parent-session-changed-unreadable', handover, 73, {'parent_sid': 'successor'}, True, 'unreadable'),
            ('parent-session-changed-unreadable-admission', ADMISSION_BUSY_REFUSAL, 73,
             {'parent_sid': 'successor'}, True, 'unreadable'),
        ]
        import dispatch_seat_handover as H
        record, before = self._claimed_owner()
        for name, output, code, changes, closes, *unreadable in cases:
            with self.subTest(name=name), contextlib.ExitStack() as after:
                closed = self._closed_before_start(record, before, **changes)
                output = output.replace('{attempt_id}', record['replacement_attempt_id'])
                result = self._launch_refused(record, closed if closes else '', output, code, after_launch=(
                    (lambda: after.enter_context(mock.patch.object(H, '_readable_lineage_signature',
                        side_effect=OSError('lineage-directory-changed')))) if unreadable else None))
                self.assertEqual((result['state'], result['reason'], result['launcher_exit']),
                                 ('needs-attention', 'replacement-launch-pending', code), result)
                # The launcher's own refusal and its attempt stay in the receipt, as before.
                self.assertEqual(result['attempt_id'], record['replacement_attempt_id'])
                self.assertIn(output.strip(), result['launcher_diagnostic'])
                for key in ('required_action', 'launch_reason', 'retry_when', 'detail'):
                    self.assertNotIn(key, result)

    def test_a_frame_replacement_refused_admission_busy_joins_the_resume_later_wait(self):
        # A frame/unit replacement met the same busy admission lock as an
        # owner: it joins the existing resume-later wait the automatic
        # resume arms, instead of the generic pending label nothing re-drives.
        import capacity_auto_resume as CAP
        record = self.claim()
        closed = self._closed_before_start(record, self.jobs.read_text(), worker_type='frame')
        result = self._launch_refused(record, closed, ADMISSION_BUSY_REFUSAL)
        self.assertEqual((result['state'], result['reason'], result['required_action'], result['launch_reason']),
                         ('needs-attention', 'replacement-launch-not-started', 'resume-later', 'admission-busy'), result)
        self.assertIn('did not start (admission-busy); nothing ran', result['next_step'])
        self.assertIn('reason=admission-busy', result['launcher_diagnostic'])
        self.assertEqual(CAP._pause(result, lambda: 0.0)[1], 'launch-not-started')

    def test_admission_busy_for_other_worker_does_not_arm_frame_unit_retry(self):
        self.meta.update(worker_type="stage", dispatch_depth="2")
        self.write(self.meta)
        record = self.claim()
        closed = self._closed_before_start(record, self.jobs.read_text(),
                                           worker_type="stage", dispatch_depth="2")
        result = self._launch_refused(record, closed, ADMISSION_BUSY_REFUSAL)
        self.assertEqual(result["reason"], "replacement-launch-pending", result)
        self.assertNotIn("required_action", result)
        self.assertNotIn("launch_reason", result)

    def test_launched_owner_rows_are_never_unlaunched(self):
        base={**self.meta,'worker_type':'owner','note':'dead-producer-binding-failed',
              'launch_outcome':'never-launched','launch_claimed':'0'}
        self.assertEqual(R.death_kind(['now','done'],base),'unlaunched')
        claimed_but_never_started={**base,'note':'dead-governor-reservation-transfer',
                                   'launch_claimed':'1'}
        self.assertEqual(R.death_kind(['now','done'],claimed_but_never_started),'unlaunched')
        for changes in ({'launch_started':'1'},{'pid':'4242'},
                        {'worker_type':'stage','dispatch_depth':'2'},{'launch_outcome':''}):
            with self.subTest(changes=changes):
                self.assertNotEqual(R.death_kind(['now','done'],{**base,**changes}),'unlaunched')
        self.assertNotEqual(R.death_kind(['now','open'],base),'unlaunched')

    def test_unlaunched_recovery_text_says_it_never_started(self):
        self._unlaunched_owner()
        record=self.claim()
        text=R.recovery_instructions(SimpleNamespace(automatic_retry_of='att-source',worker_type='owner',
                                     jobs_path=self.jobs,attempt_id=record['replacement_attempt_id']))
        self.assertIn('never started',text)
        self.assertNotIn('You replace exact-dead attempt',text)

    def test_owner_takeover_observes_merge_without_mutation_commit_or_publication(self):
        import commit_policy
        self.route.update(entry_scope_contract_version=1, entry_execution_scope="complete",
                          work_request={"text": "Publish the PR and verify final CI."})
        self.path.write_text(json.dumps(self.route), encoding="utf-8")
        self._blocked_owner()
        git = ["git", "-C", str(self.root)]
        subprocess.run(["git", "-C", str(self.root), "init", "-q", "-b", "task"], check=True)
        subprocess.run([*git, "config", "user.email", "fixture@example.test"], check=True)
        subprocess.run([*git, "config", "user.name", "Fixture"], check=True)
        source = self.root / "source.txt"
        source.write_text("base\n", encoding="utf-8")
        subprocess.run([*git, "add", "source.txt"], check=True)
        subprocess.run([*git, "commit", "-q", "-m", "base"], check=True)
        subprocess.run([*git, "switch", "-c", "merge-source"], check=True, capture_output=True)
        (self.root / "merge-source.txt").write_text("incoming\n", encoding="utf-8")
        subprocess.run([*git, "add", "merge-source.txt"], check=True)
        subprocess.run([*git, "commit", "-q", "-m", "incoming"], check=True)
        subprocess.run([*git, "switch", "task"], check=True, capture_output=True)
        subprocess.run([*git, "merge", "--no-commit", "--no-ff", "merge-source"],
                       check=True, capture_output=True)
        git_dir = self.root / ".git"
        before = {name: (git_dir / name).read_bytes() for name in ("MERGE_HEAD", "index")}
        source_before = source.read_bytes()
        self._answer()
        result, _commands = self._launch()
        record = result["record"]
        text = R.recovery_instructions(SimpleNamespace(automatic_retry_of="att-source",
            worker_type="owner", jobs_path=self.jobs, attempt_id=record["replacement_attempt_id"]))
        owner_args = SimpleNamespace(worker_type="owner", dispatch_depth=1, route_file=str(self.path),
            route_id=self.route["route_id"], route_hash=self.route["route_hash"], worktree=str(self.root),
            owner_route_binding=None)
        self.assertIn("A merge is in progress", text)
        self.assertIn("Leave the merge, source files, and index untouched", text)
        self.assertEqual(commit_policy.git_operation(self.root), "merge")
        self.assertFalse(commit_policy.may_commit(owner_args))
        self.assertIsNone(commit_policy.task_publish_scope(owner_args))
        self.assertEqual({name: (git_dir / name).read_bytes() for name in before}, before)
        self.assertEqual(source.read_bytes(), source_before)

    def _blocked_owner(self):
        """An owner that ended BLOCKED with its input channel opened at launch, as its supervisor leaves it."""
        import dispatch_owner_input as I
        meta = {**self.meta, 'worker_type': 'owner', 'launch_started': '1',
                'note': 'dead-worker-blocked', 'failure_class': 'blocked'}
        self.write(meta, 'open')
        I.initialize_owner_input(self.jobs, meta['attempt_id'], 'claude-next-turn')
        rewrite(self.jobs, self.jobs.read_text().replace('\topen\t', '\tdone\t'))
        return meta

    def _answer(self, aid='att-source', text='approved: start the full run', request_id='answer-1'):
        import dispatch_owner_input as I
        return I.submit(self.jobs, aid, text, request_id)

    def _launch(self, aid='att-source'):
        commands = []
        with mock.patch('dispatch_capacity_evidence.harness_hold', return_value=None):
            result = R.advance(self.jobs, aid, authority_check=lambda *_: True, resume_capacity=True,
                               run=lambda command, **kw: commands.append(command)
                               or SimpleNamespace(returncode=0, stdout='', stderr=''))
        return result, commands

    # -- U7/U4 default budget: a repeated runtime end stops at the budget state -------------------
    def _runtime_end(self, **changes):
        """Hand-built shape of an owner (or BC45 frame leg) whose runtime ended with no result."""
        worker = changes.pop('worker_type', 'owner')
        meta = {**self.meta, 'worker_type': worker, 'launch_started': '1', 'note': 'dead-runtime-exit',
                'failure_class': 'runtime', 'terminal_event': 'dispatch.supervisor.error',
                'supervisor_lease': 'flock-v1',
                'supervisor_lease_file': str(D.supervisor_lease_path(self.jobs, 'att-source')), **changes}
        meta.pop('launch_outcome', None)
        self.write(meta)
        return meta

    def _claim_runtime_end(self):
        with mock.patch('codex_dispatch_terminal.inspect_terminal_attempt',
                        return_value={'state': 'absent', 'failure_class': ''}):
            return self.claim()

    def _second_runtime_end(self, worker_type, first_row=None, **second):
        parent = self._runtime_end(worker_type=worker_type, **(first_row or {}))
        first = self._claim_runtime_end()
        self.assertEqual(first['proof']['death_kind'], 'runtime')
        successor = self._successor(first, parent, status='open')
        columns = {'note': 'dead-runtime-exit', 'failure_class': 'runtime',
                   'terminal_event': 'dispatch.supervisor.error', 'launch_started': '1',
                   'supervisor_lease': 'flock-v1',
                   'supervisor_lease_file': str(D.supervisor_lease_path(self.jobs, successor['attempt_id'])),
                   **second}
        ended = self._die(successor, **columns)
        return ended

    def _bound_launch(self, aid='att-source'):
        """A bound parent carrier's advance (rewake/Codex): no explicit `start`."""
        commands = []
        with mock.patch('dispatch_capacity_evidence.harness_hold', return_value=None):
            result = R.advance(self.jobs, aid, authority_check=lambda *_: True,
                               run=lambda command, **kw: commands.append(command)
                               or SimpleNamespace(returncode=0, stdout='', stderr=''))
        return result, commands

    def test_bound_carrier_launches_a_runtime_owner_successor(self):
        """A runtime end is launched by the parent's bound carrier without a person's `start`."""
        self._runtime_end(reconcile_reason='resource-outbox-binding-changed')
        result, commands = self._bound_launch()
        self.assertEqual((result['reason'], len(commands)), ('replacement-launch-pending', 1))
        self.assertEqual(result['record']['proof']['death_kind'], 'runtime')
        self.assertEqual(result['record']['proof']['note'], 'dead-runtime-exit')

    def _outage_log(self, message="Can't reach the API server (EAI_AGAIN)", **row):
        log = self.root / 'outage.jsonl'
        log.write_text(json.dumps({'type': 'result', 'is_error': True, 'subtype': 'success',
                                   'api_error': 'connection_failed', 'result': 'API Error: ' + message, **row}) + '\n')
        return str(log)

    def test_a_bound_carrier_holds_the_one_replacement_until_the_api_host_answers(self):
        for worker in ('owner', 'frame'):
            with self.subTest(worker=worker):
                self.tearDown_case()
                self._runtime_end(worker_type=worker, note='dead-runtime-error', harness='claude',
                                  delivery_intent='1', log_file=self._outage_log())
                reserved = R.accept_terminal_delivery_duty(self.jobs, 'att-source')   # the notice's own claim
                with mock.patch('execution_access_diagnose.api_reachable', return_value=False) as probe:
                    for _ in range(3):
                        held, commands = self._bound_launch()
                        self.assertEqual((held['state'], held['reason'], commands),
                                         ('needs-attention', R.NETWORK_WAIT, []))
                        self.assertEqual(R.network_held([held]), {'att-source'})
                        self.assertEqual(R.validate_attention(self.jobs, [held]), [held])
                    self.assertEqual({call.args[0] for call in probe.call_args_list}, {'claude'})
                    # a person's explicit `start` is not held
                    commands = []
                    R.advance(self.jobs, 'att-source', authority_check=lambda *_: True, resume_capacity=True,
                              run=lambda command, **_kw: commands.append(command)
                              or SimpleNamespace(returncode=0, stdout='', stderr=''))
                    self.assertEqual(len(commands), 1)
                with mock.patch('execution_access_diagnose.api_reachable', return_value=True):
                    launched, commands = self._bound_launch()
                self.assertEqual((launched['reason'], len(commands)), ('replacement-launch-pending', 1))
                self.assertEqual(R.network_held([launched], {'att-source'}), set())
                self.assertEqual(launched['attempt_id'], reserved['replacement_attempt_id'])
                self.assertEqual(len(list((R._directory(self.jobs) / 'claims').glob('*.json'))), 1)

    def test_only_a_look_known_to_be_passing_keeps_a_hold(self):
        self._runtime_end(note='dead-runtime-error', harness='claude', log_file=self._outage_log())

        def refuse(reason, cause=None):
            def look(*_args):
                raise D.DispatchContractError(reason) from cause
            return look

        stale = OSError(116, 'Stale file handle')
        for name, authority, passing in (
                ('read error', mock.Mock(side_effect=stale), True),
                ('typed read error', refuse('replacement-record-unreadable', stale), True),
                ('parent not proven at this moment', lambda *_: False, True),
                ('lineage not readable', refuse('handover-unreadable'), True),
                ('damaged record', refuse('replacement-record-unreadable', ValueError('not JSON')), False),
                ('unexpected value', mock.Mock(side_effect=ValueError('bad')), False),
                ('route file gone', refuse('replacement-route-unreadable'), False),
                ('a person said no', refuse('replacement-human-gate-changed-scope'), False),
                ('closed cycle', refuse('replacement-producer-not-open'), False),
                ('changed input', refuse('replacement-input-drift'), False),
                ('a name nobody listed', refuse('replacement-a-name-no-one-has-seen-yet'), False)):
            with self.subTest(name=name):
                look = R.advance(self.jobs, 'att-source', authority_check=authority,
                                 run=lambda *a, **k: self.fail('launched'))
                self.assertEqual(look['state'], 'needs-attention')
                self.assertEqual(R.network_held([look], {'att-source'}), {'att-source'} if passing else set())
                self.assertEqual(R.network_held([look]), set())            # it starts none either
                self.assertEqual(R.network_held([look], {'att-other'}), set())
        tried = {'source_attempt_id': 'att-source', 'reason': 'handover-unreadable', 'record': {}}
        self.assertEqual(R.network_held([tried], {'att-source'}), set())   # its launcher was refused, not the look

    def test_the_carriers_own_record_says_what_it_waits_for(self):
        arm = self.root / 'rewake-arms' / 'att-source.json'
        arm.parent.mkdir()
        mine = D.process_launch_identity(os.getpid())
        holder = [mine['pid'], mine['pid_start'], mine['pid_ns']]
        for name, record, expected in (
                ('holding', {'state': 'waiting', 'wait': R.NETWORK_WAIT, 'holder': holder}, True),
                ('carrier gone', {'state': 'waiting', 'wait': R.NETWORK_WAIT, 'holder': [holder[0], '1', holder[2]]}, False),
                ('carrier not visible from here',
                 {'state': 'waiting', 'wait': R.NETWORK_WAIT, 'holder': [*holder[:2], 'pid:[1]']}, False),
                ('waiting for the run', {'state': 'waiting', 'holder': holder}, False),
                ('handed over', {'state': 'ended', 'holder': holder}, False)):
            with self.subTest(name=name):
                arm.write_text(json.dumps(record))
                self.assertEqual(R.network_wait_recorded(self.jobs, 'att-source'), expected)
        arm.unlink()
        self.assertFalse(R.network_wait_recorded(self.jobs, 'att-source'))

    def test_another_cause_of_death_never_asks_the_network(self):
        for name, changes in (
                ('provider 5xx', {'note': 'dead-runtime-error',
                                  'log_file': self._outage_log('502 upstream ECONNREFUSED', api_error_status=502)}),
                ('auth', {'note': 'dead-auth', 'failure_class': 'auth'}), ('exit', {})):
            with self.subTest(name=name), mock.patch(
                    'execution_access_diagnose.api_reachable', side_effect=AssertionError('asked')):
                self.tearDown_case()
                self._runtime_end(harness='claude', **changes)
                with mock.patch('codex_dispatch_terminal.inspect_terminal_attempt',
                                return_value={'state': 'absent', 'failure_class': ''}):
                    result, commands = self._bound_launch()
                self.assertEqual((result['reason'], len(commands)), ('replacement-launch-pending', 1))

    def test_policy_refusal_can_release_a_bound_parent_notice_when_no_alternative_exists(self):
        self._runtime_end(provider_failure_kind="cyberPolicy", model="fixture-model")
        result = R.advance(
            self.jobs, "att-source", authority_check=lambda *_: True,
            run=lambda *_args, **_kw: SimpleNamespace(returncode=65,
                stdout="reason=provider-refusal-no-alternative\n", stderr=""))
        self.assertEqual(result["reason"], "provider-refusal-no-alternative")
        self.assertEqual(result["failure"], "cyberPolicy")
        self.assertEqual(R.recovery_delivery_state(self.jobs, "att-source"), "settled")
        self.assertIn("same harness and model", result["detail"])
        # A later explicit start may choose a new pin/model in the same claim.
        runs = []
        R.advance(self.jobs, "att-source", authority_check=lambda *_: True, resume_capacity=True,
                  run=lambda command, **_kw: runs.append(command)
                  or SimpleNamespace(returncode=65, stdout="", stderr=""))
        self.assertEqual(len(runs), 1)

    def test_a_refused_owner_waits_for_the_other_harness_to_leave_capacity(self):
        spec = importlib.util.spec_from_file_location(
            'replacement_owner_capacity_fixture', Path(__file__).with_name('dispatch_owner.test.py'))
        suite = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(suite)
        selector = suite.RouteOwnerPinTest()
        self.addCleanup(selector.doCleanups)
        path = selector._route(sealed=('claude', 'codex'))
        self.addCleanup(shutil.rmtree, path.parent)
        self._runtime_end(note='dead-runtime-error', provider_failure_kind='cyberPolicy', model='fixture-model')
        usage = {'claude': 'limited(2100-01-01T00:10:00Z)',
                 'codex': 'limited(2100-01-01T00:00:00Z)', 'opencode': 'ok'}
        launches = []
        replacement_source = R.replacement_source

        def run(command, **_kwargs):
            attempt = command[command.index('--attempt-id') + 1]
            selection = selector._launch(path, None, usage=usage,
                extra=('--automatic-retry-of', 'att-source', '--attempt-id', attempt))
            launches.extend(selection.calls)
            return SimpleNamespace(returncode=selection.rc, stdout=selection.out, stderr='')

        def hold(_jobs, harness, **_kwargs):
            if usage[harness] == 'ok':
                return None
            return {'label': usage[harness], 'until_epoch': 4102445400 if harness == 'claude' else 4102444800}

        with mock.patch.object(R, 'replacement_source',
                               side_effect=lambda _jobs, prior, next_: replacement_source(self.jobs, prior, next_)), \
             mock.patch('model_profile.resolve_runtime_profile', return_value=({'model': 'fixture-model'}, {})), \
             mock.patch('dispatch_capacity_evidence.harness_hold', side_effect=hold):
            waited = R.advance(self.jobs, 'att-source', authority_check=lambda *_: True, run=run)
            self.assertEqual((waited['reason'], waited.get('harness'), waited.get('retry_at'), launches),
                             ('replacement-capacity-wait', 'claude', '2100-01-01T00:10:00Z', []))
            usage.update(claude='ok', codex='ok')
            R.advance(self.jobs, 'att-source', authority_check=lambda *_: True, resume_capacity=True, run=run)
        self.assertEqual([Path(command[0]).parts[-3] for command in launches], ['claude'])

    def test_a_second_content_refusal_in_a_row_returns_to_the_parent(self):
        """The selector leaves a refused pair out, so A -> B -> C would alternate forever."""
        refused = {'note': 'dead-runtime-error', 'failure_class': 'runtime',
                   'provider_failure_kind': 'cyberPolicy', 'model': 'fixture-codex'}
        second_ends = (({'harness': 'claude', 'model': 'fixture-claude', 'provider_failure_kind': 'refusal'},
                        ('automatic-replacement-exhausted', 0)),
                       ({'harness': 'claude', 'model': 'fixture-claude'},
                        ('replacement-launch-pending', 1)))
        for second, expected in second_ends:
            with self.subTest(second=second):
                self.tearDown_case()
                parent = self._runtime_end(**refused)
                first, commands = self._bound_launch()
                self.assertEqual((first['reason'], len(commands)), ('replacement-launch-pending', 1))
                self.assertIn('--automatic-retry-of', commands[0])
                successor = self._successor(first['record'], parent, status='open')
                successor.pop('provider_failure_kind')   # only B's own end writes its kind
                ended = self._die(successor, note='dead-runtime-error', failure_class='runtime',
                                  terminal_event='dispatch.supervisor.error', launch_started='1',
                                  supervisor_lease='flock-v1', supervisor_lease_file=str(
                                      D.supervisor_lease_path(self.jobs, successor['attempt_id'])), **second)
                result, commands = self._bound_launch(ended['attempt_id'])
                self.assertEqual((result['reason'], len(commands)), expected)

    def test_a_fixed_replay_stops_on_a_content_refusal(self):
        """A frame or batch replay keeps its harness and model, so it cannot avoid the refused pair."""
        self._runtime_end(worker_type='frame', note='dead-runtime-error',
                          provider_failure_kind='cyberPolicy', model='fixture-codex')
        result, commands = self._bound_launch()
        self.assertEqual((result['reason'], result['failure'], commands),
                         ('provider-refusal-no-alternative', 'cyberPolicy', []))
        self.assertIn('same harness and model', result['detail'])
        self.assertIsNone(R.accept_terminal_delivery_duty(self.jobs, 'att-source'))

    def test_a_pin_names_the_model_that_was_or_was_not_refused(self):
        source = {'harness': 'codex', 'model': 'fixture-refused', 'provider_failure_kind': 'cyberPolicy',
                  'note': 'dead-runtime-error', 'failure_class': 'runtime'}
        with mock.patch('model_profile.resolve_runtime_profile', return_value=({'model': 'fixture-refused'}, {})):
            self.assertEqual(R.refused_profile_harness(source, 'deep'), 'codex')
            self.assertEqual(R.refused_profile_harness(
                source, 'deep', pin={'harness': 'codex', 'model': 'fixture-refused'}), 'codex')
            self.assertIsNone(R.refused_profile_harness(
                source, 'deep', pin={'harness': 'codex', 'model': 'fixture-pinned'}))
            self.assertIsNone(R.refused_profile_harness({**source, 'provider_failure_kind': 'usageLimitExceeded'},
                                                        'deep'))

    def test_a_supervisor_tick_does_not_launch_a_runtime_end(self):
        self._runtime_end()
        result = R.advance(self.jobs, 'att-source',
                           run=lambda *a, **k: self.fail('a supervisor tick launched'))
        self.assertEqual(result, {'state': 'not-applicable'})
        self.assertFalse((R._directory(self.jobs) / 'claims').exists())

    def test_repeated_same_runtime_owner_death_stops_at_budget(self):
        ended = self._second_runtime_end('owner', note='dead-protocol')   # note differs; columns do not
        with mock.patch('codex_dispatch_terminal.inspect_terminal_attempt',
                        return_value={'state': 'absent', 'failure_class': ''}):
            with self.assertRaises(D.DispatchContractError) as caught:
                R.claim(self.jobs, ended['attempt_id'])
        self.assertEqual(caught.exception.reason, 'automatic-replacement-exhausted')

    def test_changed_frame_failure_class_replaces_again(self):
        launch = {'note': 'dead-launch-exit-1', 'failure_class': 'launch', 'terminal_event': ''}
        ended = self._second_runtime_end('frame', launch, **{**launch, 'failure_class': 'protocol'})
        with mock.patch('codex_dispatch_terminal.inspect_terminal_attempt',
                        return_value={'state': 'absent', 'failure_class': ''}):
            self.assertEqual(R.claim(self.jobs, ended['attempt_id'])['proof']['death_kind'], 'runtime')

    def test_owner_transport_death_keeps_its_no_cutoff_policy_for_an_explicit_start(self):
        """SD-157: an explicit `start` replaces an owner's `dead-runtime-*` death every time."""
        ended = self._second_runtime_end('owner')   # same columns, note dead-runtime-exit
        with mock.patch('codex_dispatch_terminal.inspect_terminal_attempt',
                        return_value={'state': 'absent', 'failure_class': ''}):
            second = R.claim(self.jobs, ended['attempt_id'], resume_capacity=True)
        self.assertEqual(second['proof']['death_kind'], 'runtime')

    def test_the_same_runtime_owner_death_stops_an_automatic_replacement_at_the_budget(self):
        """The bound carrier's automatic path replaces an observed column once; a repeat is a budget
        fact reported to the current seat, not another launch."""
        ended = self._second_runtime_end('owner')   # same columns, note dead-runtime-exit
        with mock.patch('codex_dispatch_terminal.inspect_terminal_attempt',
                        return_value={'state': 'absent', 'failure_class': ''}):
            with self.assertRaises(D.DispatchContractError) as caught:
                R.claim(self.jobs, ended['attempt_id'])
        self.assertEqual(caught.exception.reason, 'automatic-replacement-exhausted')
        with mock.patch('dispatch_capacity_evidence.harness_hold', return_value=None):
            result = R.advance(self.jobs, ended['attempt_id'], authority_check=lambda *_: True,
                               run=lambda *a, **k: self.fail('an exhausted carrier launched'))
        self.assertEqual((result['state'], result['reason']),
                         ('needs-attention', 'automatic-replacement-exhausted'))
        self.assertEqual(result['source_attempt_id'], ended['attempt_id'])

    def test_changed_harness_or_failure_class_replaces_again(self):
        for change in ({'failure_class': 'protocol'}, {'terminal_event': 'dispatch.supervisor.other'},
                       {'harness': 'claude'}):
            with self.subTest(change=change):
                self.tearDown_case()
                ended = self._second_runtime_end('owner', **change)
                with mock.patch('codex_dispatch_terminal.inspect_terminal_attempt',
                                return_value={'state': 'absent', 'failure_class': ''}):
                    second = R.claim(self.jobs, ended['attempt_id'])
                self.assertEqual(second['proof']['death_kind'], 'runtime')

    def test_repeated_same_launch_failure_stops_at_budget(self):
        launch = {'note': 'dead-launch-exit-1', 'failure_class': 'launch', 'terminal_event': ''}
        ended = self._second_runtime_end('frame', launch, **launch)
        with mock.patch('codex_dispatch_terminal.inspect_terminal_attempt',
                        return_value={'state': 'absent', 'failure_class': ''}):
            with self.assertRaises(D.DispatchContractError) as caught:
                R.claim(self.jobs, ended['attempt_id'])
        self.assertEqual(caught.exception.reason, 'automatic-replacement-exhausted')

    def test_sd106_recovery_flags_stop_the_claim_at_the_budget_state(self):
        """U7-D2: `retry_ordinal`, `recovery_exhausted` and `start_permitted` are the receipt-unavailable
        recovery's own records (`dispatch-recovery.py`: a retry already claimed for this edge, or its
        route-wide cascade spent). The general claim reads them as the budget it is, not as a harm refusal."""
        for flags in ({'retry_ordinal': '1'}, {'recovery_exhausted': '1'}, {'start_permitted': '0'}):
            with self.subTest(flags=flags):
                self.tearDown_case()
                meta = self._runtime_end(**flags)
                self.assertTrue(R._budget_exhausted(self.jobs, meta, capacity=True))
                with mock.patch('codex_dispatch_terminal.inspect_terminal_attempt',
                                return_value={'state': 'absent', 'failure_class': ''}):
                    with self.assertRaises(D.DispatchContractError) as caught:
                        R.claim(self.jobs, 'att-source')
                self.assertEqual(caught.exception.reason, 'automatic-replacement-exhausted')
                self.assertFalse((R._directory(self.jobs) / 'claims').exists())
        self.tearDown_case()
        meta = self._runtime_end()
        self.assertFalse(R._budget_exhausted(self.jobs, meta, capacity=True))   # no flag: no budget

    def test_competing_successor_stays_protected_in_claim(self):
        parent = self._runtime_end()
        first = self._claim_runtime_end()
        successor = self._successor(first, parent, status='open')
        self._successor_competitor = successor
        rows = R._rows(self.jobs.read_text().splitlines())
        competitor = {**parent, 'attempt_id': 'att-rival', 'automatic_retry_of': 'att-source'}
        with self.assertRaises(D.DispatchContractError) as caught:
            R._no_competing_successor({**rows, 'att-rival': (['now', 'open'], competitor)}, 'att-source')
        self.assertEqual(caught.exception.reason, 'automatic-replacement-exhausted')

    # -- U7 observed continuation: an unanswered BLOCKED / format-error owner end ------------------
    def _observed_owner(self, *, with_log=True, **changes):
        """Hand-built shape of an owner that ended BLOCKED outside any gate; no recorded copy needed."""
        import dispatch_owner_input as I
        log = self.root / 'owner.log'
        if with_log:
            log.write_text('owner final result\n')
        meta = {**self.meta, 'worker_type': 'owner', 'launch_started': '1',
                'note': 'dead-worker-blocked', 'failure_class': 'blocked',
                **({'log_file': str(log)} if with_log else {}), **changes}
        meta.pop('launch_outcome', None)
        self.write(meta, 'open')
        I.initialize_owner_input(self.jobs, meta['attempt_id'], 'claude-next-turn')
        rewrite(self.jobs, self.jobs.read_text().replace('\topen\t', '\tdone\t'))
        return meta

    def _observed_launch(self, report):
        with mock.patch.object(R, '_blocked_handoff', return_value=report):
            return self._launch()

    def _owner_failure_in_git(self, parent_harness='codex', *, worker='codex', verdict='FAIL',
                              change=None, **row_updates):
        from harness_capabilities import parent_completion

        worktree = self.root / 'worktree'
        worktree.mkdir()
        git = ['git', '-C', str(worktree)]
        subprocess.run([*git, 'init', '-q', '-b', 'task'], check=True)
        source = worktree / 'source.txt'
        source.write_text('base\n')
        subprocess.run([*git, 'add', 'source.txt'], check=True)
        commit = [*git, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                  'commit', '-qm', 'fixture']
        subprocess.run(commit, check=True)
        head = subprocess.check_output([*git, 'rev-parse', 'HEAD'], text=True).strip()
        self.route.update(cwd=str(worktree), source_commit=head)
        self.args.worktree = str(worktree)
        self.bind_fixture_route()
        self.bind_source_parent(harness=parent_harness, worker=worker, carrier=True)
        artifact_root = worktree / 'cycle-output'
        artifact_root.mkdir()
        report = artifact_root / 'report.md'
        report.write_text('The work is unfinished.\n')
        log = self.root / 'owner.jsonl'
        envelope = f'artifact: {report}\nverdict: {verdict}\nblocker: unfinished'
        log.write_text(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False,
                                   'result': envelope}) + '\n')
        meta = {**self.meta, 'worker_type': 'owner', 'capability': 'autopilot-code',
                'launch_claimed': '1', 'launch_started': '1', 'launch_clean_head': head,
                'artifact_root': str(artifact_root), 'log_file': str(log),
                'parent_harness': parent_harness,
                'parent_completion_delivery': parent_completion(parent_harness)['carrier'],
                **row_updates}
        meta.pop('launch_outcome', None)
        self.write(meta, 'open', worktree=worktree)
        if change == 'tracked':
            source.write_text('edited\n')
        elif change == 'untracked':
            (worktree / 'new.txt').write_text('new source\n')
        elif change == 'commit':
            subprocess.run([*commit, '--allow-empty'], check=True)
        elif change == 'child':
            self.write({**self.meta, 'attempt_id': 'att-child', 'dispatch_depth': '2',
                        'worker_type': 'stage', 'parent_attempt_id': 'att-source'}, append=True)
        elif change == 'non-git':
            shutil.rmtree(worktree / '.git')
        note = 'completed-supervisor' if verdict == 'PASS' else f'dead-worker-{verdict.lower()}'
        self.assertTrue(D.close_attempt_row(self.jobs, 'att-source', note,
                                            evidence={'failure_class': verdict.lower()}))
        return worktree, report

    def test_unchanged_failed_owner_offers_the_parent_one_existing_continuation(self):
        import dispatch_completion_join as join
        import dispatch_pending_delivery as pending
        import dispatch_supervision as supervision

        _, report = self._owner_failure_in_git()
        with mock.patch.object(join, '_wake_obligation_runner'), \
                mock.patch('peer_obligations.retain_registered_notice') as retain:
            result_path = join.materialize_after_terminal_close(self.jobs, 'att-source')
        self.assertIsNotNone(result_path)
        retain.assert_called_once()
        notice = retain.call_args.args[1]
        self.assertEqual(notice['receipt']['reason'], 'no-progress')
        claim = R.parent_resume_obligation(self.jobs, 'att-source')['claim']
        self.assertEqual(claim['proof']['source_result'], 'FAIL')
        self.assertEqual(claim['proof']['handoff'], str(report))
        original = json.loads(result_path.read_text())
        self.assertEqual(pending._replacement_disposition(self.jobs.parent, 'parent', original,
                                                          jobs=self.jobs), 'defer')
        arm = mock.Mock(return_value={'state': 'armed'})
        self.assertIsNotNone(supervision.continue_for_parent(
            notice, session_id='parent', recipient_kind='codex-native-queue', environ={}, arm=arm))
        arm.assert_called_once()

    def _continue_failed_owner(self, parent, worker, verdict, *, kept=True):
        import capacity_auto_resume as capacity
        import dispatch_completion_join as join
        import dispatch_pending_delivery as pending
        import dispatch_supervision as supervision
        from harness_capabilities import parent_completion

        worktree, report = self._owner_failure_in_git(parent, worker=worker)
        # The only modification since launch belongs to a declared artifact folder.
        (report.parent / 'trace.txt').write_text('run trace\n')
        carrier = parent_completion(parent)['carrier']
        parent_env = self.parent_env('parent', parent)
        source = 'att-source'
        initial_row = R.registry_rows(self.jobs)[source][1]
        launches = []
        with mock.patch.object(join, '_wake_obligation_runner'), \
                mock.patch('peer_obligations.retain_registered_notice') as retain:
            original_path = join.materialize_after_terminal_close(self.jobs, source)
            self.assertEqual(join.materialize_after_terminal_close(self.jobs, source), original_path)
            self.assertEqual(retain.call_args_list[0].args[1], retain.call_args_list[1].args[1])
        notice = retain.call_args.args[1]
        claim = R.parent_resume_obligation(self.jobs, source)['claim']
        next_id = claim['replacement_attempt_id']
        spawned = mock.Mock(return_value=None)

        def arm(result, path, jobs, **kwargs):
            return capacity.arm(result, path, jobs, spawn=spawned, **kwargs)

        self.assertIsNone(supervision.continue_for_parent(
            notice, session_id='stranger', recipient_kind=carrier, environ=parent_env, arm=arm))
        spawned.assert_not_called()
        started = supervision.continue_for_parent(
            notice, session_id='parent', recipient_kind=carrier, environ=parent_env, arm=arm)
        self.assertEqual(started['state'], 'armed')
        repeated = supervision.continue_for_parent(
            notice, session_id='parent', recipient_kind=carrier, environ=parent_env, arm=arm)
        self.assertEqual((repeated['state'], repeated['record']), ('already-armed', started['record']))
        spawned.assert_called_once()
        self.assertEqual(supervision.render_text(notice['receipt'], continued=started, lang='ko'),
                         '소스 변경 없이 FAIL로 끝나 작업을 한 번 이어 가는 중입니다.')

        def launch(command, **_):
            launches.append(command)
            self.assertEqual(command[command.index('--attempt-id') + 1], next_id)
            self.assertEqual(command[command.index('--route-evidence') + 1], str(self.path))
            prompt = R.recovery_instructions(SimpleNamespace(automatic_retry_of=source, worker_type='owner',
                                                              jobs_path=self.jobs, attempt_id=next_id))
            self.assertIn(f'ended FAIL without changing source. Report: {report}', prompt)
            self.assertIn('return BLOCKED and name it', prompt)
            self.assertIn('continue the approved work to completion', prompt)
            self._successor(claim, initial_row, 'open', worktree=worktree, seal_harness=worker)
            return SimpleNamespace(returncode=0, stdout='', stderr='')

        def parent_start(command, **kwargs):
            self.assertEqual(command[2:5], ['start', '--route', str(self.path)])
            with mock.patch.dict(os.environ, kwargs['env']):
                step = R.advance(self.jobs, source, run=launch, resume_capacity=True)
            self.assertEqual((step['state'], step['attempt_id']), ('running', next_id))
            note = 'completed-supervisor' if verdict == 'PASS' else f'dead-worker-{verdict.lower()}'
            self.assertTrue(D.close_attempt_row(self.jobs, next_id, note,
                                               evidence={'failure_class': verdict.lower()}))
            # The resumed owner may already have finished when start returns.
            return SimpleNamespace(returncode=0, stdout=json.dumps({'state': 'needs-attention',
                'reason': f'owner-{verdict.lower()}', 'owner_attempt_id': next_id}))

        with mock.patch.dict(os.environ, spawned.call_args.kwargs['env']), \
                mock.patch.object(capacity, '_notify') as notify, \
                mock.patch('peer_obligations.retain_registered_completion',
                           side_effect=None if kept else OSError('no store')) as retain_next, \
                mock.patch.object(R, '_capacity_hold', return_value=None):
            def resume():
                self.assertEqual(capacity.run(Path(started['record']), call=parent_start), 0)

            if parent == 'codex':
                # A managed parent that sees the original terminal row keeps
                # the existing join until the timer hands it the successor.
                def joined(attempts):
                    return {'state': 'ready', 'children': [{'attempt_id': item} for item in attempts]}

                checkpoint = lambda attempts: R.advance_batch(self.jobs, attempts)
                clock = SimpleNamespace(monotonic=time.monotonic, sleep=lambda _: resume())
                with mock.patch.object(supervision, 'time', clock), \
                        mock.patch.object(supervision, 'materialize') as extra_notice:
                    batch = supervision.wait_for_batch(join=joined, attempts={source}, jobs=self.jobs,
                                                      replacement_checkpoint=checkpoint)
                self.assertEqual(batch['children'], [{'attempt_id': next_id}])
                extra_notice.assert_not_called()
            else:
                resume()
            self.assertEqual(capacity.run(Path(started['record']), call=parent_start), 0)
        self.assertEqual(len(launches), 1)
        retain_next.assert_called_once_with(self.jobs, next_id, 'parent')
        if not kept:
            notify.assert_called_once()
            return
        notify.assert_not_called()

        rows = R.registry_rows(self.jobs)
        first, second = rows[source], rows[next_id]
        self.assertEqual(first[0][1], 'done')
        self.assertEqual({key: first[1][key] for key in initial_row}, initial_row)
        self.assertEqual(D.committed_outcome(second[0][1], second[1]), 'succeeded' if verdict == 'PASS' else 'failed')
        self.assertIsNone(R.death_kind(*second, jobs=self.jobs))
        self.assertFalse(supervision.notice_is_current(notice))
        self.assertEqual(len(list((R._directory(self.jobs) / 'claims').glob('*.json'))), 1)
        original = pending.read(self.jobs.parent, 'parent', initial_row['delivery_id'])
        self.assertEqual(original['expiry_reason'], pending.REPLACEMENT_LAUNCHED)
        with mock.patch.object(join, '_wake_obligation_runner'), \
                mock.patch('peer_obligations.retain_registered_notice') as retain:
            second_path = join.materialize_after_terminal_close(self.jobs, next_id)
            self.assertEqual(second_path, join.materialize_after_terminal_close(self.jobs, next_id))
            retain.assert_not_called()
        result = pending.claim(self.jobs.parent, 'parent', second[1]['delivery_id'],
                               claim_owner='parent-carrier', lease_seconds=60, jobs=self.jobs)
        self.assertEqual(result['receipt']['children'][0]['attempt_id'], next_id)
        action = 'advance-completed' if verdict == 'PASS' else 'inspect-done-failure'
        self.assertEqual(result['receipt']['children'][0]['required_action'], action)
        with self.assertRaises(pending.PendingDeliveryError):
            pending.claim(self.jobs.parent, 'parent', second[1]['delivery_id'],
                          claim_owner='other-carrier', lease_seconds=60, jobs=self.jobs)
        if parent == 'codex':
            # A later owner without a replacement predecessor still shares the
            # route's allowance; changing the attempt identity cannot renew it.
            aid = 'att-later-owner'
            later = {key: value for key, value in initial_row.items()
                     if not key.startswith('delivery_') and key not in {'note', 'failure_class'}}
            args = SimpleNamespace(**{**vars(self.args), 'attempt_id': aid,
                                     'replacement_input_argv': ['--start', '--attempt-id', aid]})
            later.update(D.parse_registry_metadata(R.seal_launch_input(args, worker, 'the raw task')))
            self.write({**later, 'attempt_id': aid}, 'open', append=True, worktree=worktree)
            self.assertTrue(D.close_attempt_row(self.jobs, aid, 'dead-worker-fail',
                                               evidence={'failure_class': 'fail'}))
            self.assertIsNone(R.accept_terminal_delivery_duty(self.jobs, aid))
            self.assertIsNone(R.source_reservation(self.jobs, aid))
        if verdict == 'PASS':
            import dispatch_terminal_commit as terminal_commit
            import work_intent

            slot = self.root / 'summary'
            slot.mkdir()
            request = SimpleNamespace(jobs=self.jobs, owner_attempt_id=next_id, route_file=self.path)
            with mock.patch.object(terminal_commit, '_completion_cost', return_value={}), \
                    mock.patch.object(terminal_commit, '_review_need', return_value=None), \
                    mock.patch.object(terminal_commit, '_correction', return_value=''):
                terminal_commit._seal_completion_summary(request, self.route, report, slot)
            summary = (slot / work_intent.SUMMARY_NAME).read_text()
            self.assertEqual(summary.count('Continued once after FAIL with no source changes.'), 1)

    def test_claude_parent_continues_an_unchanged_fail_once(self):
        self._continue_failed_owner('claude', 'opencode', 'FAIL')

    def test_codex_parent_continues_an_unchanged_fail_once(self):
        self._continue_failed_owner('codex', 'claude', 'FAIL')

    def test_opencode_parent_continues_an_unchanged_fail_once(self):
        self._continue_failed_owner('opencode', 'codex', 'FAIL')

    def test_a_successor_whose_completion_was_not_kept_is_told_by_the_ordinary_notice(self):
        self._continue_failed_owner('claude', 'codex', 'FAIL', kept=False)

    def test_the_claude_hook_carries_the_continuation_whichever_it_sees_first(self):
        import capacity_auto_resume as capacity
        import contextlib
        import dispatch_completion_join as join
        import io

        spec = importlib.util.spec_from_file_location(
            'rewake_for_continuation', Path(__file__).resolve().parents[1] / 'hooks/dispatch-owner-rewake.py')
        rewake = importlib.util.module_from_spec(spec)
        with mock.patch.dict(sys.modules, {spec.name: rewake}):
            spec.loader.exec_module(rewake)
            runtime = ('111', '222', 'pid:[333]')
            spawned, arm, said = mock.Mock(return_value=None), capacity.arm, io.StringIO()
            with mock.patch('peer_obligations.ensure_normal_runner', return_value=True), \
                    mock.patch.object(join, '_wake_obligation_runner'), \
                    mock.patch.dict(os.environ, {'AGENT_DISPATCH_JOBS': str(self.jobs)}), \
                    mock.patch.object(rewake, 'runtime_ancestry_binding', return_value=runtime), \
                    mock.patch.object(capacity, 'arm', side_effect=lambda *a, **k: arm(*a, **{**k, 'spawn': spawned})), \
                    mock.patch.object(rewake, 'wait_for_attempt', return_value=('ready', 'terminal-quiescent')), \
                    contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
                self._owner_failure_in_git('claude', parent_runtime_pid=runtime[0],
                                           parent_runtime_pid_start=runtime[1], parent_runtime_ns=runtime[2])
                claim = rewake.claim_arm(self.jobs, 'att-source', 'parent', fresh=True)
                join.materialize_after_terminal_close(self.jobs, 'att-source')
                launch = rewake.Launch('att-source', self.jobs, 'parent', armed='registry')
                payload = {'hook_event_name': 'PostToolUse', 'tool_name': 'Bash', 'session_id': 'parent',
                           'tool_input': {'command': 'x'}, 'tool_response': {'stdout': '', 'stderr': ''}}
                code = rewake._run_carrier_once(launch, claim, payload, {}, {'launch': launch, 'claim': claim},
                                                time.monotonic() + 20)
        self.assertEqual((code, spawned.call_count), (2, 1), said.getvalue())
        self.assertIn('continuing once', said.getvalue())

    def test_a_blocked_successor_keeps_the_ordinary_terminal_delivery(self):
        self._continue_failed_owner('opencode', 'opencode', 'BLOCKED')

    def test_pass_after_continuation_has_one_summary_line(self):
        self._continue_failed_owner('claude', 'codex', 'PASS')

    def _owner_is_not_continued(self, **fixture):
        import dispatch_completion_join as join
        self._owner_failure_in_git(**fixture)
        with mock.patch.object(join, '_wake_obligation_runner'), \
                mock.patch('peer_obligations.retain_registered_notice') as retain:
            path = join.materialize_after_terminal_close(self.jobs, 'att-source')
            retain.assert_not_called()
        self.assertIsNotNone(path)
        self.assertIsNone(R.source_reservation(self.jobs, 'att-source'))
        self.assertEqual(R.recovery_delivery_state(self.jobs, 'att-source'), 'none')

    def test_fail_with_a_dirty_worktree_is_delivered_as_before(self):
        self._owner_is_not_continued(change='tracked')

    def test_fail_with_new_untracked_source_is_delivered_as_before(self):
        self._owner_is_not_continued(change='untracked')

    def test_fail_after_a_commit_is_delivered_as_before(self):
        self._owner_is_not_continued(change='commit')

    def test_fail_with_a_child_is_delivered_as_before(self):
        self._owner_is_not_continued(change='child')

    def test_fail_with_a_registered_resource_is_delivered_as_before(self):
        with mock.patch('route_parent_close.linked_resources', return_value=[{'run_id': 'fixture'}]):
            self._owner_is_not_continued()

    def test_blocked_does_not_enter_the_unchanged_failure_path(self):
        self._owner_is_not_continued(verdict='BLOCKED')

    def test_pass_does_not_enter_the_unchanged_failure_path(self):
        self._owner_is_not_continued(verdict='PASS')

    def test_non_git_worktree_is_delivered_as_before(self):
        self._owner_is_not_continued(change='non-git')

    def test_unreadable_git_state_is_delivered_as_before(self):
        with mock.patch.object(R, '_git_readonly', return_value=None):
            self._owner_is_not_continued()

    def test_a_missing_clean_baseline_is_delivered_as_before(self):
        self._owner_is_not_continued(launch_clean_head='')

    def test_source_status_is_read_outside_the_registry_lock(self):
        import fcntl

        worktree, report = self._owner_failure_in_git()
        index = worktree / '.git' / 'index'
        original_index = index.read_bytes()
        status = R._git_readonly
        calls = []

        def read_status(*args, **kwargs):
            with Path(f'{self.jobs}.lock').open() as lock:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            calls.append(args)
            return status(*args, **kwargs)

        with mock.patch.object(R, '_git_readonly', side_effect=read_status), \
                mock.patch('peer_obligations.retain_registered_notice'):
            self.assertIsNotNone(R.accept_terminal_delivery_duty(self.jobs, 'att-source'))
        self.assertEqual(len(calls), 1)
        self.assertEqual(index.read_bytes(), original_index)
        self.assertIsNotNone(R.clean_source_head(worktree, report.parent))
        (worktree / 'source.txt').write_text('dirty at launch\n')
        self.assertIsNone(R.clean_source_head(worktree, report.parent))

    def test_blocked_owner_reply_before_claim_is_rendered_once(self):
        self._check_blocked_owner_replacement_reply(claim_first=False)

    def test_blocked_owner_reply_after_observed_claim_is_rendered_once(self):
        self._check_blocked_owner_replacement_reply(claim_first=True)

    def _check_blocked_owner_replacement_reply(self, *, claim_first):
        import capability_route_worktree as C
        import dispatch_owner_input as I
        from unit_continue import SessionPlan, owner_turn_prompt

        source = 'att-source'
        request_id = 'scope-answer'
        answer = 'Approved for this route: defer the specification update.\nContinue within the current scope.'
        self.bind_fixture_route()
        self.bind_source_parent()
        parent = self._observed_owner()
        observed_claim = self.claim() if claim_first else None
        target = C._current_owner_attempt(self.jobs, source)
        self.assertEqual(target, source)
        with mock.patch.object(R.route_authority, 'owns', return_value=True):
            self.assertTrue(I.submit(self.jobs, target, answer, request_id)['retained'])
            self.assertTrue(I.submit(self.jobs, target, answer, request_id)['duplicate'])
        digest = I._digest(answer)
        self.assertEqual(I.retained(self.jobs, source), [{'id': request_id, 'text': answer, 'digest': digest}])
        self.assertEqual(R.death_kind(*R.registry_rows(self.jobs)[source], jobs=self.jobs), R.CORRECTED)

        result, commands = self._launch(source)
        self.assertEqual(result['reason'], 'replacement-launch-pending')
        self.assertEqual(len(commands), 1)
        record = result['record']
        self.assertEqual(record['proof']['death_kind'], R.OBSERVED if claim_first else R.CORRECTED)
        if observed_claim is not None:
            self.assertEqual(record, observed_claim)
        attempt = record['replacement_attempt_id']
        command = commands[0]
        task = Path(command[command.index('--prompt-file') + 1]).read_text()
        args = SimpleNamespace(automatic_retry_of=source, worker_type='owner', dispatch_depth=1,
                               attempt_id=attempt, jobs_path=self.jobs)
        recovery = R.recovery_instructions(args)
        resumed = owner_turn_prompt(args, SessionPlan('resumed', '', 'fixture-thread', ''),
                                    'fixture dispatch facts\n', task, recovery, self.jobs)
        fresh = owner_turn_prompt(args, SessionPlan('fresh', 'session-missing', '', ''),
                                   'fixture dispatch facts\n', task, recovery, self.jobs)
        self._successor(record, parent, status='open')
        self.assertEqual(C._current_owner_attempt(self.jobs, source), attempt)
        control = I.OwnerInput(self.jobs, attempt, 'fixture-thread', 'codex-active-turn', lambda _: None)
        first_turn = control.prepare(resumed)

        reply = [{'id': request_id, 'text': answer}]
        for surface, prompt, expected in (('raw task', task, []),
                                          ('resumed', resumed, reply),
                                          ('fresh', fresh, reply),
                                          ('first native input', first_turn, reply)):
            with self.subTest(surface=surface):
                self.assertEqual([json.loads(line) for line in prompt.splitlines() if line.startswith('{"id":')],
                                 expected)
        self.assertEqual(getattr(args, 'child_correction_refs', []),
                         [[str(I._path(self.jobs, source)), request_id, digest]])
        self.assertIn('a person has answered it', recovery)
        self.assertNotIn('no person has answered', recovery)
        self.assertEqual(R._read(R._record_path(self.jobs, record['family_id'])), record)

    def test_blocked_owner_from_hearting_refusal_continues_without_person(self):
        for refusal in ('target-identity-unverified', 'resource-route-body-conflict',
                        'reviewed-evidence-revision-not-admitted', 'subsession-batch-refused',
                        'some-other-refusal'):
            with self.subTest(refusal=refusal):
                self.tearDown_case()
                self._observed_owner()
                report = str(self.root / (refusal + '.md'))
                self.assertEqual(R.death_kind(*R._rows(self.jobs.read_text().splitlines())['att-source'],
                                              jobs=self.jobs), R.OBSERVED)
                result, commands = self._observed_launch(report)
                self.assertEqual(len(commands), 1)
                proof = result['record']['proof']
                self.assertEqual((proof['death_kind'], proof['source_result'], proof['handoff']),
                                 ('observed', 'BLOCKED', report))
                text = R.recovery_instructions(SimpleNamespace(
                    automatic_retry_of='att-source', worker_type='owner', jobs_path=self.jobs,
                    attempt_id=result['record']['replacement_attempt_id']))
                self.assertIn(report, text)
                self.assertIn('no person has answered', text)
                self.assertIn('observe again whether that refusal still holds', text)
                self.assertIn('Runtime fact: this is the one continuation made without a person', text)
                self.assertNotRegex(text, r'\bend BLOCKED\b')
                self.assertNotIn('name that question', text)
                for forbidden in ('a person approved', 'Treat it as given', 'a person has answered it',
                                  'received an answer'):
                    self.assertNotIn(forbidden, text)
                import dispatch_owner_input as I
                self.assertEqual(I.retained(self.jobs, 'att-source'), [])   # no answer store was written

    def test_format_only_end_continues_without_person(self):
        self._observed_owner(note='dead-contract', failure_class='contract',
                             classifier_source='supervisor-terminal-v1', process_exit='0',
                             reconcile_reason='pass-blocker-not-none', terminal_event='turn.completed')
        result, commands = self._observed_launch('')
        self.assertEqual(len(commands), 1)
        self.assertEqual(result['record']['proof']['source_result'], 'CONTRACT')
        self.assertEqual(result['record']['proof']['log_file'], str(self.root / 'owner.log'))
        text = R.recovery_instructions(SimpleNamespace(automatic_retry_of='att-source', worker_type='owner',
            jobs_path=self.jobs, attempt_id=result['record']['replacement_attempt_id']))
        self.assertIn('handoff-format error and no person has answered', text)
        self.assertIn('Runtime fact: this is the one continuation made without a person', text)
        self.assertNotRegex(text, r'\bend BLOCKED\b')
        self.assertNotIn('name that question', text)

    def test_observed_continuation_keeps_original_owner_verdict(self):
        meta = self._observed_owner()
        before = {k: R._rows(self.jobs.read_text().splitlines())['att-source'][1].get(k)
                  for k in ('note', 'failure_class')}
        result, _ = self._observed_launch(str(self.root / 'report.md'))
        fields, after = R._rows(self.jobs.read_text().splitlines())['att-source']
        self.assertEqual(fields[1], 'done')
        self.assertEqual({k: after.get(k) for k in ('note', 'failure_class')}, before)
        self.assertEqual(before, {'note': 'dead-worker-blocked', 'failure_class': 'blocked'})
        for row in R._rows(self.jobs.read_text().splitlines()).values():
            if row[1].get('attempt_id') != 'att-source':
                self.assertNotEqual(row[1].get('failure_class'), 'pass')

    def test_second_blocked_after_observed_continuation_goes_to_person(self):
        self._observed_owner()
        with mock.patch.object(R, 'created_as', return_value='observed'):
            fields, meta = R._rows(self.jobs.read_text().splitlines())['att-source']
            self.assertIsNone(R.death_kind(fields, meta, jobs=self.jobs))
            self.assertEqual(R.advance(self.jobs, 'att-source', authority_check=lambda *_: True,
                                       resume_capacity=True)['state'], 'not-applicable')

    def test_gate_fail_and_kept_answer_are_not_observed(self):
        import route_authority as RA
        self._observed_owner()
        fields, meta = R._rows(self.jobs.read_text().splitlines())['att-source']
        gate = {'gate': 'g', 'status': 'blocked', 'epoch': 1}
        with mock.patch.object(R, 'owner_parked_gate', return_value=gate):
            self.assertIsNone(R.death_kind(fields, meta, jobs=self.jobs))   # a declared gate keeps its path
        self.assertTrue(self._answer()['retained'])
        self.assertEqual(R.death_kind(fields, meta, jobs=self.jobs), R.CORRECTED)   # an answer keeps its wording

    def test_dead_protocol_owner_without_correction_starts_replacement(self):
        """Hand-built shape of SR rt-aad5: a supervised owner ended `dead-protocol` with no answer kept."""
        meta = self._runtime_end(note='dead-protocol', failure_class='protocol',
                                 reconcile_reason='opencode-final-stop-missing')
        fields, stored = R._rows(self.jobs.read_text().splitlines())['att-source']
        self.assertEqual(R.death_kind(fields, stored, jobs=self.jobs), 'runtime')
        with mock.patch('codex_dispatch_terminal.inspect_terminal_attempt',
                        return_value={'state': 'absent', 'failure_class': ''}):
            result, commands = self._launch()
        self.assertEqual(len(commands), 1, result)
        self.assertEqual(result['record']['proof']['death_kind'], 'runtime')
        text = R.recovery_instructions(SimpleNamespace(automatic_retry_of='att-source', worker_type='owner',
            jobs_path=self.jobs, attempt_id=result['record']['replacement_attempt_id']))
        self.assertIn('You replace exact-dead attempt', text)

    # -- U11-J: an owner PASS that left declared stages undone is unfinished work, continued once -----------
    GAPS = {'review': 'completion-marker-absent'}

    def _pass_owner_with_gaps(self, **changes):
        """Hand-built shape: the owner exited PASS (runtime-v1) while a declared stage has no completion evidence."""
        log = self.root / 'owner.log'
        log.write_text('owner final result\n')
        meta = {**self.meta, 'worker_type': 'owner', 'launch_started': '1', 'note': 'completed-supervisor',
                'failure_class': 'pass', 'workflow_completion': 'runtime-v1', 'log_file': str(log), **changes}
        meta.pop('launch_outcome', None)
        self.write(meta, 'open')
        rewrite(self.jobs, self.jobs.read_text().replace('\topen\t', '\tdone\t'))
        return meta

    def _gaps(self, value=None):
        return mock.patch('dispatch_terminal_commit.owner_workflow_gaps', return_value=self.GAPS if value is None else value)

    def test_pass_owner_with_undone_stages_continues_once_and_keeps_its_pass(self):
        self._pass_owner_with_gaps()
        before = R._rows(self.jobs.read_text().splitlines())['att-source']
        with self._gaps():
            self.assertEqual(R.death_kind(*before, jobs=self.jobs), R.OBSERVED)
            result, commands = self._observed_launch('')
            self.assertEqual(len(commands), 1, result)
            proof = result['record']['proof']
            self.assertEqual((proof['death_kind'], proof['source_result']), ('observed', 'INCOMPLETE'))
            self.assertEqual(proof['log_file'], str(self.root / 'owner.log'))
            text = R.recovery_instructions(SimpleNamespace(
                automatic_retry_of='att-source', worker_type='owner', jobs_path=self.jobs,
                attempt_id=result['record']['replacement_attempt_id']))
        self.assertIn('ended PASS with declared stages undone', text)
        self.assertIn('original PASS result stays as it is', text)
        self.assertIn('completion-marker-absent', text)
        self.assertIn('completed stages are not rerun', text)
        self.assertIn('Runtime fact: this is the one continuation made without a person', text)
        self.assertNotRegex(text, r'\bend BLOCKED\b')
        self.assertNotIn('name that question', text)
        for forbidden in ('a person approved', 'Treat it as given', 'received an answer'):
            self.assertNotIn(forbidden, text)
        # E2-N06: the runtime wrote no PASS and left the original row exactly as it was.
        rows = R._rows(self.jobs.read_text().splitlines())
        keep = ('note', 'failure_class', 'classifier_source', 'workflow_completion', 'launch_started')
        self.assertEqual((rows['att-source'][0][1], {k: rows['att-source'][1].get(k) for k in keep}),
                         (before[0][1], {k: before[1].get(k) for k in keep}))
        self.assertEqual(rows['att-source'][0][1], 'done')
        for aid, (_, meta) in rows.items():
            if aid != 'att-source':
                self.assertNotEqual(meta.get('failure_class'), 'pass')
        import dispatch_owner_input as I
        self.assertEqual(I.retained(self.jobs, 'att-source'), [])

    def test_pass_owner_continuation_is_not_repeated_for_a_replacement_owner(self):
        for created in ('observed', 'runtime', 'corrected', 'capacity'):
            with self.subTest(created=created):
                self.tearDown_case()
                self._pass_owner_with_gaps()
                fields, meta = R._rows(self.jobs.read_text().splitlines())['att-source']
                with self._gaps(), mock.patch.object(R, 'created_as', return_value=created):
                    self.assertIsNone(R.death_kind(fields, meta, jobs=self.jobs))
                    self.assertEqual(R.advance(self.jobs, 'att-source', authority_check=lambda *_: True,
                                               resume_capacity=True)['state'], 'not-applicable')
                self.assertFalse((R._directory(self.jobs) / 'claims').exists())

    def test_pass_owner_without_undone_stages_or_with_unobservable_ones_is_not_continued(self):
        self._pass_owner_with_gaps()
        fields, meta = R._rows(self.jobs.read_text().splitlines())['att-source']
        with self._gaps({}):
            self.assertIsNone(R.death_kind(fields, meta, jobs=self.jobs))   # nothing is undone
        with mock.patch('dispatch_terminal_commit.owner_workflow_gaps', side_effect=OSError('unreadable marker')):
            self.assertIsNone(R.death_kind(fields, meta, jobs=self.jobs))   # not observed, so no claim
        with self._gaps(), mock.patch.object(R, 'owner_parked_gate', return_value={'gate': 'g', 'status': 'blocked', 'epoch': 1}):
            self.assertIsNone(R.death_kind(fields, meta, jobs=self.jobs))   # a declared gate keeps its own path
        self.assertFalse((R._directory(self.jobs) / 'claims').exists())

    def test_readable_fail_still_waits_for_approved_fix(self):
        self._observed_owner(note='dead-worker-fail', failure_class='fail')
        fields, meta = R._rows(self.jobs.read_text().splitlines())['att-source']
        self.assertIsNone(R.death_kind(fields, meta, jobs=self.jobs))   # a readable FAIL waits for an approved fix

    def test_unreadable_report_and_log_waits_without_observed(self):
        import route_authority as RA
        self._observed_owner(with_log=False)
        fields, meta = R._rows(self.jobs.read_text().splitlines())['att-source']
        self.assertEqual(RA.observed_stop(fields[1], meta, self.jobs), 'unreadable')
        self.assertIsNone(R.death_kind(fields, meta, jobs=self.jobs))
        waiting = RA.decide_continuation(action='owner', jobs=self.jobs, status=fields[1], metadata=meta,
                                         facts={'observed': 'unreadable'})
        self.assertEqual((waiting.allowed, waiting.state, waiting.reason), (False, 'wait', 'owner-settlement-pending'))
        self.assertTrue(waiting.retry_when)
        self.assertEqual(R.advance(self.jobs, 'att-source', authority_check=lambda *_: True,
                                   resume_capacity=True)['state'], 'not-applicable')

    def test_an_owner_that_ended_blocked_continues_once_its_answer_arrives(self):
        self._blocked_owner()
        fields, meta = R._rows(self.jobs.read_text().splitlines())['att-source']
        self.assertIsNone(R.death_kind(fields, meta, jobs=self.jobs))   # waiting, not dead
        self.assertEqual(R.advance(self.jobs, 'att-source', authority_check=lambda *_: True,
                                   resume_capacity=True)['state'], 'not-applicable')
        self.assertFalse((R._directory(self.jobs) / 'claims').exists())
        self.assertTrue(self._answer()['retained'])
        self.assertEqual(R.death_kind(fields, meta, jobs=self.jobs), R.CORRECTED)
        # Only an explicit start (or the answer's own `correct`) launches; a supervisor tick does not.
        tick = R.advance(self.jobs, 'att-source', authority_check=lambda *_: True,
                         run=lambda *a, **k: self.fail('a tick launched'))
        self.assertEqual(tick, {'state': 'not-applicable'})
        self.assertFalse((R._directory(self.jobs) / 'claims').exists())
        result, commands = self._launch()
        self.assertEqual((len(commands), result['reason']), (1, 'replacement-launch-pending'))
        record = result['record']
        self.assertEqual(record['proof']['death_kind'], R.CORRECTED)
        self.assertEqual(record['logical_node']['after_capacity'], 'att-source')
        import dispatch_owner_input as I
        self.assertEqual(record['proof']['corrections'],
                         [{'id': 'answer-1', 'digest': I._digest('approved: start the full run')}])
        text = R.recovery_instructions(SimpleNamespace(automatic_retry_of='att-source', worker_type='owner',
                                       jobs_path=self.jobs, attempt_id=record['replacement_attempt_id']))
        for expected in ('ended BLOCKED and a person has answered it', 'approved: start the full run',
                         'do not ask for it again', '<owner-corrections>'):
            self.assertIn(expected, text)
        self.assertNotIn('You replace exact-dead attempt', text)

    def test_answered_blocked_owner_continues_a_resource_stage_its_failed_run_left_unsettled(self):
        # Cairn v216: the last host run failed, the stage stayed RUNNING, the owner wrote a
        # hand marker and ended BLOCKED; the person's answer continues that same stage.
        import artifact_producer
        self.route['nodes'] = [
            {'id': 'host-run', 'kind': 'resource-runner', 'depends_on': [],
             'outputs': ['parts/host-run/run.json', 'parts/host-run/logs/**'],
             'continuation': {'kind': 'supervised'}},
            {'id': 'impl-review', 'kind': 'review-worker', 'depends_on': ['host-run']}]
        directory = D._route_module().completion_dir('rt-test', jobs=self.jobs)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / 'host-run.json').write_text(json.dumps(
            {'route_id': 'rt-test', 'route_hash': 'sha256:test', 'node_id': 'host-run',
             'attempt_id': None, 'registered_worker': False, 'sequence': 1,
             'evidence': {'path': str(self.root / 'run.json'), 'sha256': 'fixture'}}), encoding='utf-8')
        currency = [D.GateCurrency('resource-stage-not-current', 'completion-marker-missing')]
        self.reuse.stop()
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch_split(D, 'gate_currency', side_effect=lambda *a, **k: currency[0]))
        stack.enter_context(patch_split(D, 'completion_attempt_readiness',
                                              return_value=SimpleNamespace(state='ready')))
        stack.enter_context(mock.patch.object(R, '_gate_snapshot', return_value=[]))
        stack.enter_context(patch_split(artifact_producer, 'route_cycle_for', return_value={
            'cycle_id': 'cyc-test', 'producer_id': 'prod-test'}))
        stack.enter_context(patch_split(artifact_producer, 'cycle_route_admission',
                                              return_value=SimpleNamespace(allow=True)))
        self._blocked_owner()
        answer = 'Record the timeout as an environment FAIL and continue the host runs.'
        self.assertTrue(self._answer(text=answer)['retained'])
        # A settled stage whose proof does not match is unknown: no claim, no launch, no reopening.
        refused, commands = self._launch()
        self.assertEqual((len(commands), refused['reason']), (0, 'replacement-completion-unproven'), refused)
        self.assertNotIn('not settled', refused.get('next_step', ''))
        self.assertFalse((R._directory(self.jobs) / 'claims').exists())
        # The stage observed RUNNING after its failed run: the answer continues it.
        currency[0] = D.GateCurrency('resource-stage-not-current', D.RESOURCE_STAGE_UNSETTLED)
        result, commands = self._launch()
        self.assertEqual((len(commands), result['reason']), (1, 'replacement-launch-pending'), result)
        reuse = result['record']['reuse']
        self.assertEqual(([row['node'] for row in reuse['invalidated']], reuse['pending']),
                         (['host-run'], ['host-run', 'impl-review']))
        text = R.recovery_instructions(SimpleNamespace(automatic_retry_of='att-source', worker_type='owner',
                                       jobs_path=self.jobs, attempt_id=result['record']['replacement_attempt_id']))
        for expected in ('ended BLOCKED and a person has answered it', answer,
                         'Continue these resource stages from their existing run records; their runs have '
                         'not settled as succeeded, so the marker beside each is not their result: host-run.',
                         'Unfinished route stages: host-run, impl-review.'):
            self.assertIn(expected, text)
        self.assertNotIn('former result is historical', text)

    def test_format_only_contract_end_keeps_contract_proof_and_carries_answer(self):
        meta = self._blocked_owner()
        meta.update(note='dead-contract', failure_class='contract',
                    classifier_source='supervisor-terminal-v1', process_exit='0',
                    reconcile_reason='pass-blocker-not-none', terminal_event='turn.completed')
        self.write(meta)
        rewrite(self.jobs, self.jobs.read_text().replace('\topen\t', '\tdone\t'))
        fields, stored = R._rows(self.jobs.read_text().splitlines())['att-source']
        self.assertTrue(R.route_authority.owner_result_format_only_end(fields[1], stored))
        self.assertTrue(self._answer()['retained'])
        result, commands = self._launch()
        self.assertEqual((len(commands), result['reason']), (1, 'replacement-launch-pending'))
        self.assertEqual(result['record']['proof']['source_result'], 'CONTRACT')
        text = R.recovery_instructions(SimpleNamespace(automatic_retry_of='att-source', worker_type='owner',
                                       jobs_path=self.jobs, attempt_id=result['record']['replacement_attempt_id']))
        self.assertIn('handoff-format error and received an answer', text)
        self.assertIn('final result had a handoff-format error', text)
        self.assertIn('approved: start the full run', text)
        self.assertNotIn('ended BLOCKED', text)

    def test_runtime_death_receives_correction_on_the_same_route_without_replaying_reviews(self):
        meta = self._blocked_owner()
        meta.pop('launch_outcome', None)
        meta.update(note='dead-runtime-exit', failure_class='runtime', launch_started='1',
                    supervisor_lease='flock-v1',
                    supervisor_lease_file=str(D.supervisor_lease_path(self.jobs, meta['attempt_id'])))
        self.write(meta)
        answer = '이미 통과한 검토를 보존하고 남은 관찰과 verdict만 완료하세요.'
        self.assertTrue(self._answer(text=answer)['retained'])
        R._reuse_snapshot.return_value['completed'] = [{'node': 'independent-verify'}]
        result, commands = self._launch()
        self.assertEqual(len(commands), 1)
        record = result['record']
        self.assertEqual(record['route_id'], self.route['route_id'])
        self.assertEqual(record['proof']['source_result'], 'EXITED')
        text = R.recovery_instructions(SimpleNamespace(automatic_retry_of='att-source', worker_type='owner',
                                       jobs_path=self.jobs, attempt_id=record['replacement_attempt_id']))
        for expected in (answer, 'independent-verify', 'Continue only unfinished work',
                         'exited before settlement', 'existing route'):
            self.assertIn(expected, text)
        self.assertNotIn('ended BLOCKED', text)

    def test_an_owner_the_provider_refused_continues_in_its_lineage_with_the_correction(self):
        """2026-11-13: eight owners ended `dead-auth` on a passing 403; `start` and `correct` had no
        way on, and the supervisor wrote a new route by hand. The same route continues now."""
        import route_authority as RA
        meta = self._blocked_owner()
        meta.pop('launch_outcome', None)
        meta.update(note='dead-auth', failure_class='auth', terminal_event='claude-result',
                    reconcile_reason='runtime-auth-envelope', api_status='403', process_exit='1',
                    launch_started='1', supervisor_lease='flock-v1',
                    supervisor_lease_file=str(D.supervisor_lease_path(self.jobs, meta['attempt_id'])))
        self.write(meta)
        self.assertTrue(RA.runtime_owner_can_resume('done', meta))
        self.assertEqual(RA.decide_continuation(action='owner-input', status='done', metadata=meta,
                                                facts={}).state, 'retained')
        answer = '로그인은 고쳤습니다. 남은 평가만 이어가세요.'
        self.assertTrue(self._answer(text=answer)['retained'])
        with mock.patch('codex_dispatch_terminal.inspect_terminal_attempt',
                        return_value={'state': 'invalid', 'failure_class': 'auth'}):
            result, commands = self._launch()
        self.assertEqual(len(commands), 1)
        record = result['record']
        self.assertEqual(record['route_id'], self.route['route_id'])
        self.assertEqual(record['proof']['source_result'], 'EXITED')
        text = R.recovery_instructions(SimpleNamespace(automatic_retry_of='att-source', worker_type='owner',
                                       jobs_path=self.jobs, attempt_id=record['replacement_attempt_id']))
        for expected in (answer, 'exited before settlement', 'existing route'):
            self.assertIn(expected, text)
        # an owner that is still open, or that finished with a result, is unchanged
        self.assertFalse(RA.runtime_owner_can_resume('open', meta))
        for change in ({'note': 'completed-supervisor', 'failure_class': 'pass'},
                       {'note': 'dead-worker-fail', 'failure_class': 'fail'},
                       {'launch_started': '0'}):
            self.assertFalse(RA.runtime_owner_can_resume('done', {**meta, **change}), change)

    def test_interrupted_supervisor_accepts_answer_after_previous_replacement(self):
        import dispatch_owner_input as I
        for harness in ('claude', 'codex', 'opencode'):
            with self.subTest(harness=harness):
                self.tearDown_case()
                self.meta['harness'] = harness
                meta = self._blocked_owner()
                self._answer()
                first = self.claim()
                successor = self._successor(first, meta, status='open')
                I.initialize_owner_input(self.jobs, successor['attempt_id'], 'claude-next-turn')
                ended = self._die(successor, note='dead-protocol', failure_class='protocol',
                          reconcile_reason='terminal-event-missing', terminal_event='dispatch.supervisor.error',
                          launch_started='1', supervisor_lease='flock-v1',
                          supervisor_lease_file=str(D.supervisor_lease_path(self.jobs, successor['attempt_id'])))
                before = self.jobs.read_bytes()
                tick = R.advance(self.jobs, successor['attempt_id'])
                self.assertNotEqual(tick.get('state'), 'started')
                self.assertEqual(self.jobs.read_bytes(), before)
                self.assertTrue(self._answer(successor['attempt_id'], text='정전 뒤 남은 평가만 이어가세요.')['retained'])
                record = R.claim(self.jobs, successor['attempt_id'])
                self.assertEqual(record['proof']['source_result'], 'EXITED')
                self.assertEqual(record['route_id'], first['route_id'])
                self.assertNotEqual(record['family_id'], first['family_id'])
                self.assertEqual(R.claim(self.jobs, successor['attempt_id']), record)

    def test_interrupted_supervisor_correction_excludes_results_cancel_and_unknown_process(self):
        import route_authority as RA
        meta = self._blocked_owner()
        meta.update(note='dead-protocol', failure_class='protocol', launch_started='1',
                    supervisor_lease='flock-v1', supervisor_lease_file='lease',
                    reconcile_reason='terminal-event-missing', terminal_event='dispatch.supervisor.error')
        self.write(meta)
        self.assertTrue(RA.runtime_owner_can_resume('done', meta))
        self.assertTrue(RA.runtime_owner_can_resume(
            'done', {**meta, 'reconcile_reason': 'opencode-final-stop-missing'}))
        # the reason name is not judged; the supervisor's recorded columns are
        self.assertTrue(RA.runtime_owner_can_resume(
            'done', {**meta, 'reconcile_reason': 'a-reason-no-harness-has-named-yet'}))
        for change in ({'note': 'dead-worker-fail', 'failure_class': 'fail'},
                       {'note': 'completed-supervisor', 'failure_class': 'pass'},
                       {'failure_class': 'contract'}, {'launch_started': '0'},
                       {'terminal_event': 'dispatch.supervisor.done'}):
            self.assertFalse(RA.runtime_owner_can_resume('done', {**meta, **change}))
        self.assertFalse(RA.runtime_owner_can_resume('cancelled', meta))
        with mock.patch('dispatch_attempt_policy.readable_result', return_value='PASS'):
            self.assertFalse(RA.runtime_owner_can_resume('done', meta))
        for state in ('live', 'unverifiable'):
            with self.subTest(state=state), patch_split(D, 'attempt_process_quiescence',
                    return_value=SimpleNamespace(state=state, reason='fixture')):
                with self.assertRaisesRegex(Exception, 'owner-input-unavailable'):
                    self._answer()

    # -- an owner that ended with a readable FAIL, answered with a fix a person approved ----------
    def _failed_owner(self, test_fails=2):
        """BC rt-96bab699: the owner reported its test FAIL as its result; the check's rounds are spent."""
        import dispatch_owner_input as I
        self.route.update(effective_intensity='standard',
                          nodes=[{'id': 'test', 'kind': 'pipeline-stage', 'worker_type': 'test'}])
        meta = {**self.meta, 'worker_type': 'owner', 'launch_started': '1',
                'note': 'dead-worker-fail', 'failure_class': 'fail'}
        self.write(meta, 'open')
        I.initialize_owner_input(self.jobs, meta['attempt_id'], 'claude-next-turn')
        rewrite(self.jobs, self.jobs.read_text().replace('\topen\t', '\tdone\t'))
        for index in range(1, test_fails + 1):
            self.write({'attempt_schema_version': '2', 'attempt_id': f'att-test-{index}', 'route_id': 'rt-test',
                        'route_hash': 'sha256:test', 'route_node': 'test', 'worker_type': 'stage',
                        'dispatch_depth': '2', 'note': 'dead-worker-fail', 'failure_class': 'fail',
                        'parent_attempt_id': 'att-source'}, append=True)
        return meta

    def test_a_person_approved_fix_continues_an_owner_that_ended_fail(self):
        import route_authority as RA
        import review_round_cap
        self._failed_owner()
        fields, meta = R._rows(self.jobs.read_text().splitlines())['att-source']
        self.assertIsNone(R.death_kind(fields, meta, jobs=self.jobs))   # a readable FAIL is not retried
        self.assertTrue(self._answer(text='approved fix: guard the abort path', request_id='fix-1')['retained'])
        self.assertEqual(R.death_kind(fields, meta, jobs=self.jobs), R.CORRECTED)
        result, commands = self._launch()
        self.assertEqual((len(commands), result['reason']), (1, 'replacement-launch-pending'), result)
        record = result['record']
        self.assertEqual((record['proof']['source_result'], record['proof']['answers']), ('FAIL', ['att-test-2']))
        text = R.recovery_instructions(SimpleNamespace(automatic_retry_of='att-source', worker_type='owner',
                                       jobs_path=self.jobs, attempt_id=record['replacement_attempt_id']))
        for expected in ('ended FAIL and a person approved a fix', 'approved fix: guard the abort path',
                         'Rerun the stage that makes the approved fix', 'closure-check', 'att-test-2'):
            self.assertIn(expected, text)
        self.assertNotIn('Do not rerun completed nodes', text)
        # The fix answers the spent check's last FAIL: one closure-check round, from admission's own rule.
        revisions = R.answered_fix_revisions(self.jobs, 'rt-test')
        self.assertEqual([item['answers'] for item in revisions], [['att-test-2']])
        rows = [(status, row) for _aid, (fields_, row) in R._rows(self.jobs.read_text().splitlines()).items()
                for status in [fields_[1]] if row.get('route_node') == 'test']
        node = self.route['nodes'][0]
        self.assertEqual(review_round_cap.round_budget(self.route, node, rows).state, 'exhausted')
        budget = review_round_cap.round_budget(self.route, node, rows, revisions=revisions)
        self.assertEqual((budget.state, budget.round_kind), ('admit', 'closure-check'))
        self.assertEqual(RA.fix_answers(self.route, self.jobs.read_text().splitlines(), self.jobs), (['att-test-2'], []))

    def test_approved_fix_retains_owner_closed_review_and_repairs_old_claim_read_only(self):
        import route_authority as RA
        import review_round_cap as CAP
        self._failed_owner()
        node = {'id': 'impl-review', 'kind': 'review-worker', 'worker_type': 'review'}
        self.route['nodes'].append(node)
        closed = {'attempt_schema_version': '2', 'attempt_id': 'att-review-2',
                  'route_id': 'rt-test', 'route_hash': 'sha256:test', 'route_node': 'impl-review',
                  'worker_type': 'review', 'dispatch_depth': '2', 'parent_attempt_id': 'att-source',
                  'note': 'completed-marker', 'failure_class': 'fail',
                  'review_gate_closure': 'owner-closure', 'review_independence': 'owner-overridden'}
        self.write({**closed, 'attempt_id': 'att-review-1', 'note': 'completed-review-blocking'}, append=True)
        self.write(closed, append=True)
        marker = {'route_id': 'rt-test', 'route_hash': 'sha256:test', 'node_id': 'impl-review',
                  'attempt_id': 'att-review-2', 'review_gate_closure': 'owner-closure',
                  'review_independence': 'owner-overridden', 'sequence': 1}
        directory = D._route_module().completion_dir('rt-test', jobs=self.jobs)
        directory.mkdir(parents=True)
        (directory/'impl-review.1.json').write_text(json.dumps(marker))
        (directory/'impl-review.json').write_text(json.dumps({**marker, 'state': 'superseded-by-upstream-revision'}))
        pin = {'node': 'impl-review', 'attempt_id': 'att-review-2', 'marker_digest': R._digest(marker)}
        R._reuse_snapshot.return_value['completed'] = [pin]
        self.assertTrue(self._answer(text='approved fix: both failed checks', request_id='fix-1')['retained'])
        # v3.27.5 omitted this completed-marker FAIL; preserve its immutable claim as written.
        with mock.patch.object(RA, 'fix_answers', return_value=(['att-test-2'], [])):
            record = self.claim()
        self.assertEqual(record['proof']['answers'], ['att-test-2'])
        before = {p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
        revisions = R.answered_fix_revisions(self.jobs, 'rt-test')
        self.assertEqual(revisions[0]['answers'], ['att-test-2', 'att-review-2'])
        self.assertEqual(RA.fix_answers(self.route, self.jobs.read_text().splitlines(), self.jobs),
                         (['att-test-2', 'att-review-2'], []))
        text = R.recovery_instructions(SimpleNamespace(automatic_retry_of='att-source', worker_type='owner',
                                       jobs_path=self.jobs, attempt_id=record['replacement_attempt_id']))
        self.assertIn('att-review-2', text)
        self.assertIn('closure-check', text)
        self.assertEqual({p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()}, before)
        rows = R._rows(self.jobs.read_text().splitlines())
        census = [(fields[1], meta) for fields, meta in rows.values() if meta.get('route_node') == 'impl-review']
        budget = CAP.round_budget(self.route, node, census, revisions=revisions)
        self.assertEqual((budget.state, budget.round_kind, budget.verdict_rounds), ('admit', 'closure-check', 2))
        # Neither a foreign review, an unbound snapshot nor a new failed round gets this approval.
        foreign = {**rows, 'att-review-2': (rows['att-review-2'][0], {**closed, 'route_id': 'rt-other'})}
        self.assertEqual(R._approved_fix_answers(record, self.jobs, foreign), ['att-test-2'])
        unbound = {**record, 'reuse': {**record['reuse'], 'completed': [{**pin, 'marker_digest': '0'*64}]}}
        self.assertEqual(R._approved_fix_answers(unbound, self.jobs, rows), ['att-test-2'])
        self.write({**closed, 'attempt_id': 'att-review-3', 'note': 'completed-review-blocking'}, append=True)
        revisions = R.answered_fix_revisions(self.jobs, 'rt-test')
        self.assertNotIn('att-review-3', revisions[0]['answers'])
        rows = R._rows(self.jobs.read_text().splitlines())
        census = [(fields[1], meta) for fields, meta in rows.values() if meta.get('route_node') == 'impl-review']
        self.assertEqual(CAP.round_budget(self.route, node, census, revisions=revisions).state, 'exhausted')

    def test_new_approved_claim_answers_owner_closed_fail_on_all_harnesses(self):
        for harness in ('claude', 'codex', 'opencode'):
            with self.subTest(harness=harness):
                self.tearDown_case()
                self.meta['harness'] = harness
                self._failed_owner()
                self.route['nodes'].append({'id': 'impl-review', 'kind': 'review-worker', 'worker_type': 'review'})
                for number in (1, 2):
                    self.write({'attempt_schema_version': '2', 'attempt_id': f'att-review-{number}',
                                'route_id': 'rt-test', 'route_hash': 'sha256:test', 'route_node': 'impl-review',
                                'worker_type': 'review', 'dispatch_depth': '2', 'parent_attempt_id': 'att-source',
                                'note': 'completed-marker', 'failure_class': 'fail',
                                'review_gate_closure': 'owner-closure', 'review_independence': 'owner-overridden'},
                               append=True)
                self.assertTrue(self._answer(text='approved fix: both checks', request_id='fix-1')['retained'])
                record = self.claim()
                self.assertEqual(record['proof']['answers'], ['att-test-2', 'att-review-2'])

    def _legacy_closed_review_claim(self, verdicts=2, test_fails=0):
        import route_authority as RA
        self._failed_owner(test_fails=test_fails)
        node = {'id': 'impl-review', 'kind': 'review-worker', 'worker_type': 'review'}
        self.route['nodes'].append(node)
        closed = {'attempt_schema_version': '2', 'attempt_id': f'att-review-{verdicts}',
                  'route_id': 'rt-test', 'route_hash': 'sha256:test', 'route_node': 'impl-review',
                  'worker_type': 'review', 'dispatch_depth': '2', 'parent_attempt_id': 'att-source',
                  'note': 'completed-marker', 'failure_class': 'fail',
                  'review_gate_closure': 'owner-closure', 'review_independence': 'owner-overridden'}
        for number in range(1, verdicts):
            self.write({**closed, 'attempt_id': f'att-review-{number}',
                        'note': 'completed-review-blocking'}, append=True)
        self.write(closed, append=True)
        marker = {'route_id': 'rt-test', 'route_hash': 'sha256:test', 'node_id': 'impl-review',
                  'attempt_id': closed['attempt_id'], 'review_gate_closure': 'owner-closure',
                  'review_independence': 'owner-overridden', 'sequence': 1}
        directory = D._route_module().completion_dir('rt-test', jobs=self.jobs)
        directory.mkdir(parents=True)
        (directory/'impl-review.json').write_text(json.dumps(marker))
        R._reuse_snapshot.return_value['completed'] = [{'node': 'impl-review',
            'attempt_id': closed['attempt_id'], 'marker_digest': R._digest(marker)}]
        self.assertTrue(self._answer(text='approved fix: unfinished report', request_id='fix-1')['retained'])
        with mock.patch.object(RA, 'fix_answers', return_value=(
                [f'att-test-{test_fails}'] if test_fails else [], [])):
            record = self.claim()  # A v3.27.5 claim that omitted the owner-closed review.
        return record, node

    def test_owner_closed_spent_review_does_not_block_an_approved_infra_or_report_fix(self):
        import route_authority as RA
        import review_round_cap as CAP
        self._failed_owner(test_fails=0)
        node = {'id': 'impl-review', 'kind': 'review-worker', 'worker_type': 'review'}
        self.route['nodes'].append(node)
        for number in (1, 2, 3):
            self.write({'attempt_schema_version': '2', 'attempt_id': f'att-review-{number}',
                        'route_id': 'rt-test', 'route_hash': 'sha256:test', 'route_node': 'impl-review',
                        'worker_type': 'review', 'dispatch_depth': '2', 'parent_attempt_id': 'att-source',
                        'note': 'completed-marker' if number == 3 else 'completed-review-blocking',
                        'failure_class': 'fail', 'review_gate_closure': 'owner-closure',
                        'review_independence': 'owner-overridden'}, append=True)
        self.assertEqual(RA.fix_answers(self.route, self.jobs.read_text().splitlines(), self.jobs), ([], []))
        self.assertTrue(self._answer(text='approved fix: unfinished report', request_id='report-fix')['retained'])
        result, commands = self._launch()
        self.assertEqual((len(commands), result['reason']), (1, 'replacement-launch-pending'), result)
        self.assertEqual(result['record']['proof']['answers'], [])
        self.assertEqual(self.claim(), result['record'])
        rows = R._rows(self.jobs.read_text().splitlines())
        census = [(fields[1], meta) for fields, meta in rows.values() if meta.get('route_node') == 'impl-review']
        budget = CAP.round_budget(self.route, node, census, revisions=[{'answers': ['att-review-3']}])
        self.assertEqual((budget.state, budget.verdict_rounds), ('exhausted', 3))
        self.assertEqual(rows['att-review-3'][1]['failure_class'], 'fail')

    def test_old_claim_does_not_promise_a_closure_for_an_already_spent_owner_closed_review(self):
        record, _ = self._legacy_closed_review_claim(verdicts=3)
        before = {p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
        self.assertEqual(R.answered_fix_revisions(self.jobs, 'rt-test'), [])
        text = R.recovery_instructions(SimpleNamespace(automatic_retry_of='att-source', worker_type='owner',
                                       jobs_path=self.jobs, attempt_id=record['replacement_attempt_id']))
        self.assertIn('unfinished report', text)
        self.assertNotIn('closure-check', text)
        self.assertEqual({p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()}, before)

    def test_old_claim_closure_admits_register_then_start_and_keeps_other_live_rounds_blocked(self):
        record, node = self._legacy_closed_review_claim(test_fails=2)
        spec = importlib.util.spec_from_file_location('registered_closure_dispatch_node',
                                                      Path(__file__).with_name('dispatch-node.py'))
        dispatch = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = dispatch
        spec.loader.exec_module(dispatch)
        registered = {'attempt_schema_version': '2', 'attempt_id': 'att-review-3',
                      'route_id': 'rt-test', 'route_hash': 'sha256:test', 'route_node': 'impl-review',
                      'worker_type': 'review', 'dispatch_depth': '2', 'launch_claimed': '0',
                      'parent_attempt_id': record['replacement_attempt_id'], 'note': ''}
        history = self.jobs.read_bytes()
        # This isolated claim fixture has one route; use the real registry census and admission.
        with patch_split(dispatch.ROUTE, 'review_lineage_routes', return_value=[self.route]):
            for status in ('open', 'running'):
                with self.subTest(status=status):
                    self.jobs.write_bytes(history)
                    self.write(registered, status=status, append=True)
                    before = {p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
                    budget = dispatch.admit_round(self.route, node, self.jobs,
                        exclude_attempt=registered['attempt_id'], record_auto_revisions=False).budget
                    self.assertEqual((budget.state, budget.round_kind, budget.verdict_rounds, budget.next_round),
                                     ('admit', 'closure-check', 2, 3))
                    revisions = R.answered_fix_revisions(self.jobs, 'rt-test')
                    self.assertEqual(revisions[0]['answers'], ['att-test-2', 'att-review-2'])
                    budget = dispatch.admit_round(self.route, node, self.jobs,
                                                   record_auto_revisions=False).budget
                    self.assertEqual(budget.state, 'blocked-live')
                    self.assertEqual({p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()}, before)
            self.write({**registered, 'attempt_id': 'att-other-live'}, status='open', append=True)
            budget = dispatch.admit_round(self.route, node, self.jobs,
                exclude_attempt=registered['attempt_id'], record_auto_revisions=False).budget
            self.assertEqual(budget.state, 'blocked-live')
            self.jobs.write_bytes(history)
            self.write({**registered, 'note': 'completed-review-blocking', 'failure_class': 'fail'}, append=True)
            self.write({**registered, 'attempt_id': 'att-review-4'}, status='open', append=True)
            budget = dispatch.admit_round(self.route, node, self.jobs,
                exclude_attempt='att-review-4', record_auto_revisions=False).budget
            self.assertEqual((budget.state, budget.verdict_rounds), ('exhausted', 3))

    def test_unrelated_duplicate_registry_rows_keep_an_approved_claim_original_answers(self):
        record, _ = self._legacy_closed_review_claim(test_fails=2)
        foreign = {'attempt_id': 'att-foreign', 'route_id': 'rt-other', 'route_node': 'test',
                   'worker_type': 'stage', 'note': 'completed-marker'}
        self.write(foreign, append=True)
        self.write(foreign, append=True)
        before = self.jobs.read_bytes()
        revisions = R.answered_fix_revisions(self.jobs, 'rt-test')
        self.assertEqual([item['answers'] for item in revisions], [['att-test-2']])
        self.assertEqual(R._approved_fix_answers(record, self.jobs), ['att-test-2'])
        self.assertEqual(self.jobs.read_bytes(), before)

    def test_a_reopened_owner_closed_fail_keeps_its_closure_check_answer(self):
        record, _ = self._legacy_closed_review_claim(test_fails=2)
        pin = record['reuse']['completed'][0]
        self.assertEqual(R._approved_fix_answers(record, self.jobs), ['att-test-2', 'att-review-2'])
        row = {**pin, 'currency': 'current', 'currency_reason': 'completion-marker-verified',
               'depends_on_invalid': []}
        reopened = {**record, 'reuse': {**record['reuse'], 'completed': [],
                                        'invalidated': [{**row, 'reopened': R.ANSWERED_FAIL_REOPEN}]}}
        self.assertEqual(R._approved_fix_answers(reopened, self.jobs), ['att-test-2', 'att-review-2'])
        stale = {**record, 'reuse': {**record['reuse'], 'completed': [], 'invalidated': [row]}}
        self.assertEqual(R._approved_fix_answers(stale, self.jobs), ['att-test-2'])

    # -- SR H768 [e9]: inline audit verdicts answered by a fix ---------------------------------
    def _sr_failed_owner(self):
        """The owner ran inspect and report inline and handed the FAIL report off."""
        self._failed_owner(test_fails=0)
        self.route['nodes'] = [
            {'id': 'inspect', 'kind': 'review-worker', 'unit': 'research/fact-check',
             'inputs': ['target-artifact'], 'depends_on': [], 'completion_gate': 'audit-inspect'},
            {'id': 'report', 'kind': 'pipeline-stage', 'unit': 'editorial/report',
             'depends_on': ['inspect'], 'completion_gate': 'audit-report'}]
        directory = D._route_module().completion_dir('rt-test', jobs=self.jobs)
        directory.mkdir(parents=True, exist_ok=True)
        reviews = self.root / 'artifacts' / 'reviews'
        (reviews / 'audit').mkdir(parents=True, exist_ok=True)
        markers = {}
        for node, evidence, body in (('inspect', reviews / 'audit' / 'source-review-v1.json', '{"status": "FAIL"}\n'),
                                     ('report', reviews / 'audit-report.md', '판정: FAIL\n')):
            evidence.write_text(body, encoding='utf-8')
            markers[node] = {'route_id': 'rt-test', 'route_hash': 'sha256:test', 'node_id': node,
                             'attempt_id': f'att-source-{node}-inline', 'sequence': 1,
                             'execution_surface': 'inline', 'registered_worker': False,
                             'evidence': {'path': str(evidence), 'sha256': 'fixture'}}
            (directory / f'{node}.json').write_text(json.dumps(markers[node]), encoding='utf-8')
        self.assertTrue(self._answer(text='approved fix: review the v2 contracts independently',
                                     request_id='input-fix')['retained'])
        return markers, reviews / 'audit-report.md'

    def _real_reuse(self):
        """The shared reuse reader over this fixture's markers, read as settled current completions."""
        import artifact_producer
        self.reuse.stop()
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch_split(D, 'gate_currency', return_value=D.GateCurrency(
            'current', 'completion-marker-verified')))
        stack.enter_context(patch_split(D, 'completion_attempt_readiness',
                                              return_value=SimpleNamespace(state='ready')))
        stack.enter_context(patch_split(D, 'note_evidence_change'))
        stack.enter_context(mock.patch.object(R, '_gate_snapshot', return_value=[]))
        stack.enter_context(patch_split(artifact_producer, 'route_cycle_for', return_value={
            'cycle_id': 'cyc-test', 'producer_id': 'prod-test'}))
        stack.enter_context(patch_split(artifact_producer, 'cycle_route_admission',
                                              return_value=SimpleNamespace(allow=True)))

    def _sr_recovery_text(self, record):
        return R.recovery_instructions(SimpleNamespace(automatic_retry_of='att-source', worker_type='owner',
                                       jobs_path=self.jobs, attempt_id=record['replacement_attempt_id']))

    def _assert_review_is_next(self, record, before):
        R.validate_claim_source(self.jobs, self.jobs.read_text().splitlines(), record)  # no drift
        text = self._sr_recovery_text(record)
        for expected in ('ended FAIL and a person approved a fix',
                         'completion evidence for: (none).',
                         'Reopen these stages because their former result is historical: inspect, report.',
                         'Unfinished route stages: inspect, report.',
                         'The approved fix answers the FAIL result of inspect, report',
                         'as a fresh check', 'review the v2 contracts independently'):
            self.assertIn(expected, text)
        self.assertNotIn('each get one more verdict round', text)
        spec = importlib.util.spec_from_file_location('sr_answered_fail_dispatch_node',
                                                      Path(__file__).with_name('dispatch-node.py'))
        dispatch = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = dispatch
        spec.loader.exec_module(dispatch)
        with patch_split(dispatch.ROUTE, 'review_lineage_routes', return_value=[self.route]):
            budget = dispatch.admit_round(self.route, self.route['nodes'][0], self.jobs,
                                          record_auto_revisions=False).budget
        self.assertEqual((budget.state, budget.round_kind, budget.next_round), ('admit', 'first', 1))
        self.assertEqual(R.answered_fix_revisions(self.jobs, 'rt-test'), [])
        self.assertEqual({p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()}, before)

    def test_sr_old_claim_reopens_its_answered_inline_verdicts_for_a_first_round(self):
        markers, handoff = self._sr_failed_owner()
        # The installed claim: reuse pinned both inline completions and no failed check.
        R._reuse_snapshot.return_value.update(invalidated=[], pending=[], completed=[
            {'node': node, 'marker_digest': R._digest(marker), 'attempt_id': marker['attempt_id']}
            for node, marker in markers.items()])
        with mock.patch.object(R, '_blocked_handoff', return_value=str(handoff)):
            result, commands = self._launch()
        self.assertEqual((len(commands), result['reason']), (1, 'replacement-launch-pending'), result)
        record = result['record']
        self.assertEqual((record['proof']['source_result'], record['proof']['answers'],
                          record['proof']['handoff']), ('FAIL', [], str(handoff)))
        self.assertEqual([row['node'] for row in record['reuse']['completed']], ['inspect', 'report'])
        before = {p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
        self._real_reuse()
        self._assert_review_is_next(record, before)

    def test_answered_fail_and_stale_source_share_one_reopen_rule(self):
        # The reopening of an answered FAIL and of a stale source-bound PASS is one rule
        # (`completion_superseded`); the first is the same rule with the fix's answer added.
        markers, _handoff = self._sr_failed_owner()
        self._real_reuse()
        lines = self.jobs.read_text().splitlines()
        stale = D.GateCurrency('superseded', 'completion-review-source-stale')
        with patch_split(D, 'gate_currency', side_effect=lambda route, node, *a, **k: (
                stale if node['id'] == 'report' else D.GateCurrency('current', 'completion-marker-verified'))), \
                patch_split(D, 'completion_superseded', wraps=D.completion_superseded) as rule:
            snapshot = R._reuse_snapshot(self.jobs, self.route, lines)
        self.assertEqual([row['node'] for row in snapshot['completed']], ['inspect'])
        (reopened,) = snapshot['invalidated']
        self.assertEqual((reopened['node'], reopened['currency'], reopened.get('reopened')),
                         ('report', 'superseded', None))
        self.assertGreaterEqual(rule.call_count, 2)
        # Not reopened, not reused as current: an integrity break keeps its refusal.
        with patch_split(D, 'gate_currency', return_value=D.GateCurrency(
                'integrity-broken:history-conflict', 'completion-marker-unreadable')):
            with self.assertRaises(D.DispatchContractError):
                R._reuse_snapshot(self.jobs, self.route, lines)
        # An answered verdict is reopened whatever evidence change it shows, and carries the mark.
        # Only the answered node shows the change: with gates on, the same change on an
        # unanswered node is still refused, which is not what this case is about.
        with mock.patch.object(R, '_answered_fail_verdicts', return_value={'inspect'}), \
                patch_split(D, 'gate_currency', side_effect=lambda route, node, *a, **k: D.GateCurrency(
                    'revised-unrecorded', 'completion-evidence-revised-unrecorded')
                    if node['id'] == 'inspect' else D.GateCurrency('current', 'completion-marker-verified')):
            snapshot = R._reuse_snapshot(self.jobs, self.route, lines)
        marks = {row['node']: row.get('reopened') for row in snapshot['invalidated']}
        self.assertEqual(marks.get('inspect'), R.ANSWERED_FAIL_REOPEN)

    def test_recovery_context_names_the_revision_path_of_a_reopened_stage_output(self):
        markers, _handoff = self._sr_failed_owner()
        route = self.route
        invalidated = [{'node': 'inspect'}, {'node': 'report'}]
        route['nodes'][1]['outputs'] = ['reviews/audit-report.md']
        output = self.root / 'artifacts'
        cycle = {'campaign_id': 'camp-test', 'cycle_id': 'cyc-test'}
        import artifact_producer
        with patch_split(artifact_producer, 'route_cycle_for', return_value=cycle), \
                patch_split(artifact_producer, 'cycle_dir', return_value=output.parent), \
                mock.patch.object(D, 'reopened_output_path', side_effect=lambda r, node, j, out: (
                    str(Path(out) / 'reviews/audit-report.r2.md') if node['id'] == 'report' else None)) as named:
            note = R._reopened_outputs_note(route, invalidated, self.jobs)
        self.assertEqual(named.call_count, 2)
        self.assertIn('report -> ' + str(output / 'reviews/audit-report.r2.md'), note)
        self.assertNotIn('inspect ->', note)
        # No cycle, or no path to name: nothing is added.
        with patch_split(artifact_producer, 'route_cycle_for', return_value=None):
            self.assertEqual(R._reopened_outputs_note(route, invalidated, self.jobs), '')

    def test_sr_new_claim_pins_the_reopening_on_every_harness(self):
        for harness in ('claude', 'codex', 'opencode'):
            with self.subTest(harness=harness):
                self.tearDown_case()
                self.meta['harness'] = harness
                _markers, handoff = self._sr_failed_owner()
                self._real_reuse()
                with mock.patch.object(R, '_blocked_handoff', return_value=str(handoff)):
                    result, commands = self._launch()
                self.assertEqual((len(commands), result['reason']), (1, 'replacement-launch-pending'), result)
                record = result['record']
                self.assertEqual(record['reuse']['completed'], [])
                self.assertEqual([row['node'] for row in record['reuse']['invalidated']], ['inspect', 'report'])
                self.assertEqual(record['reuse']['pending'], ['inspect', 'report'])
                before = {p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
                self._assert_review_is_next(record, before)

    def test_failed_owner_without_failed_checks_continues_once_per_answer(self):
        import dispatch_owner_input as I
        self._failed_owner(test_fails=0)
        self.assertTrue(self._answer(text='approved fix: retain missing GPU observation',
                                    request_id='infra-fix')['retained'])
        result, commands = self._launch()
        self.assertEqual((len(commands), result['reason']), (1, 'replacement-launch-pending'), result)
        record = result['record']
        self.assertEqual(record['proof']['source_result'], 'FAIL')
        self.assertEqual(record['proof']['answers'], [])
        self.assertEqual(record['logical_node']['after_capacity'], 'att-source')
        text = R.recovery_instructions(SimpleNamespace(automatic_retry_of='att-source', worker_type='owner',
                                       jobs_path=self.jobs, attempt_id=record['replacement_attempt_id']))
        self.assertIn('retain missing GPU observation', text)
        self.assertNotIn('closure-check', text)
        self.assertEqual(R.answered_fix_revisions(self.jobs, 'rt-test'), [])
        # Replay converges on the claim; the next FAIL waits for its own new answer.
        self.assertEqual(self.claim(), record)
        successor = self._successor(record, self.meta | {'worker_type': 'owner'}, status='open')
        I.initialize_owner_input(self.jobs, successor['attempt_id'], 'claude-next-turn')
        successor = self._die(successor, note='dead-worker-fail', failure_class='fail')
        retry, commands = self._launch(successor['attempt_id'])
        self.assertEqual(commands, [])
        self.assertNotEqual(retry.get('state'), 'running')
        self.assertEqual(len(list((R._directory(self.jobs) / 'claims').glob('*.json'))), 1)
        self.assertTrue(self._answer(aid=successor['attempt_id'], text='another fix',
                                    request_id='infra-fix-2')['retained'])
        # The route may still name the original owner: following lineage sees the new answer too.
        retry, commands = self._launch('att-source')
        self.assertEqual(len(commands), 1, retry)
        second = retry['record']
        self.assertEqual(second['logical_node']['after_capacity'], successor['attempt_id'])
        self.assertNotEqual(second['family_id'], record['family_id'])
        self.assertEqual(second['proof']['corrections'][0]['id'], 'infra-fix-2')
        self.assertEqual(R.claim(self.jobs, successor['attempt_id']), second)
        self.assertEqual(len(list((R._directory(self.jobs) / 'claims').glob('*.json'))), 2)
        rows = R._rows(self.jobs.read_text().splitlines())
        for aid in ('att-source', successor['attempt_id']):
            self.assertEqual((rows[aid][0][1], rows[aid][1]['note'], rows[aid][1]['failure_class']),
                             ('done', 'dead-worker-fail', 'fail'))

    def test_resource_fail_answer_continues_after_the_silent_replacement_was_spent(self):
        import dispatch_owner_input as I
        self._owner(note='dead-exact-pid')
        first = self.claim()
        self.assertNotIn('after_capacity', first['logical_node'])
        successor = self._successor(first, self.meta | {'worker_type': 'owner'}, status='open')
        I.initialize_owner_input(self.jobs, successor['attempt_id'], 'claude-next-turn')
        successor = self._die(successor, note='dead-worker-fail', failure_class='fail')
        self.assertTrue(self._answer(aid=successor['attempt_id'], text='approved: fix GPU check and run __a2',
                                    request_id='resource-fix')['retained'])
        result, commands = self._launch('att-source')
        self.assertEqual(len(commands), 1, result)
        record = result['record']
        self.assertEqual(record['route_id'], first['route_id'])
        self.assertEqual(record['proof']['death_kind'], R.CORRECTED)
        self.assertEqual(record['proof']['source_result'], 'FAIL')
        self.assertEqual(record['proof']['answers'], [])
        self.assertEqual(record['logical_node']['after_capacity'], successor['attempt_id'])
        text = R.recovery_instructions(SimpleNamespace(automatic_retry_of=successor['attempt_id'],
                                       worker_type='owner', jobs_path=self.jobs,
                                       attempt_id=record['replacement_attempt_id']))
        self.assertIn('fix GPU check and run __a2', text)
        self.assertNotIn('closure-check', text)

    def test_a_fix_for_a_check_that_used_its_closure_check_makes_no_round(self):
        import review_round_cap as CAP
        import route_authority as RA
        self._failed_owner(test_fails=3)                                  # cap 2 + its one closure-check
        self.assertEqual(RA.fix_answers(self.route, self.jobs.read_text().splitlines(), self.jobs),
                         ([], ['test:exhausted']))
        self.assertTrue(self._answer(text='another fix', request_id='fix-2')['retained'])
        result, commands = self._launch()
        self.assertEqual((len(commands), result['reason']), (1, 'replacement-launch-pending'), result)
        record = result['record']
        self.assertEqual(record['proof']['answers'], [])
        self.assertEqual(record['proof']['fallback_nodes'], ['test:exhausted'])
        self.assertEqual(self.claim(), record)
        instructions = R.recovery_instructions(SimpleNamespace(automatic_retry_of='att-source',
            worker_type='owner', jobs_path=self.jobs, attempt_id=record['replacement_attempt_id']))
        self.assertIn('do not register another check round', instructions)
        rows = R._rows(self.jobs.read_text().splitlines())
        rounds = [(f[1], m) for f, m in rows.values() if m.get('route_node') == 'test']
        budget = CAP.round_budget(self.route, next(n for n in self.route['nodes'] if n['id'] == 'test'), rounds,
                                  revisions=R.answered_fix_revisions(self.jobs, 'rt-test'))
        self.assertEqual((budget.state, budget.verdict_rounds), ('exhausted', 3))
        self.assertTrue(all(m['failure_class'] == 'fail' for _, m in rounds))

    def test_a_fix_does_not_answer_a_check_bound_by_blocked_rounds(self):
        # RA-5: a FAIL followed by two BLOCKED rounds without progress binds the node; the
        # closure-check admission would not run, so the fix answers nothing there.
        import route_authority as RA
        self._failed_owner(test_fails=1)
        for index in (1, 2):
            self.write({'attempt_schema_version': '2', 'attempt_id': f'att-test-blocked-{index}',
                        'route_id': 'rt-test', 'route_hash': 'sha256:test', 'route_node': 'test',
                        'worker_type': 'stage', 'dispatch_depth': '2', 'note': 'dead-worker-blocked',
                        'failure_class': 'blocked', 'parent_attempt_id': 'att-source'}, append=True)
        self.assertEqual(RA.fix_answers(self.route, self.jobs.read_text().splitlines(), self.jobs),
                         ([], ['test:verdictless-bound']))

    def test_an_owner_whose_fail_is_not_readable_keeps_no_answer(self):
        import dispatch_owner_input as I
        import route_authority as RA
        for meta, expected in (({'note': 'dead-worker-fail', 'failure_class': 'fail'}, 'FAIL'),
                               ({'note': 'dead-worker-blocked', 'failure_class': 'blocked'}, 'BLOCKED'),
                               ({'note': 'dead-worker-fail'}, ''), ({'note': 'dead-exact-pid'}, ''),
                               ({'note': 'dead-worker-fail', 'failure_class': 'fail', 'worker_type': 'review'}, '')):
            with self.subTest(meta=meta):
                self.assertEqual(RA.answerable_owner_end('done', meta), expected)
        self.assertEqual(RA.answerable_owner_end('open', {'note': 'dead-worker-fail', 'failure_class': 'fail'}), '')
        meta = {**self.meta, 'worker_type': 'owner', 'note': 'dead-exact-pid'}
        self.write(meta, 'open')
        I.initialize_owner_input(self.jobs, meta['attempt_id'], 'claude-next-turn')
        rewrite(self.jobs, self.jobs.read_text().replace('\topen\t', '\tdone\t'))
        with self.assertRaises(I.InputError) as refused:
            self._answer()
        self.assertEqual(str(refused.exception), "owner-input-unavailable-retain-correction")

    def _move_owner(self, harness='claude'):
        import route_authority as RA
        return RA.record_pin_change(self.route, target='owner', pin={'harness': harness}, by={'harness': 'codex',
                                    'session_id': 'parent'}, source='unattributed', tuples=[], candidates=[])

    def _moved_successor(self, record, command, harness='claude', write=True):
        """The new harness's wrapper seals the forwarded owner command and registers the replacement."""
        aid = record['replacement_attempt_id']
        args = SimpleNamespace(**vars(self.args)); args.attempt_id = aid
        if harness == 'opencode':
            args.opencode_config_content = json.dumps({
                'permissions': [{'action': 'read', 'resource': '*', 'effect': 'allow'}],
                'agents': {},
            })
        args.automatic_retry_of = record['original_attempt_id']
        args.replacement_input_argv = command[3:]
        meta = {k: v for k, v in self.meta.items() if k not in ('note', 'failure_class', 'launch_outcome',
                                                                'replacement_input_digest')}
        meta.update(worker_type='owner', harness=harness, attempt_id=aid, automatic_retry_of='att-source',
                    launch_claimed='0', replacement_family_id=record['family_id'],
                    replacement_original_attempt_id='att-source', replacement_ordinal='1',
                    replacement_claim_digest=R._digest(record))
        meta.update(D.parse_registry_metadata(R.seal_launch_input(args, harness, 'the raw task')))
        if write:
            self.write(meta, 'open', append=True)
        return meta

    def test_a_parent_moved_owner_pin_continues_the_answered_owner_on_the_new_harness(self):
        # RA-3: BC's Codex owner ended BLOCKED; its parent moved the owner pin to Claude and answered.
        self._blocked_owner()
        self._answer()
        self.assertEqual(self._move_owner()['previous'], None)
        result, commands = self._launch()
        record = result['record']
        self.assertEqual(record['harness'], 'claude')
        (command,) = commands
        self.assertTrue(command[1].endswith('utilities/dispatch-owner.py'))
        self.assertNotIn('--adapter', command)  # ordinary selector reads the current route pin
        self.assertEqual(command[command.index('--attempt-id') + 1], record['replacement_attempt_id'])
        self.assertEqual(command[command.index('--automatic-retry-of') + 1], 'att-source')
        self.assertEqual(Path(command[command.index('--prompt-file') + 1]).read_text(), 'the raw task')
        # The Claude wrapper's own sealed input is admitted as the same work ...
        moved = self._moved_successor(record, command)
        lines = self.jobs.read_text().splitlines()
        self.assertEqual(R.admission(self.jobs, lines, moved)['harness'], 'claude')
        text = R.recovery_instructions(SimpleNamespace(automatic_retry_of='att-source', worker_type='owner',
                                       jobs_path=self.jobs, attempt_id=record['replacement_attempt_id']))
        self.assertIn('approved: start the full run', text)        # the answer goes first, unchanged
        # ... and a launch on any other harness is not.
        wrong = {**moved, 'attempt_id': record['replacement_attempt_id']}
        with mock.patch.object(R, 'launch_input', side_effect=lambda jobs, aid, meta: {
                **json.loads((R._directory(self.jobs) / 'inputs' / (aid + '.json')).read_text()),
                **({'harness': 'opencode'} if aid == record['replacement_attempt_id'] else {})}):
            with self.assertRaises(D.DispatchContractError) as refused:
                R.admission(self.jobs, lines, wrong)
        self.assertEqual((refused.exception.reason, refused.exception.detail),
                         ('pin-ignored-for-replacement', 'claude'))

    def test_a_replacement_owner_runs_with_the_access_request_its_parent_handed_over(self):
        # BC rt-839dbd48: the parent handed a new request and answered; the replacement replayed the first one.
        import execution_access as EA
        self._blocked_owner()
        self._answer()
        access = {'request_path': str(self.root / 'given.json'), 'request_sha256': 'b' * 64,
                  'source': 'unattributed', 'at': '2026-10-07T00:00:00Z'}
        with mock.patch.object(R, '_access_in_force', return_value=access):
            result, commands = self._launch()
        record = result['record']
        self.assertEqual(record['execution_access'], access)
        (command,) = commands
        self.assertEqual(command.count('--execution-access-file'), 1)
        self.assertEqual(command[command.index('--execution-access-file') + 1], access['request_path'])
        def grant(sha):
            return EA.ExecutionAccessGrant(request_sha256=sha, writable_roots=(), read_roots=(Path('/data'),),
                                           additional_writable_roots=(), absorbed_writable_roots=(),
                                           network='not-requested', file_enforcement='os-sandbox',
                                           network_enforcement='os-sandbox', unmet=())
        self.args.execution_access_grant = grant('b' * 64)
        successor = self._successor(record, self.meta | {'worker_type': 'owner'}, status='open')
        lines = self.jobs.read_text().splitlines()
        self.assertEqual(R.admission(self.jobs, lines, successor)['execution_access'], access)
        # A replacement that still carries the first request is not the claimed one.
        sealed = json.loads((R._directory(self.jobs) / 'inputs' / (successor['attempt_id'] + '.json')).read_text())
        sealed['applied_permissions']['execution_access']['request_sha256'] = 'c' * 64
        with mock.patch.object(R, 'launch_input', side_effect=lambda jobs, aid, meta: sealed
                               if aid == successor['attempt_id'] else json.loads(
                                   (R._directory(self.jobs) / 'inputs' / (aid + '.json')).read_text())):
            with self.assertRaises(D.DispatchContractError) as refused:
                R.admission(self.jobs, lines, successor)
        self.assertEqual((refused.exception.reason, refused.exception.detail),
                         ('replacement-input-tuple-mismatch',
                          'compared with the original owner att-source: execution_access'))

    def test_the_access_in_force_is_prepared_from_the_route_s_record(self):
        import execution_access as EA
        import route_authority as RA
        route = {'route_id': 'rt-access', 'route_hash': 'sha256:' + 'e' * 64, 'artifact_root': str(self.root),
                 'cwd': str(self.root / 'wt'), 'capability': 'autopilot-code', 'work_request': {'text': 'task'}}
        (self.root / 'wt').mkdir()
        data = self.root / 'data'
        data.mkdir()
        self.assertIsNone(R._access_in_force(self.jobs, route))
        given = self.root / 'given-input.json'
        given.write_text(json.dumps({'schema_version': 1, 'writable_roots': [], 'read_roots': [str(data)],
                                     'network': {'required': False}}))
        context = EA.AccessContext.build(worktree=route['cwd'], artifact_root=self.root,
                                         dispatch_state_root=self.jobs.parent, agent_home=R.ROOT)
        request = EA.load_request(given, context=context)
        RA.record_access_change(route, request=EA.normalized_request(request), request_sha256=request.request_sha256,
                                by={}, source='derived')
        self.assertIsNone(R._access_in_force(self.jobs, route))     # a derived row is the first request itself
        RA.record_access_change(route, request=EA.normalized_request(request), request_sha256='f' * 64,
                                by={}, source='unattributed')
        self.assertIsNone(R._access_in_force(self.jobs, route))     # a row that does not digest to its request
        self.assertIsNone(RA.record_access_change(route, request=EA.normalized_request(request),
                                                  request_sha256=request.request_sha256, by={},
                                                  source='unattributed'))  # the same request is already in force
        (self.root / 'more').mkdir()
        given.write_text(json.dumps({'schema_version': 1, 'writable_roots': [], 'network': {'required': False},
                                     'read_roots': [str(data), str(self.root / 'more')]}))
        handed = EA.load_request(given, context=context)
        RA.record_access_change(route, request=EA.normalized_request(handed), request_sha256=handed.request_sha256,
                                by={}, source='unattributed')
        access = R._access_in_force(self.jobs, route)
        self.assertEqual((access['request_sha256'], access['source']), (handed.request_sha256, 'unattributed'))
        self.assertEqual(json.loads(Path(access['request_path']).read_text())['read_roots'],
                         [str(data), str(self.root / 'more')])

    def test_a_pin_moved_after_the_claim_controls_the_next_owner_launch(self):
        self._blocked_owner()
        self._answer()
        record = self.claim()
        self.assertNotIn('harness', record)
        self._move_owner()
        result, commands = self._launch()
        self.assertTrue(commands[0][1].endswith('utilities/dispatch-owner.py'))
        self.assertEqual(result['record'], record)  # lineage remains immutable
        moved = self._moved_successor(record, commands[0])
        self.assertEqual(R.admission(self.jobs, self.jobs.read_text().splitlines(), moved), record)
        self.assertIn('approved: start the full run', R.recovery_instructions(SimpleNamespace(
            automatic_retry_of='att-source', worker_type='owner', jobs_path=self.jobs,
            attempt_id=record['replacement_attempt_id'])))

    def test_an_unstarted_registered_owner_can_follow_a_later_pin(self):
        self._blocked_owner(); self._answer()
        record = self.claim()
        _, commands = self._launch()
        old = self._moved_successor(record, commands[0], harness='codex')
        self._move_owner('opencode')
        _, commands = self._launch()
        candidate = self._moved_successor(record, commands[0], harness='opencode', write=False)
        row = 'now\topen\t'+str(self.root)+'\t'+str(self.root)+'\ttask\t'+','.join(k+'='+v for k,v in candidate.items())
        self.assertFalse(D.claim_attempt_row(self.jobs, candidate['attempt_id'], row, launch=False))
        current = R._rows(self.jobs.read_text().splitlines())[candidate['attempt_id']][1]
        self.assertEqual((current['harness'], current['launch_claimed']), ('opencode', '0'))
        self.assertEqual(current['replacement_claim_digest'], old['replacement_claim_digest'])

    def test_a_started_replacement_with_a_conflicting_pin_returns_a_diagnostic(self):
        self._blocked_owner(); self._answer()
        record = self.claim()
        old = self._successor(record, self.meta | {'worker_type': 'owner'}, status='open')
        self._move_owner('opencode')
        result, commands = self._launch()
        self.assertEqual(commands, [])
        self.assertEqual((result['state'], result['reason'], result['requested_harness']),
                         ('needs-attention', 'pin-ignored-for-replacement', 'opencode'))
        self.assertEqual(R._rows(self.jobs.read_text().splitlines())[old['attempt_id']][1]['harness'], 'codex')
        self.assertEqual(R.validate_attention(self.jobs, [result])[0]['reason'], 'pin-ignored-for-replacement')

    def test_only_real_limits_on_every_selector_candidate_become_a_capacity_pause(self):
        self._blocked_owner(); self._answer()
        limited = {'label': 'limited', 'until_epoch': 4102444800}
        diagnostic = 'reason=no-eligible-route-evidence-candidate\nconfigured_candidates=claude,codex,opencode\n'
        for holds, expected in ((dict.fromkeys(('claude', 'codex', 'opencode'), limited), 'replacement-capacity-wait'),
                                ({'claude': limited, 'codex': None, 'opencode': limited}, 'replacement-launch-pending')):
            with self.subTest(expected=expected), mock.patch('dispatch_capacity_evidence.harness_hold',
                    side_effect=lambda jobs, harness, **kw: holds[harness]):
                result = R.advance(self.jobs, 'att-source', authority_check=lambda *_: True, resume_capacity=True,
                                   run=lambda *a, **k: SimpleNamespace(returncode=65, stdout=diagnostic, stderr=''))
            self.assertEqual(result['reason'], expected)
        # A pin rejected by the actual launch seam retains its explicit diagnostic.
        result = R.advance(self.jobs, 'att-source', authority_check=lambda *_: True, resume_capacity=True,
                           run=lambda *a, **k: SimpleNamespace(returncode=64, stdout='reason=pin-ignored-for-replacement\n', stderr=''))
        self.assertEqual(result['reason'], 'pin-ignored-for-replacement')

    def test_a_registered_owner_cannot_reseal_after_launch_started(self):
        self._blocked_owner(); self._answer()
        record = self.claim()
        _, commands = self._launch()
        self._moved_successor(record, commands[0], harness='codex')
        rewrite(self.jobs, self.jobs.read_text().replace('launch_claimed=0', 'launch_claimed=1'))
        self._move_owner('opencode')
        before = (R._directory(self.jobs)/'inputs'/(record['replacement_attempt_id']+'.json')).read_bytes()
        with self.assertRaises(D.DispatchContractError):
            self._moved_successor(record, commands[0], harness='opencode', write=False)
        self.assertEqual((R._directory(self.jobs)/'inputs'/(record['replacement_attempt_id']+'.json')).read_bytes(), before)

    def test_the_replacement_command_uses_the_real_owner_selector(self):
        opencode_enabled_fixture.use(self)  # a `deep` owner can be pinned to OpenCode
        spec = importlib.util.spec_from_file_location('replacement_owner_selector_test', Path(__file__).with_name('dispatch_owner.test.py'))
        suite = importlib.util.module_from_spec(spec); spec.loader.exec_module(suite)
        self._blocked_owner(); self._answer()
        record = self.claim()  # the original Codex claim already exists
        helper = suite.RouteOwnerPinTest()
        for pin, scores, usage, expected in (
                ('claude', {'claude': 1, 'codex': 80, 'opencode': 80}, None, 'claude'),
                ('opencode', {'claude': 1, 'codex': 80, 'opencode': 1}, None, 'opencode'),
                ('codex', {'claude': 80, 'codex': 1, 'opencode': 80}, None, 'codex'),
                (None, {'claude': 80, 'codex': 1, 'opencode': 80}, None, 'claude'),
                (None, {'claude': 80, 'codex': 80, 'opencode': 80}, {'claude': 'limited', 'codex': 'limited', 'opencode': 'limited'}, None)):
            with self.subTest(pin=pin, expected=expected):
                path = helper._route(pin=pin, sealed=('claude', 'codex', 'opencode'))
                self.addCleanup(lambda p=path: __import__('shutil').rmtree(p.parent))
                route = json.loads(path.read_text()); route['cwd'] = str(self.root)
                path.write_text(json.dumps(route))
                command = R._owner_command(self.jobs, {**record, 'route_file': str(path)},
                                          self.meta | {'worker_type': 'owner'}, R.launch_input(self.jobs, 'att-source', self.meta))
                extra = command[3:]
                del extra[extra.index('--route-evidence'):extra.index('--route-evidence')+2]
                with mock.patch.object(suite.OWNER._capacity, 'capacity_report',
                                       return_value={'scores': scores, 'sources': dict.fromkeys(scores, 'fixture')}):
                    selected = helper._launch(path, None, usage=usage, scores=scores, extra=extra)
                self.assertEqual(selected.wrapper, expected, selected.out)
                if expected:
                    launched = selected.calls[0]
                    self.assertEqual(launched[launched.index('--model-profile')+1], 'deep')
                    self.assertEqual(launched[launched.index('--automatic-retry-of')+1], 'att-source')
                else:
                    self.assertIn('no-eligible-route-evidence-candidate', selected.out)


    def test_d5_automatic_owner_replacement_public_start_never_launches_disabled_codex(self):
        self._d5_owner_replacement_public_start()

    def test_d5_owner_replacement_continues_admitted_pin_disabled_since_admission(self):
        self._d5_owner_replacement_public_start(pin='codex')

    def _d5_owner_replacement_public_start(self, pin=None):
        spec=importlib.util.spec_from_file_location('d5_replacement_owner_fixture',Path(__file__).with_name('dispatch_owner.test.py'))
        suite=importlib.util.module_from_spec(spec);spec.loader.exec_module(suite)
        self._blocked_owner();self._answer()
        config=suite.d5_defaults(self.root,enabled=('claude','codex','opencode'))
        env=suite._isolated_env({'DISPATCH_DEFAULTS_CONFIG':str(config),'HARNESS_STATE_ROOT':str(self.root/'state'),
             'AGENT_DISPATCH_JOBS':str(self.jobs),'AGENT_DISPATCH_CALLER_HARNESS':'claude'})
        for key in list(env):
            if key.startswith('AGENT_ARTIFACT_'):env.pop(key)
        with mock.patch.dict(os.environ,env,clear=True):
            for command in (["git","init","-q",str(self.root)],
                            ["git","-C",str(self.root),"-c","user.name=Fixture","-c","user.email=fixture@example.com","commit","--allow-empty","-qm","fixture"]):
                subprocess.run(command,check=True,capture_output=True)
            path,route=suite.d5_public_route(self.root,cwd=self.root,pin=pin)
            # Keep the existing replacement family/claim and original task. The
            # selector consumes this real verified stale route at its public seam.
            self.route.update(route);self.path.write_text(json.dumps(self.route))
            source_before=self.jobs.read_bytes();route_before=self.path.read_bytes()
            suite.d5_defaults(self.root)
            launched=[];commands=[];outputs=[]
            def run(command,**kwargs):
                commands.append(command)
                self.assertEqual(Path(command[1]).name,'dispatch-owner.py')
                self.assertIn('--start',command)
                self.assertNotIn('--adapter',command)
                out=io.StringIO()
                with contextlib.redirect_stdout(out):code=suite.OWNER.main(command[2:])
                outputs.append(out.getvalue())
                return SimpleNamespace(returncode=code,stdout=out.getvalue(),stderr='')
            with mock.patch('dispatch_capacity_evidence.harness_hold',return_value=None), \
                 mock.patch.object(suite.OWNER,'_usage',return_value={h:'ok' for h in ('claude','codex','opencode')}) as usage, \
                 mock.patch.object(suite.OWNER._capacity,'capacity_report',return_value={'scores':{'claude':80,'codex':99,'opencode':70},'sources':{}}), \
                 mock.patch.object(suite.OWNER,'run_owner_wrapper',side_effect=lambda argv,env:launched.append(argv) or 0), \
                 mock.patch('artifact_producer.prepare_route_artifact_env',return_value={}):
                result=R.advance(self.jobs,'att-source',run=run,authority_check=lambda *_:True,resume_capacity=True)
            self.assertEqual(len(commands),1,result)
            self.assertEqual(len(launched),1,result)
            self.assertEqual(Path(launched[0][0]).parts[-3],pin or 'claude')
            self.assertEqual(usage.call_args.args[1],None if pin else 'deep')
            if pin:
                self.assertEqual(outputs[0].count('policy_note=disabled-since-admission'),1)
            self.assertIn('--automatic-retry-of',launched[0])
            self.assertIn('att-source',launched[0])
            self.assertEqual(self.path.read_bytes(),route_before)
            # A fake wrapper registers nothing; e0 owns its status classification.
            self.assertNotIn('headless-main-session-only-model',result.get('launcher_diagnostic',''))
            # The existing claim binds the source row once; all historical
            # values survive and no successor row is fabricated by the fake.
            original=R._rows(source_before.decode().splitlines())
            current=R._rows(self.jobs.read_text().splitlines())
            self.assertEqual(set(current),set(original))
            for aid, (fields, meta) in original.items():
                self.assertEqual(current[aid][0][:5],fields[:5])
                for key,value in meta.items():self.assertEqual(current[aid][1][key],value)

    def test_d5_disabled_fixed_replay_launches_exact_source_with_policy_note(self):
        spec=importlib.util.spec_from_file_location('d5_fixed_replay_fixture',Path(__file__).with_name('dispatch_owner.test.py'))
        suite=importlib.util.module_from_spec(spec);spec.loader.exec_module(suite)
        config=suite.d5_defaults(self.root)
        self.meta.update(launch_started='1', launch_outcome='spawned')
        self.write(self.meta)
        commands=[]; diagnostic=io.StringIO()
        with mock.patch.dict(os.environ,{'DISPATCH_DEFAULTS_CONFIG':str(config)}), \
             mock.patch('dispatch_capacity_evidence.harness_hold',return_value=None), \
             contextlib.redirect_stderr(diagnostic):
            result=R.advance(self.jobs,'att-source',run=lambda command,**kw:(commands.append(command) or
                SimpleNamespace(returncode=0,stdout='',stderr='')),authority_check=lambda *_:True)
        self.assertEqual(len(commands),1,result)
        self.assertEqual(Path(commands[0][1]).parts[-3],'codex')
        self.assertIn('--automatic-retry-of',commands[0])
        self.assertEqual(diagnostic.getvalue().count('policy_note=disabled-since-admission'),1)

    def test_gpu_lab_correction_prepares_compute_defaults_instead_of_replaying_old_access(self):
        import execution_access as EA
        inventory = self.root / 'config/hearting/compute-hosts.yaml'
        inventory.parent.mkdir(parents=True)
        inventory.write_text(f'schema_version: 1\nrun_root: {self.root}/runs\nhosts:\n  fixture:\n    ssh_host: local\n')
        route = {'route_id': 'rt-compute', 'route_hash': 'sha256:' + 'a' * 64,
                 'artifact_root': str(self.root), 'cwd': str(self.root),
                 'capability': 'autopilot-lab',
                 'nodes': [{'id': 'full-run', 'kind': 'resource-runner'}],
                 'work_request': {'text': 'GPU lab'}}
        with mock.patch.dict(os.environ, {'COMPUTE_HOSTS_CONFIG': str(inventory)}):
            old = EA.prepare_task_request(route, self.jobs, environment=False)
            old_bytes = old.read_bytes()
            # No manual access-change row or extra parent input is required.
            access = R._access_in_force(self.jobs, route)
        request = json.loads(Path(access['request_path']).read_text())
        self.assertTrue(request['network']['required'])
        self.assertIn(str(inventory.parent), request['read_roots'])
        self.assertEqual(access['source'], 'compute-runtime-defaults')
        self.assertIsNone(access['at'])
        self.assertEqual(old.read_bytes(), old_bytes)
        replay = {'argv': ['--execution-access-file', str(old)], 'harness': 'opencode'}
        argv = R._replacement_argv({'execution_access': access}, {'worker_type': 'owner'}, replay)
        self.assertEqual(argv[argv.index('--execution-access-file') + 1], access['request_path'])

    def test_a_sealed_pin_also_controls_the_replacement_launch(self):
        self._blocked_owner()
        self._answer()
        self.route['selection_pins'] = {'owner': {'harness': 'claude'}}   # sealed, never followed by the launch
        result, commands = self._launch()
        self.assertNotIn('harness', result['record'])
        self.assertTrue(commands[0][1].endswith('utilities/dispatch-owner.py'))

    def test_an_answer_queued_just_before_the_owner_ended_blocked_continues_it(self):
        import dispatch_owner_input as I
        meta = {**self.meta, 'worker_type': 'owner', 'launch_started': '1'}
        self.write(meta, 'open')
        I.initialize_owner_input(self.jobs, 'att-source', 'claude-next-turn')
        self.assertFalse(I.submit(self.jobs, 'att-source', 'approved: go', 'early').get('retained'))
        self.write({**meta, 'note': 'dead-worker-blocked', 'failure_class': 'blocked'})
        fields, row = R._rows(self.jobs.read_text().splitlines())['att-source']
        self.assertEqual(R.death_kind(fields, row, jobs=self.jobs), R.CORRECTED)
        record = self.claim()
        text = R.recovery_instructions(SimpleNamespace(automatic_retry_of='att-source', worker_type='owner',
                                       jobs_path=self.jobs, attempt_id=record['replacement_attempt_id']))
        self.assertIn('approved: go', text)

    def test_a_changed_pinned_answer_is_refused_rather_than_sent(self):
        self._blocked_owner()
        self._answer()
        record = self.claim()
        import dispatch_owner_input as I
        path = I._path(self.jobs, 'att-source')
        value = json.loads(path.read_text())
        value['requests'][0]['text'] = 'something else'
        value['requests'][0]['digest'] = I._digest('something else')
        path.write_text(json.dumps(value))
        with self.assertRaises(D.DispatchContractError) as caught:
            R.recovery_instructions(SimpleNamespace(automatic_retry_of='att-source', worker_type='owner',
                                    jobs_path=self.jobs, attempt_id=record['replacement_attempt_id']))
        self.assertEqual(caught.exception.reason, 'replacement-correction-drift')

    def test_a_gate_park_keeps_its_own_answer_path(self):
        self._parked_owner(self._raise())
        import dispatch_owner_input as I
        lines = self.jobs.read_text().replace('\tdone\t', '\topen\t')
        self.jobs.write_text(lines)
        I.initialize_owner_input(self.jobs, 'att-source', 'claude-next-turn')
        rewrite(self.jobs, lines.replace('\topen\t', '\tdone\t'))
        self._answer()
        fields, meta = R._rows(self.jobs.read_text().splitlines())['att-source']
        self.assertIsNone(R.death_kind(fields, meta, jobs=self.jobs))
        with self.assertRaises(D.DispatchContractError):
            self.claim()

    def test_an_answered_replacement_that_ends_blocked_again_continues_again(self):
        self._blocked_owner()
        self._answer()
        first = self.claim()
        self.assertEqual(first['original_attempt_id'], 'att-source')
        successor = self._successor(first, self.meta | {'worker_type': 'owner'}, status='open')
        import dispatch_owner_input as I
        I.initialize_owner_input(self.jobs, successor['attempt_id'], 'claude-next-turn')
        successor = self._die(successor, note='dead-worker-blocked', failure_class='blocked')
        self._answer(successor['attempt_id'], 'approved: phase two as well', 'answer-2')
        result, commands = self._launch(successor['attempt_id'])
        self.assertNotEqual(result.get('reason'), 'automatic-replacement-exhausted', result)
        self.assertEqual(len(commands), 1)
        second = result['record']
        self.assertEqual(second['original_attempt_id'], successor['attempt_id'])
        self.assertNotEqual(second['family_id'], first['family_id'])
        self.assertEqual(second['logical_node']['after_capacity'], successor['attempt_id'])
        self.assertEqual(R.claim(self.jobs, successor['attempt_id']), second)
        self.assertEqual(commands[0][commands[0].index('--attempt-id') + 1],
                         second['replacement_attempt_id'])
        self.assertEqual(commands[0][commands[0].index('--automatic-retry-of') + 1],
                         successor['attempt_id'])

    def test_an_answered_replacement_its_launcher_refused_hands_the_answer_to_the_next_owner(self):
        self._blocked_owner()
        self._answer()
        first = self.claim()
        # The wrapper refused at spawn and closed the row: no model ever saw this prompt.
        refused = self._die(self._successor(first, self.meta | {'worker_type': 'owner'}, status='open'),
                            note='dead-launch-error', launch_outcome='never-launched', launch_claimed='0')
        result, commands = self._launch(refused['attempt_id'])
        self.assertEqual(len(commands), 1, result)
        second = result['record']
        self.assertEqual(second['proof']['death_kind'], 'unlaunched')
        def text():
            return R.recovery_instructions(SimpleNamespace(
                automatic_retry_of=refused['attempt_id'], worker_type='owner', jobs_path=self.jobs,
                attempt_id=second['replacement_attempt_id']))
        rendered = text()
        for expected in ('never started', f"{refused['attempt_id']} was itself the continuation of att-source",
                         'ended BLOCKED and a person has answered it', 'approved: start the full run',
                         'do not ask for it again', '<owner-corrections>'):
            self.assertIn(expected, rendered)
        # The answer is checked against the pinned digest exactly as before.
        import dispatch_owner_input as I
        path = I._path(self.jobs, 'att-source')
        value = json.loads(path.read_text())
        value['requests'][0].update(text='something else', digest=I._digest('something else'))
        path.write_text(json.dumps(value))
        with self.assertRaises(D.DispatchContractError) as caught:
            text()
        self.assertEqual(caught.exception.reason, 'replacement-correction-drift')

    def test_an_unlaunched_owner_that_was_not_a_refused_replacement_carries_nothing_more(self):
        self._unlaunched_owner()
        record = self.claim()
        text = R.recovery_instructions(SimpleNamespace(automatic_retry_of='att-source', worker_type='owner',
                                       jobs_path=self.jobs, attempt_id=record['replacement_attempt_id']))
        self.assertIn('never started', text)
        self.assertNotIn('was itself the continuation', text)
        self.assertNotIn('<owner-corrections>', text)

    def test_stage_worker_capacity_death_is_not_a_replacement_source(self):
        self.write({**self.meta,'worker_type':'stage','dispatch_depth':'2','note':'dead-capacity','failure_class':'capacity'})
        self.assertIsNone(R.death_kind(['now','done'],R._rows(self.jobs.read_text().splitlines())['att-source'][1]))
        self.assertEqual(R.advance(self.jobs,'att-source',authority_check=lambda *_:True,resume_capacity=True)['state'],'not-applicable')
        _,_,attention=R.advance_batch(self.jobs,{'att-source'},authority_check=lambda *_:True)
        self.assertEqual(attention,[])
        with self.assertRaises(D.DispatchContractError):self.claim()
        self.assertFalse((R._directory(self.jobs)/'claims').exists())

    def test_capacity_recovery_text_says_resume_not_replace(self):
        self._capacity_owner()
        record=self.claim()
        text=R.recovery_instructions(SimpleNamespace(automatic_retry_of='att-source',worker_type='owner',
                                     jobs_path=self.jobs,attempt_id=record['replacement_attempt_id']))
        self.assertIn('stopped at a usage limit; this resumes it',text)
        self.assertNotIn('You replace exact-dead attempt',text)
        self.assertIn(R.CONTINUATION_WAIT_NOTE,text)

    def test_cleanup_pending_owner_is_settled_only_when_the_runtime_can_prove_it(self):
        self._owner()
        calls=[]
        for state,expected in (('unverifiable',[('att-source',True)]),('live',[]),('quiescent',[])):
            calls.clear()
            rows=R._rows(self.jobs.read_text().splitlines())
            with patch_split(D,'attempt_process_quiescence',return_value=SimpleNamespace(state=state,reason='r')), \
                 mock.patch.object(D,'resolve_attempt_cleanup',side_effect=lambda j,a,apply=False:calls.append((a,apply))):
                R._settle_terminal_cleanup(self.jobs,rows,'att-source',rows['att-source'][1])
            self.assertEqual(calls,expected,state)

    def _owner_with_open_child(self):
        self._owner()
        child={**self.meta,'attempt_id':'att-child','parent_attempt_id':'att-source',
               'worker_type':'stage','dispatch_depth':'2','route_node':'execute'}
        self.write(child,'open',append=True)
        return child

    def test_cleanup_settles_a_proven_dead_open_child_once_then_claim_succeeds(self):
        # setUp's quiescence stands in for the host-reboot proof: the child is
        # open but proven dead, so cleanup closes it through the exact-dead
        # reconcile (mocked to flip the row like the real subprocess) and the
        # claim that follows no longer sees an unsettled child.
        self._owner_with_open_child()
        settled=[]
        def reconcile(jobs,row):
            settled.append(row.attempt_id)
            rewrite(self.jobs, self.jobs.read_text().replace('\topen\t','\tdone\t'))
            return {'attempt_id':row.attempt_id,'closed':True,'reason':'host-reboot'}
        with mock.patch('dispatch_completion_join.exact_attempt_row',
                        side_effect=lambda jobs,attempt:SimpleNamespace(attempt_id=attempt)), \
             mock.patch('dispatch_completion_join.reconcile_exact_dead_attempt',side_effect=reconcile), \
             mock.patch.object(D,'resolve_attempt_cleanup',return_value={}) as cleanup:
            rows=R._rows(self.jobs.read_text().splitlines())
            R._settle_terminal_cleanup(self.jobs,rows,'att-source',rows['att-source'][1])
            # A second cleanup over the same stale rows closes nothing twice.
            R._settle_terminal_cleanup(self.jobs,rows,'att-source',rows['att-source'][1])
        self.assertEqual(settled,['att-child'])
        self.assertEqual(cleanup.call_args_list,[mock.call(self.jobs,'att-child',apply=True)])
        self.assertEqual(self.claim()['original_attempt_id'],'att-source')

    def test_cleanup_leaves_an_unproven_open_child_for_the_claim_to_refuse(self):
        self._owner_with_open_child()
        rows=R._rows(self.jobs.read_text().splitlines())
        def quiescence(meta,terminal_receipt=False):
            state='unverifiable' if meta.get('attempt_id')=='att-child' else 'quiescent'
            return SimpleNamespace(state=state,reason='no-proof')
        with patch_split(D,'attempt_process_quiescence',side_effect=quiescence), \
             mock.patch('dispatch_completion_join.reconcile_exact_dead_attempt',
                        side_effect=AssertionError('unproven child closed')), \
             mock.patch.object(D,'resolve_attempt_cleanup',return_value={}):
            R._settle_terminal_cleanup(self.jobs,rows,'att-source',rows['att-source'][1])
            with self.assertRaises(D.DispatchContractError) as caught:
                self.claim()
        self.assertEqual(caught.exception.reason,'replacement-owner-child-unsettled')

    def test_release_drift_follows_the_release_and_identity_stays_strict(self):
        replay=R.launch_input(self.jobs,'att-source',R._rows(self.jobs.read_text().splitlines())['att-source'][1])
        old={**replay,'launch_home':'/releases/v-old','resolved':{'model':'m1','permission_mode':'default'}}
        R.route_authority.require_recovery_work(old,old)
        newer={**old,'launch_home':replay['launch_home'],'resolved':{'model':'m2','permission_mode':'default'}}
        R.route_authority.require_recovery_work(newer,old)
        with self.assertRaises(D.DispatchContractError) as caught:
            R.route_authority.require_recovery_work({**newer,'resolved':{'model':'m2','permission_mode':'config'}},old)
        self.assertEqual((caught.exception.reason,caught.exception.detail),('replacement-input-tuple-mismatch','resolved'))
        with self.assertRaises(D.DispatchContractError):R.route_authority.require_recovery_work({**newer,'harness':'claude'},old)
        # The release is where the launch ran, not the work: no refusal with the gates on either.
        R.route_authority.require_recovery_work(newer,old)
        with self.assertRaises(D.DispatchContractError):
            R.route_authority.require_recovery_work({**newer,'resolved':{'model':'m2','permission_mode':'config'}},old)
        same_release=dict(old,resolved={'model':'m3','permission_mode':'default'})
        with self.assertRaises(D.DispatchContractError):R.route_authority.require_recovery_work(same_release,old)
        # A key the older release never sealed (runtime_dir, added later) follows the
        # current release; a key the older release did seal still has to match.
        added={**newer,'resolved':{**newer['resolved'],'runtime_dir':'/checkout/.agent_runtime'}}
        R.route_authority.require_recovery_work(added,old)
        with self.assertRaises(D.DispatchContractError):
            R.route_authority.require_recovery_work(added,dict(old,resolved={**old['resolved'],'runtime_dir':None}))
        with self.assertRaises(D.DispatchContractError):
            R.route_authority.require_recovery_work(dict(old,resolved={**old['resolved'],'runtime_dir':'/checkout/.agent_runtime'}),old)

    def test_permission_widening_and_narrowing_are_refused_with_axis_values(self):
        base = {
            'attempt_id': 'att-permission-axis', 'jobs': str(self.jobs.resolve()),
            'worktree': str(self.root / 'wt'), 'launch_home': '/release/v1', 'resolved': {},
            'applied_permissions': {
                'runtime_sandbox': 'workspace-write', 'nested_headless_network': True,
                'execution_access': {
                    'writable_roots': ['/approved/output'], 'read_roots': ['/approved/input'],
                    'network': 'enforced', 'file_enforcement': 'os-sandbox',
                    'read_enforcement': 'os-sandbox', 'network_enforcement': 'os-sandbox',
                },
            },
        }
        variants = (
            ('file', {'execution_access': {'writable_roots': ['/approved/output', '/extra/output'],
                                           'read_roots': ['/approved/input'], 'network': 'enforced',
                                           'file_enforcement': 'os-sandbox', 'read_enforcement': 'os-sandbox',
                                           'network_enforcement': 'os-sandbox'}}),
            ('file', {'execution_access': {'writable_roots': [], 'read_roots': ['/approved/input'],
                                           'network': 'enforced', 'file_enforcement': 'none',
                                           'read_enforcement': 'os-sandbox',
                                           'network_enforcement': 'os-sandbox'}}),
            ('read', {'execution_access': {'writable_roots': ['/approved/output'],
                                           'read_roots': ['/other/input'], 'network': 'enforced',
                                           'file_enforcement': 'os-sandbox', 'read_enforcement': 'os-sandbox',
                                           'network_enforcement': 'os-sandbox'}}),
            ('network', {'nested_headless_network': False}),
            ('file', {'runtime_sandbox': 'read-only'}),
        )
        for axis, delta in variants:
            permissions = dict(base['applied_permissions'])
            permissions.update(delta)
            candidate = {**base, 'applied_permissions': permissions}
            with self.subTest(axis=axis, delta=delta), self.assertRaises(D.DispatchContractError) as refused:
                R.route_authority.require_recovery_work(candidate, base)
            self.assertEqual(refused.exception.reason, 'replacement-input-tuple-mismatch')
            self.assertIn(f'axis={axis}', refused.exception.detail)
            self.assertIn('predecessor=', refused.exception.detail)
            self.assertIn('candidate=', refused.exception.detail)
            self.assertIn('child_spawned=0', refused.exception.detail)
        no_network = json.loads(json.dumps(base))
        no_network['applied_permissions']['nested_headless_network'] = False
        no_network['applied_permissions']['execution_access']['network'] = 'not-requested'
        with self.assertRaises(D.DispatchContractError) as widened:
            R.route_authority.require_recovery_work(base, no_network)
        self.assertIn('axis=network', widened.exception.detail)
        self.assertIn("predecessor='not-requested'", widened.exception.detail)
        self.assertIn("candidate='enforced'", widened.exception.detail)
        self.assertIn('child_spawned=0', widened.exception.detail)

    def test_a_release_added_policy_record_follows_the_release_and_grants_stay_strict(self):
        sealed = {'attempt_id': 'att-release-added', 'jobs': str(self.jobs.resolve()),
                  'worktree': str(self.root / 'wt'), 'launch_home': '/release/v1', 'resolved': {},
                  'applied_permissions': {'runtime_sandbox': 'workspace-write'}}
        newer = {**sealed, 'launch_home': '/release/v2', 'applied_permissions': {
            **sealed['applied_permissions'], 'commit_policy': {'may_commit': True}}}
        R.route_authority.require_recovery_work(newer, sealed)
        with self.assertRaises(D.DispatchContractError):
            R.route_authority.require_recovery_work({**newer, 'launch_home': '/release/v1'}, sealed)
        with self.assertRaises(D.DispatchContractError) as refused:
            R.route_authority.require_recovery_work({**newer, 'applied_permissions': {
                **newer['applied_permissions'], 'nested_headless_network': True}}, sealed)
        self.assertIn('axis=network', refused.exception.detail)

    def test_a_release_root_spelled_through_its_pointer_is_the_same_permission(self):
        # TF rt-34ca7756: the owner's rules named releases/v3.13.0, the correcting session's
        # replacement named the `current` pointer to it, and the same work was refused.
        share=self.root/'share'
        for tree in (share/'releases'/'v1',share/'releases'/'v2',self.root/'dev'):
            (tree/'core').mkdir(parents=True)
            (tree/'core'/'CORE.md').write_text('core')
        (share/'current').symlink_to(share/'releases'/'v1')
        def launch(root,home,*extra):
            rules=[f'Bash(python3 {root}/utilities/capability-route.py *)',f'Edit(//{self.root}/wt/**)',*extra]
            return {'harness':'claude','jobs':str(self.jobs),'worktree':str(self.root/'wt'),'launch_home':str(home),
                    'resolved':{'model':'m1'},'applied_permissions':{'launch_lifecycle':'detached',
                    'claude':{'mode':'bypass','allowed_tools':rules}}}
        v1,v2=share/'releases'/'v1',share/'releases'/'v2'
        sealed=launch(v1,v1)
        import route_authority
        self.assertTrue(route_authority.same_sealed_work(sealed,launch(share/'current',v1)))
        R.route_authority.require_recovery_work(launch(share/'current',v1),sealed)
        # BC r2: sealed through the pointer at v1; the pointer and the replacement are at v2 now.
        (share/'current').unlink();(share/'current').symlink_to(v2)
        R.route_authority.require_recovery_work(launch(v2,v2),launch(share/'current',v1))
        R.route_authority.require_recovery_work(launch(share/'current',v2),launch(share/'current',v1))
        # Another harness tree, such as a development checkout, is not the same release root.
        for changed in (launch(self.root/'dev',v1),launch(share/'current',v1,'Bash(git push *)'),
                        {**launch(share/'current',v1),'applied_permissions':{'claude':{'mode':'bypass',
                         'allowed_tools':[f'Bash(python3 {v1}/utilities/capability-route.py *)',
                                          f'Edit(//{self.root}/other/**)']}}}):
            with self.assertRaises(D.DispatchContractError) as caught:
                R.route_authority.require_recovery_work(changed,sealed)
            self.assertEqual(caught.exception.reason, 'replacement-input-tuple-mismatch')
            self.assertIn('axis=adapter-permission', caught.exception.detail)
            self.assertIn('predecessor=', caught.exception.detail)
            self.assertIn('candidate=', caught.exception.detail)
            self.assertIn('child_spawned=0', caught.exception.detail)

    def test_carried_allowed_tools_follow_the_sealed_lineage_across_a_release_move(self):
        # #1510: a Claude owner sealed on an older release is replaced on a newer one. The
        # launcher would compute its allow list again, with rules the newer release adds, so
        # the unchanged strict comparison refuses it. The replacement keeps the sealed list.
        import route_authority
        share=self.root/'share'
        va,vb=share/'releases'/'vA',share/'releases'/'vB'
        for tree in (va,vb,self.root/'dev'):(tree/'core').mkdir(parents=True)
        (share/'current').symlink_to(vb)
        public=['Bash(git push -u origin HEAD:refs/heads/task)','Bash(gh pr view)']
        def rules(home,*extra):
            return [f'Bash(python3 {home}/utilities/peer-steward.py *)',f'Bash({home}/utilities/peer-steward.py)',
                    'Bash(git status *)',f'Bash(python3 {self.root}/dev/utilities/tool.py *)',
                    f'Edit(//{self.root}/**)',*extra]
        def seal(attempt,home,tools,*,harness='claude',worker_type='owner',retry=None,digest=None):
            args=SimpleNamespace(attempt_id=attempt,jobs_path=self.jobs,worktree=str(self.root),route_id='rt-test',
                route_node='frame',launch_lifecycle='detached',
                replacement_input_argv=['--start','--attempt-id',attempt,'--prompt-text','the raw task'],
                resolved_permission_posture={'mode':'bypass','mode_flag':'bypassPermissions',
                    'allowed_tools':tools,'inherited_default_mode':'default'})
            with mock.patch.object(R,'ROOT',Path(home)):
                fragment=R.seal_launch_input(args,harness,'the raw task')
            meta={**self.meta,'attempt_id':attempt,'worker_type':worker_type,'harness':harness,
                  **D.parse_registry_metadata(fragment)}
            if retry:meta['automatic_retry_of']=retry
            if digest:meta['replacement_input_digest']=digest
            self.write(meta,append=True)
        work={'worktree':self.root,'route':{'route_id':'rt-test','route_hash':'sha256:test'}}
        def carried(attempt,*,home=vb,agent_home=None,**options):
            return R.carried_allowed_tools(self.jobs,attempt,**{**work,'harness':'claude','worker_type':'owner',
                'agent_home':agent_home or home,'current_home':home,**options})
        sealed=rules(va)
        seal('att-p',va,sealed)
        # (a) The release moved: the sealed list comes back with only its release root moved.
        moved=carried('att-p')
        self.assertEqual(moved,rules(vb))
        self.assertEqual(len(moved),len(sealed))
        # (g) Another harness tree (a development checkout) and the Edit rule keep their place.
        self.assertIn(f'Bash(python3 {self.root}/dev/utilities/tool.py *)',moved)
        self.assertIn(f'Edit(//{self.root}/**)',moved)
        # (h) The moved list is the same permission as the sealed one for the strict comparison.
        sealed_input=R.launch_input(self.jobs,'att-p',R._rows(self.jobs.read_text().splitlines())['att-p'][1])
        candidate=json.loads(json.dumps(sealed_input))
        candidate['launch_home']=str(vb);candidate['applied_permissions']['claude']['allowed_tools']=moved
        self.assertEqual(route_authority.granted_permissions(sealed_input['applied_permissions'],va)['claude'],
                         route_authority.granted_permissions(candidate['applied_permissions'],vb)['claude'])
        # The pointer spelling is kept when the launch was started through it.
        self.assertEqual(carried('att-p',agent_home=share/'current'),rules(share/'current'))
        # Without a rule or a predecessor to carry, and on the other axes, nothing is carried.
        for name,value in (('retry_of',None),('harness','codex'),('worker_type','stage')):
            with self.subTest(refused=name):
                options={name:value} if name!='retry_of' else {}
                self.assertIsNone(R.carried_allowed_tools(self.jobs,value if name=='retry_of' else 'att-p',
                    **{**work,'harness':'claude','worker_type':'owner','agent_home':vb,'current_home':vb,**options}))
        self.assertIsNone(carried('att-unknown'))
        # The launch names its predecessor itself: an owner of other work hands it no list.
        for other in ({'worktree':share},{'route':{'route_id':'rt-other','route_hash':'sha256:other'}},
                      {'route':{'route_id':None,'route_hash':None}}):
            with self.subTest(other=other):
                self.assertIsNone(carried('att-p',**other))
        # (b) A lineage that stayed on one release keeps computing afresh, so a change there is
        # still refused by the comparator.
        seal('att-same',vb,rules(vb))
        self.assertIsNone(carried('att-same'))
        # (c) A replacement already carried to vB, replaced again on vB: the move is still in
        # its lineage, so the predecessor's carried list is used rather than a fresh one.
        seal('att-r1',vb,moved,retry='att-p')
        self.assertEqual(carried('att-r1'),rules(vb))
        seal('att-r2',vb,moved,retry='att-r1')
        self.assertEqual(carried('att-r2'),rules(vb))
        # Once the install moves again, the chain's own sealed list is re-addressed again.
        vc=share/'releases'/'vC';(vc/'core').mkdir(parents=True)
        self.assertEqual(carried('att-r2',home=vc),rules(vc))
        # An unrelated chain on the release does not borrow another chain's move.
        seal('att-r1-other',vb,rules(vb),retry='att-same')
        self.assertIsNone(carried('att-r1-other'))
        # (d) A predecessor of another harness, (e) a predecessor stage, (f) an input that does
        # not prove itself: the ordinary computation stays.
        seal('att-codex',va,sealed,harness='codex')
        self.assertIsNone(carried('att-codex'))
        seal('att-stage',va,sealed,worker_type='stage')
        self.assertIsNone(carried('att-stage'))
        seal('att-digest',va,sealed,digest='0'*64)
        self.assertIsNone(carried('att-digest'))
        # A lineage whose earlier link was sealed by another harness does not count that link.
        seal('att-x1',va,sealed,harness='codex')
        seal('att-x2',vb,rules(vb),retry='att-x1')
        self.assertIsNone(carried('att-x2'))
        # (i) A list sealed while a Git operation was in progress names no release path: there
        # is nothing to move, so the ordinary computation stays as it is today.
        observation=['Bash(git status *)','Bash(git diff *)',f'Edit(//{self.root}/**)']
        seal('att-observation',va,observation)
        self.assertIsNone(carried('att-observation'))
        # (j) A carried list never gains a rule: rules the newer release would add stay out.
        grown=rules(va,*public)
        seal('att-grown',va,grown)
        self.assertEqual(carried('att-grown'),rules(vb,*public))
        self.assertNotIn('Bash(git push -u origin HEAD:refs/heads/other)',carried('att-p'))
        # The default current home is read when called, so a patched ROOT is honoured.
        with mock.patch.object(R,'ROOT',vb):
            self.assertEqual(R.carried_allowed_tools(self.jobs,'att-p',harness='claude',worker_type='owner',
                                                     agent_home=vb,**work),rules(vb))
        with mock.patch.object(R,'ROOT',va):
            self.assertIsNone(R.carried_allowed_tools(self.jobs,'att-p',harness='claude',worker_type='owner',
                                                      agent_home=va,**work))

    def test_the_sealed_publish_branch_is_read_only_from_an_owner_seal_that_names_one(self):
        import opencode_runtime
        push='git push origin HEAD:refs/heads/route-branch'
        def claude(*rules):
            return {'resolved_permission_posture':{'mode':'allowlist','mode_flag':'acceptEdits',
                    'allowed_tools':['Read',*rules],'inherited_default_mode':'default'}}
        def opencode(**bash):
            return {'agent':None,'opencode_config_content':json.dumps({'permission':{'bash':{'*':'ask',**bash}}})}
        def sealed(attempt,harness,fields,*,worker_type='owner',may_commit=True,digest=None):
            args=SimpleNamespace(**{'attempt_id':attempt,'jobs_path':self.jobs,'worktree':str(self.root),
                'route_id':'rt-test','route_node':'frame','launch_lifecycle':'detached',
                '_launch_permission_projection':{'may_commit':may_commit},
                'replacement_input_argv':['--start','--attempt-id',attempt,'--prompt-text','the raw task'],**fields})
            fragment=R.seal_launch_input(args,harness,'the raw task')
            meta={**self.meta,'attempt_id':attempt,'worker_type':worker_type,'harness':harness,
                  **D.parse_registry_metadata(fragment)}
            if digest:meta['replacement_input_digest']=digest
            self.write(meta,append=True)
            return read(attempt)
        here={'route_id':'rt-test','route_hash':'sha256:test','route_file':str(self.path)}
        def read(attempt,worktree=self.root,**route):
            return R.sealed_publish_branch(self.jobs,attempt,worktree=worktree,route={**here,**route})
        with mock.patch.object(opencode_runtime,'is_v2',return_value=False):
            self.assertEqual(sealed('att-pb-claude','claude',claude(f'Bash({push})')),'route-branch')
            self.assertEqual(sealed('att-pb-open','opencode',opencode(**{push:'allow'})),'route-branch')
            # The seal is read, and it publishes nothing.
            self.assertEqual(sealed('att-pb-claude-none','claude',claude('Bash(git status *)')),'')
            self.assertEqual(sealed('att-pb-open-none','opencode',opencode(**{push:'deny'})),'')
            # No seal answers: the ordinary computation stays.
            self.assertIsNone(sealed('att-pb-codex','codex',{'approval':'never'}))
            self.assertIsNone(sealed('att-pb-merge','claude',claude(),may_commit=False))
            self.assertIsNone(sealed('att-pb-stage','claude',claude(f'Bash({push})'),worker_type='stage'))
            self.assertIsNone(sealed('att-pb-digest','claude',claude(f'Bash({push})'),digest='0'*64))
            self.assertIsNone(read('att-pb-unknown'))
            # A seal of other work gives nothing: another worktree, another route, a launch
            # that names no route, or a seal that names none.
            other=self.root/'other';other.mkdir()
            for attempt in ('att-pb-claude','att-pb-open'):
                self.assertIsNone(read(attempt,worktree=other))
                self.assertIsNone(read(attempt,route_id='rt-other',route_hash='sha256:other'))
                self.assertIsNone(read(attempt,route_id=None))
            self.assertIsNone(sealed('att-pb-routeless','claude',{**claude(f'Bash({push})'),'route_id':''}))
            self.assertIsNone(read('att-pb-routeless',route_id=None,route_hash=None,route_file=None))
            # The route an owner moved to keeps the branch, by the record of its move. A route file
            # that names the owner's route as its source proves no move.
            import route_identity
            folder=self.root/'.runtime'/'routes';folder.mkdir(parents=True,exist_ok=True)
            def route(**fields):
                value={'artifact_root':str(self.root),'cwd':str(self.root),'capability':'autopilot-code','nodes':[],**fields}
                value['route_hash']=route_identity.route_hash(value)
                value['route_id']=route_identity.route_id_from_hash(value['route_hash'])
                path=folder/(value['route_id']+'.json');path.write_text(json.dumps(value))
                return {'route_id':value['route_id'],'route_hash':value['route_hash'],'route_file':str(path)}
            first=route()
            moved=route(continuation_contract_version=1,source_route_id=first['route_id'],
                        source_route_hash=first['route_hash'])
            unrelated=route(slug='unrelated')
            with mock.patch.dict(self.meta,{'owner_route_hash':first['route_hash']}):
                self.assertIsNone(sealed('att-pb-moved','claude',{**claude(f'Bash({push})'),'route_id':'',
                    'route_node':'','owner_route_binding':SimpleNamespace(**first)}))
            self.assertEqual(read('att-pb-moved',**first),'route-branch')
            self.assertIsNone(read('att-pb-moved',**moved))
            with mock.patch('owner_route_binding.current_owner_route',
                            return_value=(SimpleNamespace(**moved),'owner-route-advance-current')) as current:
                self.assertEqual(read('att-pb-moved',**moved),'route-branch')
                self.assertEqual(current.call_args.kwargs,{'owner_attempt_id':'att-pb-moved'})
                self.assertIsNone(read('att-pb-moved',**unrelated))
                self.assertIsNone(read('att-pb-moved',**{**moved,'route_hash':'sha256:forged'}))
                self.assertIsNone(read('att-pb-moved',worktree=other,**moved))
                current.side_effect=ValueError('unreadable')
                self.assertIsNone(read('att-pb-moved',**moved))
                self.assertEqual(read('att-pb-moved',**first),'route-branch')

    def test_historical_read_axis_mismatch_is_detailed_on_normal_and_never_started_reentry(self):
        import route_authority

        jobs = self.root / 'history.jobs.log'
        jobs.write_text('', encoding='utf-8')
        attempt = 'att-history'
        old = {
            'attempt_id': attempt, 'jobs': str(jobs.resolve()), 'worktree': str(self.root / 'wt'),
            'launch_home': '/release/v1', 'resolved': {}, 'route_id': 'rt-history',
            'applied_permissions': {'execution_access': {
                'writable_roots': [], 'read_roots': ['/data/records'],
                'file_enforcement': 'none', 'read_enforcement': 'none',
                'network': 'not-requested', 'network_enforcement': 'none',
            }},
        }
        new = json.loads(json.dumps(old))
        new['applied_permissions']['execution_access']['read_enforcement'] = 'os-sandbox'
        sealed = R._directory(jobs) / 'inputs' / f'{attempt}.json'
        sealed.parent.mkdir(parents=True, exist_ok=True)
        sealed.write_bytes(R._bytes(old))
        effective = jobs.parent / 'execution-access' / 'attempts' / attempt / 'effective.json'
        effective.parent.mkdir(parents=True)
        effective.write_text(json.dumps({
            'attempt_id': attempt, 'route_id': 'rt-history', 'route_hash': 'sha256:' + '1' * 64,
            'runtime': 'codex-exec', 'sandbox': 'workspace-write',
            'writable_roots': [], 'read_roots': ['/data/records'], 'network_allowed': False,
        }, sort_keys=True, separators=(',', ':')), encoding='utf-8')
        before_bytes = sealed.read_bytes()

        detail = route_authority.permission_mismatch_detail(old, new)
        self.assertIn('axis=read', detail)
        self.assertIn("predecessor='none'", detail)
        self.assertIn("candidate='os-sandbox'", detail)
        self.assertIn(f'effective={effective}#sha256:', detail)
        self.assertIn(f'sealed_input={sealed}#sha256:', detail)
        with self.assertRaises(D.DispatchContractError) as refused:
            R.route_authority.require_recovery_work(new, old)
        self.assertIn('axis=read', refused.exception.detail)
        with self.assertRaises(D.DispatchContractError) as reentry:
            R._reseal_allowed(jobs, attempt, sealed, new, lines=[])
        self.assertEqual(reentry.exception.reason, 'replacement-input-tuple-mismatch')
        self.assertIn("compared with this attempt's earlier preparation: axis=read", reentry.exception.detail)
        self.assertIn('child_spawned=0', reentry.exception.detail)
        self.assertEqual(sealed.read_bytes(), before_bytes)


class RowsTest(unittest.TestCase):
    """``_rows`` answers like a fresh parse of the lines it was given, borrows the rows the
    shared index already parsed, and hands out copies a caller cannot use to change them."""

    LINES = ("t\tdone\t/r\t/w\tslug-a\tattempt_id=att-a,harness=codex",
             "malformed row",
             "t\topen\t/r\t/w\tslug-b\tattempt_id=att-b,parent_attempt_id=att-a",
             "t\tdone\t/r\t/w\tslug-c\tnote=no-attempt")

    def _indexed(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        jobs = Path(tmp.name)/'jobs.log'
        jobs.write_text('\n'.join(self.LINES) + '\n')
        return R.registry_rows(jobs)

    def test_rows_match_a_fresh_parse_and_callers_get_copies(self):
        expected = copy.deepcopy(R._parse_rows(self.LINES))
        shared = self._indexed()
        first = R._rows(list(self.LINES))
        self.assertEqual(first, expected)
        first["att-a"][0][1] = "changed"
        first["att-a"][1]["harness"] = "changed"
        self.assertEqual(R._rows(self.LINES), expected)
        self.assertEqual(shared, expected)

    def test_a_row_the_shared_index_parsed_is_not_parsed_again(self):
        # The lock-held readers ask from their own lines: only a row whose text the index
        # has not parsed is parsed, and the answer is the one those lines give.
        self._indexed()
        changed = self.LINES + ("t\tdone\t/r\t/w\tslug-d\tattempt_id=att-d",)
        moved = (self.LINES[0].replace("\tdone\t", "\tkilled\t"),) + self.LINES[1:]
        for lines, parsed in ((self.LINES, 1), (changed, 2), (moved, 1)):   # 1: the row without an attempt id
            with mock.patch.object(R.DC, "parse_registry_metadata", wraps=R.DC.parse_registry_metadata) as parse:
                rows = R._rows(lines)
            self.assertEqual(parse.call_count, parsed)
            self.assertEqual(rows, R._parse_rows(lines))
        self.assertEqual(rows["att-a"][0][1], "killed")

    def test_a_changed_registry_is_parsed_again_and_duplicates_stay_ambiguous(self):
        R._rows(self.LINES)
        changed = self.LINES[:2] + ("t\tdone\t/r\t/w\tslug-b\tattempt_id=att-b",)
        self.assertEqual(R._rows(changed)["att-b"][0][1], "done")
        with self.assertRaises(D.DispatchContractError) as raised:
            R._rows(changed + (self.LINES[0],))
        self.assertEqual(raised.exception.reason, "replacement-attempt-ambiguous")


class ReplacementLaunchSafetyTest(unittest.TestCase):
    """Real claim/reuse/input and fenced child at the two launch commits.

    Reuse currency, cycle admission and route/process selection are the existing
    ReplacementTest fixture boundaries. These are not native namespace or CI
    proofs; registry, claim/input digests, gate pipe and child are real.
    """
    def setUp(self):
        self.fixture = ReplacementTest()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.children = []
        self.addCleanup(self.finish_children)

    def finish_children(self):
        for child in self.children:
            if child.poll() is None:
                child.terminate()
            child.wait(timeout=5)
        self.assertTrue(all(p.poll() is not None for p in self.children))

    def spawn(self, payload):
        def start(fd):
            child = subprocess.Popen([sys.executable, str(Path(__file__).with_name('launch-fence.py')),
                '--parent-pid', str(os.getpid()), '--gate-fd', str(fd), '--', sys.executable,
                '-c', 'from pathlib import Path; Path(' + repr(str(payload)) + ').write_text("released")'],
                pass_fds=(fd,), start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.children.append(child)
            return child
        return start

    def launch(self, meta, payload, *, post_claim=None):
        return D.spawn_claimed_attempt(self.fixture.jobs, meta['attempt_id'], parent_binding=None,
                                       spawn=self.spawn(payload), post_claim=post_claim)

    def test_handover_parent_is_current_at_admission_and_owned_spawn_for_every_harness(self):
        import dispatch_seat_handover as H
        import session_tidy as S
        self.fixture.doCleanups()
        for harness in ('claude', 'codex', 'opencode'):
            for change in ('none', 'stale', 'foreign', 'unreadable', 'after-registration', 'after-claim'):
                with self.subTest(harness=harness, change=change), contextlib.ExitStack() as stack:
                    t = ReplacementTest(); t.setUp(); stack.callback(t.doCleanups)
                    stack.callback(self.finish_children)
                    old_fixture, self.fixture = self.fixture, t
                    stack.callback(setattr, self, 'fixture', old_fixture)
                    t.bind_source_parent(carrier=True)
                    t.handover(harness=harness)
                    record = t.claim()
                    candidate = t.replacement_candidate(record,
                        parent='parent' if change == 'stale' else 'successor',
                        harness='codex' if change == 'stale' else harness)
                    stack.enter_context(mock.patch.dict(os.environ, t.parent_env('successor', harness), clear=True))
                    if change != 'stale':
                        self.assertEqual(R.admission(t.jobs, t.jobs.read_text().splitlines(), candidate), record)
                    if change in {'stale', 'foreign', 'unreadable'}:
                        if change == 'foreign':
                            t.handover(successor='foreign', harness=harness)
                        elif change == 'unreadable':
                            stack.enter_context(mock.patch.object(H, '_unread_snapshots', side_effect=OSError('lineage unavailable')))
                        with self.assertRaises(D.DispatchContractError):
                            R.admission(t.jobs, t.jobs.read_text().splitlines(), candidate)
                        # The same shared validator also refuses the exact owned row.
                        owned = dict(candidate, launch_claimed='1', **D.process_launch_identity(os.getpid()))
                        t.write(owned, status='open', append=True)
                        with self.assertRaises(D.DispatchContractError):
                            R.validate_owned_launch(t.jobs, t.jobs.read_text().splitlines(), owned)
                        continue
                    row = 'now\topen\t' + str(t.root) + '\t' + str(t.root) + '\treplacement\t' + \
                        ','.join(k + '=' + v for k, v in candidate.items())
                    self.assertTrue(D.claim_attempt_row(t.jobs, candidate['attempt_id'], row, launch=False))
                    meta = R._rows(t.jobs.read_text().splitlines())[candidate['attempt_id']][1]

                    def advance(_identity=None):
                        path = S._ledger_path(S.Seat('pane', 'replacement-test-seat', 'wY:p5'))
                        with path.open('a') as handle:
                            handle.write(json.dumps({'event': 'handover', 'from': 'successor',
                                'sid': 'next-successor', 'harness': harness, 'ts': 2,
                                'bindings': [H.binding_of(t.jobs, t.meta), H.binding_of(t.jobs, meta)]}) + '\n')

                    if change == 'after-registration':
                        advance()
                    payload = t.root / 'payload'
                    if change == 'none':
                        proc, _ = self.launch(meta, payload)
                        proc.wait(timeout=5)
                        self.assertTrue(payload.exists())
                    else:
                        with self.assertRaises(D.DispatchContractError):
                            self.launch(meta, payload, post_claim=advance if change == 'after-claim' else None)
                        self.assertFalse(payload.exists())
                    self.finish_children()

    def retained_peer(self, stack):
        import artifact_producer as P
        t = self.fixture
        t.reuse.stop()
        t.route['nodes'] = [{'id': 'retained-peer', 'depends_on': []}]
        completion = t.root / 'completion' / t.route['route_id']
        completion.mkdir(parents=True)
        (completion / 'retained-peer.json').write_text(json.dumps({
            'attempt_id': 'att-retained-peer', 'node_id': 'retained-peer'}))
        peer = {**t.meta, 'attempt_id': 'att-retained-peer', 'dispatch_depth': '2',
                'worker_type': 'stage', 'route_node': 'retained-peer', 'note': 'completed-marker',
                'failure_class': '', 'launch_outcome': 'reaped-before-publish'}
        t.write(peer, append=True)
        stack.enter_context(patch_split(D._route_module(), 'completion_dir', return_value=completion))
        stack.enter_context(patch_split(D, 'gate_currency', return_value=D.GateCurrency('current', 'fixture-current')))
        stack.enter_context(patch_split(D, 'note_evidence_change'))
        stack.enter_context(mock.patch.object(R, '_gate_snapshot', return_value=[]))
        stack.enter_context(patch_split(P, 'route_cycle_for', return_value={'cycle_id': 'cyc-test', 'producer_id': 'prod-test'}))
        stack.enter_context(patch_split(P, 'cycle_route_admission', return_value=SimpleNamespace(allow=True)))
        return peer

    def test_retained_non_direct_peer_is_pinned_at_both_commits_and_registration(self):
        # Each case gets its own claim, files, real child and registry.
        self.fixture.doCleanups()
        for phase in ('registration', 1, 2):
            for change in ('conflict', 'competitor', 'descendant', 'annotation', 'independent'):
                with self.subTest(phase=phase, change=change), contextlib.ExitStack() as stack:
                    t = ReplacementTest(); t.setUp(); stack.callback(t.doCleanups)
                    stack.callback(self.finish_children)
                    old_fixture, self.fixture = self.fixture, t
                    stack.callback(setattr, self, 'fixture', old_fixture)
                    self.retained_peer(stack)
                    record = t.claim()
                    self.assertEqual([n['node'] for n in record['reuse']['completed']], ['retained-peer'])
                    meta = t._successor(record, t.meta, status='open', launch_claimed='0')
                    payload = t.root / 'payload'
                    def change_lines(lines):
                        index, fields, _ = D._launch_row(lines, 'att-retained-peer')
                        if change in {'conflict', 'annotation'}:
                            fields[5] += ',terminal_conflict=1' if change == 'conflict' else ',summary_sid=fresh'
                            lines[index] = '\t'.join(fields)
                        else:
                            extra = D.parse_registry_metadata(fields[5])
                            extra.update(attempt_id='att-late-peer', note='', launch_outcome='')
                            if change != 'competitor':
                                extra['route_node'] = 'independent'
                            if change == 'descendant':
                                extra['parent_attempt_id'] = 'att-retained-peer'
                            lines.append('now\topen\t' + str(t.root) + '\t' + str(t.root)
                                         + '\tpeer\t' + ','.join(k+'='+v for k,v in extra.items()))
                        D._atomic_registry_replace(t.jobs, lines)
                    original = D._launch_registry_transaction
                    commits = []
                    @contextlib.contextmanager
                    def mutate(jobs):
                        with original(jobs) as lines:
                            commits.append(True)
                            if len(commits) == phase:
                                change_lines(lines)
                            yield lines
                    if phase == 'registration':
                        lines = t.jobs.read_text().splitlines()
                        index, fields, _ = D._launch_row(lines, meta['attempt_id'])
                        del lines[index]
                        D._atomic_registry_replace(t.jobs, lines)
                        commit = D._commit_attempt_row
                        def register(*args, **kwargs):
                            change_lines(t.jobs.read_text().splitlines())
                            return commit(*args, **kwargs)
                        stack.enter_context(mock.patch.object(D, '_commit_attempt_row', side_effect=register))
                        action = lambda: D.claim_attempt_row(t.jobs, meta['attempt_id'], '\t'.join(fields))
                    else:
                        stack.enter_context(mock.patch.object(D, '_launch_registry_transaction', side_effect=mutate))
                        action = lambda: self.launch(meta, payload)
                    if change in {'annotation', 'independent'}:
                        result = action()
                        if phase != 'registration':
                            result[0].wait(timeout=5)
                            self.assertTrue(payload.exists())
                        self.assertIn('summary_sid=fresh' if change == 'annotation' else 'att-late-peer', t.jobs.read_text())
                    else:
                        with self.assertRaises(D.DispatchContractError) as refused:
                            action()
                        expected = ('attempt-registration-dependency-changed' if phase == 'registration'
                                    else 'attempt-' + ('pre-release' if phase == 1 else 'post-claim') + '-identity-changed')
                        self.assertEqual(refused.exception.reason, expected)
                        self.assertFalse(payload.exists())
                        if phase != 'registration':
                            self.assertIsNotNone(self.children[-1].poll())
                    self.finish_children()  # settle before this case's scratch retires

    def test_owned_launch_revalidates_original_and_candidate_inputs_after_publication(self):
        self.fixture.doCleanups()
        for which in ('original', 'candidate'):
            for change in ('mutate', 'missing'):
                with self.subTest(which=which, change=change), contextlib.ExitStack() as stack:
                    t = ReplacementTest(); t.setUp(); stack.callback(t.doCleanups)
                    stack.callback(self.finish_children)
                    old_fixture, self.fixture = self.fixture, t
                    stack.callback(setattr, self, 'fixture', old_fixture)
                    record = t.claim()
                    meta = t._successor(record, t.meta, status='open', launch_claimed='0')
                    aid = 'att-source' if which == 'original' else meta['attempt_id']
                    path = R._directory(t.jobs) / 'inputs' / (aid + '.json')
                    def drift(_identity):
                        if change == 'missing':
                            path.unlink()
                        else:
                            value = json.loads(path.read_text()); value['task'] = 'changed after publication'
                            path.write_text(json.dumps(value))
                    payload = t.root / 'payload'
                    with self.assertRaises(D.DispatchContractError) as refused:
                        self.launch(meta, payload, post_claim=drift)
                    self.assertEqual(refused.exception.reason, 'replacement-input-unproven')
                    self.assertFalse(payload.exists())
                    self.assertIsNotNone(self.children[-1].poll())

    def test_owned_launch_revalidates_claim_reservation_route_and_current_pin(self):
        self.fixture.doCleanups()
        for change in ('claim', 'missing-claim', 'reservation', 'route-outcome', 'route-hash', 'pin'):
            with self.subTest(change=change), contextlib.ExitStack() as stack:
                t = ReplacementTest(); t.setUp(); stack.callback(t.doCleanups)
                stack.callback(self.finish_children)
                old_fixture, self.fixture = self.fixture, t
                stack.callback(setattr, self, 'fixture', old_fixture)
                record = t.claim(); meta = t._successor(record, t.meta, status='open', launch_claimed='0')
                def drift(_identity):
                    if change in {'claim', 'missing-claim'}:
                        path = R._record_path(t.jobs, record['family_id'])
                        if change == 'missing-claim':
                            path.unlink()
                        else:
                            value = json.loads(path.read_text()); value['input_digest'] = '0'*64
                            path.write_text(json.dumps(value))
                    elif change == 'reservation':
                        path = R._directory(t.jobs) / 'by-source/att-source.json'
                        value = json.loads(path.read_text()); value['family_id'] = '0'*64
                        path.write_text(json.dumps(value))
                    elif change == 'route-outcome':
                        t.path.with_suffix('.outcome.json').write_text('{}')
                    elif change == 'route-hash':
                        value = json.loads(t.path.read_text()); value['route_hash'] = 'sha256:changed'
                        t.path.write_text(json.dumps(value))
                    else:
                        t.route['selection_pins'] = {'frame': {'harness': 'claude'}}
                payload = t.root / 'payload'
                with self.assertRaises(D.DispatchContractError):
                    self.launch(meta, payload, post_claim=drift)
                self.assertFalse(payload.exists())
                self.assertIsNotNone(self.children[-1].poll())

    def test_owned_launch_keeps_initial_eligibility_duplicate_and_terminal_refusals(self):
        t = self.fixture
        record = t.claim(); meta = t._successor(record, t.meta, status='open', launch_claimed='0')
        payload = t.root / 'payload'
        proc, _ = self.launch(meta, payload)
        proc.wait(timeout=5)
        self.assertTrue(payload.exists())
        with self.assertRaises(D.DispatchContractError) as duplicate:
            self.launch(meta, t.root / 'duplicate')
        self.assertEqual(duplicate.exception.reason, 'attempt-launch-already-claimed')
        lines = t.jobs.read_text().splitlines(); index, fields, _ = D._launch_row(lines, meta['attempt_id'])
        fields[1] = 'done'; lines[index] = '\t'.join(fields); D._atomic_registry_replace(t.jobs, lines)
        with self.assertRaises(D.DispatchContractError) as terminal:
            self.launch(meta, t.root / 'terminal')
        self.assertEqual(terminal.exception.reason, 'attempt-not-open')
        self.assertEqual(len(self.children), 1)


class CompletedStageReplacementTest(unittest.TestCase):
    """84b68e (2): the owner completed execute inline after its worker timed out, and the
    replacement of that dead worker still launched and published a second execute result."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.jobs = self.root / 'jobs.log'
        self.meta = {'attempt_schema_version': '2', 'dispatch_depth': '2', 'transport': 'headless',
                     'execution_surface': 'registered-headless', 'registered_worker': '1',
                     'fallback_hop': 'same-harness-headless', 'attempt_id': 'att-dead-execute',
                     'parent_attempt_id': 'att-owner', 'worker_type': 'stage', 'route_node': 'execute',
                     'route_id': 'rt-test', 'route_hash': 'sha256:test', 'harness': 'claude',
                     'parent_sid': 'parent', 'note': 'dead-timeout', 'failure_class': 'runtime',
                     'launch_claimed': '1', 'launch_started': '1'}
        self.jobs.write_text('2026-10-21T18:51:30.574067Z\tdone\t' + str(self.root) + '\t' + str(self.root)
                             + '\texecute\t' + ','.join(k + '=' + v for k, v in self.meta.items()) + '\n')
        self.fields = self.jobs.read_text().rstrip('\n').split('\t')

    def marker(self, attempt, completed_at, route_hash='sha256:test'):
        path = self.root / 'completion' / 'rt-test' / 'execute.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({'route_id': 'rt-test', 'route_hash': route_hash, 'node_id': 'execute',
                                    'attempt_id': attempt, 'completed_at': completed_at}))

    def progress(self):
        return R.route_authority.decide_continuation(
            action='replacement-progress', jobs=self.jobs, status='done', metadata=self.meta,
            facts={'kind': 'silent', 'resume_capacity': False, 'bound_carrier': False,
                   'registry_rows': R.registry_rows(self.jobs),
                   'completed_since': R.stage_completed_since(self.jobs, self.fields, self.meta)})

    def test_a_stage_another_attempt_finished_after_it_began_is_not_replaced(self):
        self.assertEqual(self.progress().state, 'launch')
        self.marker('att-owner-execute-inline', '2026-10-21T23:30:33.055743Z')
        self.assertTrue(R.stage_completed_since(self.jobs, self.fields, self.meta))
        self.assertEqual((self.progress().state, self.progress().allowed), ('not-applicable', False))
        with mock.patch.object(R, 'claim', side_effect=AssertionError('a finished stage was claimed')):
            self.assertEqual(R._advance(self.jobs, 'att-dead-execute')['state'], 'not-applicable')

    def test_a_replacement_already_in_flight_keeps_its_decision_after_a_later_marker(self):
        # RV-BC-P1B: the in-flight guard is needed because the replacement's own marker
        # is also "another attempt's later marker"; removing it must fail here.
        self.marker('att-dead-execute-replacement', '2026-10-21T23:30:33.055743Z')
        self.assertTrue(R.stage_completed_since(self.jobs, self.fields, self.meta))
        self.assertEqual(self.progress().state, 'not-applicable')
        with mock.patch.object(R, '_replacement_in_flight', return_value=True):
            self.assertNotEqual(self.progress().state, 'not-applicable')

    def test_an_earlier_or_own_or_foreign_result_still_leaves_the_replacement(self):
        for attempt, completed_at, route_hash in (
                ('att-earlier-round', '2026-10-21T14:41:59.113038Z', 'sha256:test'),
                ('att-dead-execute', '2026-10-21T23:30:33.055743Z', 'sha256:test'),
                ('att-other-route', '2026-10-21T23:30:33.055743Z', 'sha256:other')):
            with self.subTest(attempt=attempt):
                self.marker(attempt, completed_at, route_hash)
                self.assertFalse(R.stage_completed_since(self.jobs, self.fields, self.meta))
                self.assertEqual(self.progress().state, 'launch')


class StageRecoveryProgressTest(unittest.TestCase):
    def test_timeout_and_no_progress_report_bounded_git_and_cycle_observations(self):
        import artifact_context
        from datetime import datetime, timedelta, timezone
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            repo = root / 'repo'; repo.mkdir()
            subprocess.run(['git', 'init', '-q', str(repo)], check=True)
            subprocess.run(['git', '-C', str(repo), 'config', 'user.email', 'fixture@example.com'], check=True)
            subprocess.run(['git', '-C', str(repo), 'config', 'user.name', 'Fixture'], check=True)
            (repo / 'base.py').write_text('base\n')
            subprocess.run(['git', '-C', str(repo), 'add', 'base.py'], check=True)
            subprocess.run(['git', '-C', str(repo), 'commit', '-qm', 'launch base'], check=True)
            launch_head = subprocess.check_output(['git', '-C', str(repo), 'rev-parse', 'HEAD'], text=True).strip()
            expected_commits = []
            for name in ('first', 'second'):
                (repo / f'{name}.py').write_text(name + '\n')
                subprocess.run(['git', '-C', str(repo), 'add', f'{name}.py'], check=True)
                subprocess.run(['git', '-C', str(repo), 'commit', '-qm', f'{name} commit'], check=True)
                commit = subprocess.check_output(
                    ['git', '-C', str(repo), 'rev-parse', 'HEAD'], text=True).strip()
                expected_commits.append((commit, f'{name} commit'))
            (repo / 'tests').mkdir()
            (repo / 'tests' / 'original file.py').write_text('rename me\n')
            subprocess.run(['git', '-C', str(repo), 'add', 'tests/original file.py'], check=True)
            subprocess.run(['git', '-C', str(repo), 'commit', '-qm', 'add scoped path'], check=True)
            commit = subprocess.check_output(
                ['git', '-C', str(repo), 'rev-parse', 'HEAD'], text=True).strip()
            expected_commits.append((commit, 'add scoped path'))
            (repo / 'tests' / 'original file.py').rename(repo / 'tests' / 'renamed\npath.py')
            subprocess.run(['git', '-C', str(repo), 'add', '-A'], check=True)
            (repo / 'tests' / 'left uncommitted.py').write_text('pending\n')
            (repo / '.agent_reports').mkdir()
            (repo / '.agent_reports' / 'foreign.md').write_text('artifact shadow\n')

            output = root / 'cycle' / 'artifacts'
            (output / 'dev_logs').mkdir(parents=True)
            (output / 'dev_logs' / 'changed.md').write_text('metadata only\n')
            (output / 'other').mkdir()
            (output / 'other' / 'unscoped.md').write_text('ignore\n')
            route = {
                'route_id': 'rt-progress-fixture', 'route_hash': 'fixture',
                'artifact_root': str(root), 'cwd': str(repo),
                'nodes': [{'id': 'execute', 'outputs': ['dev_logs/**'],
                           'write_scope': ['source/**', 'tests/**', 'dev_logs/**']}],
            }
            route_path = root / 'route.json'; route_path.write_text(json.dumps(route))
            fixed_now = datetime.now(timezone.utc)
            start = (fixed_now - timedelta(minutes=5)).isoformat()
            jobs = root / 'jobs.log'; jobs.write_text('')
            with patch_split(D._route_module(), 'verify_route'), \
                 mock.patch.object(artifact_context, 'resolve_context',
                                   return_value=SimpleNamespace(output_dir=output)):
                for note in ('dead-timeout', 'dead-no-progress'):
                    meta = {'worker_type': 'stage', 'route_node': 'execute',
                            'route_file': str(route_path), 'note': note,
                            'failure_class': 'runtime', 'launch_head': launch_head}
                    block = R._stage_progress_block(
                        jobs, 'att-stage-failed', [start, 'done', '', '', '', ''], meta, [])
                    self.assertIn('Observed prior-attempt progress', block)
                    self.assertIn('end unavailable; observed at', block)
                    self.assertIn('interval since recorded start', block)
                    self.assertIn('first commit', block)
                    self.assertIn('second commit', block)
                    for commit, subject in reversed(expected_commits):
                        self.assertIn(f'  - {commit} {subject}', block)
                    self.assertIn('tests/left uncommitted.py', block)
                    self.assertIn('tests/original file.py', block)
                    self.assertIn('tests/renamed\npath.py', block)
                    self.assertNotIn('.agent_reports/foreign.md', block)
                    self.assertIn('dev_logs/changed.md', block)
                    self.assertNotIn('other/unscoped.md', block)
                    self.assertIn('mtime is not authorship proof', block)
                    jobs.write_text(
                        f'{start}\tdone\t{repo}\t{repo}\tstage\t'
                        + ','.join(f'{key}={value}' for key, value in {
                            **meta, 'attempt_id': 'att-stage-failed',
                            'route_id': route['route_id'],
                        }.items()) + '\n')
                    prompt_context = R.recovery_instructions(SimpleNamespace(
                        automatic_retry_of='att-stage-failed', worker_type='stage',
                        jobs_path=jobs, attempt_id='att-next-stage'))
                    self.assertIn('Observed prior-attempt progress', prompt_context)
                    self.assertIn('second commit', prompt_context)
                self.assertEqual(R._stage_progress_block(
                    jobs, 'att-stage-failed', ['now', 'done', '', '', '', ''],
                    {'worker_type': 'stage', 'route_node': 'execute',
                     'route_file': str(route_path), 'note': 'context-limit'}, []), '')
                no_head = R._stage_progress_block(
                    jobs, 'att-stage-failed', [start, 'done', '', '', '', ''],
                    {'worker_type': 'stage', 'route_node': 'execute',
                     'route_file': str(route_path), 'note': 'dead-timeout'}, [])
                self.assertIn('launch_head unavailable; commit range not observed', no_head)
                with mock.patch.object(R, '_git_readonly', return_value=None):
                    unavailable = R._stage_progress_block(
                        jobs, 'att-stage-failed', [start, 'done', '', '', '', ''],
                        {'worker_type': 'stage', 'route_node': 'execute',
                         'route_file': str(route_path), 'note': 'dead-timeout',
                         'launch_head': launch_head}, [])
                self.assertIn('current worktree HEAD unavailable', unavailable)
                self.assertIn('scoped uncommitted paths unavailable', unavailable)


class NonGitStageProgressTest(unittest.TestCase):
    def test_unversioned_progress_skips_git_and_lists_cycle_outputs(self):
        import artifact_context
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cwd = root / "documents"
            cwd.mkdir()
            output = root / "cycle" / "artifacts"
            output.mkdir(parents=True)
            result = output / "research.md"
            result.write_text("observed output\n", encoding="utf-8")
            route = {"route_id": "rt-non-git-progress", "route_hash": "fixture",
                     "source_commit": "unversioned", "cwd": str(cwd),
                     "artifact_root": str(root), "nodes": [{"id": "execute",
                     "outputs": ["research.md"], "write_scope": ["artifacts/**"]}]}
            route_path = root / "route.json"
            route_path.write_text(json.dumps(route), encoding="utf-8")
            meta = {"worker_type": "stage", "route_node": "execute",
                    "route_file": str(route_path), "note": "dead-timeout"}
            with patch_split(D._route_module(), "verify_route"), \
                 mock.patch.object(artifact_context, "resolve_context",
                                   return_value=SimpleNamespace(output_dir=output)), \
                 mock.patch.object(R, "_git_readonly", side_effect=AssertionError("Git must not be probed")):
                block = R._stage_progress_block(
                    root / "jobs.log", "att-stage", ["2000-01-01T00:00:00Z", "done", "", "", "", ""], meta, [])
            self.assertIn("git 아닌 폴더 — 커밋·미커밋 관찰 해당 없음", block)
            self.assertIn("research.md", block)


class ReplacementReuseCurrencyTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.jobs = self.root / "jobs.log"
        self.jobs.write_text("", encoding="utf-8")
        self.completion = self.root / "completion" / "rt-reuse"
        self.completion.mkdir(parents=True)
        self.route = {
            "route_id": "rt-reuse", "route_hash": "sha256:reuse",
            "artifact_root": str(self.root), "cwd": str(self.root),
            "human_gate_bindings": [],
            "nodes": [
                {"id": "plan", "depends_on": []},
                {"id": "impl-review", "depends_on": ["plan"]},
                {"id": "test", "completion_gate": "code-test", "depends_on": ["impl-review"]},
                {"id": "report", "depends_on": ["test"]},
                {"id": "independent-verify", "depends_on": ["plan"]},
            ],
        }
        self.markers = {}
        for node in self.route["nodes"]:
            marker = {"route_id": self.route["route_id"], "route_hash": self.route["route_hash"],
                      "node_id": node["id"], "attempt_id": f"att-{node['id']}",
                      "sequence": 1, "verdict": "PASS"}
            self.markers[node["id"]] = marker
            (self.completion / f"{node['id']}.json").write_text(json.dumps(marker), encoding="utf-8")

    def snapshot(self, states, *, readiness="ready"):
        module = SimpleNamespace(completion_dir=lambda route_id, jobs=None: self.completion)
        currency = lambda _route, node, _path, _marker, **_kwargs: D.GateCurrency(
            states[node["id"]][0], states[node["id"]][1])
        import artifact_producer
        with patch_split(D, "_route_module", return_value=module), \
                patch_split(D, "gate_currency", side_effect=currency), \
                patch_split(D, "completion_attempt_readiness",
                                  return_value=SimpleNamespace(state=readiness)), \
                patch_split(D, "note_evidence_change"), \
                mock.patch.object(R, "_gate_snapshot", return_value=[]), \
                patch_split(artifact_producer, "route_cycle_for",
                                  return_value={"cycle_id": "cyc-reuse", "producer_id": "prod-reuse"}), \
                patch_split(artifact_producer, "cycle_route_admission",
                                  return_value=SimpleNamespace(allow=True)):
            return R._reuse_snapshot(self.jobs, self.route, [])

    def test_unreadable_marker_is_wait_not_damage(self):
        """Hand-built shape: a marker path that exists but cannot be read (here, not a file) is not damage."""
        states = {node["id"]: ("current", "") for node in self.route["nodes"]}
        marker_path = self.completion / "plan.json"
        marker_path.unlink()
        marker_path.mkdir()   # exists, but reading it fails with an OS error
        with self.assertRaises(D.DispatchContractError) as caught:
            self.snapshot(states)
        self.assertEqual(caught.exception.reason, "replacement-completion-unobservable")
        self.assertEqual((caught.exception.next_action, bool(caught.exception.retry_when)), ("same-command", True))

    def test_corrupt_marker_still_refused(self):
        states = {node["id"]: ("current", "") for node in self.route["nodes"]}
        (self.completion / "plan.json").write_text("{not json", encoding="utf-8")
        with self.assertRaises(D.DispatchContractError) as caught:
            self.snapshot(states)
        self.assertEqual(caught.exception.reason, "replacement-record-unreadable")
        (self.completion / "plan.json").write_text("[]", encoding="utf-8")
        with self.assertRaises(D.DispatchContractError) as caught:
            self.snapshot(states)
        self.assertEqual(caught.exception.reason, "replacement-record-invalid")

    def test_shared_reader_reuses_both_automatic_record_forms_and_rejects_history_conflict(self):
        spec = importlib.util.spec_from_file_location(
            "replacement_completion_marker_fixture",
            Path(__file__).with_name("dispatch_completion_marker.test.py"),
        )
        completion_tests = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(completion_tests)

        def fixture():
            case = completion_tests.CompletionMarkerTest("runTest")
            case.setUp()
            self.addCleanup(case.tearDown)
            return case

        gates_off = fixture()
        gates_off_env = {**gates_off.base_env()}
        with mock.patch.dict(os.environ, gates_off_env, clear=True):
            route, route_path, evidence, marker_path = gates_off._gates_off_cycle_route(
                "replacement-gates-off-auto.json")
            jobs = Path(route["launch_compatibility_tuple"]["jobs_path"]["path"])
            jobs.parent.mkdir(parents=True, exist_ok=True)
            jobs.touch(exist_ok=True)
            nodes = {node["id"]: node for node in route["nodes"]}
            evidence.write_text("gates-off runtime-auto evidence\n", encoding="utf-8")
            D.note_evidence_change(route, nodes["plan"], marker_path)
            reused, _turn = completion_tests.ROUTE._continuation_reused_evidence(
                route, nodes["plan"])
            self.assertEqual(reused["new_attempt_count"], 0)
            self.assertEqual(reused["output_evidence_digest"],
                             completion_tests.ROUTE.evidence_digest(evidence))
            review = evidence.with_name("plan-check.md")
            review.write_text("plan-check consumed gates-off evidence\n", encoding="utf-8")
            completed = gates_off.complete(route_path, "plan-check", review)
            self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
            snapshot = R._reuse_snapshot(jobs, route, jobs.read_text().splitlines())
            self.assertEqual({row["node"] for row in snapshot["completed"]},
                             {"plan", "plan-check"})

            history = completion_tests.D.evidence_change_history_path(marker_path, "plan")
            plan_history = marker_path.parent / "plan.1.json"
            plan_history.write_text("{\"tampered\":true}\n", encoding="utf-8")
            with self.assertRaises(D.DispatchContractError) as broken:
                R._reuse_snapshot(jobs, route, jobs.read_text().splitlines())
            self.assertEqual(broken.exception.reason, "replacement-completion-unproven")
            self.assertTrue(history.is_file())

    def previous_snapshot(self):
        return {
            "cycle_id": "cyc-reuse", "producer_id": "prod-reuse", "gates": [],
            "completed": [{"node": node, "marker_digest": R._digest(marker),
                           "attempt_id": marker["attempt_id"]}
                          for node, marker in self.markers.items()],
        }

    def test_only_typed_stale_results_and_their_descendants_reopen(self):
        states = {node["id"]: ("current", "completion-marker-verified")
                  for node in self.route["nodes"]}
        states["impl-review"] = ("superseded", "completion-review-source-stale")
        current = self.snapshot(states)
        self.assertEqual({row["node"] for row in current["completed"]}, {"plan", "independent-verify"})
        invalid = {row["node"]: row for row in current["invalidated"]}
        self.assertEqual(set(invalid), {"impl-review", "test", "report"})
        self.assertEqual(invalid["impl-review"]["currency"], "superseded")
        self.assertEqual(invalid["test"]["depends_on_invalid"], ["impl-review"])
        self.assertEqual(current["pending"], ["impl-review", "test", "report"])
        self.assertTrue(R._reuse_preserved(self.previous_snapshot(), current))

    def test_unfinished_resource_stage_is_continued_not_refused(self):
        # A marker beside a resource stage observed not to have settled as succeeded is not
        # its result: the replacement continues that stage and what follows it.
        states = {node["id"]: ("current", "completion-marker-verified")
                  for node in self.route["nodes"]}
        states["impl-review"] = ("resource-stage-not-current", D.RESOURCE_STAGE_UNSETTLED)
        current = self.snapshot(states)
        self.assertEqual({row["node"] for row in current["completed"]}, {"plan", "independent-verify"})
        invalid = {row["node"]: row for row in current["invalidated"]}
        self.assertEqual(set(invalid), {"impl-review", "test", "report"})
        self.assertEqual((invalid["impl-review"]["currency"], invalid["impl-review"]["currency_reason"]),
                         ("resource-stage-not-current", "resource-stage-unsettled"))
        self.assertEqual(invalid["test"]["depends_on_invalid"], ["impl-review"])
        self.assertEqual(current["pending"], ["impl-review", "test", "report"])
        self.assertTrue(R._reuse_preserved(current, current))
        # Settled at claim, found unsettled before launch: the same successor continues it.
        self.assertTrue(R._reuse_preserved(self.previous_snapshot(), current))
        # Unsettled at claim; before launch the stage records STAGE_SUCCEEDED for the identity
        # marker its settlement already wrote: the same successor reuses that marker.
        settled = self.snapshot({node["id"]: ("current", "completion-marker-verified")
                                 for node in self.route["nodes"]})
        self.assertIn("impl-review", {row["node"] for row in settled["completed"]})
        self.assertTrue(R._reuse_preserved(current, settled))
        # Unproven evidence elsewhere keeps its refusal.
        states["plan"] = ("integrity-broken:history-conflict", "completion-marker-history-conflict")
        with self.assertRaises(D.DispatchContractError) as broken:
            self.snapshot(states)
        self.assertEqual((broken.exception.reason, broken.exception.detail),
                         ("replacement-completion-unproven", "plan"))

    def test_settled_resource_stage_with_unproven_or_unreadable_records_is_not_reopened(self):
        # The same `resource-stage-not-current` state without the unsettled observation is
        # unknown: a settled stage whose proof does not match, or records that could not be read.
        states = {node["id"]: ("current", "completion-marker-verified")
                  for node in self.route["nodes"]}
        states["impl-review"] = ("resource-stage-not-current", "completion-marker-missing")
        with self.assertRaises(D.DispatchContractError) as refused:
            self.snapshot(states)
        error = refused.exception
        self.assertEqual((error.reason, error.detail), ("replacement-completion-unproven", "impl-review"))
        self.assertEqual(error.completion["completion_reason"], "completion-marker-missing")
        self.assertNotIn("not settled", error.next_step)
        self.assertNotIn("revise", error.next_step)
        self.assertIn("missing or malformed", error.next_step)
        # Records that exist but cannot be read right now follow the unobservable rule: retry.
        states["impl-review"] = ("resource-stage-not-current", D.RESOURCE_STAGE_UNOBSERVABLE)
        with self.assertRaises(D.DispatchContractError) as waiting:
            self.snapshot(states)
        error = waiting.exception
        self.assertEqual((error.reason, error.detail), ("replacement-completion-unobservable", "impl-review"))
        self.assertEqual(error.next_action, "same-command")
        self.assertIn("can be read again", error.retry_when)

    def test_claim_to_launch_drift_shrinks_the_same_successors_reuse_projection(self):
        settled = {node["id"]: ("current", "completion-marker-verified")
                   for node in self.route["nodes"]}
        claim_reuse = self.snapshot(settled)
        later = dict(settled)
        later["impl-review"] = ("superseded", "completion-review-source-stale")
        launch_reuse = self.snapshot(later)
        self.assertTrue(R._reuse_preserved(claim_reuse, launch_reuse))
        self.assertEqual({row["node"] for row in launch_reuse["completed"]},
                         {"plan", "independent-verify"})

    def test_provenance_and_settlement_refusals_are_not_reclassified_as_stale(self):
        states = {node["id"]: ("current", "completion-marker-verified")
                  for node in self.route["nodes"]}
        states["impl-review"] = ("integrity-broken:history-conflict", "completion-marker-history-conflict")
        with self.assertRaises(D.DispatchContractError) as integrity:
            self.snapshot(states)
        self.assertEqual(integrity.exception.reason, "replacement-completion-unproven")
        states["impl-review"] = ("superseded", "completion-review-source-stale")
        with self.assertRaises(D.DispatchContractError) as unsettled:
            self.snapshot(states, readiness="unsettled")
        self.assertEqual(unsettled.exception.reason, "replacement-completion-unsettled")

    def test_broken_and_unsettled_completion_refusals_keep_their_next_step(self):
        states = {node["id"]: ("current", "completion-marker-verified")
                  for node in self.route["nodes"]}
        states["impl-review"] = ("integrity-broken:history-conflict", "completion-marker-history-conflict")
        with self.assertRaises(D.DispatchContractError) as broken:
            self.snapshot(states)
        self.assertNotIn("revise", broken.exception.next_step)
        self.assertIn("Inspect that node's completion marker", broken.exception.next_step)

        # Waiting does clear an unsettled completion, so it keeps no next_step of its own.
        states["impl-review"] = ("current", "completion-marker-verified")
        with self.assertRaises(D.DispatchContractError) as unsettled:
            self.snapshot(states, readiness="unsettled")
        self.assertFalse(hasattr(unsettled.exception, "next_step"))

    def test_revised_unrecorded_evidence_is_reusable(self):
        states = {node["id"]: ("current", "completion-marker-verified")
                  for node in self.route["nodes"]}
        states["impl-review"] = ("revised-unrecorded", "completion-evidence-revised-unrecorded")
        snapshot = self.snapshot(states)
        self.assertIn("impl-review", {row["node"] for row in snapshot["completed"]})
        self.assertNotIn("impl-review", {row["node"] for row in snapshot["invalidated"]})

    def test_unchanged_gates_off_descendant_of_a_stale_result_keeps_claim_reuse(self):
        states = {node["id"]: ("current", "completion-marker-verified")
                  for node in self.route["nodes"]}
        states["impl-review"] = ("superseded", "completion-review-source-stale")
        states["test"] = ("revised-unrecorded", "completion-evidence-revised-unrecorded")
        claim_reuse = self.snapshot(states)
        launch_reuse = self.snapshot(states)
        invalid = {row["node"]: row for row in launch_reuse["invalidated"]}
        self.assertEqual(invalid["test"]["currency"], "revised-unrecorded")
        self.assertTrue(R._reuse_preserved(claim_reuse, launch_reuse))
        changed = copy.deepcopy(launch_reuse)
        next(row for row in changed["invalidated"] if row["node"] == "test")["attempt_id"] = "att-retried"
        self.assertFalse(R._reuse_preserved(claim_reuse, changed))

    def test_restored_tombstone_transition_preserves_claim_reuse(self):
        tombstone_digest = "digest-of-prior-tombstone"
        old = {"cycle_id": "cyc-reuse", "producer_id": "prod-reuse", "gates": [],
               "completed": [], "invalidated": [{"node": "impl-review",
                   "marker_digest": tombstone_digest, "attempt_id": "att-impl-review",
                   "currency": "superseded", "currency_reason": "completion-evidence-superseded",
                   "depends_on_invalid": []}], "pending": ["impl-review"]}
        restored = {"cycle_id": "cyc-reuse", "producer_id": "prod-reuse", "gates": [],
                    "completed": [{"node": "impl-review", "marker_digest": "restored-marker",
                                   "attempt_id": "att-impl-review", "restored_from": tombstone_digest}],
                    "invalidated": [], "pending": []}
        self.assertTrue(R._reuse_preserved(old, restored))
        unrelated = copy.deepcopy(restored)
        unrelated["completed"][0]["restored_from"] = "different-tombstone"
        self.assertFalse(R._reuse_preserved(old, unrelated))
        changed_attempt = copy.deepcopy(restored)
        changed_attempt["completed"][0]["attempt_id"] = "att-retried"
        self.assertFalse(R._reuse_preserved(old, changed_attempt))

    def test_restored_from_stays_with_its_own_node_in_a_mixed_route(self):
        # plan is restored, impl-review is ordinary (restored first), and
        # independent-verify is restored after the ordinary test/report rows.
        for node_id in ("plan", "independent-verify"):
            tombstone = dict(self.markers[node_id], state="superseded-by-upstream-revision",
                             superseded_by={"node": "upstream", "sequence": 2})
            (self.completion / f"{node_id}.1.json").write_text(json.dumps(tombstone), encoding="utf-8")
            restored = dict(self.markers[node_id], sequence=2, stage_authority="revision",
                            revision={"basis": "upstream-revision-consumed", "of_sequence": 1})
            (self.completion / f"{node_id}.json").write_text(json.dumps(restored), encoding="utf-8")
        states = {node["id"]: ("current", "completion-marker-verified")
                  for node in self.route["nodes"]}
        snapshot = self.snapshot(states)
        rows = {row["node"]: row for row in snapshot["completed"]}
        self.assertEqual(set(rows), {node["id"] for node in self.route["nodes"]})
        for node_id in ("plan", "independent-verify"):
            tombstone = json.loads((self.completion / f"{node_id}.1.json").read_text(encoding="utf-8"))
            self.assertEqual(rows[node_id]["restored_from"], R._digest(tombstone))
        self.assertNotEqual(rows["plan"]["restored_from"], rows["independent-verify"]["restored_from"])
        for node_id in ("impl-review", "test", "report"):
            self.assertNotIn("restored_from", rows[node_id])

    def test_merge_index_snapshot_is_pending_only_while_merge_is_observed(self):
        git = ["git", "-C", str(self.root)]
        subprocess.run([*git, "init", "-q", "-b", "main"], check=True)
        subprocess.run([*git, "config", "user.email", "fixture@example.test"], check=True)
        subprocess.run([*git, "config", "user.name", "Fixture"], check=True)
        source = self.root / "engine.py"
        source.write_text("value = 'base'\n", encoding="utf-8")
        subprocess.run([*git, "add", "engine.py"], check=True)
        subprocess.run([*git, "commit", "-q", "-m", "base"], check=True)
        subprocess.run([*git, "switch", "-c", "merge-source"], check=True, capture_output=True)
        source.write_text("value = 'incoming'\n", encoding="utf-8")
        subprocess.run([*git, "commit", "-qam", "incoming"], check=True)
        subprocess.run([*git, "switch", "main"], check=True, capture_output=True)
        source.write_text("value = 'current'\n", encoding="utf-8")
        subprocess.run([*git, "commit", "-qam", "current"], check=True)
        subprocess.run([*git, "merge", "--no-commit", "--no-ff", "merge-source"],
                       check=False, capture_output=True)
        self.assertTrue((self.root / ".git" / "MERGE_HEAD").is_file())
        index_before = (self.root / ".git" / "index").read_bytes()
        source_before = source.read_bytes()
        states = {node["id"]: ("current", "completion-marker-verified")
                  for node in self.route["nodes"]}
        states["impl-review"] = ("completion-evidence-unreadable", "review-source-index-unmerged")
        pending = self.snapshot(states)
        self.assertEqual({row["node"] for row in pending["completed"]},
                         {"plan", "independent-verify"})
        self.assertIn("impl-review", {row["node"] for row in pending["invalidated"]})
        self.assertEqual((self.root / ".git" / "index").read_bytes(), index_before)
        self.assertEqual(source.read_bytes(), source_before)

        (self.root / ".git" / "MERGE_HEAD").unlink()
        with self.assertRaises(D.DispatchContractError) as refused:
            self.snapshot(states)
        self.assertEqual(refused.exception.reason, "replacement-completion-unproven")


class AnsweredFailVerdictReuseTest(unittest.TestCase):
    """SR H768 [e9]: a fix answering an owner's FAIL reopens the verdict that FAIL came from.

    The route is the audit shape: an owner-inline ``inspect`` review whose FAIL the
    inline ``report`` wrote, and the owner handed that report off as its FAIL.
    """

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.jobs = self.root / "jobs.log"
        self.jobs.write_text("", encoding="utf-8")
        self.completion = self.root / "completion" / "rt-answered"
        self.completion.mkdir(parents=True)
        self.evidence = self.root / "artifacts" / "reviews"
        (self.evidence / "audit").mkdir(parents=True)
        self.route = {
            "route_id": "rt-answered", "route_hash": "sha256:answered",
            "artifact_root": str(self.root), "cwd": str(self.root), "human_gate_bindings": [],
            "nodes": [
                {"id": "inspect", "kind": "review-worker", "depends_on": [],
                 "unit": "research/fact-check", "inputs": ["target-artifact"],
                 "completion_gate": "audit-inspect"},
                {"id": "report", "kind": "pipeline-stage", "depends_on": ["inspect"],
                 "unit": "editorial/report", "completion_gate": "audit-report"},
            ],
        }
        self.markers = {}
        self.mark("inspect", self.evidence / "audit" / "source-review-v1.json")
        self.mark("report", self.evidence / "audit-report.md")
        self.states = {}

    def mark(self, node_id, evidence, *, attempt=None, sequence=1):
        evidence = Path(evidence)
        evidence.parent.mkdir(parents=True, exist_ok=True)
        if not evidence.exists():
            evidence.write_text(f"{node_id} v{sequence}: FAIL\n", encoding="utf-8")
        marker = {"route_id": self.route["route_id"], "route_hash": self.route["route_hash"],
                  "node_id": node_id, "attempt_id": attempt or f"att-owner-{node_id}-inline",
                  "sequence": sequence, "execution_surface": "inline", "registered_worker": False,
                  "evidence": {"path": str(evidence), "sha256": "fixture"}}
        if node_id == "inspect":
            marker.update(reviewer_kind="owner-inline", review_independence="degraded")
        self.markers[node_id] = marker
        (self.completion / f"{node_id}.json").write_text(json.dumps(marker), encoding="utf-8")
        return marker

    def fail_proof(self, **changes):
        return {"death_kind": R.CORRECTED, "source_result": "FAIL", "note": "dead-worker-fail",
                "answers": [], "fallback_nodes": [],
                "corrections": [{"id": "input-fix", "digest": "0" * 64}],
                "handoff": str(self.evidence / "audit-report.md"), **changes}

    def snapshot(self, proof=None, pinned=None, *, readiness="ready"):
        module = SimpleNamespace(completion_dir=lambda route_id, jobs=None: self.completion)

        def currency(_route, node, _path, _marker, **_kwargs):
            return D.GateCurrency(*self.states.get(node["id"], ("current", "completion-marker-verified")))

        import artifact_producer
        with patch_split(D, "_route_module", return_value=module), \
                patch_split(D, "gate_currency", side_effect=currency), \
                patch_split(D, "completion_attempt_readiness",
                                  return_value=SimpleNamespace(state=readiness)), \
                patch_split(D, "note_evidence_change") as noted, \
                mock.patch.object(R, "_gate_snapshot", return_value=[]), \
                patch_split(artifact_producer, "route_cycle_for",
                                  return_value={"cycle_id": "cyc-answered", "producer_id": "prod-answered"}), \
                patch_split(artifact_producer, "cycle_route_admission",
                                  return_value=SimpleNamespace(allow=True)):
            snapshot = R._reuse_snapshot(self.jobs, self.route, [], proof=proof, pinned=pinned)
        self.noted = {call.args[1]["id"] for call in noted.call_args_list}
        return snapshot

    @staticmethod
    def nodes(rows):
        return [row["node"] for row in rows]

    def test_d1_sr_shape_reuses_both_without_the_fix_and_reopens_both_with_it(self):
        before = self.snapshot()  # the pre-fix reading: no proof reaches reuse
        self.assertEqual(self.nodes(before["completed"]), ["inspect", "report"])
        self.assertEqual((before["invalidated"], before["pending"]), ([], []))
        after = self.snapshot(self.fail_proof())
        self.assertEqual(after["completed"], [])
        self.assertEqual(self.nodes(after["invalidated"]), ["inspect", "report"])
        self.assertEqual(after["pending"], ["inspect", "report"])
        for row in after["invalidated"]:
            self.assertEqual(row["reopened"], R.ANSWERED_FAIL_REOPEN)
            self.assertEqual(row["marker_digest"], R._digest(self.markers[row["node"]]))
            self.assertEqual(row["attempt_id"], self.markers[row["node"]]["attempt_id"])
        # A reopened verdict is not reusable evidence, so no evidence change is noted for it.
        self.assertEqual(self.noted, set())

    def test_d2_an_existing_claim_that_pinned_both_completed_validates_without_drift(self):
        claim_reuse = self.snapshot()  # the SR claim: completed=[inspect, report], answers=[]
        launch_reuse = self.snapshot(self.fail_proof(), claim_reuse)
        self.assertEqual(self.nodes(launch_reuse["invalidated"]), ["inspect", "report"])
        self.assertTrue(R._reuse_preserved(claim_reuse, launch_reuse))
        # A claim written after the fix pins the reopening and replays it unchanged.
        new_claim = self.snapshot(self.fail_proof())
        self.assertEqual(self.snapshot(self.fail_proof(), new_claim), new_claim)
        self.assertTrue(R._reuse_preserved(new_claim, self.snapshot(self.fail_proof(), new_claim)))

    def test_reopened_verdict_admits_its_own_evidence_or_input_change(self):
        claim_reuse = self.snapshot()
        for state in (("revised-unrecorded", "completion-evidence-revised-unrecorded"),
                      ("completion-evidence-unreadable", "review-source-subject-changed")):
            with self.subTest(state=state[0]):
                self.states = {"inspect": state}
                reopened = self.snapshot(self.fail_proof(), claim_reuse)
                rows = {row["node"]: row for row in reopened["invalidated"]}
                self.assertEqual(rows["inspect"]["currency"], state[0])
                self.assertEqual(rows["inspect"]["reopened"], R.ANSWERED_FAIL_REOPEN)
                self.assertTrue(R._reuse_preserved(claim_reuse, reopened))
                new_claim = self.snapshot(self.fail_proof())
                self.assertTrue(R._reuse_preserved(new_claim, self.snapshot(self.fail_proof(), new_claim)))
        self.states = {"inspect": ("integrity-broken:history-conflict", "completion-marker-history-conflict")}
        with self.assertRaises(D.DispatchContractError) as broken:
            self.snapshot(self.fail_proof(), claim_reuse)
        self.assertEqual(broken.exception.reason, "replacement-completion-unproven")
        self.states = {}
        with self.assertRaises(D.DispatchContractError) as unsettled:
            self.snapshot(self.fail_proof(), claim_reuse, readiness="unsettled")
        self.assertEqual(unsettled.exception.reason, "replacement-completion-unsettled")

    def test_d3_other_proofs_and_an_unmatched_handoff_keep_ordinary_reuse(self):
        ordinary = self.snapshot()
        proofs = {
            "pass-or-silent": {"death_kind": "silent", "note": "dead-exact-pid"},
            "capacity": {"death_kind": "capacity", "note": "dead-capacity"},
            "unlaunched": {"death_kind": "unlaunched", "note": "dead-unlaunched"},
            "transport": {"death_kind": "transport", "note": "dead-runtime-exit"},
            "exited": self.fail_proof(source_result="EXITED"),
            "contract": self.fail_proof(source_result="CONTRACT"),
            "blocked": {k: v for k, v in self.fail_proof().items() if k != "source_result"},
            "fail-handoff-elsewhere": self.fail_proof(handoff=str(self.root / "final_report.md")),
            "fail-handoff-relative": self.fail_proof(handoff="artifacts/reviews/audit-report.md"),
            "fail-without-handoff": {k: v for k, v in self.fail_proof().items() if k != "handoff"},
        }
        for name, proof in proofs.items():
            with self.subTest(proof=name):
                self.assertEqual(self.snapshot(proof), ordinary)
                self.assertEqual(self.snapshot(proof, ordinary), ordinary)

    def test_handoff_identity_is_the_real_path(self):
        link = self.root / "handoff-link.md"
        link.symlink_to(self.evidence / "audit-report.md")
        reopened = self.snapshot(self.fail_proof(handoff=str(link)))
        self.assertEqual(self.nodes(reopened["invalidated"]), ["inspect", "report"])

    def test_preparation_siblings_and_far_checks_keep_reuse(self):
        self.route["nodes"] = [
            {"id": "plan", "kind": "pipeline-stage", "depends_on": []},
            {"id": "plan-check", "kind": "review-worker", "depends_on": ["plan"]},
            {"id": "execute", "kind": "pipeline-stage", "depends_on": ["plan-check"]},
            {"id": "impl-review", "kind": "review-worker", "depends_on": ["execute"]},
            {"id": "test", "kind": "pipeline-stage", "depends_on": ["impl-review"]},
            {"id": "report", "kind": "pipeline-stage", "depends_on": ["test"]},
            {"id": "docs", "kind": "pipeline-stage", "depends_on": ["plan"]},
        ]
        for node in self.route["nodes"]:
            if node["id"] != "report":
                self.mark(node["id"], self.evidence / f"{node['id']}.md")
        # The report wrote the FAIL: it reopens with the check it consumed directly (test);
        # the earlier review, its preparation and an unrelated sibling keep their reuse.
        answered = self.snapshot(self.fail_proof())
        self.assertEqual(self.nodes(answered["invalidated"]), ["report", "test"])
        self.assertEqual(self.nodes(answered["completed"]),
                         ["plan", "plan-check", "execute", "impl-review", "docs"])
        # A report reading the check through an ordinary stage reopens alone.
        self.route["nodes"][5] = {"id": "report", "kind": "pipeline-stage", "depends_on": ["summary"]}
        self.route["nodes"].append({"id": "summary", "kind": "pipeline-stage", "depends_on": ["test"]})
        self.mark("summary", self.evidence / "summary.md")
        answered = self.snapshot(self.fail_proof())
        self.assertEqual(self.nodes(answered["invalidated"]), ["report"])
        self.assertEqual(self.nodes(answered["completed"]),
                         ["plan", "plan-check", "execute", "impl-review", "test", "docs", "summary"])
        # A FAIL the review itself wrote reopens that review and, through its closure, its consumers.
        answered = self.snapshot(self.fail_proof(handoff=str(self.evidence / "impl-review.md")))
        rows = {row["node"]: row for row in answered["invalidated"]}
        self.assertEqual(sorted(rows), ["impl-review", "report", "summary", "test"])
        self.assertEqual(rows["impl-review"]["reopened"], R.ANSWERED_FAIL_REOPEN)
        self.assertNotIn("reopened", rows["test"])
        self.assertEqual(rows["test"]["depends_on_invalid"], ["impl-review"])
        self.assertEqual(self.nodes(answered["completed"]), ["plan", "plan-check", "execute", "docs"])

    def test_a_resource_run_whose_evidence_is_the_handoff_is_not_reopened(self):
        self.route["nodes"] = [
            {"id": "smoke", "kind": "review-worker", "depends_on": []},
            {"id": "full-run", "kind": "resource-runner", "depends_on": ["smoke"],
             "continuation": {"kind": "supervised"}},
        ]
        self.completion.joinpath("inspect.json").unlink()
        self.completion.joinpath("report.json").unlink()
        self.mark("smoke", self.evidence / "smoke.md")
        self.mark("full-run", self.evidence / "audit-report.md")
        ordinary = self.snapshot()
        self.assertEqual(self.snapshot(self.fail_proof()), ordinary)
        self.assertEqual(self.nodes(ordinary["completed"]), ["smoke", "full-run"])

    def test_a_completion_written_after_the_claim_is_never_reopened(self):
        claim_reuse = self.snapshot()
        # The replacement's own v2 inspect completes: a new marker the claim did not pin.
        self.mark("inspect", self.evidence / "audit" / "source-review-v2.json",
                  attempt="att-replacement-inspect", sequence=2)
        later = self.snapshot(self.fail_proof(), claim_reuse)
        self.assertEqual(self.nodes(later["completed"]), ["inspect"])
        self.assertEqual(self.nodes(later["invalidated"]), ["report"])
        # A v2 report written to the same sealed path is not the answered FAIL either.
        self.mark("report", self.evidence / "audit-report.md", attempt="att-replacement-report", sequence=2)
        self.assertEqual(self.nodes(self.snapshot(self.fail_proof(), claim_reuse)["completed"]),
                         ["inspect", "report"])
        # The ordinary rule still treats a pinned completion replaced before launch as drift.
        self.assertFalse(R._reuse_preserved(claim_reuse, later))

    def test_an_unlaunched_continuation_carries_the_reopening_by_digest(self):
        claim_reuse = self.snapshot()
        logical = {"root_route_id": "rt-answered", "node": "__owner__", "after_capacity": "att-owner"}
        family = R._digest(logical)
        carried = {"schema": R.SCHEMA, "family_id": family, "logical_node": logical,
                   "original_attempt_id": "att-owner",
                   "replacement_attempt_id": "att-" + __import__("hashlib").sha256(
                       ("replacement:" + family).encode()).hexdigest()[:48],
                   "ordinal": 1, "proof": self.fail_proof(), "reuse": claim_reuse}
        path = R._record_path(self.jobs, family)
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(carried), encoding="utf-8")
        proof = {"death_kind": "unlaunched", "note": "dead-unlaunched",
                 "carried_continuation": {"attempt_id": "att-owner", "family_id": family,
                                          "claim_digest": R._digest(carried), "corrections": []}}
        second = self.snapshot(proof)
        self.assertEqual(self.nodes(second["invalidated"]), ["inspect", "report"])
        self.assertTrue(R._reuse_preserved(second, self.snapshot(proof, second)))
        forged = {**proof, "carried_continuation": {**proof["carried_continuation"],
                                                    "claim_digest": "f" * 64}}
        self.assertEqual(self.snapshot(forged), claim_reuse)
        missing = {**proof, "carried_continuation": {**proof["carried_continuation"],
                                                     "family_id": "e" * 64}}
        self.assertEqual(self.snapshot(missing), claim_reuse)


class FrameTopCapacityTest(unittest.TestCase):
    """D2: a frame leg at the `top` the frame rule assigned is replaced once, at `deep`, when it stops
    at a usage limit. Nothing else lowers a profile, and a second limit grants no further descent."""
    write=ReplacementTest.write
    claim=ReplacementTest.claim
    bind_fixture_route=ReplacementTest.bind_fixture_route
    _successor=ReplacementTest._successor
    _die=ReplacementTest._die

    harness='claude'

    def setUp(self):
        ReplacementTest.setUp(self)
        import model_profile
        self.node={'id':'frame','worker_type':'frame','model_profile':'top','dispatch_depth':1,'profile_demand':None,
                   'profile_selection':model_profile.resolve_profile_demand(None,explicit_profile='top')}
        self.set_route()
        self.args.model_profile='top';self.args.model='m-top'
        self.args.resolved_model_settings={'profile':'top','model':'m-top','effort':'max'}
        (R._directory(self.jobs)/'inputs/att-source.json').unlink()
        self.meta.update(note='dead-capacity',failure_class='capacity',model_profile='top',harness=self.harness,
                         route_file=str(self.path),model='m-top',
                         **D.parse_registry_metadata(R.seal_launch_input(self.args,self.harness,'the raw task')))
        self.write(self.meta)

    def set_route(self,**changes):
        self.route.update(effective_intensity='standard',nodes=[self.node],profile_selection_contract_version=1,**changes)
        self.bind_fixture_route()

    def rows(self):return R._rows(self.jobs.read_text().splitlines())

    def kind(self,**changes):
        self.write({**self.meta,**changes})
        fields,meta=self.rows()['att-source']
        return R.death_kind(fields,meta,jobs=self.jobs)

    def _rotated_alternative(self, hint="deep"):
        from model_config import resolve_config
        from model_profile import resolve_profile_values
        config, _ = resolve_config(self.harness, source_root=R.ROOT)
        top_model = resolve_profile_values(self.harness, config, "top")["model"]
        self.route.update(nodes=[
            {"id": "frame", "worker_type": "frame", "dispatch_depth": 1, "model_profile": "top"},
            {"id": "frame-alternative", "worker_type": "frame", "dispatch_depth": 1, "model_profile": "top"},
        ])
        self.path.write_text(json.dumps(self.route))
        first = {**self.meta, "attempt_id": "att-first", "route_node": "frame",
                 "worker_type": "frame", "dispatch_depth": "1", "harness": self.harness,
                 "model": top_model, "model_profile": "top", "note": ""}
        self.write(first, status="running")
        args = SimpleNamespace(
            attempt_id="att-alt", jobs_path=self.jobs, worktree=str(self.root),
            route_id=self.route["route_id"], route_node="frame-alternative",
            replacement_input_argv=["--start", "--pair-model-profile", hint],
        )
        fragment = R.seal_launch_input(args, self.harness, "the raw task")
        meta = {**self.meta, "attempt_id": "att-alt", "route_node": "frame-alternative",
                "worker_type": "frame", "dispatch_depth": "1", "harness": self.harness,
                "model_profile": "deep", "model": resolve_profile_values(
                    self.harness, config, "deep")["model"], "model_diversity": "rotated",
                **D.parse_registry_metadata(fragment)}
        self.write(meta, status="done", append=True)
        return meta

    def test_rotated_frame_alternative_handles_contract_error(self):
        meta = self._rotated_alternative()
        with mock.patch.object(R, "launch_input", side_effect=D.DispatchContractError("bad-input")):
            self.assertFalse(R._frame_pair_rotation_verified(self.jobs, meta))

    def test_rotated_frame_alternative_requires_the_sealed_launch_input_and_pair_model(self):
        meta = self._rotated_alternative()
        self.assertTrue(R._frame_pair_rotation_verified(self.jobs, meta))
        self.assertIsNone(R._transition_of({"proof": {"death_kind": "capacity"}}))
        (R._directory(self.jobs) / "inputs" / "att-alt.json").unlink()
        forged = self._rotated_alternative("balanced")
        self.assertFalse(R._frame_pair_rotation_verified(self.jobs, forged))

    def candidate(self,record,profile='deep'):
        """The replacement row as a wrapper registers it, launched at `profile`."""
        source=self.rows()['att-source'][1]
        replay=R.launch_input(self.jobs,'att-source',source)
        args=SimpleNamespace(**vars(self.args));args.attempt_id=record['replacement_attempt_id']
        args.replacement_input_argv=R._replacement_argv(record,source,replay)
        args.model_profile=profile;args.model='m-'+profile
        args.resolved_model_settings={'profile':profile,'model':'m-'+profile,'effort':'high'}
        meta={**self.meta,'attempt_id':record['replacement_attempt_id'],'automatic_retry_of':'att-source',
              'model_profile':profile,'model':'m-'+profile}
        for key in ('note','failure_class'):meta.pop(key)
        meta.update(D.parse_registry_metadata(R.seal_launch_input(args,self.harness,'the raw task')))
        return meta

    def test_a_frame_rule_top_capacity_death_is_its_own_kind(self):
        self.assertEqual(self.kind(),R.FRAME_CAPACITY)
        self.assertEqual(self.kind(note='dead-worker-fail',failure_class='capacity'),R.FRAME_CAPACITY)

    def test_nothing_but_a_frame_rule_top_capacity_death_is_a_downgrade_kind(self):
        for label,changes in {
            'auth':{'note':'dead-worker-fail','failure_class':'auth'},
            'valid fail':{'note':'dead-worker-fail','failure_class':'contract'},
            'cancelled':{'note':'cancelled-by-user','failure_class':''},
            'unverifiable death':{'note':'dead-unverifiable','failure_class':''},
            'not at top':{'model_profile':'deep'},
            'a replacement row':{'replacement_original_attempt_id':'att-earlier'},
            'a stage worker':{'worker_type':'stage','dispatch_depth':'2'},
        }.items():
            with self.subTest(label):self.assertNotEqual(self.kind(**changes),R.FRAME_CAPACITY)
        self.assertIsNone(self.kind(note='dead-worker-fail',failure_class='auth'))
        fields,meta=self.rows()['att-source']
        self.assertIsNone(R.death_kind(['now','cancelled'],{**self.meta,'model_profile':'top'},jobs=self.jobs))
        self.assertIsNone(R.death_kind(fields,{**self.meta},lines=None))  # no registry in hand: no reading of the route

    def test_a_top_the_person_chose_is_never_lowered(self):
        for label,changes in {
            'pin with effort':{'selection_pins':{'contract_version':1,'frame':{'harness':'claude','model':None,'effort':'max'}}},
            'explicit node profile':{'explicit_profiles':{'frame':'top'}},
        }.items():
            with self.subTest(label):
                self.set_route(**changes)
                self.assertIsNone(self.kind())
                with self.assertRaises(D.DispatchContractError) as caught:self.claim()
                self.assertEqual(caught.exception.reason,'replacement-not-silent-death')
        # A model the parent pinned is resumed on that model as an ordinary capacity pause, never lowered.
        self.set_route(selection_pins={'contract_version':1,'frame':{'harness':'claude','model':'opus','effort':None}})
        self.assertEqual(self.kind(),'capacity')
        self.set_route(selection_pins={'contract_version':1,'frame':{'harness':'claude','model':None,'effort':None}},
                       explicit_profiles={'__owner__':'deep'})
        self.assertEqual(self.kind(),R.FRAME_CAPACITY)  # a harness-only pin and an owner profile choose no frame profile
        # An owner pin selects only the owner: even one naming a model chooses no frame model.
        self.set_route(selection_pins={'contract_version':1,'owner':{'harness':'claude','model':'opus','effort':'max'}})
        self.assertEqual(self.kind(),R.FRAME_CAPACITY)
        self.set_route();self.node['model_profile']='deep'
        self.set_route();self.assertIsNone(self.kind())

    def test_the_claim_carries_the_one_transition_and_stays_a_single_logical_family(self):
        record=self.claim()
        self.assertEqual(record['profile_transition'],
                         {'from':'top','to':'deep','reason':'capacity','ordinal':1,'origin':'frame-rule'})
        self.assertNotIn('after_capacity',record['logical_node'])
        self.assertEqual(record['logical_node']['node'],'frame')
        self.assertEqual(record['proof']['death_kind'],R.FRAME_CAPACITY)
        self.assertEqual(self.claim(),record)
        self.assertEqual(len(list((R._directory(self.jobs)/'claims').glob('*.json'))),1)

    def test_an_ordinary_silent_death_claim_has_no_transition(self):
        self.write({**self.meta,'note':'dead-exact-pid','failure_class':'contract'})
        record=self.claim()
        self.assertNotIn('profile_transition',record)
        source=self.rows()['att-source'][1]
        argv=R._replacement_argv(record,source,R.launch_input(self.jobs,'att-source',source))
        self.assertEqual(argv[argv.index('--model-profile')+1] if '--model-profile' in argv else None,None)

    def test_the_replacement_argv_resolves_deep_only_with_the_transition(self):
        record=self.claim();source=self.rows()['att-source'][1]
        replay=R.launch_input(self.jobs,'att-source',source)
        replay['argv']=['--model-profile','top','--route-node','frame']
        argv=R._replacement_argv(record,source,replay)
        self.assertEqual(argv[argv.index('--model-profile')+1],'deep')
        bare={k:v for k,v in record.items() if k!='profile_transition'}
        with self.assertRaises(D.DispatchContractError) as caught:R._replacement_argv(bare,source,replay)
        self.assertEqual(caught.exception.reason,'replacement-profile-transition-invalid')

    def test_admission_accepts_the_verified_deep_launch_and_refuses_every_other_one(self):
        record=self.claim();lines=self.jobs.read_text().splitlines()
        self.assertEqual(R.admission(self.jobs,lines,self.candidate(record)),record)

    def test_a_launch_at_any_profile_but_the_transition_target_is_refused(self):
        record=self.claim();lines=self.jobs.read_text().splitlines()
        self.assertEqual(self.claim(),record)
        for profile in ('top','balanced-deep','light'):
            with self.subTest(profile):
                self.args.attempt_id='att-source'
                (R._directory(self.jobs)/'inputs'/(record['replacement_attempt_id']+'.json')).unlink(missing_ok=True)
                with self.assertRaises(D.DispatchContractError) as caught:
                    R.admission(self.jobs,lines,self.candidate(record,profile))
                self.assertIn(caught.exception.reason,{'replacement-input-tuple-mismatch','replacement-argv-mismatch'})

    def test_a_claim_less_deep_launch_is_refused(self):
        # a silent-death claim on the same frame leg: deep without a transition is a tuple mismatch
        self.write({**self.meta,'note':'dead-exact-pid','failure_class':'contract'})
        record=self.claim();lines=self.jobs.read_text().splitlines()
        self.assertNotIn('profile_transition',record)
        with self.assertRaises(D.DispatchContractError) as caught:
            R.admission(self.jobs,lines,self.candidate(record))
        self.assertEqual(caught.exception.reason,'replacement-input-tuple-mismatch')

    def test_a_claim_that_says_more_or_less_than_the_frame_rule_is_refused(self):
        record=self.claim();path=R._record_path(self.jobs,record['family_id'])
        for label,change in {'other target':{'to':'balanced-deep'},'other reason':{'reason':'auth'},
                             'other origin':{'origin':'user-pin'},'second ordinal':{'ordinal':2}}.items():
            with self.subTest(label):
                forged={**record,'profile_transition':{**record['profile_transition'],**change}}
                with self.assertRaises(D.DispatchContractError) as caught:R._transition_of(forged)
                self.assertEqual(caught.exception.reason,'replacement-profile-transition-invalid')
        stripped={k:v for k,v in record.items() if k!='profile_transition'}
        with self.assertRaises(D.DispatchContractError):R._transition_of(stripped)
        added={**record,'proof':{**record['proof'],'death_kind':'silent'}}
        with self.assertRaises(D.DispatchContractError):R._transition_of(added)

    def test_the_one_reader_verifies_the_claim_against_route_node_and_attempt(self):
        record=self.claim();aid=record['replacement_attempt_id']
        read=lambda **kw:R.read_profile_transition(self.jobs,**{'route':self.route,'node':'frame','attempt_id':aid,**kw})
        self.assertEqual(read(),record['profile_transition'])
        self.assertIsNone(read(attempt_id='att-invented'))
        with self.assertRaises(D.DispatchContractError) as caught:read(node='frame-alternative')
        self.assertEqual(caught.exception.reason,'replacement-profile-transition-mismatch')
        with self.assertRaises(D.DispatchContractError):read(route={**self.route,'route_hash':'sha256:other'})
        # a source that is no longer a proven capacity death stops the claim from counting
        self.write({**self.rows()['att-source'][1],'note':'dead-worker-fail','failure_class':'contract'})
        with self.assertRaises(D.DispatchContractError) as caught:read()
        self.assertEqual(caught.exception.reason,'replacement-not-silent-death')

    def test_the_reader_has_nothing_to_say_about_an_ordinary_replacement(self):
        self.write({**self.meta,'note':'dead-exact-pid','failure_class':'contract'})
        record=self.claim()
        self.assertIsNone(R.read_profile_transition(self.jobs,route=self.route,node='frame',
                                                    attempt_id=record['replacement_attempt_id']))

    def test_spawn_admission_runs_deep_only_with_the_claim_and_a_second_limit_spawns_nothing(self):
        record=self.claim();aid=record['replacement_attempt_id']
        candidate=self.candidate(record)
        row='now\topen\t'+str(self.root)+'\t'+str(self.root)+'\tframe\t'+','.join(k+'='+v for k,v in candidate.items())
        self.assertTrue(D.claim_attempt_row(self.jobs,aid,row,launch=False))
        class Spawned(Exception):pass
        def spawn(_fd):raise Spawned()
        with self.assertRaises(Spawned):   # admission passed; only the fake spawn stopped it
            D.spawn_claimed_attempt(self.jobs,aid,parent_binding=None,spawn=spawn)
        self.assertEqual(self.rows()[aid][1]['model_profile'],'deep')
        self.assertEqual(self.rows()[aid][1]['replacement_claim_digest'],R._digest(record))
        # the replacement stops at a limit too: no third attempt, the existing exhaustion
        self._die(self.rows()[aid][1],note='dead-capacity',failure_class='capacity',launch_claimed='1')
        with self.assertRaises(D.DispatchContractError):R.claim(self.jobs,aid)   # no kind: the replacement is nobody's source
        spawned=[]
        with self.assertRaises(D.DispatchContractError) as caught:
            R.admission(self.jobs,self.jobs.read_text().splitlines(),
                        {**self.candidate(record),'attempt_id':'att-third','automatic_retry_of':aid})
        self.assertEqual(caught.exception.reason,'automatic-replacement-exhausted')
        self.assertEqual(spawned,[])
        self.assertEqual(len(list((R._directory(self.jobs)/'claims').glob('*.json'))),1)

    def test_the_actual_spawn_verifies_the_transition_again(self):
        record=self.claim();aid=record['replacement_attempt_id'];candidate=self.candidate(record)
        row='now\topen\t'+str(self.root)+'\t'+str(self.root)+'\tframe\t'+','.join(k+'='+v for k,v in candidate.items())
        self.assertTrue(D.claim_attempt_row(self.jobs,aid,row,launch=False))   # registered at deep with the claim
        # before the spawn the source stops being a proven capacity death: the registered deep row may not run
        self._die(self.rows()['att-source'][1],note='dead-worker-fail',failure_class='contract')
        spawned=[]
        with self.assertRaises(D.DispatchContractError) as caught:
            D.spawn_claimed_attempt(self.jobs,aid,parent_binding=None,spawn=lambda _fd:spawned.append(aid))
        self.assertEqual(caught.exception.reason,'replacement-not-silent-death')
        self.assertEqual(spawned,[])

    def test_advance_replaces_once_at_deep_and_a_second_capacity_death_needs_attention(self):
        commands=[]
        order=[]
        route_module=D._route_module()
        original_claim=R.claim
        def claim(*args,**kwargs):
            order.append('claim')
            return original_claim(*args,**kwargs)
        def restore(*_args,**_kwargs):
            order.append('restore')
            raise OSError('fixture restore error')
        def run(command,**kw):commands.append(command);return SimpleNamespace(returncode=0)
        with mock.patch.object(R,'_authorized'),\
                mock.patch('dispatch_capacity_evidence.harness_hold',return_value=None) as hold,\
                mock.patch.object(R,'_retry_model',return_value='m-deep') as retry,\
                mock.patch.object(route_module,'restore_consumed_tombstones',side_effect=restore),\
                mock.patch.object(R,'claim',side_effect=claim):
            error_output=io.StringIO()
            with contextlib.redirect_stderr(error_output):
                result=R.advance(self.jobs,'att-source',run=run)
        self.assertEqual(order[:2],['restore','claim'])
        self.assertIn('restore-consumed-tombstones error=OSError:fixture restore error',error_output.getvalue())
        self.assertEqual(result['reason'],'replacement-launch-pending')  # the fake launcher registered nothing
        retry.assert_called_once_with(mock.ANY,R.FRAME_CAPACITY)
        self.assertEqual(len(commands),1)
        argv=commands[0]
        self.assertEqual(argv[argv.index('--model-profile')+1],'deep') if '--model-profile' in argv else None
        record=result['record'];aid=record['replacement_attempt_id']
        self._die(self._successor(record,self.meta,'open'),note='dead-capacity',failure_class='capacity')
        _,_,attention=R.advance_batch(self.jobs,{'att-source'},authority_check=lambda *_:True)
        self.assertEqual(attention, [])
        self.assertEqual(len(commands),1)   # nothing was launched for the second death

    def test_advance_asks_for_the_hold_of_the_model_it_would_run(self):
        seen=[]
        def hold(jobs,harness,*,model=None,**kw):seen.append((harness,model));return None
        with mock.patch.object(R,'_authorized'),\
                mock.patch('dispatch_capacity_evidence.harness_hold',side_effect=hold),\
                mock.patch('model_profile.resolve_runtime_profile',return_value=({'model':'m-deep'},None)):
            R.advance(self.jobs,'att-source',run=lambda *a,**k:SimpleNamespace(returncode=0))
        self.assertEqual(seen,[('claude','m-deep')])

    def restart(self,target,meta,pin):
        """`start` after the parent's pin change; only the dead row's top model is limited."""
        import route_authority
        self.write(meta)
        if pin:route_authority.record_pin_change(self.route,target=target,pin=pin,by={'harness':'claude','session_id':'parent'},
                                                 source='fixture',tuples=[],candidates=[])
        seen,launched=[],[]
        def hold(jobs,harness,*,model=None,**kw):
            seen.append((harness,model))
            return {'until_epoch':4102444800,'label':'2100-01-01T00:00:00Z'} if model=='m-top' else None
        def run(command,**kw):launched.append(command);return SimpleNamespace(returncode=0,stdout='',stderr='')
        with mock.patch.object(R,'_authorized'),mock.patch('dispatch_capacity_evidence.harness_hold',side_effect=hold):
            result=R.advance(self.jobs,'att-source',resume_capacity=True,run=run)
        return result,seen,launched

    def relaunched_on_the_pinned_model(self,target,meta):
        result,seen,launched=self.restart(target,meta,{'harness':'claude','model':'m-pinned','effort':None})
        self.assertEqual(seen,[('claude','m-pinned')],result)
        self.assertEqual(result['reason'],'replacement-launch-pending',result)
        self.assertEqual(len(list((R._directory(self.jobs)/'claims').glob('*.json'))),1)
        self.assertEqual(len(launched),1)
        return launched[0]

    def test_a_frame_pinned_to_another_model_of_its_harness_is_relaunched_on_that_models_limit(self):
        # A first-call limit closes the row as an ended launch; the adapter runs the pinned model.
        meta={**self.meta,'note':'dead-launch-exit-1','launch_started':'1'};meta.pop('failure_class')
        for pin in (None,{'harness':'claude'},{'harness':'codex','model':'m-pinned'}):
            with self.subTest(pin=pin):  # no model pinned on its harness: the dead row's model still waits
                result,seen,launched=self.restart('frame',meta,pin)
                self.assertEqual((seen,result['reason'],launched),([('claude','m-top')],'replacement-capacity-wait',[]))
                self.assertFalse((R._directory(self.jobs)/'claims').exists())
        command=self.relaunched_on_the_pinned_model('frame',meta)
        self.assertTrue(command[1].endswith('adapters/claude/bin/dispatch-headless.py'),command)

    def test_a_unit_pinned_to_another_model_of_its_harness_is_relaunched_on_that_models_limit(self):
        self.node={'id':'unit','worker_type':'review','dispatch_depth':1,'model_profile':'deep','unit':'qa/code-review'}
        self.set_route(capability='unit')
        meta={**self.meta,'capability':'unit','route_node':'unit','worker_type':'review','model_profile':'deep',
              'workflow_completion':'runtime-v1','artifact_root':str(self.root),'launch_started':'1',
              'route_id':self.route['route_id'],'route_hash':self.route['route_hash']}
        result,seen,_=self.restart('worker',meta,{'harness':'claude'})  # a harness-only pin still waits
        self.assertEqual((seen,result['reason']),([('claude','m-top')],'replacement-capacity-wait'))
        command=self.relaunched_on_the_pinned_model('worker',meta)
        self.assertTrue(command[1].endswith('utilities/dispatch-owner.py'),command)  # the route's pinned selector

    def first_call_end(self,status=429,code=1):
        """A launched top frame whose first model call is refused: the Claude CLI writes its stream-json
        lines and exits at once, and the early-death watch closes the row the way the wrapper does."""
        import dispatch_wrapper_common as C
        from route_authority import scan_anchored_death
        log=self.root/'frame.att-source.claude.jsonl'
        meta={**self.meta,'launch_started':'1','log_file':str(log)}
        for key in ('note','failure_class'):meta.pop(key)
        self.write(meta,status='open')
        reset=int(time.time())+3600
        session={'session_id':'sid-first-call'}
        lines=[json.dumps(row) for row in (
            {'type':'system','subtype':'init',**session,'model':'m-top','cwd':str(self.root),
             'tools':['Bash','Edit','Glob','Grep','Read','Write','Agent','TodoWrite','WebFetch','NotebookEdit']},
            {'type':'rate_limit_event',**session,'rate_limit_info':{'status':'rejected' if status==429 else 'allowed',
             'rateLimitType':'seven_day',
             'resetsAt':reset,'unifiedWindows':{'seven_day':{'utilization':1}},'isUsingOverage':False,
             'overageStatus':'rejected'}},
            # The refused call's result line, error fields only: longer than the 200-character short-line scan.
            {'type':'result','subtype':'success','is_error':True,'api_error_status':status,'terminal_reason':'api_error',
             'result':f'API Error: {status} '+json.dumps({'type':'error','error':(
                 {'type':'rate_limit_error','message':'This request would exceed your account\'s rate limit. Please try again later.'}
                 if status==429 else {'type':'api_error','message':'Internal server error while handling the request.'})}),
             **session})]
        self.assertTrue(all(len(line)>200 for line in lines))
        self.assertIsNone(scan_anchored_death('\n'.join(lines)))
        proc=subprocess.Popen([sys.executable,'-c','import sys;open(sys.argv[1],"a").write(sys.argv[2]);sys.exit(int(sys.argv[3]))',
                               str(log),'\n'.join(lines)+'\n',str(code)])
        death=C.watch_early_death(proc,log,5,jobs=self.jobs,attempt_id='att-source')
        self.assertTrue(C.close_job_row(self.jobs,'task',str(self.root),*death,'att-source',materialize=mock.Mock()))
        return death,reset

    def test_a_first_call_limit_in_long_json_lines_is_a_capacity_death_and_start_relaunches_deep(self):
        from model_profile import resolve_runtime_profile
        death,reset=self.first_call_end()
        self.assertEqual(death,('capacity',str(reset)))
        fields,meta=self.rows()['att-source']
        self.assertEqual((fields[1],meta['note'],meta['failure_class']),('done','dead-capacity','capacity'))
        self.assertEqual(R.death_kind(fields,meta,jobs=self.jobs),R.FRAME_CAPACITY)
        deep=resolve_runtime_profile('claude','deep')[0]['model']
        _,seen,launched=self.restart('frame',meta,None)   # `start`: only the dead row's top model is limited
        self.assertEqual(seen,[('claude',deep)])
        self.assertEqual(len(launched),1)
        argv=launched[0]
        self.assertTrue(argv[1].endswith('adapters/claude/bin/dispatch-headless.py'),argv)
        self.assertEqual(argv[argv.index('--model-profile')+1],'deep')

    def test_a_first_call_limit_with_a_model_pinned_on_its_harness_relaunches_that_model(self):
        self.first_call_end()
        meta=self.rows()['att-source'][1]
        command=self.relaunched_on_the_pinned_model('frame',meta)
        # never None, and never the frame rule's lowering: the route's selector runs the pinned model
        self.assertEqual(R.death_kind(*self.rows()['att-source'],jobs=self.jobs),'capacity')
        self.assertTrue(command[1].endswith('utilities/dispatch-owner.py'),command)

    def test_an_early_exit_that_is_not_a_limit_stays_a_runtime_end(self):
        death,_=self.first_call_end(status=500,code=2)
        self.assertEqual(death,('launch-exit-2',''))
        fields,meta=self.rows()['att-source']
        self.assertEqual((meta['note'],meta.get('failure_class')),('dead-launch-exit-2',None))
        self.assertEqual(R.death_kind(fields,meta,jobs=self.jobs),'runtime')

    def _first_call_end_harness(self,harness,rows):
        """A launched top frame of `harness` whose first model call is refused, in its
        recorded raw/direct log shape; the row starts open as the wrapper registers it."""
        import dispatch_wrapper_common as C
        from route_authority import scan_anchored_death
        log=self.root/f'frame.att-source.{harness}.jsonl'
        meta={**self.meta,'harness':harness,'launch_started':'1','log_file':str(log)}
        for key in ('note','failure_class'):meta.pop(key)
        self.write(meta,status='open')
        lines=[json.dumps(row) for row in rows]
        self.assertIsNone(scan_anchored_death('\n'.join(lines)))  # the short-line watch cannot see these
        proc=subprocess.Popen([sys.executable,'-c','import sys;open(sys.argv[1],"a").write(sys.argv[2]);sys.exit(1)',
                               str(log),'\n'.join(lines)+'\n'])
        death=C.watch_early_death(proc,log,5,jobs=self.jobs,attempt_id='att-source')
        self.assertTrue(C.close_job_row(self.jobs,'task',str(self.root),*death,'att-source',materialize=mock.Mock()))
        return death

    def test_a_codex_raw_exec_first_call_limit_is_a_capacity_death(self):
        message=("You've hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro), visit "
                 "https://chatgpt.com/codex/settings/usage to purchase more credits or try again at 3:05 PM.")
        death=self._first_call_end_harness('codex',[
            {'type':'thread.started','thread_id':'t'},{'type':'turn.started'},
            {'type':'error','message':message},{'type':'turn.failed','error':{'message':message}}])
        self.assertEqual(death[0],'capacity')
        fields,meta=self.rows()['att-source']
        self.assertEqual((fields[1],meta['note'],meta['failure_class']),('done','dead-capacity','capacity'))
        self.assertEqual(R.death_kind(fields,meta,jobs=self.jobs),R.FRAME_CAPACITY)

    def test_an_opencode_direct_first_call_limit_is_a_capacity_death(self):
        death=self._first_call_end_harness('opencode',[
            {'type':'error','timestamp':1,'sessionID':'ses_x','error':{'name':'APIError','data':{
                'message':'Rate limit exceeded: you have reached the usage limit for this model, try again later.',
                'statusCode':429,'isRetryable':True,
                'responseBody':'{"error":{"code":"rate_limit_exceeded"}} '+'x'*120}}}])
        self.assertEqual(death[0],'capacity')
        fields,meta=self.rows()['att-source']
        self.assertEqual((fields[1],meta['note'],meta['failure_class']),('done','dead-capacity','capacity'))
        self.assertEqual(R.death_kind(fields,meta,jobs=self.jobs),R.FRAME_CAPACITY)

    def test_a_codex_raw_exec_overload_without_limit_evidence_is_a_runtime_death(self):
        # The bare overload sentence with no limit wording and no status is
        # transient congestion, not an account limit: the first-call death
        # stays runtime instead of taking the capacity replacement road.
        message="Selected model is at capacity. Please try a different model."
        death=self._first_call_end_harness('codex',[
            {'type':'thread.started','thread_id':'t'},{'type':'turn.started'},
            {'type':'error','message':message},{'type':'turn.failed','error':{'message':message}}])
        self.assertEqual(death,('launch-exit-1',''))
        fields,meta=self.rows()['att-source']
        self.assertEqual((fields[1],meta['note'],meta.get('failure_class')),('done','dead-launch-exit-1',None))
        self.assertEqual(R.death_kind(fields,meta,jobs=self.jobs),'runtime')

    def test_a_waiting_hold_is_not_a_death_and_writes_nothing(self):
        hold={'until_epoch':4102444800,'label':'2100-01-01T00:00:00Z'}
        with mock.patch.object(R,'_authorized'),mock.patch('dispatch_capacity_evidence.harness_hold',return_value=hold),\
                mock.patch.object(R,'_retry_model',return_value='m-deep'):
            result=R.advance(self.jobs,'att-source',run=lambda *a,**k:self.fail('launched'))
        self.assertEqual(result['reason'],'replacement-capacity-wait')
        self.assertFalse((R._directory(self.jobs)/'claims').exists())

    def test_the_summary_names_node_profiles_cause_and_attempt(self):
        import work_start as W
        self.assertIsNone(W._frame_downgrade_summary(self.route,self.jobs))
        record=self.claim()
        self.assertIsNone(W._frame_downgrade_summary(self.route,self.jobs))   # a claim alone ran nothing
        meta=self._successor(record,self.meta,'done',model_profile='deep',route_node='frame',route_id=self.route['route_id'])
        self.assertEqual(W._frame_downgrade_summary(self.route,self.jobs),
                         [{'node':'frame','original_profile':'top','actual_profile':'deep','cause':'capacity',
                           'attempt_id':record['replacement_attempt_id'],'original_attempt_id':'att-source'}])
        # an ordinary silent replacement is not a downgrade
        self.write({**self.meta,'note':'dead-exact-pid','failure_class':'contract'})
        self.assertIsNone(W._frame_downgrade_summary(self.route,self.jobs))



class ClosedNativeFrameCapacityRecoveryTest(unittest.TestCase):
    """A closed invalid-envelope row may recover only from its exact native quota log."""

    harness = "claude"
    write = ReplacementTest.write
    claim = ReplacementTest.claim
    bind_fixture_route = ReplacementTest.bind_fixture_route
    rows = FrameTopCapacityTest.rows
    kind = FrameTopCapacityTest.kind

    def set_route(self, **changes):
        policy = {"primary": ["codex", "claude"], "relief": ["opencode"],
                  "last_resort": [], "promote_relief_below": 25}
        self.node.update(role="deep maker", harness_policy=policy)
        frame = {**self.node, "kind": "map-worker", "unit": "plan/frame"}
        peer = {"id": "frame-alternative", "kind": "map-worker", "unit": "plan/frame",
                "worker_type": "frame",
                "dispatch_depth": 1,
                "role": "deep maker", "model_profile": "top", "harness_policy": dict(policy)}
        self.route.update(effective_intensity="standard", nodes=[frame, peer],
            profile_selection_contract_version=1,
            dispatch_evidence={"tuples": [{"status": "supported", "child_harness": harness}
                                            for harness in ("claude", "codex", "opencode")]},
            dispatch_allocation={"strategy": "capacity-aware", "window": 30,
                "harness_order": ["codex", "claude", "opencode"],
                "usage_gate_used_percent": 90}, **changes)
        self.bind_fixture_route()

    def _native_result(self, *, status=429):
        reset = int(time.time()) + 3600
        self.log_path.write_text("".join(json.dumps(value) + "\n" for value in (
            {"type": "rate_limit_event", "session_id": "sid-capacity", "rate_limit_info": {
                "status": "rejected", "rateLimitType": "five_hour", "resetsAt": reset,
                "unifiedWindows": {"five_hour": {"utilization": 1}}, "isUsingOverage": False}},
            {"type": "result", "session_id": "sid-capacity", "is_error": True,
             "subtype": "success", "terminal_reason": "api_error", "api_error_status": status},
        )), encoding="utf-8")
        return reset

    def setUp(self):
        FrameTopCapacityTest.setUp(self)
        self.args.model_role = "deep maker"
        self.args.worker_type = "frame"
        self.args.dispatch_depth = 1
        self.args.model_profile = "top"
        self.args.model = "m-top"
        self.args.resolved_model_settings = {"profile": "top", "role": "deep maker",
                                             "model": "m-top", "effort": "max"}
        source_input = R._directory(self.jobs) / "inputs" / "att-source.json"
        source_input.unlink()
        self.log_path = self.root / "frame.att-source.claude.jsonl"
        self._native_result()
        self.meta.update(model_role="deep maker", model_profile="top", harness="claude",
            note="dead-invalid-envelope", failure_class="invalid-envelope",
            classifier_source="completion-join-invalid-envelope-v1",
            reconcile_reason="terminal-invalid:claude-result-capacity", log_file=str(self.log_path),
            route_file=str(self.path), route_node="frame")
        self.meta.update(D.parse_registry_metadata(
            R.seal_launch_input(self.args, "claude", "the raw task")))
        self.write(self.meta)
        self.peer = {key: value for key, value in self.meta.items()
                     if key not in {"replacement_input_digest", "launch_outcome"}}
        self.peer.update(attempt_id="att-peer", route_node="frame-alternative", harness="codex",
                         model="codex-model-deep", note="completed-marker", failure_class="pass",
                         log_file=str(self.root / "peer.att-peer.codex.jsonl"))
        self.write(self.peer, append=True)

    def _candidate_input(self, record):
        source = self.rows()["att-source"][1]
        history = R.launch_input(self.jobs, "att-source", source)
        args = SimpleNamespace(**history["resolved"])
        args.attempt_id = record["replacement_attempt_id"]
        args.jobs_path = self.jobs
        args.worktree = str(self.root)
        args.route_id = self.route["route_id"]
        args.route_hash = self.route["route_hash"]
        args.route_file = str(self.path)
        args.route_node = "frame"
        args.model_role = "deep maker"
        args.model_profile = "top"
        args.model = "codex-model-deep"
        args.resolved_model_settings = {"profile": "top", "role": "deep maker",
                                       "model": "codex-model-deep", "effort": "high"}
        args.replacement_input_argv = list(history["argv"])
        args.launch_lifecycle = (history.get("applied_permissions") or {}).get("launch_lifecycle", "detached")
        digest_field = R.seal_launch_input(args, "codex", history["task"])
        digest = D.parse_registry_metadata(digest_field)["replacement_input_digest"]
        candidate = R.launch_input(self.jobs, record["replacement_attempt_id"], {
            "attempt_id": record["replacement_attempt_id"],
            "replacement_input_digest": digest,
            "jobs": str(self.jobs.resolve()),
        })
        metadata = {**source, "attempt_id": record["replacement_attempt_id"],
                    "automatic_retry_of": "att-source", "harness": "codex",
                    "model": "codex-model-deep", "model_role": "deep maker", "model_profile": "top",
                    "note": "", "failure_class": "", "launch_outcome": "",
                    **D.parse_registry_metadata(digest_field)}
        return history, candidate, metadata

    def _public_start(self, launches, *, register=True, refuse=False, arm_callback=None):
        import work_start as W

        def join(**kwargs):
            rows = self.rows()
            ready = all(rows[aid][0][1] == "done" for aid in kwargs["expected_attempts"])
            return {"state": "ready" if ready else "timeout", "children": []}

        def launch(command, **kwargs):
            launches.append(command)
            if not register:   # the launcher returned before it registered the replacement row
                return subprocess.CompletedProcess(command, 0, "", "")
            source = self.rows()["att-source"][1]
            binding = R.source_binding(self.jobs, source)
            record = R._read(R._record_path(self.jobs, binding[0]))
            _, _, metadata = self._candidate_input(record)
            if refuse:
                metadata.update(launch_claimed="0", launch_started="0", launch_outcome="never-launched",
                                note="dead-launch-error")
                row = (f"now\tdone\t{self.root}\t{self.root}\tframe\t"
                       + ",".join(f"{key}={value}" for key, value in metadata.items()))
                with R._locked(self.jobs) as lines:
                    row, _ = R.replacement_row(self.jobs, lines, row)
                    with self.jobs.open("a") as stream:
                        stream.write(row + "\n")
                return subprocess.CompletedProcess(command, 73, ADMISSION_BUSY_REFUSAL, "")
            metadata.update(launch_claimed="1", launch_started="1")
            self.assertEqual(R.admission(self.jobs, self.jobs.read_text().splitlines(), metadata), record)
            row = (f"now\trunning\t{self.root}\t{self.root}\tframe\t"
                   + ",".join(f"{key}={value}" for key, value in metadata.items()))
            self.assertTrue(D.claim_attempt_row(self.jobs, metadata["attempt_id"], row, launch=True))
            return subprocess.CompletedProcess(command, 0, "registered=1\nstarted=1\nchild_spawned=1\n", "")

        # Reuse the existing sealed-input/authority/claim fixture. Only the
        # request, observation and native launcher are stand-ins; the public
        # start, batch, capacity decision and replacement admission are real.
        with mock.patch.dict(os.environ, ReplacementTest.parent_env(self, "parent", "codex"), clear=True), \
             mock.patch.object(W, "continuation_work_request", return_value={"text": "the raw task"}), \
             mock.patch.object(W, "join_selected_attempts", side_effect=join), \
             mock.patch("capacity_auto_resume.arm", return_value=None, side_effect=arm_callback), \
             mock.patch("start_receipt.save", side_effect=lambda result, _jobs: result):
            return W.start_work(self.route, self.path, self.jobs, run=launch)

    @contextlib.contextmanager
    def _current_capacity(self, headroom):
        source = "unknown:no-fresh-taps" if headroom is None else "fixture-headroom"
        report = {"scores": {"claude": headroom, "codex": headroom, "opencode": 0},
                  "sources": {"claude": source, "codex": source}}
        # A released quota does not imply fresh headroom. Control both inputs
        # instead of borrowing the developer's real taps outside the fixture.
        capacity = R._capacity_reader()
        with mock.patch.object(R, "_current_launch_harnesses", return_value={"claude", "codex", "opencode"}), \
             mock.patch("dispatch_capacity_evidence.harness_hold", return_value=None), \
             mock.patch("dispatch_capacity_evidence.usage_states", return_value={
                 harness: "unknown" if headroom is None else "ok"
                 for harness in ("claude", "codex", "opencode")}), \
             mock.patch.object(R, "_capacity_reader", return_value=capacity), \
             mock.patch.object(capacity, "capacity_report", return_value=report):
            yield

    def test_frame_replacement_admission_busy_arms_resume_through_public_start(self):
        import capacity_auto_resume as CAP
        real_arm = CAP.arm
        seen = []
        def arm(result, path, jobs):
            seen.append(dict(result))
            return real_arm(result, path, jobs, environ={}, spawn=lambda *a, **k: object())
        launches = []
        with self._current_capacity(80), mock.patch.object(CAP, "end_with_test"):
            result = self._public_start(launches, refuse=True, arm_callback=arm)
        self.assertEqual(len(launches), 1)
        self.assertEqual((seen[-1].get("reason"), seen[-1].get("required_action"), seen[-1].get("launch_reason")),
                         ("replacement-launch-not-started", "resume-later", "admission-busy"), result)
        self.assertEqual((result["state"], result["required_action"], result["auto_resume"]["cause"]),
                         ("waiting-capacity", "wait-for-auto-resume", "launch-not-started"))
        self.assertTrue(Path(result["auto_resume"]["record"]).is_file())
        self.assertEqual(result["parent_next"], "end-turn")
        self.assertIn("does not automatically restart", result["next_step"])
        with self._current_capacity(80):
            second = self._public_start(launches, refuse=True)
        self.assertEqual(len(launches), 1, second)
        self.assertEqual(second.get("reason"), "frame-outcome-needs-inspection", second)

    def test_public_start_resumes_released_capacity_once_and_preserves_successful_peer(self):
        before = self.jobs.read_bytes()
        peer = self.rows()["att-peer"][0]
        terminal = self.log_path.read_bytes()
        launches = []
        with self._current_capacity(80):
            result = self._public_start(launches)
            self.assertEqual(result["state"], "preparing", result)
            self.assertEqual(len(launches), 1)
            replacement = next(aid for aid in result["frame_attempts"] if aid != "att-peer")
            self.assertNotEqual(replacement, "att-source")
            self.assertEqual(self.rows()[replacement][1]["harness"], "codex")
            self.assertEqual(self.rows()[replacement][1]["automatic_retry_of"], "att-source")
            replay = self._public_start(launches)
        self.assertEqual(replay["frame_attempts"], result["frame_attempts"])
        self.assertEqual(len(launches), 1)
        self.assertEqual(len(list((R._directory(self.jobs) / "claims").glob("*.json"))), 1)
        self.assertEqual(self.rows()["att-peer"][0], peer)
        self.assertEqual(self.log_path.read_bytes(), terminal)
        self.assertNotEqual(self.jobs.read_bytes(), before)

    def test_capacity_dead_frame_leg_is_replaced_and_decision_waits(self):
        """T4-4: hand-built shape (not a copy) of E4-C4 -- frame-alternative `dead-capacity` with no output,
        a replacement claim but no registry row for it. The claim is re-entered; the decision stays closed."""
        launches = []
        with self._current_capacity(80):
            first = self._public_start(launches, register=False)
            claims = list((R._directory(self.jobs) / "claims").glob("*.json"))
            self.assertEqual(len(claims), 1)                 # claim written, no registry row for its replacement
            claim = R._read(claims[0])
            self.assertNotIn(claim["replacement_attempt_id"], self.rows())
            self.assertNotEqual(first.get("reason"), "frame-outcome-needs-inspection", first)
            self.assertNotIn("frame_interview", first)
            second = self._public_start(launches)
        self.assertEqual([len(launches)], [2])               # the same claim launched again, not a second claim
        self.assertEqual(len(list((R._directory(self.jobs) / "claims").glob("*.json"))), 1)
        self.assertIn(claim["replacement_attempt_id"], self.rows())
        self.assertEqual(second["state"], "preparing", second)
        self.assertNotEqual(second.get("reason"), "frame-outcome-needs-inspection", second)
        for receipt in (first, second):   # one successful brief never opens the decision
            self.assertNotIn("frame_interview", receipt)
            self.assertNotIn("gate", receipt)
            self.assertNotEqual(receipt["state"], "needs-interview")

    def test_public_start_keeps_pinned_limited_frame_waiting_with_reset_without_claim(self):
        import route_authority
        route_authority.record_pin_change(self.route, target="frame", pin={"harness": "claude"},
            by={"harness": "codex", "session_id": "parent"}, source="fixture", tuples=[], candidates=[])
        before = self.jobs.read_bytes()
        hold = {"label": "five-hour", "until_epoch": 4102444800}
        launches = []
        with mock.patch("dispatch_capacity_evidence.harness_hold", return_value=hold):
            result = self._public_start(launches)
        self.assertEqual((result["state"], result["reason"]),
                         ("waiting-capacity", "owner-capacity-wait"), result)
        self.assertEqual(result["retry_at"], "2100-01-01T00:00:00Z")
        self.assertEqual(result["source_attempt_id"], "att-source")
        self.assertEqual(launches, [])
        self.assertEqual(self.jobs.read_bytes(), before)
        self.assertFalse((R._directory(self.jobs) / "claims").exists())

    def test_passive_batch_keeps_capacity_wait_without_claim_after_limit_clears(self):
        before = self.jobs.read_bytes()
        run = mock.Mock(side_effect=AssertionError("passive batch launched a frame"))
        with self._current_capacity(80):
            effective, lineage, attention = R.advance_batch(
                self.jobs, {"att-source", "att-peer"}, run=run)
        self.assertEqual(effective, {"att-source", "att-peer"})
        self.assertEqual(lineage, [])
        self.assertEqual([(item["source_attempt_id"], item["reason"]) for item in attention],
                         [("att-source", "replacement-capacity-wait")])
        self.assertEqual(self.jobs.read_bytes(), before)
        self.assertFalse((R._directory(self.jobs) / "claims").exists())
        run.assert_not_called()

    def test_public_start_keeps_unknown_headroom_waiting_without_claim(self):
        before = self.jobs.read_bytes()
        launches = []
        with self._current_capacity(None):
            result = self._public_start(launches)
        self.assertEqual((result["state"], result["usage_state"]),
                         ("waiting-capacity", "allocation-usage-gate"), result)
        self.assertEqual(result["replacement_attention"][0]["capacity_source"], "unknown:no-fresh-taps")
        self.assertNotIn("retry_at", result)
        self.assertEqual(launches, [])
        self.assertEqual(self.jobs.read_bytes(), before)
        self.assertFalse((R._directory(self.jobs) / "claims").exists())

    def test_closed_row_reuses_exact_capacity_raw_and_successful_peer_without_mutation(self):
        from review_round_cap import logical_round_records
        source_fields_before, source_meta_before = self.rows()["att-source"]
        peer_raw = self.rows()["att-peer"][0]
        terminal_raw = self.log_path.read_bytes()
        rounds_before = [meta["attempt_id"] for _, meta in
                         logical_round_records(list(self.rows().values()), jobs=self.jobs)]
        self.assertEqual(R.death_kind(*self.rows()["att-source"], jobs=self.jobs), "capacity")

        record = self.claim()
        self.assertEqual(self.claim(), record)
        self.assertEqual(record["proof"]["death_kind"], "capacity")
        self.assertNotIn("profile_transition", record)
        self.assertEqual(len(list((R._directory(self.jobs) / "claims").glob("*.json"))), 1)

        command = R._command(self.jobs, record, self.rows()["att-source"][1],
                             R.launch_input(self.jobs, "att-source", self.rows()["att-source"][1]))
        self.assertTrue(command[1].endswith("utilities/dispatch-owner.py"), command)
        self.assertEqual(command[command.index("--route-node") + 1], "frame")
        self.assertEqual(command[command.index("--automatic-retry-of") + 1], "att-source")
        self.assertNotIn("--adapter", command)
        self.assertNotIn("--model-profile", command)  # selector reads the sealed top profile and role
        self.assertEqual(self.route["nodes"][0]["role"], "deep maker")
        self.assertEqual(self.route["nodes"][0]["model_profile"], "top")

        history, candidate, metadata = self._candidate_input(record)
        import route_authority as RA
        self.assertEqual(R.admission(self.jobs, self.jobs.read_text().splitlines(), metadata), record)
        self.assertTrue(self.path.is_relative_to(self.root))
        self.assertTrue(self.jobs.is_relative_to(self.root))
        self.assertTrue(self.log_path.is_relative_to(self.root))
        self.assertEqual(
            [(node["kind"], node["unit"], node["worker_type"], node["dispatch_depth"],
              node["role"], node["model_profile"])
             for node in self.route["nodes"]],
            [("map-worker", "plan/frame", "frame", 1, "deep maker", "top")] * 2)
        self.assertIs(RA._frame_peer_recovery_harness(candidate, history, self.route), True)
        self.assertIsNone(RA.require_recovery_work(
            candidate, history, route=self.route, worker_type="frame"))
        for field, value in (("model_profile", "deep"), ("model_role", "fast reviewer")):
            changed = {**candidate, "resolved": {**candidate["resolved"], field: value}}
            with self.subTest(field=field), self.assertRaises(D.DispatchContractError):
                RA.require_recovery_work(changed, history, route=self.route, worker_type="frame")

        self.assertIs(RA._frame_peer_recovery_harness(
            {**candidate, "route_id": "rt-unrelated"}, history, self.route), False)

        pin_path = RA.pin_changes_path(self.route)
        self.assertTrue(pin_path.is_relative_to(self.root))
        pin_path.parent.mkdir(parents=True, exist_ok=True)
        pin_path.write_text(json.dumps({
            "schema": 1, "route_id": self.route["route_id"],
            "route_hash": self.route["route_hash"], "target": "frame",
            "pin": {"harness": "claude"}, "tuples": [],
        }) + "\n", encoding="utf-8")
        self.assertIs(RA._frame_peer_recovery_harness(candidate, history, self.route), False)
        # An owner pin selects only the owner: moving it to another harness leaves the frame
        # peer reusable (d4: a replacement reads the pin of its own target).
        pin_path.write_text(json.dumps({
            "schema": 1, "route_id": self.route["route_id"],
            "route_hash": self.route["route_hash"], "target": "owner",
            "pin": {"harness": "opencode"}, "tuples": [],
        }) + "\n", encoding="utf-8")
        self.assertEqual(RA.selection_pin_rows(self.route).get("owner"), {"harness": "opencode"})
        self.assertIs(RA._frame_peer_recovery_harness(candidate, history, self.route), True)
        pin_path.unlink()

        def helper_with_peer_variant(name, **changes):
            variant_jobs = self.root / f"jobs-{name}.log"
            variant_lines = []
            for attempt_id in ("att-source", "att-peer"):
                fields, row = self.rows()[attempt_id]
                fields = list(fields)
                row = dict(row)
                if attempt_id == "att-peer":
                    row.update(changes)
                fields[5] = ",".join(f"{key}={value}" for key, value in row.items())
                variant_lines.append("\t".join(fields))
            variant_jobs.write_text("\n".join(variant_lines) + "\n", encoding="utf-8")
            return RA._frame_peer_recovery_harness(
                candidate, {**history, "jobs": str(variant_jobs)}, self.route)

        self.assertIs(helper_with_peer_variant("unsupported-peer", harness="unsupported"), False)
        self.assertIs(helper_with_peer_variant("unsuccessful-peer", failure_class="fail"), False)

        current = self.rows()
        source_fields_after, source_meta_after = current["att-source"]
        self.assertEqual(source_fields_after[:5], source_fields_before[:5])
        for key, value in source_meta_before.items():
            self.assertEqual(source_meta_after.get(key), value, key)
        self.assertLessEqual(set(source_meta_after) - set(source_meta_before), {
            "replacement_family_id", "replacement_attempt_id", "replacement_claim_digest",
            "replacement_ordinal"})
        self.assertEqual(current["att-peer"][0], peer_raw)
        self.assertEqual(self.log_path.read_bytes(), terminal_raw)
        self.assertEqual(len(current), 2)  # no peer row or replacement process was registered
        self.assertEqual([meta["attempt_id"] for _, meta in
                          logical_round_records(list(current.values()), jobs=self.jobs)], rounds_before)

    def test_source_capacity_hold_yields_only_when_the_existing_selector_picks_the_peer(self):
        capacity = R._capacity_reader()
        selected_rows = []
        real_select = capacity.select
        def select(*args, **kwargs):
            selected = real_select(*args, **kwargs)
            selected_rows.append(selected)
            return selected
        with mock.patch("dispatch_capacity_evidence.harness_hold", return_value={"label": "limited"}), \
             mock.patch("dispatch_capacity_evidence.usage_states",
                        return_value={"claude": "limited(now)", "codex": "ok", "opencode": "limited"}), \
             mock.patch("model_config.resolve_config", return_value=({}, "fixture")), \
             mock.patch("model_profile.resolve_profile_values",
                        side_effect=lambda harness, _config, profile: {"model": f"{harness}-{profile}"}), \
             mock.patch.object(R, "_capacity_reader", return_value=capacity), \
             mock.patch.object(capacity, "capacity_report", return_value={
                "scores": {"claude": 0, "codex": 80, "opencode": 0}, "sources": {}}), \
             mock.patch.object(capacity, "select", side_effect=select) as select_call, \
             mock.patch("dispatch_allocation.attempt_counts", return_value={"claude": 0, "codex": 0,
                                                                             "opencode": 0}):
            self.assertIsNone(R._capacity_hold(self.jobs, self.meta, allow_frame_peer=True))
            self.assertEqual(select_call.call_args.args[1]["claude"], "limited(limited)")
            self.assertEqual(selected_rows[0][0], "codex")
            self.assertIsNotNone(R._capacity_hold(self.jobs, self.meta, allow_frame_peer=False))


    def test_peer_precheck_ranks_the_candidates_the_frame_selector_ranks(self):
        """2026-11-29: the pre-check lets the replacement proceed when the ordinary frame
        selector would pick the successful peer. It ranks the selector's candidates: the
        route's sealed evidence, `top` declarations, and the allocation's `owner_order`."""
        capacity = R._capacity_reader()
        base = json.loads(self.path.read_text())
        policy = {"primary": ["claude", "codex", "opencode"], "relief": [], "last_resort": [],
                  "promote_relief_below": 0}
        def hold(evidence, *, declares=("claude", "codex", "opencode"), owner_order=None):
            route = json.loads(json.dumps(base))
            route["dispatch_evidence"] = {"tuples": [{"status": "supported", "child_harness": name}
                                                     for name in evidence]}
            route["dispatch_allocation"] = {"strategy": "balanced", "window": 30, "harness_order":
                ["claude", "codex", "opencode"], "usage_gate_used_percent": 85, **(
                {"owner_order": owner_order} if owner_order else {})}
            for node in route["nodes"]:
                node["harness_policy"] = dict(policy)
            with mock.patch.object(R, "_route", return_value=(None, route)), \
                 mock.patch("dispatch_capacity_evidence.harness_hold", return_value={"label": "limited"}), \
                 mock.patch("dispatch_capacity_evidence.usage_states",
                            return_value={"claude": "ok", "codex": "ok", "opencode": "ok"}), \
                 mock.patch("model_config.resolve_config", return_value=({}, "fixture")), \
                 mock.patch("model_profile.resolve_profile_values",
                            side_effect=lambda harness, _config, profile: {"model": f"{harness}-{profile}"}), \
                 mock.patch("model_profile.declares_runtime_profile", side_effect=lambda h, _p: h in declares), \
                 mock.patch.object(R, "_capacity_reader", return_value=capacity), \
                 mock.patch.object(capacity, "capacity_report", return_value={
                    "scores": {"claude": 80, "codex": 80, "opencode": 80}, "sources": {}}), \
                 mock.patch("dispatch_allocation.attempt_counts",
                            return_value={"claude": 0, "codex": 3, "opencode": 0}):
                return R._capacity_hold(self.jobs, self.meta, allow_frame_peer=True)
        # Recent attempts codex 3 and opencode 0: OpenCode is the one furthest under its share
        # and would win the ranking; the selector never sees it when the sealed evidence leaves
        # it out (a third, unapproved candidate) or it does not declare `top`.
        self.assertIsNone(hold(("claude", "codex")))
        self.assertIsNone(hold(("claude", "codex", "opencode"), declares=("claude", "codex")))
        self.assertIsNotNone(hold(("claude", "codex", "opencode")))
        # The allocation's owner_order is the selector's own preference over the ranked band.
        self.assertIsNone(hold(("claude", "codex", "opencode"), owner_order=["codex", "opencode", "claude"]))
        self.assertIsNotNone(hold(("claude", "codex", "opencode"), owner_order=["opencode", "codex", "claude"]))

    def test_d5_disabled_successful_frame_peer_cannot_release_a_new_capacity_choice(self):
        config=self.root/'d5-frame-policy.yaml'
        config.write_text((R.ROOT/'profiles/dispatch-defaults.yaml').read_text().replace(
            '  enabled: [claude, codex, opencode]','  enabled: [claude, opencode]'))
        capacity=R._capacity_reader()
        before=self.jobs.read_bytes()
        with mock.patch.dict(os.environ,{'DISPATCH_DEFAULTS_CONFIG':str(config)}), \
             mock.patch('dispatch_capacity_evidence.harness_hold',return_value={'label':'limited'}), \
             mock.patch('dispatch_capacity_evidence.usage_states',return_value={'claude':'limited(now)','codex':'ok','opencode':'limited'}), \
             mock.patch('model_config.resolve_config',return_value=({},'fixture')), \
             mock.patch('model_profile.resolve_profile_values',side_effect=lambda h,c,p:{'model':h+'-'+p}), \
             mock.patch.object(R,'_capacity_reader',return_value=capacity), \
             mock.patch.object(capacity,'capacity_report',return_value={'scores':{'claude':0,'codex':99,'opencode':0},'sources':{}}), \
             mock.patch('dispatch_allocation.attempt_counts',return_value={'claude':0,'codex':0,'opencode':0}):
            self.assertIsNotNone(R._capacity_hold(self.jobs,self.meta,allow_frame_peer=True))
        self.assertEqual(self.jobs.read_bytes(),before)

    def test_light_frame_retry_uses_the_light_history_to_find_the_peer(self):
        route = json.loads(self.path.read_text())
        route["dispatch_evidence"] = {"tuples": [
            {"status": "supported", "child_harness": harness}
            for harness in ("claude", "codex", "opencode")
        ]}
        route["dispatch_allocation"].update(
            split_light_history=True, harness_weights={"codex": 0.2},
        )
        for node in route["nodes"]:
            node["harness_policy"] = {
                "primary": ["claude", "codex", "opencode"], "relief": [],
                "last_resort": [], "promote_relief_below": 0,
            }
        history = [("balanced", "codex")] * 30 + [("light", "opencode")]
        with self.jobs.open("a", encoding="utf-8") as stream:
            for i, (profile, harness) in enumerate(history):
                stream.write(f"t\tdone\t/r\t/w\tx{i}\tattempt_schema_version=2,registered_worker=1,"
                             f"attempt_id=att-{i:012d},model_profile={profile},harness={harness}\n")
        capacity = R._capacity_reader()
        with mock.patch.object(R, "_route", return_value=(None, route)), \
             mock.patch.object(R, "_same_role_successful_frame_peer_harness", return_value="codex"), \
             mock.patch("dispatch_capacity_evidence.harness_hold", return_value={"label": "limited"}), \
             mock.patch("dispatch_capacity_evidence.usage_states", return_value={
                 "claude": "ok", "codex": "ok", "opencode": "ok"}), \
             mock.patch("model_config.resolve_config", return_value=({}, "fixture")), \
             mock.patch("model_profile.resolve_profile_values",
                        side_effect=lambda h, _c, p: {"model": f"{h}-{p}"}), \
             mock.patch.object(R, "_capacity_reader", return_value=capacity), \
             mock.patch.object(capacity, "capacity_report", return_value={
                 "scores": {"claude": 0, "codex": 90, "opencode": 90}, "sources": {}}):
            source = {**self.meta, "model_profile": "light"}
            self.assertIsNone(R._capacity_hold(self.jobs, source, allow_frame_peer=True))
            route["dispatch_allocation"].pop("split_light_history")
            self.assertIsNotNone(R._capacity_hold(self.jobs, source, allow_frame_peer=True))

    def test_wrong_raw_identity_auth_runtime_and_non_capacity_results_are_refused(self):
        self.assertIsNone(self.kind(reconcile_reason="terminal-invalid:claude-result-auth"))
        self.assertIsNone(self.kind(note="dead-worker-fail", failure_class="fail"))
        self.assertIsNone(self.kind(note="dead-worker-blocked", failure_class="blocked"))

        wrong_path = self.root / "frame.att-other.claude.jsonl"
        self._native_result()
        self.assertIsNone(self.kind(log_file=str(wrong_path)))
        for status in (401, 503):
            self._native_result(status=status)
            self.assertIsNone(self.kind())
        self.log_path.write_text("not-json\n", encoding="utf-8")
        self.assertIsNone(self.kind())

    def test_live_or_unknown_process_proof_never_creates_a_claim(self):
        for state in ("live", "unverifiable"):
            with self.subTest(state=state), \
                 patch_split(D, "attempt_process_quiescence",
                    return_value=SimpleNamespace(state=state, reason="fixture-" + state)), \
                 self.assertRaises(D.DispatchContractError):
                self.claim()
        self.assertFalse((R._directory(self.jobs) / "claims").exists())


class FrameCapacityFlow:
    """argv -> profile -> route guard -> register -> spawn claim for one adapter, with the real
    guard CLI and transition reader. Guard transport and process spawn are stand-ins; the existing
    source-proof fixture is shared in-process. Each adapter's sd45 suite runs this flow."""

    def __init__(self, wrapper, harness, case):
        self.wrapper, self.harness, self.case = wrapper, harness, case

    def fixture(self, death):
        fx = FrameTopCapacityTest('test_a_frame_rule_top_capacity_death_is_its_own_kind')
        fx.harness = self.harness
        fx.setUp()
        self.case.addCleanup(fx.doCleanups)
        self.case.addCleanup(fx.tmp.cleanup)
        # The earlier minimal route never reached the real launch guard. Seal
        # an actual route and isolate the compiler and guard from the
        # operator's home, artifact root and canonical registry.
        env = mock.patch.dict(os.environ, {
            'AGENT_HOME': str(R.ROOT), 'AGENT_DISPATCH_JOBS': str(fx.jobs),
            'AGENT_ARTIFACT_ROOT': str(fx.root),
        })
        env.start(); fx.addCleanup(env.stop)
        subprocess.run(['git', 'init', '-q', '--initial-branch=frame-fixture', str(fx.root)], check=True)
        subprocess.run(['git', '-C', str(fx.root), '-c', 'user.name=Fixture',
                        '-c', 'user.email=fixture@example.com', 'commit', '--allow-empty',
                        '-qm', 'base'], check=True)
        gate = {'spec_read': {'satisfied': True, 'source': 'fixture'},
                'drift_verdict': 'within-spec', 'workflow_mode': 'tracked',
                'artifact_guard': {'satisfied': True, 'source': 'fixture'}}
        dispatch = {'tuples': [{
            'parent_harness': 'codex', 'parent_transport': 'headless',
            'parent_sandbox': 'workspace-write', 'child_harness': self.harness,
            'launch_authority': 'conductor', 'status': 'supported',
            'probe_source': 'fixture', 'probe_time': '2026-07-16T00:00:00Z',
            'failure_class': '', 'checked_worktree': str(fx.root),
            'failure_scope': 'none', 'codex_command': 'ok', 'retry_on_isolated_worktree': 0,
        }], 'native_subagent': []}
        compiled = D._route_module().compile_route(
            'autopilot-code', 'dev', 'standard', fx.root, fx.root,
            transport='headless', tracking='tracked',
            tracked_gate_evidence=gate, dispatch_evidence=dispatch, slug='frame-fixture')
        fx.route.clear(); fx.route.update(compiled)
        fx.node = next(node for node in fx.route['nodes'] if node['id'] == 'frame')
        fx.bind_fixture_route()
        (R._directory(fx.jobs)/'inputs/att-source.json').unlink()
        if self.harness == 'opencode':
            # Exercise downgrade guards with an explicitly enabled top/deep
            # user table even though the shipped profiles are disabled.
            fx.model_config_path = fx.root/'enabled-models.conf'
            shipped = (R.ROOT/'adapters/opencode/config/models.conf').read_text()
            fx.model_config_path.write_text(shipped.replace('CFG_MODEL_PROFILE_TOP=off',
                'CFG_MODEL_PROFILE_TOP=balanced-deep:xhigh').replace('CFG_MODEL_PROFILE_DEEP=off',
                'CFG_MODEL_PROFILE_DEEP=balanced-deep:xhigh').replace(
                'CFG_MODEL_PROFILE_BALANCED_DEEP=model/opencode-go/muse-ember-1.1:max',
                'CFG_MODEL_PROFILE_BALANCED_DEEP=balanced-deep:xhigh'))
        args = self.args(fx, self.cli(fx, 'att-source', 'top'))
        fx.meta.update(death, model=args.resolved_model_settings['model'],
                       **D.parse_registry_metadata(R.seal_launch_input(args, self.harness, 'the raw task')))
        fx.write(fx.meta)
        return fx

    def cli(self, fx, attempt, profile, *extra):
        return ['--start', '--attempt-id', attempt, '--jobs', str(fx.jobs), '--worktree', str(fx.root),
                '--prompt-text', 'the raw task', '--slug', 'frame-x', '--capability', 'autopilot-code',
                '--capability-mode', 'dev', '--worker-type', 'frame', '--unit', 'plan/frame',
                '--dispatch-depth', '1', '--registered-worker', '1', '--route-file', str(fx.path),
                '--route-id', fx.route['route_id'], '--route-hash', fx.route['route_hash'],
                '--route-node', 'frame', '--model-role', 'deep maker', '--model-profile', profile,
                '--registry-digest', fx.route['registry_digest'],
                '--intensity', fx.route['effective_intensity'],
                '--write-scope', ';'.join(fx.node['write_scope']), *extra]

    def guard(self, fx, args):
        # Execute the guard CLI with the wrapper's exact argv while sharing
        # this fixture's existing source-proof mocks. Do not stub its model or
        # claim validation. Git probes still use real subprocesses.
        path = R.ROOT / 'utilities/worker-route-guard.py'
        spec = importlib.util.spec_from_file_location('frame_capacity_guard', path)
        guard = importlib.util.module_from_spec(spec); spec.loader.exec_module(guard)
        real_run = subprocess.run
        def run(command, *positional, **kwargs):
            if len(command) < 2 or command[1] != str(path):
                return real_run(command, *positional, **kwargs)
            output, errors = io.StringIO(), io.StringIO()
            with mock.patch.object(sys, 'argv', command[1:]), \
                    contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
                code = guard.main()
            return subprocess.CompletedProcess(command, code, output.getvalue(), errors.getvalue())
        # Production has not bound jobs_path at this admission boundary yet.
        jobs_path = vars(args).pop('jobs_path')
        try:
            with mock.patch.object(subprocess, 'run', side_effect=run), \
                    mock.patch('route_authority.completion_gate', return_value=None):
                return self.wrapper.validate_route_record(args)
        finally:
            args.jobs_path = jobs_path

    def args(self, fx, argv):
        args = self.wrapper.parser().parse_args(argv)
        args.replacement_input_argv = list(argv)
        args.jobs_path = Path(args.jobs)
        args.worktree = str(Path(args.worktree).resolve())
        args.artifact_root = str(fx.root)
        args.agent_home = R.ROOT
        args.action = 'start'
        # Read each adapter's shipped whole-file defaults unless this fixture
        # deliberately supplies its own user config; never use the operator's.
        with mock.patch('model_config.user_path', return_value=getattr(fx, 'model_config_path', fx.root/'missing-models.conf')):
            args.resolved_model_settings = self.wrapper.resolve_model_settings(args)
        if self.harness == 'opencode':
            args.opencode_config_content = json.dumps({
                'permissions': [{'action': 'read', 'resource': '*', 'effect': 'allow'}],
                'agents': {},
            })
        return args

    def register(self, fx, args):
        """The row the wrapper would register for these parsed args (its own sealed input included)."""
        meta = {k: v for k, v in fx.meta.items() if k not in ('note', 'failure_class', 'replacement_input_digest')}
        settings = args.resolved_model_settings
        meta.update(attempt_id=args.attempt_id, automatic_retry_of=args.automatic_retry_of or 'att-source',
                    model_profile=settings['profile'], model=settings['model'])
        meta.update(D.parse_registry_metadata(R.seal_launch_input(args, self.harness, 'the raw task')))
        row = 'now\topen\t'+str(fx.root)+'\t'+str(fx.root)+'\tframe\t'+','.join(k+'='+v for k, v in meta.items())
        return D.claim_attempt_row(fx.jobs, args.attempt_id, row, launch=False)

    def spawn(self, fx, attempt):
        spawned = []
        class Spawned(Exception): pass
        def stand_in(_fd):
            spawned.append(attempt); raise Spawned()
        try:
            D.spawn_claimed_attempt(fx.jobs, attempt, parent_binding=None, spawn=stand_in)
        except Spawned:
            pass
        return spawned

    def run(self):
        case = self.case
        fx = self.fixture({'note': 'dead-capacity', 'failure_class': 'capacity'})
        record = fx.claim()
        source = fx.rows()['att-source'][1]
        cmd = R._command(fx.jobs, record, source, R.launch_input(fx.jobs, 'att-source', source))
        case.assertTrue(cmd[1].endswith(f'adapters/{self.harness}/bin/dispatch-headless.py'), cmd[1])
        argv = cmd[2:]
        case.assertEqual(argv[argv.index('--model-profile')+1], 'deep')
        args = self.args(fx, argv)
        case.assertEqual(args.resolved_model_settings['profile'], 'deep')
        import model_profile
        case.assertEqual(model_profile.selection_receipt(args)['profile_selection_source'], 'explicit')
        case.assertNotIn(args.attempt_id, fx.rows())
        # An explicit foreign registry must not borrow the inherited claim.
        other_jobs = fx.root / 'other-state/jobs.log'
        other_jobs.parent.mkdir(); other_jobs.touch()
        wrong_registry = SimpleNamespace(**vars(args)); wrong_registry.jobs = str(other_jobs)
        before = fx.jobs.read_bytes()
        case.assertEqual(self.guard(fx, wrong_registry), 65)
        case.assertEqual(fx.jobs.read_bytes(), before)
        case.assertEqual(self.guard(fx, args), 0)
        case.assertEqual(json.loads(args.route_validation)['status'], 'ok')
        case.assertEqual(json.loads(fx.path.read_text())['route_hash'], record['route_hash'])
        case.assertEqual(fx.node['model_profile'], 'top')
        case.assertTrue(self.register(fx, args))
        row = fx.rows()[args.attempt_id][1]
        case.assertEqual((row['model_profile'], row['replacement_claim_digest']), ('deep', R._digest(record)))
        case.assertEqual(self.spawn(fx, args.attempt_id), [args.attempt_id])   # admitted at spawn, at deep
        # the replacement stops at a limit too: nothing registers, nothing spawns
        fx._die(fx.rows()[args.attempt_id][1], note='dead-capacity', failure_class='capacity', launch_claimed='1')
        _, _, attention = R.advance_batch(fx.jobs, {'att-source'}, authority_check=lambda *_: True)
        case.assertEqual(attention, [])
        with case.assertRaises(D.DispatchContractError) as no_transition:
            R.claim(fx.jobs, args.attempt_id)
        case.assertEqual(no_transition.exception.reason, 'replacement-not-silent-death')
        third = self.args(fx, self.cli(fx, 'att-third', 'deep', '--automatic-retry-of', args.attempt_id))
        with case.assertRaises(D.DispatchContractError) as refused:
            self.register(fx, third)
        case.assertEqual(refused.exception.reason, 'automatic-replacement-exhausted')  # no outgoing claim authorizes it
        case.assertNotIn('att-third', fx.rows())
        with case.assertRaises(D.DispatchContractError) as nothing:   # no row to claim, so no spawn either
            self.spawn(fx, 'att-third')
        case.assertEqual(nothing.exception.reason, 'attempt-row-not-unique')
        case.assertEqual(len(list((R._directory(fx.jobs)/'claims').glob('*.json'))), 1)

    def run_claimless(self):
        """`deep` with no claim: refused by the profile binding, and again by registration."""
        case = self.case
        fx = self.fixture({'note': 'dead-exact-pid', 'failure_class': 'contract'})   # a silent death: no transition
        record = fx.claim()
        case.assertNotIn('profile_transition', record)
        forged = self.cli(fx, record['replacement_attempt_id'], 'deep', '--automatic-retry-of', 'att-source')
        args = self.args(fx, forged)
        import model_profile
        with case.assertRaises(model_profile.ModelProfileError) as refused:
            model_profile.selection_receipt(args)
        case.assertEqual(refused.exception.reason, 'profile-selection-mismatch')
        before = fx.jobs.read_bytes()
        case.assertEqual(self.guard(fx, args), 65)
        case.assertEqual(fx.jobs.read_bytes(), before)
        with case.assertRaises(D.DispatchContractError) as refused:   # even past the wrapper, the registry says no
            self.register(fx, args)
        case.assertEqual(refused.exception.reason, 'replacement-input-tuple-mismatch')
        case.assertNotIn(record['replacement_attempt_id'], fx.rows())

    def run_undeclared_profile(self):
        """Claude/Codex still require an effective user config to opt in to `top`."""
        case = self.case
        fx = self.fixture({'note': 'dead-capacity', 'failure_class': 'capacity'})
        shipped = self.wrapper.ROOT/'adapters'/self.harness/'config/models.conf'
        fx.model_config_path = fx.root/'models-without-top.conf'
        fx.model_config_path.write_text('\n'.join(line for line in shipped.read_text().splitlines()
            if not line.startswith(('CFG_MODEL_PROFILE_TOP=', 'CFG_MODEL_PROFILE_GRANULARITY_TOP=')))+'\n')
        with case.assertRaises(self.wrapper.ModelSelectionError) as refused:
            self.args(fx, self.cli(fx, 'att-unsupported', 'top'))
        case.assertEqual(refused.exception.reason, 'invalid-dispatch-model-profile')
        case.assertIn('does not declare CFG_MODEL_PROFILE_TOP', str(refused.exception))
        case.assertNotIn('att-unsupported', fx.rows())
        case.assertFalse((R._directory(fx.jobs)/'claims').exists())

    def run_opencode_undeclared_profile(self):
        """OpenCode's old whole-file config resolves TOP in memory; launch guards still apply."""
        case = self.case
        case.assertEqual(self.harness, 'opencode')
        fx = self.fixture({'note': 'dead-capacity', 'failure_class': 'capacity'})
        shipped = self.wrapper.ROOT/'adapters/opencode/config/models.conf'
        fx.model_config_path = fx.root/'models-without-top.conf'
        fixture_text = shipped.read_text().replace('CFG_MODEL_PROFILE_DEEP=off',
            'CFG_MODEL_PROFILE_DEEP=balanced-deep:xhigh').replace(
            'CFG_MODEL_PROFILE_BALANCED_DEEP=model/opencode-go/muse-ember-1.1:max',
            'CFG_MODEL_PROFILE_BALANCED_DEEP=balanced-deep:xhigh')
        fx.model_config_path.write_text('\n'.join(line for line in fixture_text.splitlines()
            if not line.startswith(('CFG_MODEL_PROFILE_TOP=', 'CFG_MODEL_PROFILE_GRANULARITY_TOP=')))+'\n')
        config_before, route_before, jobs_before = (
            fx.model_config_path.read_bytes(), fx.path.read_bytes(), fx.jobs.read_bytes())
        args = self.args(fx, self.cli(fx, 'att-undeclared-top', 'top'))
        # Resolve the comparison through the same parser and actual user-file
        # reader, rather than hard-coding the shipped provider/model.
        balanced = self.args(fx, self.cli(fx, 'att-balanced-read', 'balanced-deep'))
        settings = args.resolved_model_settings
        case.assertEqual((settings['profile'], settings['tier'], settings['granularity']),
                         ('top', 'balanced-deep', 'collapsed-top-to-balanced-deep'))
        case.assertEqual((settings['model'], settings['variant']),
                         (balanced.resolved_model_settings['model'], balanced.resolved_model_settings['variant']))
        import model_profile
        case.assertEqual(model_profile.selection_receipt(args)['profile_selection_source'], 'explicit')
        case.assertEqual(self.guard(fx, args), 0)
        case.assertEqual(json.loads(args.route_validation)['status'], 'ok')
        # Resolution alone does not register or authorize a process spawn.
        case.assertNotIn(args.attempt_id, fx.rows())
        with case.assertRaises(D.DispatchContractError) as refused:
            self.spawn(fx, args.attempt_id)
        case.assertEqual(refused.exception.reason, 'attempt-row-not-unique')
        wrong = self.args(fx, self.cli(fx, 'att-wrong-profile', 'deep'))
        case.assertEqual(self.guard(fx, wrong), 65)
        for extra, reason in ((('--model', settings['model'], '--variant', settings['variant']),
                               'model-profile-override-forbidden'),
                              (('--capacity-retry', '1', '--model', settings['model'], '--variant', settings['variant']),
                               'profile-top-override-forbidden')):
            with case.subTest(extra=extra), case.assertRaises(self.wrapper.ModelSelectionError) as refused:
                self.args(fx, self.cli(fx, 'att-forged-model', 'top', *extra))
            case.assertEqual(refused.exception.reason, reason)
        case.assertEqual(fx.model_config_path.read_bytes(), config_before)
        # Explicit invalid TOP remains invalid; absence alone admits collapse.
        fx.model_config_path.write_bytes(config_before + b'CFG_MODEL_PROFILE_TOP=missing:xhigh\n')
        invalid_before = fx.model_config_path.read_bytes()
        with case.assertRaises(self.wrapper.ModelSelectionError) as refused:
            self.args(fx, self.cli(fx, 'att-invalid-top', 'top'))
        case.assertEqual(refused.exception.reason, 'invalid-dispatch-model-profile')
        case.assertIn('names tier', str(refused.exception))
        case.assertEqual(fx.model_config_path.read_bytes(), invalid_before)
        case.assertEqual(fx.path.read_bytes(), route_before)
        case.assertEqual(fx.jobs.read_bytes(), jobs_before)
        case.assertFalse((R._directory(fx.jobs)/'claims').exists())
        # The route-authorized ordinary TOP launch is still admitted through
        # the real registry/spawn guard, using the collapsed model. Capacity
        # replacements and claimless DEEP remain covered by run/run_claimless.
        fx.model_config_path.write_bytes(config_before)
        case.assertTrue(self.register(fx, args))
        row = fx.rows()[args.attempt_id][1]
        case.assertEqual((row['model_profile'], row['model']), ('top', settings['model']))
        case.assertEqual(self.spawn(fx, args.attempt_id), [args.attempt_id])
        case.assertEqual(fx.model_config_path.read_bytes(), config_before)
        case.assertFalse((R._directory(fx.jobs)/'claims').exists())



class NamespaceExtinctDeathProofTest(unittest.TestCase):
    """5th Codex run: a closed row whose recorded namespaces left the host."""

    def row(self, note):
        meta = {'attempt_schema_version': '2', 'dispatch_depth': '2', 'transport': 'headless',
                'execution_surface': 'registered-headless', 'registered_worker': '1',
                'fallback_hop': 'same-harness-headless', 'worker_type': 'stage',
                'attempt_id': 'att-namespace-dead', 'route_id': 'rt-test', 'route_node': 'plan',
                'pid': '464', 'pid_start': '537327887', 'pgid': '464',
                'pid_scope': 'namespace-local', 'pid_observer_ns': 'pid:[4026534323]',
                'pid_ns': 'pid:[4026534323]', 'launch_lifecycle': 'foreground-scoped',
                'note': note, 'failure_class': 'runtime'}
        return ['now', 'done', '/repo', '/repo', 'plan'], meta

    def namespace(self, gone):
        def probe(_metadata, *, host_complete=False):
            if host_complete:
                return D.ProcessGroupObservation('empty')
            return D.ProcessGroupObservation('unverifiable', (), 'observer-namespace-mismatch')
        stack = __import__('contextlib').ExitStack()
        stack.enter_context(patch_split(D, 'namespace_gone', return_value=gone))
        stack.enter_context(patch_split(D, 'attempt_tagged_descendants', side_effect=probe))
        return stack

    def test_dead_namespace_absent_is_a_silent_death_with_an_exact_proof(self):
        fields, meta = self.row('dead-namespace-absent')
        self.assertEqual(R.death_kind(fields, meta), 'silent')
        with self.namespace('extinct'):
            proof = R.death_proof(fields, meta)
        self.assertEqual((proof['state'], proof['reason'], proof['death_kind']),
                         ('quiescent', D.NAMESPACE_EXTINCT_REASON, 'silent'))

    def test_without_proven_extinction_the_receipt_gate_still_holds(self):
        fields, meta = self.row('dead-namespace-absent')
        for gone in ('present', 'unverifiable'):
            with self.subTest(gone=gone), self.namespace(gone), \
                    self.assertRaises(D.DispatchContractError):
                R.death_proof(fields, meta)

    def test_an_interrupted_foreground_worker_is_not_replaced_by_the_runtime(self):
        # The caller stopped it; its next explicit start retries (B2).
        fields, meta = self.row('dead-interrupted')
        self.assertIsNone(R.death_kind(fields, meta))
        with self.namespace('extinct'), self.assertRaises(D.DispatchContractError) as refused:
            R.death_proof(fields, meta)
        self.assertEqual(refused.exception.reason, 'replacement-not-silent-death')


class ObservedRetryLineageTest(unittest.TestCase):
    def setUp(self):
        from uuid import uuid4

        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.jobs = Path(scratch.name) / "jobs.log"
        self.current = "att-" + uuid4().hex
        self.prior = "att-" + uuid4().hex

    def metadata(self, attempt, prior):
        return {"attempt_id": attempt, "replacement_original_attempt_id": prior}

    def row(self, meta):
        metadata = ",".join(f"{key}={value}" for key, value in meta.items())
        return f"now\tdone\t/repo\t/wt\towner\t{metadata}\n"

    def test_gate_release_renews_observation_after_an_observed_predecessor(self):
        older = self.metadata(self.prior, "att-original")
        self.jobs.write_text(self.row(older))
        created = {self.current: "parked", self.prior: R.OBSERVED}
        with mock.patch.object(R, "created_as", side_effect=lambda _jobs, meta: created[meta["attempt_id"]]):
            self.assertFalse(R.observed_retry_spent(self.jobs, self.metadata(self.current, self.prior)))

    def test_missing_predecessor_row_spends_observation(self):
        self.jobs.write_text("")
        with mock.patch.object(R, "created_as", return_value="runtime"):
            self.assertTrue(R.observed_retry_spent(self.jobs, self.metadata(self.current, self.prior)))

    def test_predecessor_cycle_spends_observation(self):
        current = self.metadata(self.current, self.prior)
        self.jobs.write_text(self.row(current) + self.row(self.metadata(self.prior, self.current)))
        with mock.patch.object(R, "created_as", side_effect=["runtime"] * 3):
            self.assertTrue(R.observed_retry_spent(self.jobs, current))


class RegistryRowsTest(unittest.TestCase):
    """Read-only lookups reuse one parse per registry file generation."""

    def test_an_unchanged_registry_is_not_read_again_and_an_append_is_seen(self):
        row = lambda aid: f'2026-10-28T00:00:00Z\topen\th\t/w\ts-{aid}\tattempt_id={aid}\n'
        with tempfile.TemporaryDirectory() as tmp:
            jobs = Path(tmp) / 'jobs.log'
            jobs.write_text(row('att-a'), encoding='utf-8')
            first = R.registry_rows(jobs)
            self.assertEqual(set(first), {'att-a'})
            with mock.patch.object(Path, 'read_text', side_effect=AssertionError('re-read')):
                self.assertIs(R.registry_rows(jobs), first)
            with jobs.open('a', encoding='utf-8') as handle:
                handle.write(row('att-b'))
            self.assertEqual(set(R.registry_rows(jobs)), {'att-a', 'att-b'})

class RegistryRowsSharedViewTest(unittest.TestCase):
    """``registry_rows`` answers from the shared registry view exactly as the text parse did."""

    @staticmethod
    def _row(number, status='done', aid=None):
        return (f'2026-10-28T00:00:00Z\t{status}\th\t/w\ts-{number}\t'
                f'attempt_id={aid or "att-%d" % number},k={number},k={number + 1}\n')

    @staticmethod
    def _oracle(path):
        """The text parse ``registry_rows`` did before it used the shared view."""
        try:
            return R._parse_rows(Path(path).read_text(encoding='utf-8').splitlines())
        except D.DispatchContractError as exc:
            return ('error', exc.reason, exc.args[-1] if exc.args else None)

    @staticmethod
    def _actual(path):
        try:
            return R.registry_rows(path)
        except D.DispatchContractError as exc:
            return ('error', exc.reason, exc.args[-1] if exc.args else None)

    def setUp(self):
        import dispatch_registry_cache as cache
        self.cache = cache
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.jobs = Path(tmp.name) / 'jobs.log'
        cache.clear_cache()
        cache.reset_metrics()
        R._REGISTRY_ROWS_MEMO[:] = [None, None, None]
        patcher = mock.patch.object(cache, '_PARSE_CHUNK_LINES', 3)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(cache.clear_cache)

    def _same(self, data):
        self.jobs.write_bytes(data)
        self.cache.clear_cache()
        got, want = self._actual(self.jobs), self._oracle(self.jobs)
        self.assertEqual(got, want, data)
        if isinstance(want, dict):
            for aid, (fields, meta) in got.items():
                self.assertIs(type(fields), list)
                self.assertIs(type(meta), dict)
        return got

    def test_matches_the_text_parse_on_every_shape(self):
        rows = [self._row(n) for n in range(10)]
        join = lambda items: ''.join(items).encode()
        self._same(join(rows))
        self._same(join(rows) + b'')
        # duplicate inside one segment (rows 1 and 2 share a segment of three)
        dup_inside = list(rows); dup_inside[2] = self._row(2, aid='att-1')
        self.assertEqual(self._same(join(dup_inside))[0:2], ('error', 'replacement-attempt-ambiguous'))
        # duplicate across segments
        dup_across = list(rows); dup_across[7] = self._row(7, aid='att-1')
        self.assertEqual(self._same(join(dup_across))[2], 'att-1')
        # both: the second occurrence that comes first in the file wins
        both = list(rows); both[4] = self._row(4, aid='att-2'); both[8] = self._row(8, aid='att-0')
        self.assertEqual(self._same(join(both))[2], 'att-2')
        both = list(rows); both[1] = self._row(1, aid='att-0'); both[8] = self._row(8, aid='att-5')
        self.assertEqual(self._same(join(both))[2], 'att-0')
        # an unterminated last row is still a row, and still counts for duplicates
        self._same(join(rows) + self._row(10).rstrip('\n').encode())
        tail_dup = self._row(10, aid='att-3').rstrip('\n').encode()
        self.assertEqual(self._same(join(rows) + tail_dup)[2], 'att-3')
        self._same(join(rows) + b'half a row')
        # malformed rows, blank rows, a row without an attempt id
        self._same(join(rows[:4]) + b'\nmalformed\n' + b't\topen\th\t/w\ts\tno_attempt=1\n' + join(rows[4:]))

    def test_other_line_separators_and_invalid_utf8_keep_the_text_path(self):
        rows = ''.join(self._row(n) for n in range(5)).encode()
        self._same(rows.replace(b'att-1', b'att-1\r'))
        self._same(rows + b'\xe2\x80\xa8' + self._row(9).encode())
        self._same(rows + b'x\x0bt\topen\th\t/w\ts\tattempt_id=att-z\n')
        self.jobs.write_bytes(rows + b'\xff\n')
        with self.assertRaises(UnicodeDecodeError):
            R.registry_rows(self.jobs)
        with self.assertRaises(UnicodeDecodeError):
            self._oracle(self.jobs)

    def test_a_rewrite_that_keeps_the_leading_rows_keeps_their_rows(self):
        rows = [self._row(n) for n in range(10)]
        self.jobs.write_text(''.join(rows), encoding='utf-8')
        first = R.registry_rows(self.jobs)
        segments = self.cache.registry_view(self.jobs)._segments
        self.assertGreater(len(segments), 2)
        staged = self.jobs.with_name('jobs.staged')
        rows[8] = self._row(8, 'killed')
        rows.append(self._row(10))
        staged.write_text(''.join(rows), encoding='utf-8')
        os.replace(staged, self.jobs)
        before = self.cache.metrics_snapshot()
        second = R.registry_rows(self.jobs)
        after = self.cache.metrics_snapshot()
        self.assertIsNot(first, second)
        self.assertEqual(after['full_metadata_parses'], before['full_metadata_parses'])
        self.assertEqual(after['prefix_reuses'], before['prefix_reuses'] + 1)
        new_segments = self.cache.registry_view(self.jobs)._segments
        self.assertIs(new_segments[0].replacement_rows, segments[0].replacement_rows)
        self.assertIs(second['att-0'], first['att-0'])           # carried over, not rebuilt
        self.assertEqual(second['att-8'][0][1], 'killed')
        self.assertEqual(second, self._oracle(self.jobs))
        # the segments parsed after the first request were indexed with the parse
        self.assertEqual(after['replacement_segment_builds'], before['replacement_segment_builds'])
        self.assertIs(R.registry_rows(self.jobs), second)

    def test_an_append_through_the_shared_view_is_seen(self):
        self.jobs.write_text(self._row(0), encoding='utf-8')
        first = R.registry_rows(self.jobs)
        with self.jobs.open('a', encoding='utf-8') as handle:
            handle.write(self._row(1))
        second = R.registry_rows(self.jobs)
        self.assertEqual(set(first), {'att-0'})
        self.assertEqual(set(second), {'att-0', 'att-1'})
        self.assertEqual(second, self._oracle(self.jobs))

    def test_segments_built_before_the_first_request_are_indexed_once_on_demand(self):
        with mock.patch.object(self.cache, '_REPLACEMENT_ROWS_DEMAND', False):
            self.jobs.write_text(''.join(self._row(n) for n in range(7)), encoding='utf-8')
            view = self.cache.registry_view(self.jobs)
            self.assertTrue(all(segment.replacement_rows is None for segment in view._segments))
            built = self.cache.metrics_snapshot()['replacement_segment_builds']
            rows = view.replacement_rows()
            self.assertEqual(self.cache.metrics_snapshot()['replacement_segment_builds'],
                             built + len(view._segments))
            view.replacement_rows()
            self.assertEqual(self.cache.metrics_snapshot()['replacement_segment_builds'],
                             built + len(view._segments))
            self.assertEqual(rows[0], self._oracle(self.jobs))


class SuccessorSetsTests(unittest.TestCase):
    """The per-generation successor sets answer exactly what scanning every row answered."""

    @staticmethod
    def _scan_plain(rows, aid):
        return any((meta.get('automatic_retry_of') == aid or meta.get('prior_attempt_id') == aid)
                   and not meta.get('replacement_family_id') for _, meta in rows.values())

    @staticmethod
    def _scan_replaced(rows, aid):
        return any(meta.get('replacement_original_attempt_id') == aid
                   and fields[1] in {'open', 'running', 'done'} for fields, meta in rows.values())

    def test_sets_agree_with_a_scan_of_every_row(self):
        import dispatch_replacement as mod
        rows = {
            'att-a': (['t', 'done'], {'attempt_id': 'att-a'}),
            'att-b': (['t', 'open'], {'attempt_id': 'att-b', 'automatic_retry_of': 'att-a'}),
            'att-c': (['t', 'done'], {'attempt_id': 'att-c', 'prior_attempt_id': 'att-b'}),
            'att-d': (['t', 'open'], {'attempt_id': 'att-d', 'prior_attempt_id': 'att-x',
                                      'replacement_family_id': 'fam'}),
            'att-e': (['t', 'killed'], {'attempt_id': 'att-e', 'replacement_original_attempt_id': 'att-y'}),
            'att-f': (['t', 'running'], {'attempt_id': 'att-f', 'replacement_original_attempt_id': 'att-z'}),
        }
        for aid in ('att-a', 'att-b', 'att-c', 'att-d', 'att-x', 'att-y', 'att-z', 'att-nobody'):
            self.assertEqual(mod._plain_retry_successor(rows, aid), self._scan_plain(rows, aid), aid)
            self.assertEqual(mod._replacement_row_of(rows, aid), self._scan_replaced(rows, aid), aid)
        self.assertTrue(mod._plain_retry_successor(rows, 'att-a'))
        self.assertFalse(mod._plain_retry_successor(rows, 'att-x'))     # only a replacement claim names it
        self.assertTrue(mod._replacement_row_of(rows, 'att-z'))
        self.assertFalse(mod._replacement_row_of(rows, 'att-y'))        # that replacement was killed
        # Another rows object, even an equal one, is scanned on its own; a longer one is not stale.
        longer = dict(rows)
        longer['att-g'] = (['t', 'open'], {'attempt_id': 'att-g', 'automatic_retry_of': 'att-nobody'})
        self.assertTrue(mod._plain_retry_successor(longer, 'att-nobody'))
        self.assertFalse(mod._plain_retry_successor(rows, 'att-nobody'))


class LaterTurnReplacementTest(unittest.TestCase):
    """(다) A one-shot owner's route closed PASS took a later request (`correct --route`), and that turn ended
    without a PASS. Its replacement (the parent's answer to a FAIL, the runtime's observation of a format error)
    continues the turn's own cycle as a unit route's later turn does: the earlier turn's COMPLETE ledger and
    completion marker are that turn's history, not a closed workflow."""

    def setUp(self):
        import workflow_state as WS
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.jobs = self.root / "jobs.log"
        self.jobs.write_text("", encoding="utf-8")
        self.completion = self.root / "completion" / "rt-later"
        self.completion.mkdir(parents=True)
        self.route = {"route_id": "rt-later", "route_hash": "sha256:later", "capability": "autopilot-code",
                      "artifact_root": str(self.root), "cwd": str(self.root), "human_gate_bindings": [],
                      "nodes": [{"id": "one-shot", "depends_on": []}]}
        # Turn 1 ended PASS: its marker and the ledger it completed stay as they were.
        (self.completion / "one-shot.json").write_text(json.dumps(
            {"route_id": "rt-later", "route_hash": "sha256:later", "node_id": "one-shot",
             "attempt_id": "att-turn-1", "sequence": 1, "verdict": "PASS"}), encoding="utf-8")
        ledger = WS.WorkflowLedger("rt-later", "sha256:later", jobs=self.jobs)
        for state in WS.completion_transition_path("CREATED", "COMPLETE"):
            ledger.set_workflow_state(state)

    def snapshot(self, cycle):
        import artifact_producer
        module = SimpleNamespace(completion_dir=lambda route_id, jobs=None: self.completion)
        with patch_split(D, "_route_module", return_value=module), \
                patch_split(D, "gate_currency", side_effect=AssertionError("an earlier turn's marker is not read")), \
                patch_split(artifact_producer, "route_cycle_for", return_value=cycle), \
                patch_split(artifact_producer, "cycle_route_admission", return_value=SimpleNamespace(allow=True)):
            return R._reuse_snapshot(self.jobs, self.route, [])

    def test_a_later_turns_replacement_continues_that_turns_cycle(self):
        later = {"cycle_id": "cyc-turn-2", "producer_id": "prod-turn-2", "state": "open",
                 "continuation_attempt_id": "att-turn-2", "continues_cycle_id": "cyc-turn-1"}
        snapshot = self.snapshot(later)
        self.assertEqual((snapshot["cycle_id"], snapshot["completed"], snapshot["pending"], snapshot["gates"]),
                         ("cyc-turn-2", [], ["one-shot"], []))

    def test_a_sealed_later_turn_takes_no_replacement(self):
        sealed = {"cycle_id": "cyc-turn-2", "producer_id": "prod-turn-2", "state": "sealed",
                  "continuation_attempt_id": "att-turn-2", "continues_cycle_id": "cyc-turn-1"}
        with self.assertRaises(D.DispatchContractError) as caught:
            self.snapshot(sealed)
        self.assertEqual(caught.exception.reason, "replacement-producer-not-open")

    def test_a_finished_workflow_is_refused_once_with_what_to_do_instead(self):
        # The route's own (first) cycle: COMPLETE still takes no replacement, and the refusal says why and what to
        # do next rather than "retry after the launch settles" (the same start refuses the same way every time).
        (self.completion / "one-shot.json").unlink()
        with self.assertRaises(D.DispatchContractError) as caught:
            self.snapshot({"cycle_id": "cyc-turn-1", "producer_id": "prod-turn-1", "state": "open"})
        self.assertEqual(caught.exception.reason, "replacement-workflow-not-open")
        self.assertIn("already ended (COMPLETE)", caught.exception.next_step)
        self.assertIn("running the same start again is refused the same way", caught.exception.next_step)
        self.assertIn("run close_command", caught.exception.next_step)
        # The `next:` line appends a command for each name its step says: resume_command would invite the repeat.
        self.assertNotIn("resume_command", caught.exception.next_step)
        self.assertFalse(getattr(caught.exception, "retry_when", ""))


if __name__=='__main__':unittest.main()
