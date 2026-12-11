#!/usr/bin/env python3
"""Initial owner execution is visible without mutating the route journal."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import importlib.util
import io
import json
import sqlite3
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

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.store = self.tmp / "store"
        self.store.mkdir()
        self.env = {**os.environ, "MEM_STORE": str(self.store)}
        patcher = mock.patch.dict(os.environ, {"MEM_STORE": str(self.store)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.mem = str(Path(__file__).resolve().parents[1] / "tools" / "memory" / "mem.py")
        sys.path.insert(0, str(Path(self.mem).parent))
        import mem as mem_module   # imported once per process: point its store at this test's
        patcher = mock.patch.object(mem_module, "DB", self.store / "memory.db")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.logs = self.tmp / "logs"
        self.logs.mkdir()

    def mem_run(self, *args):
        return subprocess.run([sys.executable, self.mem, *args], cwd=self.tmp, env=self.env, check=True,
                              capture_output=True, text=True).stdout

    def add(self, body, *extra):
        return self.mem_run("add", "durable", "preference", body, "--scope", "global", *extra).rsplit("→ ", 1)[1].strip()

    def block(self, *flags):
        """The real renderer's output wrapped like a worker prompt."""
        out = self.mem_run("bootstrap-context", "--cwd", str(self.tmp), "--topic", "field:code", *flags)
        return ("Intro\nUnit bootstrap material (runtime-supplied, read-only reference):\n"
                "- Your user's working style (reference only):\n" + out.rstrip("\n") + "\n\n"
                "Assignment:\n## [durable/preference] not-a-delivery (global)\n")

    def prompt(self, name, text, harness="claude"):
        log = self.logs / f"{name}.{harness}.jsonl"
        (self.logs / f"{name}.{harness}.prompt.txt").write_text(text, encoding="utf-8")
        return log

    @staticmethod
    def row(aid, log, route="rt-fixture", harness="claude", **meta):
        return {"status": "done", "meta": {"attempt_id": aid, "route_id": route, "route_node": "execute",
                                           "harness": harness, "log_file": str(log), **meta}}

    def setdb(self, sql, *args):
        con = sqlite3.connect(self.store / "memory.db")
        con.execute(sql, args)
        con.commit()
        con.close()

    def test_the_stored_prompt_names_the_records_why_and_their_state_now(self):
        old = self.add("STATUS-OLD say it the old way.", "--topic", "field:code", "--topic", "unit:qa/code-review")
        new = self.add("STATUS-NEW say it the new way.", "--topic", "field:code")
        self.mem_run("supersede", old, "--by", new)
        keep = self.add("STATUS-KEEP stays as it was.", "--topic", "field:code")
        log = self.prompt("slug.att-1", self.block("--limit", "1"))
        # both kept records and the superseded one are in the block when it was rendered
        text = ("Unit bootstrap material (runtime-supplied, read-only reference):\n# Saved preferences (bodies)\n"
                f"## [durable/preference] {old} (global) · matched: unit:qa/code-review, field:code · direct\n"
                "  STATUS-OLD say it the old way.\n"
                "# Also matching, title and ID only (not shown in full; read one with: mem show <id> --no-touch)\n"
                f"- [durable/preference] {new} new way · matched: field:code\n\nAssignment:\n")
        log = self.prompt("slug.att-1", text)
        rows = [self.row("att-1", log),
                self.row("att-2", self.logs / "gone.codex.jsonl", harness="codex"),
                self.row("att-3", log, route="rt-other"), keep and self.row("att-4", log, launch_outcome="never-launched")]
        report = supervisor._memory_delivery({"route_id": "rt-fixture"}, rows)
        self.assertEqual([entry["attempt_id"] for entry in report], ["att-1", "att-2", "att-4"])
        first = report[0]["records"]
        self.assertEqual([(item["id"], item["form"]) for item in first], [(old, "body"), (new, "title")])
        self.assertEqual(first[0]["why"], "matched: unit:qa/code-review, field:code · direct")
        self.assertTrue(first[0]["state"].startswith(f"superseded by {new}"), first[0]["state"])
        self.assertTrue(first[1]["state"].startswith("active"), first[1]["state"])
        self.assertEqual((report[1]["prompt"], report[1]["records"]), ("prompt-not-kept", []))
        self.assertIs(report[2]["launched"], False)             # prepared, never started: not delivered
        self.assertEqual([e["attempt_id"] for e in supervisor._memory_delivery(
            {"route_id": "rt-fixture"}, rows, attempt="att-2")], ["att-2"])

    def test_body_text_that_looks_like_framing_is_not_read_as_records(self):
        ids = [self.add(f"HEAD{n} The Assignment: heading precedes the details.\n"
                        "## [example/item] sample-id Example item\n- [example/item] sample-id Example title",
                        "--topic", "field:code") for n in range(4)]
        log = self.prompt("slug.att-1", self.block("--limit", "4"))
        report = supervisor._memory_delivery({"route_id": "rt-fixture"}, [self.row("att-1", log)])
        got = [item["id"] for item in report[0]["records"]]
        self.assertEqual(sorted(got), sorted(ids))
        self.assertTrue(all(item["form"] == "body" for item in report[0]["records"]))

    def test_validity_comes_from_the_row_and_a_same_day_rewrite_reads_as_changed(self):
        rid = self.add("STATE-ONE the first wording.", "--topic", "field:code", "--source", "state-src")
        gone = self.add("STATE-TWO expires later.", "--topic", "field:code")
        same = self.add("STATE-THREE never changes.", "--topic", "field:code")
        log = self.prompt("slug.att-1", self.block("--limit", "4"))
        self.add("STATE-ONE the second wording.", "--topic", "field:code", "--source", "state-src")   # same id, same day
        self.setdb("UPDATE records SET expires='2000-01-01' WHERE id=?", gone)
        report = supervisor._memory_delivery({"route_id": "rt-fixture"}, [self.row("att-1", log)])
        states = {item["id"]: item["state"] for item in report[0]["records"]}
        self.assertEqual(states[rid], "active; changed since delivery")
        self.assertEqual(states[gone], "expired; unchanged since delivery")
        self.assertEqual(states[same], "active; unchanged since delivery")

    def test_a_prompt_pruned_between_listing_and_reading_is_that_attempts_result_only(self):
        self.add("PRUNE-ONE a record.", "--topic", "field:code")
        good = self.prompt("slug.att-1", self.block())
        gone = self.prompt("slug.att-2", self.block())
        bad = self.prompt("slug.att-3", self.block())
        (self.logs / "slug.att-2.claude.prompt.txt").unlink()
        (self.logs / "slug.att-3.claude.prompt.txt").chmod(0)
        self.addCleanup(lambda: (self.logs / "slug.att-3.claude.prompt.txt").chmod(0o600))
        rows = [self.row("att-1", good), self.row("att-2", gone), self.row("att-3", bad)]
        report = {entry["attempt_id"]: entry for entry in supervisor._memory_delivery({"route_id": "rt-fixture"}, rows)}
        self.assertEqual(len(report["att-1"]["records"]), 1)
        self.assertEqual(report["att-2"]["prompt"], "prompt-not-kept")
        if os.geteuid() != 0:
            self.assertEqual(report["att-3"]["prompt"], "prompt-unreadable")

    @unittest.skipIf(os.geteuid() == 0, "root can read a mode-zero directory")
    def test_inaccessible_log_directory_leaves_other_attempts_visible(self):
        self.add("A healthy sibling remains visible.", "--topic", "field:code")
        good = self.prompt("slug.healthy", self.block())
        private = self.logs / "inaccessible"
        private.mkdir()
        private.chmod(0)
        self.addCleanup(private.chmod, 0o700)
        rows = [self.row("att-unreadable", private / "slug.claude.jsonl"), self.row("att-healthy", good)]
        bad, healthy = supervisor._memory_delivery({"route_id": "rt-fixture"}, rows)
        self.assertIsNone(bad["launched"])
        self.assertEqual((bad["records"], bad["prompt"]), ([], "prompt-unreadable"))
        self.assertEqual((healthy["prompt"], len(healthy["records"])), ("kept", 1))

    def test_an_attempt_alone_finds_its_route_through_the_command_line(self):
        route = {"route_id": "rt-fixture", "route_hash": "sha256:fixture", "nodes": [{"id": "one-shot"}]}
        self.add("CLI-ONE a record.", "--topic", "field:code")
        log = self.prompt("slug.att-1", self.block())
        rows = [{**self.row("att-1", log), "meta": {**self.row("att-1", log)["meta"], "route_file": "route.json"}}]
        ledger = mock.Mock()
        ledger.read_only_state.return_value = {"nodes": {}, "workflow_state": "CREATED", "updated_at": None}
        ledger.claims.return_value = []
        resolved = []

        def resolve(argument, jobs):
            resolved.append(argument)
            return "route.json"
        with contextlib.ExitStack() as stack:
            for name, value in [("route_module", SimpleNamespace(resolve_route_argument=resolve)),
                                ("load_route", route), ("ledger_for", ledger), ("read_armed", {}),
                                ("terminal_gate_state", {}), ("_closed_terminal_projection", False),
                                ("read_resource_watches", []), ("resource_children", []), ("ledger_metadata", {}),
                                ("_registry_rows", rows)]:
                stack.enter_context(mock.patch.object(supervisor, name, return_value=value))
            stack.enter_context(mock.patch("dispatch_contract.attempt_process_quiescence",
                                           return_value=SimpleNamespace(state="quiescent", reason="fixture")))

            def status(**given):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    supervisor.cmd_status(SimpleNamespace(**{"route": None, "jobs": "j", "json": True, "memory": False,
                                                             "attempt": None, **given}))
                return json.loads(out.getvalue())
            report = status(attempt="att-1")["memory_delivery"]
            self.assertEqual([entry["attempt_id"] for entry in report], ["att-1"])
            self.assertEqual(resolved, ["route.json"])
            self.assertEqual(len(status(route="rt-fixture", attempt="att-1")["memory_delivery"]), 1)
            self.assertEqual(len(status(route="rt-fixture", memory=True)["memory_delivery"]), 1)
            with self.assertRaises(supervisor.SupervisorError):
                status(attempt="att-unknown")
            with self.assertRaises(supervisor.SupervisorError):
                status(route="rt-fixture", attempt="att-unknown")
            with self.assertRaises(supervisor.SupervisorError):
                status()


if __name__ == '__main__':
    unittest.main()
