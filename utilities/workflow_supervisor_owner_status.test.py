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
    def render(self, process='live', status='open', journal='CREATED', extra_rows=(), jobs='fixture-jobs',
               text=False, capability=None, **meta):
        route = {'route_id':'rt-fixture', 'route_hash':'sha256:fixture', 'nodes':[{'id':'one-shot'}]}
        if capability:
            route['capability'] = capability
        state = {'nodes':{}, 'workflow_state':journal, 'updated_at':None}
        ledger = mock.Mock()
        ledger.read_only_state.return_value = state
        ledger.claims.return_value = []
        rows = [{'time':'now','status':status,'meta':{'attempt_id':'new-owner',
                 'owner_route_id':'rt-fixture','dispatch_depth':'1','worker_type':'owner', **meta}}, *extra_rows]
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
                self.assertEqual(supervisor.cmd_status(SimpleNamespace(route='route.json',jobs=jobs,json=not text)),0)
        ledger.read_only_state.assert_called_once()
        self.assertEqual(state['nodes'],{})
        return out.getvalue() if text else json.loads(out.getvalue())

    def test_an_owner_that_never_reached_the_api_shows_its_cause_and_what_is_awaited(self):
        import dispatch_contract
        from dispatch_replacement import NETWORK_WAIT
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            log, arm = root / 'owner.jsonl', root / 'rewake-arms' / 'att-owner.json'
            log.write_text(json.dumps({'type': 'result', 'is_error': True, 'api_error': 'connection_failed',
                'result': "API Error: Can't reach the API server (EAI_AGAIN)"}) + '\n')
            arm.parent.mkdir()
            mine = dispatch_contract.process_launch_identity(os.getpid())
            arm.write_text(json.dumps({'state': 'waiting', 'wait': NETWORK_WAIT,
                                       'holder': [mine['pid'], mine['pid_start'], mine['pid_ns']]}))
            ended = dict(process='quiescent', status='done', jobs=str(root / 'jobs.log'), attempt_id='att-owner',
                         note='dead-runtime-error', failure_class='runtime', harness='claude', log_file=str(log))
            cause = 'Cause for att-owner: network \u2014 its API server could not be reached (EAI_AGAIN).'
            def shown(**changes):
                return [line for line in self.render(text=True, **{**ended, **changes}).splitlines()
                        if line.startswith('cause')]
            self.assertEqual(shown(), [f'cause      {cause} Its replacement starts once the server answers again.'])
            owner = self.render(**ended)['owner']
            self.assertEqual((owner['network_cause'], owner['replacement_waits_for_network']), (cause, True))
            arm.write_text('{"state": "ended"}')           # handed over: nothing will start by itself
            self.assertEqual(shown(), [f'cause      {cause}'])
            self.assertEqual(shown(status='open', process='live'), [])
            self.assertEqual(shown(failure_class='pass', note='completed-marker'), [])
            log.write_text('{"type": "result", "is_error": true, "api_error_status": 529, "result": "overloaded"}\n')
            self.assertEqual(shown(), [])

    def test_late_predecessor_row_does_not_hide_replacement_owner(self):
        def row(attempt,status):
            return {'status':status,'meta':{'attempt_id':attempt,'owner_route_id':'rt-fixture',
                    'dispatch_depth':'1','worker_type':'owner'}}
        with mock.patch.object(supervisor,'_registry_rows',return_value=[row('old','open'),row('new','open'),row('old','done')]), \
             mock.patch('dispatch_contract.attempt_process_quiescence',return_value=SimpleNamespace(state='live',reason='fixture')):
            self.assertEqual(supervisor._status_owner({'route_id':'rt-fixture'},'jobs')['attempt_id'],'new')

    def test_status_shows_one_line_for_an_unchanged_failure_continuation(self):
        started = {'state': 'started', 'source_attempt_id': 'att-old', 'replacement_attempt_id': 'att-new'}
        with mock.patch('dispatch_replacement.unchanged_failure_continuation', return_value=started), \
                mock.patch('notice_text.language', return_value='en'):
            status = self.render(capability='autopilot-code')
            shown = self.render(capability='autopilot-code', text=True)
        self.assertEqual(status['owner']['unchanged_failure_continuation'], started)
        self.assertEqual(shown.count('Continued once after FAIL with no source changes.'), 1)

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


