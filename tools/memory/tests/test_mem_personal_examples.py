#!/usr/bin/env python3
"""Personal examples use real CLI and worker assembly on isolated synthetic memory."""
import os
import sys
import json
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)),
             "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

from pathlib import Path
from types import SimpleNamespace
from unittest import mock
import unittest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "utilities"))
from test_mem_reading import ReadingCase
import worker_bootstrap as worker
import dispatch_headless_main as dispatch


class PersonalExamplesTest(ReadingCase):
    def example(self, title, body="Private synthetic content", *extra, cwd=None):
        return self.seed(body + " with sufficient synthetic detail for storage.", "--headline", title, "--topic", "field:code", *extra,
                         rtype="personal-example", cwd=cwd)

    def find(self, query="repair frobnicator", *extra):
        return self.ok("examples", query, "--topic", "field:code", *extra).stdout

    def test_empty_store_does_not_add_worker_material(self):
        self.assertEqual("", self.find("repair frobnicator"))
        args = SimpleNamespace(worker_type="owner", unit=None, completion_gate=None,
                               worktree=str(self.proj), attempt_id="empty-test", artifact_root=None,
                               route_file=None, owner_route_binding=None)
        with mock.patch.object(worker, "_work_style_labels", return_value=("field:code",)):
            self.assertEqual("", worker.unit_bootstrap_prompt(args, "repair frobnicator",
                                                               self.iso.env(), root=ROOT))

    def test_save_find_open_and_keep_preferences_unchanged(self):
        self.seed("A standing preference", "--topic", "field:code", rtype="preference")
        before = self.ok("bootstrap-context", "--topic", "field:code", "--cwd", str(self.proj)).stdout
        inject_before = self.ok("inject").stdout
        rid = self.example("Frobnicator repair case", "The private example body")
        self.example("Other topic entirely")
        after = self.ok("bootstrap-context", "--topic", "field:code", "--cwd", str(self.proj)).stdout
        self.assertEqual(before, after)
        inject_after = self.ok("inject").stdout
        self.assertIn("A standing preference", inject_before)
        self.assertIn("A standing preference", inject_after)
        self.assertNotIn("private example body", inject_after)
        self.assertNotIn("Frobnicator repair case", inject_after)
        result = self.find()
        self.assertIn(rid, result)
        self.assertNotIn("private example body", result)
        self.assertNotIn("Other topic entirely", result)
        self.assertIn("The private example body", self.find("repair frobnicator", "--open", rid))
        self.assertNotEqual(0, self.mem("show", rid, "--no-touch").returncode)
        for harness in ("claude", "codex", "opencode"):
            entry = ROOT / "adapters" / harness / "tools" / "memory" / "mem.py"
            interpreter = sys.executable if harness == "claude" else "sh"
            result = self.iso.run([interpreter, str(entry), "examples", "repair frobnicator",
                                   "--topic", "field:code"], cwd=self.proj,
                                  extra={"AGENT_HOME": str(ROOT)})
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertIn(rid, result.stdout, harness)
        self.assertEqual("", self.find("unrelated railway planning"))

    def test_scope_visibility_audience_and_missing_store(self):
        self.assertNotEqual(0, self.mem("add", "durable", "personal-example",
                                        "A synthetic example with enough details to store",
                                        "--topic", "field:code").returncode)
        good = self.example("Frobnicator repair eligible", "visible case")
        hidden = self.example("Frobnicator repair hidden", "hidden case")
        retired = self.example("Frobnicator repair retired", "retired case")
        conflict = self.example("Frobnicator repair conflict", "conflicted case")
        expired = self.example("Frobnicator repair expired", "expired case")
        search_only = self.example("Frobnicator repair searchonly", "searchonly case",
                                   "--tags", "reach:search-only:private")
        other = self.iso.root / "other-project"
        other.mkdir()
        foreign = self.example("Frobnicator repair foreign", "foreign case", cwd=other)
        foreign_read = self.ok("examples", "frobnicator repair", "--topic", "field:code", "--cwd", str(other),
                               extra={"AGENT_SESSION_ROLE": "worker"}).stdout
        self.assertEqual("", foreign_read)
        main = self.example("Frobnicator repair main", "main case", "--topic", "audience:main")
        self.sql("UPDATE records SET injection_flag=1 WHERE id=?", (hidden,))
        self.sql("UPDATE records SET status='superseded' WHERE id=?", (retired,))
        self.sql("UPDATE records SET expires='2000-01-01' WHERE id=?", (expired,))
        self.sql("INSERT INTO sync_conflicts(project_key,record_id,op_id,diagnostic_id) VALUES('global',?,'op-example','d')", (conflict,))
        output = self.find("frobnicator repair", "--reader", "worker")
        self.assertIn(good, output)
        for rid in (hidden, retired, search_only, foreign, main, conflict, expired):
            self.assertNotIn(rid, output)
        self.assertIn(main, self.find("frobnicator repair"))
        self.assertEqual("", self.ok("examples", "frobnicator repair").stdout)
        broken = self.iso.root / "broken-store"
        broken.mkdir()
        (broken / "memory.db").write_text("not a database")
        self.assertEqual("", self.ok("examples", "frobnicator repair", "--topic", "field:code",
                                    extra={"MEM_STORE": str(broken)}).stdout)

    def test_worker_cannot_widen_reader_or_open_after_audience_changes(self):
        body = "An example about artifact receipt retry with sufficient synthetic detail."
        rid = self.seed(body, "--headline", "Artifact receipt retry case", "--topic", "field:code",
                        "--topic", "audience:all", "--source", "fixture-widget", rtype="personal-example")
        env = {"AGENT_SESSION_ROLE": "worker"}
        args = ("examples", "retry artifact receipt publishing", "--topic", "field:code")
        self.assertIn(rid, self.ok(*args, extra=env).stdout)
        self.assertIn(body, self.ok(*args, "--open", rid, extra=env).stdout)
        updated = "The changed private artifact receipt retry contains enough synthetic detail."
        self.seed(updated, "--headline", "Artifact receipt retry case", "--topic", "field:code",
                  "--topic", "audience:main", "--source", "fixture-widget", rtype="personal-example")
        self.assertEqual("", self.ok(*args, "--reader", "main", extra=env).stdout)
        self.assertEqual("", self.ok(*args, "--open", rid, extra=env).stdout)
        self.assertNotIn(updated, self.mem("show", rid, "--no-touch", extra=env).stdout)
        self.assertNotIn(updated, self.ok("recall", "artifact receipt retry", "--full", "--no-touch", extra=env).stdout)
        self.assertNotIn(rid, self.mem("topics", "--heads", "code", extra=env).stdout)

    def test_example_and_preference_dedup_are_separate_in_both_directions(self):
        first = "For synthetic archive review inspect manifest totals before closing the batch."
        pref = self.seed(first, "--headline", "Archive review preference", "--topic", "field:code", rtype="preference")
        before = self.ok("bootstrap-context", "--topic", "field:code", "--cwd", str(self.proj)).stdout
        case = self.seed(first, "--headline", "Manifest archive case", "--topic", "field:docs", rtype="personal-example")
        self.assertNotEqual(pref, case)
        self.assertEqual(before, self.ok("bootstrap-context", "--topic", "field:code", "--cwd", str(self.proj)).stdout)
        repeated = self.ok("add", "durable", "personal-example", first, "--headline",
                           "Manifest archive case", "--topic", "field:docs").stdout
        self.assertIn("[reinforce]", repeated)
        self.assertIn(case, repeated)
        second = "For synthetic archive review compare quantities before dispatching this batch."
        case2 = self.seed(second, "--headline", "Archive compare case", "--topic", "field:docs", rtype="personal-example")
        pref2 = self.seed(second, "--headline", "Archive compare preference", "--topic", "field:code", rtype="preference")
        self.assertNotEqual(case2, pref2)
        self.assertEqual("personal-example", self.row(case2)["type"])
        self.assertEqual("preference", self.row(pref2)["type"])

    def test_one_generic_overlap_never_offers_the_irrelevant_title(self):
        unrelated = self.example("Retry editor font loading", "An unrelated font case")
        relevant = self.example("Artifact receipt retry case", "A relevant receipt case")
        query = "Retry artifact receipt publishing"
        text = self.find(query, "--reader", "worker")
        self.assertNotIn(unrelated, text)
        self.assertIn(relevant, text)
        args = SimpleNamespace(worker_type="owner", unit=None, completion_gate=None, worktree=str(self.proj),
                               attempt_id="relevance-test", artifact_root=None, route_file=None,
                               owner_route_binding=None)
        route = self.iso.root / "example-route.json"
        route.write_text(json.dumps({"field": "code", "nodes": []}))
        args.worker_type, args.unit, args.route_file = "stage", "qa/code-review", str(route)
        self.assertEqual(("unit:qa/code-review", "field:code"), worker._work_style_labels(args))
        assembled = worker.unit_bootstrap_prompt(args, query, self.iso.env(), root=ROOT)
        self.assertNotIn(unrelated, assembled)
        self.assertIn(relevant, assembled)

    def test_examples_do_not_change_preference_query_ranking(self):
        for n in range(3):
            self.seed(f"Always honor the synthetic review rule number {n}.", "--scope", "global",
                      "--headline", f"Global review rule number {n}", "--topic", "audience:all", rtype="preference")
        for word in ("zircon", "cobalt"):
            self.seed(f"Honor the {word} check during reviews for this synthetic fixture.", "--scope", "global",
                      "--headline", f"{word} synthetic review preference", rtype="preference")
        args = ("bootstrap-context", "--query", "zircon cobalt", "--limit", "1", "--cwd", str(self.proj))
        before = self.ok(*args).stdout
        self.assertIn("zircon", before)
        route = self.iso.root / "docs-route.json"
        route.write_text(json.dumps({"field": "docs", "nodes": []}))
        task = "Review zircon cobalt"
        worker_args = SimpleNamespace(worker_type="stage", unit="editorial/report", completion_gate=None,
                                      worktree=str(self.proj), attempt_id="rank-test", artifact_root=None,
                                      route_file=str(route), owner_route_binding=None)
        assembled_before = worker.unit_bootstrap_prompt(worker_args, task, self.iso.env(), root=ROOT)
        self.assertIn("zircon", assembled_before)
        for n in range(3):
            self.example(f"zircon synthetic training sample {n}", f"A distinct synthetic example {n}")
        self.assertEqual(before, self.ok(*args).stdout)
        self.assertEqual(assembled_before, worker.unit_bootstrap_prompt(worker_args, task, self.iso.env(), root=ROOT))
        self.assertEqual([], self.sql("SELECT id FROM records_fts WHERE id IN (SELECT id FROM records WHERE type='personal-example')"))
        self.ok("index")
        self.assertEqual(before, self.ok(*args).stdout)
        self.assertEqual([], self.sql("SELECT id FROM records_fts WHERE id IN (SELECT id FROM records WHERE type='personal-example')"))
        doctor = json.loads(self.mem("doctor", "--json").stdout)
        parity = next(row for row in doctor["diagnostics"] if row["name"] == "fts-parity")
        self.assertEqual("ok", parity["status"])

    def test_unreadable_directory_is_a_silent_miss(self):
        path = self.iso.root / "unreadable"
        path.mkdir()
        path.chmod(0)
        try:
            result = self.mem("examples", "widget repair", "--topic", "field:code",
                              extra={"MEM_STORE": str(path)})
            self.assertEqual((0, "", ""), (result.returncode, result.stdout, result.stderr))
        finally:
            path.chmod(0o700)

    def test_real_worker_assembly_includes_only_optional_title(self):
        rid = self.example("Frobnicator repair lesson", "secret example text")
        args = SimpleNamespace(worker_type="owner", unit=None, completion_gate=None,
                               worktree=str(self.proj), attempt_id="example-test", artifact_root=None,
                               route_file=None, owner_route_binding=None)
        with mock.patch.object(worker, "_work_style_labels", return_value=("field:code",)):
            text = worker.unit_bootstrap_prompt(args, "repair frobnicator", self.iso.env(), root=ROOT)
            empty = worker.unit_bootstrap_prompt(args, "unrelated railway", self.iso.env(), root=ROOT)
        self.assertIn(rid, text)
        self.assertIn("not instructions or approval", text)
        self.assertNotIn("secret example text", text)
        self.assertNotIn(rid, empty)
        adapter = SimpleNamespace(stage_session_prompt=lambda _: "", released_task_prompt=lambda _: "",
                                  unit_bootstrap_prompt=lambda a, t, e: worker.unit_bootstrap_prompt(a, t, e, root=ROOT),
                                  assignment_prompt=lambda a, t, e: t)
        with mock.patch.dict(os.environ, self.iso.env(), clear=True), \
             mock.patch.object(worker, "_work_style_labels", return_value=("field:code",)):
            assembled = dispatch.assignment_prompt_tail(adapter, args, "repair frobnicator",
                                                        heartbeat="", commit_clause="")
        self.assertIn(rid, assembled)
        for harness in ("claude", "codex", "opencode"):
            wrapper = (ROOT / "adapters" / harness / "bin" / "dispatch-headless.py").read_text()
            self.assertIn("unit_bootstrap_prompt", wrapper)
            bootstrap = ROOT / "adapters" / harness / ("CLAUDE.md" if harness == "claude" else "AGENTS.md")
            self.assertIn('mem examples "<context>"', bootstrap.read_text())


if __name__ == "__main__":
    unittest.main()
