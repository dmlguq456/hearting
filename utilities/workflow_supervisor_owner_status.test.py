#!/usr/bin/env python3
"""Initial owner execution is visible without mutating the route journal."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import importlib.util
import io
import json
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock

spec = importlib.util.spec_from_file_location('owner_status', Path(__file__).with_name('workflow-supervisor.py'))
supervisor = importlib.util.module_from_spec(spec)
spec.loader.exec_module(supervisor)


class OwnerStatusTest(unittest.TestCase):
    def render(self, process='live', status='open', journal='CREATED', extra_rows=()):
        route = {'route_id':'rt-fixture', 'route_hash':'sha256:fixture', 'nodes':[{'id':'one-shot'}]}
        state = {'nodes':{}, 'workflow_state':journal, 'updated_at':None}
        ledger = mock.Mock()
        ledger.read_only_state.return_value = state
        ledger.claims.return_value = []
        rows = [{'time':'now','status':status,'meta':{'attempt_id':'new-owner',
                 'owner_route_id':'rt-fixture','dispatch_depth':'1','worker_type':'owner'}}, *extra_rows]
        with contextlib.ExitStack() as stack:
            for name, value in [('route_module', SimpleNamespace(resolve_route_argument=lambda *a:'route.json')),
                                ('load_route',route),('ledger_for',ledger),('read_armed',{}),
                                ('terminal_gate_state',{}),('_closed_terminal_projection',False),
                                ('read_resource_watches',[]),('resource_children',[]),('ledger_metadata',{}),
                                ('_registry_rows',rows)]:
                stack.enter_context(mock.patch.object(supervisor,name,return_value=value))
            stack.enter_context(mock.patch('dispatch_contract.attempt_process_quiescence',
                return_value=SimpleNamespace(state=process,reason='exact-fixture')))
            out=io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(supervisor.cmd_status(SimpleNamespace(route='route.json',jobs='fixture-jobs',json=True)),0)
        ledger.read_only_state.assert_called_once()
        self.assertEqual(state['nodes'],{})
        return json.loads(out.getvalue())

    def test_late_predecessor_row_does_not_hide_replacement_owner(self):
        def row(attempt,status):
            return {'status':status,'meta':{'attempt_id':attempt,'owner_route_id':'rt-fixture',
                    'dispatch_depth':'1','worker_type':'owner'}}
        with mock.patch.object(supervisor,'_registry_rows',return_value=[row('old','open'),row('new','open'),row('old','done')]), \
             mock.patch('dispatch_contract.attempt_process_quiescence',return_value=SimpleNamespace(state='live',reason='fixture')):
            self.assertEqual(supervisor._status_owner({'route_id':'rt-fixture'},'jobs')['attempt_id'],'new')

    def test_first_owner_running_before_first_journal_event(self):
        result=self.render()
        self.assertEqual(result['workflow_state'],'RUNNING')
        self.assertEqual(result['journal_workflow_state'],'CREATED')
        self.assertEqual(result['owner_attempt_id'],'new-owner')
        self.assertEqual(result['owner']['liveness'],'live')
        self.assertEqual(result['current_stage'],['one-shot'])
        self.assertEqual(result['next_stage'],[])

    def test_a_live_followup_after_complete_reads_running_on_top(self):
        result = self.render(journal='COMPLETE')
        self.assertEqual(result['workflow_state'], 'RUNNING')
        self.assertEqual(result['journal_workflow_state'], 'COMPLETE')
        self.assertEqual(result['derived_workflow_state'], 'CREATED')
        self.assertEqual(result['owner']['liveness'], 'live')
        self.assertEqual(result['current_stage'], ['one-shot'])
        self.assertEqual(result['next_stage'], [])

    def test_missing_observation_does_not_invent_execution(self):
        result=self.render(process='unverifiable')
        self.assertEqual(result['workflow_state'],'CREATED')
        self.assertEqual(result['owner']['liveness'],'unknown')
        self.assertEqual(result['current_stage'],[])

    def test_dead_or_terminal_owner_is_not_projected_as_running(self):
        for process,status in [('quiescent','open'),('live','done')]:
            with self.subTest(process=process,status=status):
                self.assertEqual(self.render(process,status)['workflow_state'],'CREATED')

    def test_status_projects_only_provider_kinds_from_the_exact_terminal_route(self):
        meta = {"route_id": "rt-fixture", "route_hash": "sha256:fixture", "route_node": "review",
                "harness": "codex", "attempt_id": "att-fixture", "provider_failure_kind": "cyberPolicy"}
        rows = [
            {"status": "done", "meta": meta},
            {"status": "done", "meta": {**meta, "route_hash": "sha256:different"}},
            {"status": "open", "meta": meta},
            {"status": "done", "meta": {**meta, "provider_failure_kind": "private-fixture-output"}},
        ]
        self.assertEqual(self.render(extra_rows=rows)["provider_failures"], [
            {"attempt_id": "att-fixture", "node": "review", "harness": "codex",
             "provider_failure_kind": "cyberPolicy"},
        ])

    def test_human_gate_state_survives_live_owner(self):
        self.assertEqual(self.render(journal='BLOCKED_HUMAN_GATE')['workflow_state'],'BLOCKED_HUMAN_GATE')


class MemoryDeliveryStatusTest(unittest.TestCase):
    """`status --memory`: what each attempt's stored prompt carried, why, and the record's state now."""

    def test_the_stored_prompt_names_the_records_why_and_their_state_now(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            store = tmp / "store"
            store.mkdir()
            env = {**os.environ, "MEM_STORE": str(store)}
            mem = str(Path(__file__).resolve().parents[1] / "tools" / "memory" / "mem.py")

            def add(*args):
                done = subprocess.run([sys.executable, mem, "add", *args], cwd=tmp, env=env, check=True,
                                      capture_output=True, text=True)
                return done.stdout.rsplit("→ ", 1)[1].strip()
            old = add("durable", "preference", "STATUS-OLD say it the old way.", "--scope", "global")
            new = add("durable", "preference", "STATUS-NEW say it the new way.", "--scope", "global")
            subprocess.run([sys.executable, mem, "supersede", old, "--by", new], cwd=tmp, env=env, check=True,
                           capture_output=True)
            log = tmp / "logs" / "slug.att-1.claude.jsonl"
            log.parent.mkdir()
            log.with_name("slug.att-1.claude.prompt.txt").write_text(
                "Intro\nUnit bootstrap material (runtime-supplied, read-only reference):\n"
                "- Your user's working style (reference only):\n"
                "# Saved preferences (bodies, read-only reference)\n"
                f"## [durable/preference] {old} (global) · matched: unit:qa/code-review, field:code · direct\n"
                "STATUS-OLD say it the old way.\n"
                "# Also matching, title and ID only (not shown in full; read one with: mem show <id> --no-touch)\n"
                f"- [durable/preference] {new} new way · matched: field:code\n\n"
                "Assignment:\n## [durable/preference] not-a-delivery (global)\n", encoding="utf-8")
            rows = [{"status": "done", "meta": {"attempt_id": "att-1", "route_id": "rt-fixture", "route_node": "execute",
                                                "harness": "claude", "log_file": str(log)}},
                    {"status": "done", "meta": {"attempt_id": "att-2", "route_id": "rt-fixture", "route_node": "test",
                                                "harness": "codex", "log_file": str(tmp / "logs" / "gone.codex.jsonl")}},
                    {"status": "done", "meta": {"attempt_id": "att-3", "route_id": "rt-other", "log_file": str(log)}}]
            with mock.patch.dict(os.environ, {"MEM_STORE": str(store)}):
                report = supervisor._memory_delivery({"route_id": "rt-fixture"}, rows)
                one = supervisor._memory_delivery({"route_id": "rt-fixture"}, rows, attempt="att-2")
        self.assertEqual([entry["attempt_id"] for entry in report], ["att-1", "att-2"])
        first = report[0]["records"]
        self.assertEqual([(item["id"], item["form"]) for item in first], [(old, "body"), (new, "title")])
        self.assertEqual(first[0]["why"], "matched: unit:qa/code-review, field:code · direct")
        self.assertEqual(first[0]["state"], f"superseded by {new}")
        self.assertEqual(first[1]["state"], "active")
        self.assertEqual((report[1]["prompt"], report[1]["records"]), ("prompt-not-kept", []))
        self.assertEqual([entry["attempt_id"] for entry in one], ["att-2"])


if __name__ == '__main__':
    unittest.main()