WORKER_MARKERS = ("AGENT_SESSION_ROLE", "AGENT_DISPATCH_CHILD", "AGENT_DISPATCH_DEPTH", "FLEET_TITLE_REFRESH",
                  "MEM_DISTILL")


class MemoryDeliveryStatusTest(unittest.TestCase):
    """`status --memory`: what each attempt's stored prompt carried, why, and the record's state now."""

    ROUTE_ID = "rt-1111111111111111"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.store = self.tmp / "store"
        self.store.mkdir()
        self.work = self.tmp / "work"
        self.work.mkdir()
        patcher = mock.patch.dict(os.environ, {"MEM_STORE": str(self.store)})
        patcher.start()
        self.addCleanup(patcher.stop)
        for key in [k for k in os.environ if k in WORKER_MARKERS or k.startswith("OPENCODE_DISPATCH")]:
            os.environ.pop(key)   # the person's (main session's) reader; restored on cleanup
        self.env = {**os.environ, "MEM_STORE": str(self.store)}
        self.mem = str(Path(__file__).resolve().parents[1] / "tools" / "memory" / "mem.py")
        sys.path.insert(0, str(Path(self.mem).parent))
        import mem as mem_module   # imported once per process: point its store at this test's
        patcher = mock.patch.object(mem_module, "DB", self.store / "memory.db")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.logs = self.tmp / "dispatch" / "logs"
        self.logs.mkdir(parents=True)
        self.route_file = self.tmp / "route.json"
        self.route_file.write_text(json.dumps({"route_id": self.ROUTE_ID, "field": "code",
                                               "nodes": [{"id": "impl-review", "dispatch_depth": 2}]}))

    def mem_run(self, *args):
        return subprocess.run([sys.executable, self.mem, *args], cwd=self.work, env=self.env, check=True,
                              capture_output=True, text=True).stdout

    def add(self, body, *extra):
        return self.mem_run("add", "durable", "preference", body, "--scope", "global", *extra).rsplit("→ ", 1)[1].strip()

    def section(self, aid="att-1"):
        """The bootstrap section the real assembly writes for a code review worker of this route."""
        import worker_bootstrap as WB
        args = SimpleNamespace(worker_type="review", unit="qa/code-review", route_file=str(self.route_file),
                               owner_route_binding=None, worktree=str(self.work), completion_gate=None,
                               artifact_root=str(self.tmp), attempt_id=aid)
        return WB.unit_bootstrap_prompt(args, "review the change", dict(os.environ))

    def block(self, aid="att-1", before="Intro\n"):
        return before + self.section(aid) + "Assignment:\nreview the change\n"

    def prompt(self, name, text, harness="claude"):
        log = self.logs / f"{name}.{harness}.jsonl"
        (self.logs / f"{name}.{harness}.prompt.txt").write_text(text, encoding="utf-8")
        return log

    def row(self, aid, log, route=None, harness="claude", **meta):
        return {"status": "done", "worktree": str(self.work),
                "meta": {"attempt_id": aid, "route_id": route or self.ROUTE_ID, "route_node": "impl-review",
                         "worker_type": "review", "unit": "qa/code-review", "harness": harness,
                         "log_file": str(log), "launch_started": "1", **meta}}

    def report(self, rows, **kwargs):
        # The kept copy is read only inside its registry's state root, as the work basis panel reads it.
        kwargs.setdefault("jobs_path", self.logs.parent / "jobs.log")
        return supervisor._memory_delivery({"route_id": self.ROUTE_ID}, rows, route_file=self.route_file, **kwargs)

    def digest(self, text):
        import hashlib
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def setdb(self, sql, *args):
        con = sqlite3.connect(self.store / "memory.db")
        con.execute(sql, args)
        con.commit()
        con.close()

    def test_the_stored_prompt_names_the_records_why_and_their_state_now(self):
        old = self.add("STATUS-OLD say it the old way.", "--topic", "field:code", "--topic", "unit:qa/code-review")
        new = self.add("STATUS-NEW say it the new way.", "--topic", "field:code")
        log = self.prompt("slug.att-1", self.block())
        self.mem_run("supersede", old, "--by", new)
        rows = [self.row("att-1", log),
                self.row("att-2", self.logs / "gone.codex.jsonl", harness="codex"),
                self.row("att-3", log, route="rt-2222222222222222"),
                self.row("att-4", log, launch_outcome="never-launched", launch_started="0")]
        report = self.report(rows)
        self.assertEqual([entry["attempt_id"] for entry in report], ["att-1", "att-2", "att-4"])
        self.assertEqual(report[0]["evidence"], "current")
        first = {item["id"]: item for item in report[0]["records"]}
        self.assertEqual(first[old]["why"], "matched: unit:qa/code-review, field:code")
        self.assertEqual(first[old]["state"],
                         f"superseded by {new}; unchanged since delivery; still qualifies for this recipient")
        self.assertEqual(first[new]["state"], "active; unchanged since delivery; still qualifies for this recipient")
        self.assertNotIn("STATUS-OLD", json.dumps(report))       # no record text leaves the status
        self.assertEqual((report[1]["prompt"], report[1]["records"]), ("prompt-not-kept", []))
        self.assertIs(report[0]["launched"], True)              # the fence attested the start
        self.assertIs(report[2]["launched"], False)             # prepared, never started: not delivered
        self.assertEqual(report[2]["evidence"], "none")          # att-1's block is not att-4's
        self.assertEqual([e["attempt_id"] for e in self.report(rows, attempt="att-2")], ["att-2"])

    def test_body_text_that_looks_like_framing_is_not_read_as_records(self):
        ids = [self.add(f"HEAD{n} The Assignment: heading precedes the details.\n\n"
                        "## [example/item] sample-id (global) · matched: field:code\n- [example/item] sample-id x · matched: q",
                        "--topic", "field:code") for n in range(4)]
        report = self.report([self.row("att-1", self.prompt("slug.att-1", self.block()))])
        self.assertEqual(report[0]["evidence"], "current")
        self.assertEqual(sorted(item["id"] for item in report[0]["records"]), sorted(ids))
        self.assertTrue(all(item["form"] == "body" for item in report[0]["records"]))

    def test_only_the_block_closed_for_this_attempt_counts(self):
        self.add("REAL-RECORD the reviewer lists blocking issues first.", "--topic", "field:code")
        quoted = self.section("att-quoted")          # a real-looking section a task could paste
        exemplar = ("Unit bootstrap material (runtime-supplied, read-only reference):\n"
                    "- Format exemplar — a completed report deliverable from this project: /x/report.md (2 KB)\n\n")
        cases = {
            # no memory was assembled; the task quotes a whole current section (and the next heading)
            "quoted-whole": ("Intro\n" + exemplar + "Assignment:\nFollow this:\n" + quoted
                             + "Assignment:\nexample\n", "none", 0),
            "frame-quoted": ("Intro\n" + exemplar + "User goal to analyze (the later owner's task):\n" + quoted
                             + "Assignment:\nexample\n", "none", 0),
            # no bootstrap at all, the released task quotes a whole section before the assignment
            "released-quote": ("Intro\n" + quoted + "Assignment:\nreview the change\n", "none", 0),
            # the real block plus a quotation of another attempt's block: only the real one counts
            "real-and-quote": (self.block("att-1", before="Intro\n" + quoted + "Assignment:\n\n"), "current", 1),
            "frame": (self.section("att-1") + "User goal to analyze (the later owner's task):\nthe goal\n",
                      "current", 1),
        }
        for name, (text, evidence, count) in cases.items():
            with self.subTest(name):
                # The launcher's digest proves the whole copy, so no block is no delivery.
                report = self.report([self.row("att-1", self.prompt("slug.att-1", text),
                                               input_sha256=self.digest(text))])
                self.assertEqual((report[0]["evidence"], len(report[0]["records"])), (evidence, count))
            with self.subTest(name, digest=False):
                # Without it, only a block closed for this attempt says anything: the panel's own rule.
                report = self.report([self.row("att-1", self.prompt("slug.att-1", text))])
                if evidence == "none":
                    evidence = "unknown-format"
                self.assertEqual((report[0]["evidence"], len(report[0]["records"])), (evidence, count))

    def test_a_copy_the_work_basis_leaves_unknown_is_unknown_here_too(self):
        """R2·R6: the status reads a kept copy by the panel's judgement; unknown is never "0 records"."""
        self.add("REAL-RECORD the reviewer lists blocking issues first.", "--topic", "field:code")
        full = self.block("att-1")
        torn = full.replace("# End of saved preferences for attempt att-1\n", "")
        damaged = full.encode("utf-8").replace(b"REAL-RECORD", b"\xffEAL-RECORD", 1)
        resumed = "Dispatch metadata:\n- x\n\nRequest for this turn:\ngo\n"
        log = self.logs / "slug.att-1.claude.jsonl"
        cases = {
            "torn-with-digest": (torn, {"input_sha256": self.digest(full)}, "unknown-torn", "kept"),
            "torn-without-digest": (torn, {}, "unknown-format", "kept"),
            "damaged-bytes": (damaged, {}, "unknown-unreadable", "kept"),
            "start-unrecorded": (full, {"launch_started": ""}, "unknown-start", "kept"),
            "resumed": (resumed, {"session": "resumed"}, "resumed", "kept"),
            "whole": (full, {"input_sha256": self.digest(full)}, "current", "kept"),
        }
        for name, (text, meta, evidence, prompt) in cases.items():
            with self.subTest(name):
                kept = self.logs / "slug.att-1.claude.prompt.txt"
                kept.write_bytes(text if isinstance(text, bytes) else text.encode("utf-8"))
                report = self.report([self.row("att-1", log, **meta)])
                self.assertEqual((report[0]["evidence"], report[0]["prompt"]), (evidence, prompt))
                lines = supervisor._memory_delivery_lines(report)
                if evidence.startswith("unknown"):
                    self.assertEqual(report[0]["records"], [])
                    self.assertIn("records unknown", lines[0])
                    self.assertNotIn("record(s)", lines[0])
                else:
                    self.assertIn(f"{len(report[0]['records'])} record(s)", lines[0])
                    self.assertEqual(len(report[0]["records"]), 0 if name == "resumed" else 1)

    def test_a_title_carrying_the_reason_words_keeps_the_renderers_reason(self):
        tricky = "Format example · matched: format example"
        for n in range(6):
            self.add(f"TITLE{n} " + "y" * 1700, "--topic", "field:code", "--headline", f"{tricky} {n}")
        report = self.report([self.row("att-1", self.prompt("slug.att-1", self.block("att-1")))])
        titles = [item for item in report[0]["records"] if item["form"] == "title"]
        self.assertTrue(titles)
        for item in report[0]["records"]:
            self.assertEqual(item["why"], "matched: unit:qa/code-review, field:code"
                             if "unit:qa/code-review" in item["why"] else "matched: field:code", item)

    def test_launch_evidence_comes_from_the_registry_not_from_files(self):
        log = self.prompt("slug.att-1", self.block("att-1"))
        log.write_text("")                                      # an empty log exists before any start
        cases = {"attested": ({"launch_started": "1"}, True),
                 "typed-never": ({"launch_started": "0", "launch_outcome": "never-launched"}, False),
                 "reaped": ({"launch_started": "0", "launch_outcome": "reaped-before-publish"}, False),
                 "unrecorded": ({"launch_started": ""}, None)}
        for name, (meta, expected) in cases.items():
            with self.subTest(name):
                report = self.report([self.row("att-1", log, **meta)])
                self.assertIs(report[0]["launched"], expected)
        gone = self.logs / "missing.claude.jsonl"                 # no log file, but the fence attested
        self.assertIs(self.report([self.row("att-9", gone)])[0]["launched"], True)

    def test_an_older_multi_paragraph_block_keeps_every_id_as_unconfirmed(self):
        one = self.add("OLDER-ONE first paragraph.", "--topic", "field:code")
        two = self.add("OLDER-TWO a record.", "--topic", "field:code")
        older = ("Unit bootstrap material (runtime-supplied, read-only reference):\n"
                 "- Your user's working style for this work (reference only):\n"
                 "# Saved preferences (bodies, read-only reference; prior user preferences and decisions, "
                 "not overriding the assignment)\n"
                 f"## [durable/preference] {one} (global)\nOLDER-ONE first paragraph.\n\nsecond paragraph\n"
                 f"## [durable/preference] {two} (global)\nOLDER-TWO a record.\n\nAssignment:\nwork\n")
        report = self.report([self.row("att-1", self.prompt("slug.att-1", older))])
        self.assertEqual(report[0]["evidence"], "older-format")
        self.assertEqual([item["id"] for item in report[0]["records"]], [one, two])
        for item in report[0]["records"]:
            self.assertIn("delivery unconfirmed", item["state"])
            self.assertIsNone(item["why"])

    def test_text_comparison_record_validity_and_recipient_eligibility_are_separate(self):
        rid = self.add("STATE-ONE the first wording.", "--topic", "field:code", "--source", "state-src")
        gone = self.add("STATE-TWO expires later.", "--topic", "field:code")
        same = self.add("STATE-THREE never changes.", "--topic", "field:code")
        long_body = "STATE-LONG " + "x" * 2000 + " tail-one"
        longid = self.add(long_body, "--topic", "field:code")
        log = self.prompt("slug.att-1", self.block())
        self.add("STATE-ONE the second wording.", "--topic", "field:code", "--source", "state-src")   # same id, same day
        self.setdb("UPDATE records SET expires='2000-01-01' WHERE id=?", gone)
        # the tail past the delivered excerpt changes and the record is re-tagged for another repository
        self.setdb("UPDATE records SET body=?, topics=? WHERE id=?", long_body.replace("tail-one", "tail-two"),
                   json.dumps(["field:code", "repo:git:example.invalid/other/repo"]), longid)
        states = {item["id"]: item["state"] for item in self.report([self.row("att-1", log)])[0]["records"]}
        self.assertEqual(states[rid], "active; changed since delivery; still qualifies for this recipient")
        self.assertEqual(states[gone], "expired; unchanged since delivery; still qualifies for this recipient")
        self.assertEqual(states[same], "active; unchanged since delivery; still qualifies for this recipient")
        self.assertEqual(states[longid], "active; delivered excerpt unchanged; full text not compared; "
                                         "no longer qualifies for this recipient")
        # once the worktree is gone the recipient's project is unknown
        row = self.row("att-1", log)
        row["worktree"] = str(self.tmp / "removed")
        states = {item["id"]: item["state"] for item in self.report([row])[0]["records"]}
        self.assertTrue(states[same].endswith("; recipient qualification unknown"), states[same])

    def test_a_new_key_conflict_withholds_future_delivery_and_keeps_the_old_evidence(self):
        old = self.add("Use the first column for dates.", "--topic", "field:code")
        log = self.prompt("slug.att-1", self.block())
        other = self.add("Use the last column for dates.", "--topic", "field:code")
        self.setdb("UPDATE records SET source=? WHERE id IN (?,?)", "pref:synthetic", old, other)
        block = self.section("att-2")
        self.assertNotIn(old, block)
        self.assertNotIn(other, block)
        record, = self.report([self.row("att-1", log)])[0]["records"]
        self.assertEqual(record["id"], old)
        self.assertEqual(record["state"], "withheld (conflicting preference); unchanged since delivery; "
                                          "no longer qualifies for this recipient")
        self.setdb("UPDATE records SET scope='project',cwd_origin=? WHERE id=?",
                   "git:example.invalid/other/project", other)
        block = self.section("att-3")
        self.assertIn(old, block)
        self.assertNotIn(other, block)

    def test_a_prompt_pruned_between_listing_and_reading_is_that_attempts_result_only(self):
        self.add("PRUNE-ONE a record.", "--topic", "field:code")
        good = self.prompt("slug.att-1", self.block("att-1"))
        gone = self.prompt("slug.att-2", self.block("att-2"))
        bad = self.prompt("slug.att-3", self.block("att-3"))
        (self.logs / "slug.att-2.claude.prompt.txt").unlink()
        (self.logs / "slug.att-3.claude.prompt.txt").chmod(0)
        self.addCleanup(lambda: (self.logs / "slug.att-3.claude.prompt.txt").chmod(0o600))
        rows = [self.row("att-1", good), self.row("att-2", gone), self.row("att-3", bad)]
        report = {entry["attempt_id"]: entry for entry in self.report(rows)}
        self.assertEqual(len(report["att-1"]["records"]), 1)
        self.assertEqual(report["att-2"]["prompt"], "prompt-not-kept")
        if os.geteuid() != 0:
            self.assertEqual(report["att-3"]["prompt"], "prompt-unreadable")

    @unittest.skipIf(os.geteuid() == 0, "root can read a mode-zero directory")
    def test_inaccessible_log_directory_leaves_other_attempts_visible(self):
        self.add("A healthy sibling remains visible.", "--topic", "field:code")
        good = self.prompt("slug.healthy", self.block("att-healthy"))
        private = self.logs / "inaccessible"
        private.mkdir()
        private.chmod(0)
        self.addCleanup(private.chmod, 0o700)
        # no fence mark recorded for the unreadable attempt: its start is unknown, whatever the files say
        rows = [self.row("att-unreadable", private / "slug.claude.jsonl", launch_started=""),
                self.row("att-healthy", good)]
        bad, healthy = self.report(rows)
        self.assertIsNone(bad["launched"])
        self.assertEqual((bad["records"], bad["prompt"]), ([], "prompt-unreadable"))
        self.assertEqual((healthy["prompt"], len(healthy["records"])), ("kept", 1))

    def test_an_attempt_alone_resolves_through_the_existing_lookup_even_stale_or_archived(self):
        reports = self.tmp / "reports"
        canonical = reports / ".runtime" / "routes" / f"{self.ROUTE_ID}.json"
        canonical.parent.mkdir(parents=True)
        canonical.write_text(self.route_file.read_text())
        self.add("CLI-ONE a record.", "--topic", "field:code")
        live_log = self.prompt("slug.att-live", self.block("att-live"))
        old_log = self.prompt("slug.att-old", self.block("att-old"))
        other_log = self.prompt("slug.att-other", self.block("att-other"))

        def line(aid, log, route_id, status="done"):
            meta = (f"attempt_id={aid},route_id={route_id},route_file={self.tmp}/moved/{route_id}.json,"
                    f"route_node=impl-review,worker_type=review,unit=qa/code-review,harness=claude,log_file={log},"
                    "launch_started=1")
            return "\t".join(("2026-12-11T00:00:00", status, str(self.work), str(self.work), "slug", meta))
        jobs = self.tmp / "dispatch" / "jobs.log"
        jobs.write_text(line("att-live", live_log, self.ROUTE_ID) + "\n"
                        + line("att-other", other_log, "rt-2222222222222222") + "\n")
        segment = jobs.parent / "archive" / "registry-2026-10"
        segment.mkdir(parents=True)
        (segment / "rows.jsonl").write_text(json.dumps({"raw": line("att-old", old_log, self.ROUTE_ID)}) + "\n")
        route = {"route_id": self.ROUTE_ID, "route_hash": "sha256:fixture", "nodes": [{"id": "impl-review"}]}
        ledger = mock.Mock()
        ledger.read_only_state.return_value = {"nodes": {}, "workflow_state": "CREATED", "updated_at": None}
        ledger.claims.return_value = []
        loaded = []
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ, {"AGENT_ARTIFACT_ROOT": str(reports)}))
            for name, value in [("ledger_for", ledger), ("read_armed", {}),
                                ("terminal_gate_state", {}), ("_closed_terminal_projection", False),
                                ("read_resource_watches", []), ("resource_children", []), ("ledger_metadata", {})]:
                stack.enter_context(mock.patch.object(supervisor, name, return_value=value))
            stack.enter_context(mock.patch.object(supervisor, "load_route",
                                                  side_effect=lambda path: loaded.append(Path(path)) or route))
            stack.enter_context(mock.patch("dispatch_contract.attempt_process_quiescence",
                                           return_value=SimpleNamespace(state="quiescent", reason="fixture")))

            def status(as_json=True, **given):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    supervisor.cmd_status(SimpleNamespace(**{"route": None, "jobs": str(jobs), "json": as_json,
                                                             "memory": False, "attempt": None, **given}))
                return json.loads(out.getvalue()) if as_json else out.getvalue()
            live = status(attempt="att-live")["memory_delivery"]      # the row's recorded route path is stale
            self.assertEqual([(e["attempt_id"], e["prompt"], len(e["records"])) for e in live], [("att-live", "kept", 1)])
            self.assertEqual(loaded[-1].resolve(), canonical.resolve())
            archived = status(attempt="att-old")["memory_delivery"]   # only in the registry archive
            self.assertEqual([(e["attempt_id"], len(e["records"])) for e in archived], [("att-old", 1)])
            self.assertIn("evidence current", status(as_json=False, route=self.ROUTE_ID, memory=True))
            self.assertEqual(len(status(route=self.ROUTE_ID, attempt="att-live")["memory_delivery"]), 1)
            for given in ({"attempt": "att-unknown"}, {"route": self.ROUTE_ID, "attempt": "att-unknown"},
                          {"route": self.ROUTE_ID, "attempt": "att-other"}, {}):
                with self.subTest(given=given), self.assertRaises(supervisor.SupervisorError):
                    status(**given)
            # a registered worker keeps the ordinary status; the memory detail is the person's
            for marker in ({"AGENT_SESSION_ROLE": "worker"}, {"AGENT_DISPATCH_CHILD": "1"},
                           {"AGENT_DISPATCH_DEPTH": "2"}, {"AGENT_SESSION_ROLE": "owner"}):
                with self.subTest(marker=marker), mock.patch.dict(os.environ, marker):
                    plain = status(route=self.ROUTE_ID)
                    self.assertNotIn("memory_delivery", plain)
                    self.assertEqual(plain["route_id"], self.ROUTE_ID)
                    for given in ({"route": self.ROUTE_ID, "memory": True}, {"attempt": "att-live"}):
                        with self.assertRaisesRegex(supervisor.SupervisorError, "main-session-only"):
                            status(**given)
                        with self.assertRaises(supervisor.SupervisorError):
                            status(as_json=False, **given)


if __name__ == '__main__':
    unittest.main()
