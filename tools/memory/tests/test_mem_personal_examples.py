#!/usr/bin/env python3
"""Personal examples use real CLI and worker assembly on isolated synthetic memory."""
import os
import sys
import json
import sqlite3
import re
import shlex
import shutil
import subprocess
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
from test_tidy_common_rules import CommonRuleCase, codex, SAID, RULE
import worker_bootstrap as worker
import dispatch_headless_main as dispatch
import tidy_decisions


class LegacyExamplesFixture(ReadingCase):
    """Seed old records directly, including titles the current writer would reject."""
    def seed(self, body, *flags, tier="durable", rtype="decision", cwd=None):
        if rtype != "personal-example":
            return super().seed(body, *flags, tier=tier, rtype=rtype, cwd=cwd)
        code = """import argparse, json, sys
sys.path.insert(0, sys.argv[1])
import mem
p = argparse.ArgumentParser()
p.add_argument('--headline'); p.add_argument('--topic', action='append'); p.add_argument('--alias', action='append')
p.add_argument('--entity', action='append'); p.add_argument('--tags', default=''); p.add_argument('--source')
p.add_argument('--scope', default='project')
a = p.parse_args(json.loads(sys.argv[4]))
mem.write_record(sys.argv[2], a.scope, 'personal-example', sys.argv[3], headline=a.headline,
                 topics=a.topic, aliases=a.alias, entities=a.entity, tags=a.tags.split(','), source=a.source)
"""
        result = self.iso.run([sys.executable, "-c", code, str(ROOT / "tools/memory"), tier, body,
                               json.dumps(flags)], cwd=cwd or self.proj)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        import re
        match = re.search(r"→ (\S+)", result.stdout)
        self.assertIsNotNone(match, result.stdout + result.stderr)
        return match.group(1)


class PersonalExamplesTest(LegacyExamplesFixture):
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
        self.assertIn("The private example body", self.ok("show", rid, "--no-touch").stdout)
        for harness in ("claude", "codex", "opencode"):
            entry = ROOT / "adapters" / harness / "tools" / "memory" / "mem.py"
            interpreter = sys.executable if harness == "claude" else "sh"
            result = self.iso.run([interpreter, str(entry), "examples", "repair frobnicator",
                                   "--topic", "field:code"], cwd=self.proj)
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertIn(rid, result.stdout, harness)
        self.assertEqual("", self.find("unrelated railway planning"))

    def test_worker_reads_examples_only_within_the_remaining_byte_budget(self):
        self.seed("Keep the saved preference first.", "--topic", "field:code", rtype="preference")
        rid = self.example("Synthetic event manifest", "Private example text")
        command = [sys.executable, ROOT / "tools/memory/mem.py", "bootstrap-context",
                   "--topic", "field:code", "--cwd", self.proj]
        plain = self.iso.run(command, cwd=self.proj)
        self.assertIn("Keep the saved preference first.", plain.stdout)
        mixed = self.iso.run([*command, "--examples-stdin"], input="event manifest", cwd=self.proj)
        rules, _, titles = mixed.stdout.partition("\0")
        self.assertEqual(rules, plain.stdout.rstrip("\n"))
        self.assertIn(rid, titles)
        self.assertNotIn("Private example text", mixed.stdout)
        tight = [*command, "--max-bytes", str(len(plain.stdout.encode()))]
        base = self.iso.run(tight, cwd=self.proj)
        limited = self.iso.run([*tight, "--examples-stdin"], input="event manifest", cwd=self.proj)
        self.assertEqual(limited.returncode, 0, limited.stderr)
        self.assertEqual(limited.stdout, base.stdout)
        self.assertNotIn(rid, limited.stdout)

    def test_slow_example_lookup_keeps_completed_preferences(self):
        self.seed("Keep sample captions before tables.", "--topic", "field:code", rtype="preference")
        korean = "표 앞에 합성 자료의 설명을 둔다."
        self.seed(korean, "--topic", "field:code", rtype="preference")
        runtime = self.iso.root / "slow-examples"
        entry = runtime / "tools/memory/mem.py"
        entry.parent.mkdir(parents=True)
        # Only the optional lookup stalls. Use the real CLI, worker assembly,
        # child process and timeout with the isolated preference store.
        entry.write_text(
            "import sys, signal\n"
            f"sys.path.insert(0, {str(HERE.parent)!r})\n"
            "import mem\n"
            "def late(*a, **kw):\n"
            "    print('unfinished title', end='', flush=True)\n"
            "    signal.pause()\n"
            "mem.personal_examples = late\n"
            "mem._cli_main()\n")
        route = self.iso.root / "slow-route.json"
        route.write_text(json.dumps({"field": "code", "nodes": []}))
        args = SimpleNamespace(worker_type="stage", unit="qa/code-review", completion_gate=None,
                               worktree=str(self.proj), attempt_id="timeout-test", artifact_root=None,
                               route_file=str(route), owner_route_binding=None)
        for codec in ("utf-8", "euc-kr"):
            with self.subTest(codec=codec):
                env = self.iso.env({"PYTHONIOENCODING": codec})
                task = "Compare print layouts"
                normal = worker.unit_bootstrap_prompt(args, task, env, root=ROOT)
                result = worker.unit_bootstrap_prompt(args, task, env, root=runtime)
                self.assertIn(korean, normal)
                self.assertIn(korean, result)
                self.assertIn("Keep sample captions before tables.", result)
                self.assertNotIn("unfinished title", result)
                self.assertNotIn("\0", result)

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
        unlabelled = self.ok("examples", "frobnicator repair", "--reader", "worker").stdout
        self.assertIn(good, unlabelled)
        for rid in (hidden, retired, search_only, foreign, main, conflict, expired):
            self.assertNotIn(rid, unlabelled)
        self.assertIn("visible case", self.ok("show", good).stdout)
        for rid in (hidden, retired, search_only, foreign, conflict, expired):
            for flags in ((), ("--all",), ("--include-superseded", "--no-touch")):
                shown = self.mem("show", rid, *flags)
                self.assertNotEqual(0, shown.returncode, shown.stdout)
                self.assertNotIn(" case with sufficient", shown.stdout)
        self.assertIn("main case", self.ok("show", main).stdout)
        refused = self.mem("show", main, extra={"AGENT_SESSION_ROLE": "worker"})
        self.assertNotEqual(0, refused.returncode)
        self.assertNotIn("main case", refused.stdout)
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
        self.assertIn('"status": "existing"', repeated)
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

    def test_existing_decision_writer_ignores_same_example(self):
        payload = tidy_decisions.make_payload("Which review layout is preferred?", ["One concise table"],
                                              cwd=str(self.proj))
        body = tidy_decisions.decision_body(payload)
        self.seed(body, "--headline", "Review layout example", "--topic", "field:code",
                  tier="working", rtype="personal-example")
        code = ("import json,sys; from pathlib import Path; "
                "sys.path[:0]=[sys.argv[1],sys.argv[2]]; import mem,tidy_decisions as t; "
                "print(t.write_decision(mem,json.loads(sys.argv[3]))[0])")
        out = self.iso.run([sys.executable, "-c", code, str(ROOT / "tools/memory"),
                            str(ROOT / "utilities"), json.dumps(payload)], cwd=self.proj)
        self.assertEqual(0, out.returncode, out.stderr)
        self.assertEqual("written", out.stdout.strip())

    def test_native_children_cannot_read_main_only_examples(self):
        rid = self.example("Artifact receipt case for the main reader", "An explicitly private synthetic case",
                           "--topic", "audience:main")
        args = ("examples", "Check artifact receipt before publishing", "--topic", "field:code")
        self.assertIn(rid, self.ok(*args).stdout)
        home = self.iso.root / "codex-native"
        home.mkdir()
        with sqlite3.connect(home / "state_1.sqlite") as con:
            con.execute("CREATE TABLE thread_spawn_edges(parent_thread_id,child_thread_id)")
            con.execute("INSERT INTO thread_spawn_edges VALUES ('synthetic-root','synthetic-child')")
        codex_child = {"CODEX_HOME": str(home), "CODEX_THREAD_ID": "synthetic-child"}
        opencode_child = {"OPENCODE_SESSION_ID": "synthetic-child", "OPENCODE_ROOT_SESSION_ID": "synthetic-root"}
        other = self.iso.root / "native-other-project"
        other.mkdir()
        foreign = self.example("Artifact receipt case for a different project", "A foreign synthetic example", cwd=other)
        for harness, env in (("codex", codex_child), ("opencode", opencode_child)):
            entry = ROOT / "adapters" / harness / "tools" / "memory" / "mem.py"
            for flags in ((), ("--reader", "main"), ("--open", rid), ("--cwd", str(other))):
                result = self.iso.run(["sh", str(entry), *args, *flags], cwd=self.proj,
                                      extra=env)
                self.assertEqual((0, "", ""), (result.returncode, result.stdout, result.stderr), harness)
                self.assertNotIn(foreign, result.stdout)

    def test_unknown_codex_root_stays_within_worker_scope(self):
        main = self.example("Artifact receipt main case", "A main only synthetic example", "--topic", "audience:main")
        worker_id = self.example("Artifact receipt worker case", "A worker accessible synthetic example")
        other = self.iso.root / "unreadable-native-other"
        other.mkdir()
        self.example("Artifact receipt foreign case", "A foreign synthetic example", cwd=other)
        home = self.iso.root / "unreadable-codex"
        home.mkdir()
        db = home / "state_1.sqlite"
        with sqlite3.connect(db) as con:
            con.execute("CREATE TABLE threads(id TEXT)")
            con.executemany("INSERT INTO threads VALUES (?)", [("synthetic-root",), ("synthetic-child",)])
            con.execute("CREATE TABLE thread_spawn_edges(parent_thread_id,child_thread_id)")
            con.execute("INSERT INTO thread_spawn_edges VALUES ('synthetic-root','synthetic-child')")
        query = ("examples", "Check artifact receipt before publishing", "--topic", "field:code")
        child = {"CODEX_HOME": str(home), "CODEX_THREAD_ID": "synthetic-child"}
        root = {"CODEX_HOME": str(home), "CODEX_THREAD_ID": "synthetic-root"}
        self.assertIn(main, self.ok(*query, extra=root).stdout)
        for mode in (0o600, 0, 0o600):
            db.chmod(mode)
            try:
                listed = self.ok(*query, extra=child)
                self.assertIn(worker_id, listed.stdout)
                self.assertNotIn(main, listed.stdout)
                self.assertEqual("", self.ok(*query, "--open", main, extra=child).stdout)
                self.assertEqual("", self.ok(*query, "--cwd", str(other), extra=child).stdout)
            finally:
                db.chmod(0o600)

    def test_route_identifier_is_not_content_evidence(self):
        unit = "qa/code-review"
        bad_body = "Unrelated synthetic editor font details that should remain private."
        good_body = "Relevant synthetic event manifest details for this test."
        bad = self.seed(bad_body, "--headline", "qa/code-review: editor font preview",
                        "--topic", "unit:" + unit, rtype="personal-example")
        good = self.seed(good_body, "--headline", "qa/code-review: event manifest verification",
                         "--topic", "unit:" + unit, rtype="personal-example")
        path_bad = self.seed("A separate unrelated editor font occurrence for this test.",
                             "--headline", "roles/units/qa/code-review.md: editor font preview",
                             "--topic", "unit:" + unit, rtype="personal-example")
        route = self.iso.root / "label-route.json"
        route.write_text(json.dumps({"field": "code", "nodes": []}))
        args = SimpleNamespace(worker_type="stage", unit=unit, completion_gate=None,
                               worktree=str(self.proj), attempt_id="label-test", artifact_root=None,
                               route_file=str(route), owner_route_binding=None)
        for prefix in ("", "qa/code-review: ", "unit:qa/code-review: ", "code-review: ",
                       "roles/units/qa/code-review.md: "):
            query = prefix + "Check event manifest before publishing."
            command = ("examples", query, "--topic", "unit:" + unit, "--reader", "worker")
            with self.subTest(prefix=prefix):
                listed = self.ok(*command).stdout
                self.assertNotIn(bad, listed)
                self.assertNotIn(path_bad, listed)
                self.assertIn(good, listed)
                self.assertEqual("", self.ok(*command, "--open", bad).stdout)
                self.assertEqual("", self.ok(*command, "--open", path_bad).stdout)
                self.assertIn(good_body, self.ok(*command, "--open", good).stdout)
                assembled = worker.unit_bootstrap_prompt(args, query, self.iso.env(), root=ROOT)
                self.assertNotIn(bad, assembled)
                self.assertNotIn(path_bad, assembled)
                self.assertIn(good, assembled)

    def test_compound_addition_preserves_independent_content_words(self):
        with_alias = self.example("Artifact receipt filing", "Synthetic filing details", "--alias", "artifact-receipt")
        without_alias = self.example("Artifact receipt filing", "Synthetic validation details")
        route = self.iso.root / "compound-route.json"
        route.write_text(json.dumps({"field": "code", "nodes": []}))
        args = SimpleNamespace(worker_type="stage", unit="qa/code-review", completion_gate=None,
                               worktree=str(self.proj), attempt_id="compound-test", artifact_root=None,
                               route_file=str(route), owner_route_binding=None)
        for query in ("Check artifact receipt before publishing.",
                      "artifact-receipt: Check artifact receipt before publishing.",
                      "Check artifact receipt before publishing via artifact-receipt."):
            with self.subTest(query=query):
                listed = self.find(query, "--reader", "worker")
                self.assertIn(with_alias, listed)
                self.assertIn(without_alias, listed)
                self.assertIn("Synthetic filing details", self.find(query, "--reader", "worker", "--open", with_alias))
                assembled = worker.unit_bootstrap_prompt(args, query, self.iso.env(), root=ROOT)
                self.assertIn(with_alias, assembled)
                self.assertIn(without_alias, assembled)

    def _check_example_selection(self, query, relevant, rejected, topic="field:code"):
        route = self.iso.root / "selection-route.json"
        route.write_text(json.dumps({"field": "code", "nodes": []}))
        unit = topic.removeprefix("unit:") if topic.startswith("unit:") else "qa/code-review"
        args = SimpleNamespace(worker_type="stage", unit=unit, completion_gate=None,
                               worktree=str(self.proj), attempt_id="selection-test", artifact_root=None,
                               route_file=str(route), owner_route_binding=None)
        cmd = ("examples", query, "--topic", topic, "--reader", "worker")
        listed = self.ok(*cmd).stdout
        assembled = worker.unit_bootstrap_prompt(args, query, self.iso.env(), root=ROOT)
        for rid in rejected:
            self.assertNotIn(rid, listed)
            self.assertNotIn(rid, assembled)
            self.assertEqual("", self.ok(*cmd, "--open", rid).stdout)
        for rid, marker in relevant.items():
            self.assertIn(rid, listed)
            self.assertIn(rid, assembled)
            self.assertNotIn(marker, listed + assembled)
            self.assertIn(marker, self.ok(*cmd, "--open", rid).stdout)

    def test_unit_document_suffix_and_emphasis_do_not_supply_evidence(self):
        topic = "unit:qa/code-review"
        def add(title, marker):
            return self.seed("Synthetic private note: " + marker, "--headline", title,
                             "--topic", topic, rtype="personal-example")
        wrong = [add("_qa/code-review.md_: editor font preview", "font preview note"),
                 add("qa/code-review.md: Compare editor font settings", "settings note")]
        right = add("qa/code-review.md: event manifest checks", "manifest note")
        for text in ("_qa/code-review.md_: Check event manifest before publishing.",
                     "qa/code-review.md: Compare event manifest before publishing.",
                     "**unit:qa/code-review.md**: Compare event manifest before publishing."):
            with self.subTest(text=text):
                self._check_example_selection(text, {right: "manifest note"}, wrong, topic)

    def test_a_shared_constituent_counts_once_across_compounds(self):
        wrong = self.example("Invoice-font invoice-layout in the editor", "private font details")
        right = self.example("Invoice export archive workflow", "private export details")
        for text in ("Check invoice-export and invoice-archive.", "Check invoice export archive."):
            with self.subTest(text=text):
                self._check_example_selection(text, {right: "private export details"}, [wrong])

    def test_alias_does_not_erase_explicit_fused_word(self):
        alias = self.example("Git and GitHub release notes", "private release note", "--alias", "git-hub")
        plain = self.example("Git and GitHub commit log", "private log note")
        for text in ("Compare Git with GitHub history.", "git-hub: Compare Git with GitHub history.",
                     "Compare Git with GitHub history via git-hub."):
            with self.subTest(text=text):
                self._check_example_selection(text, {alias: "private release note", plain: "private log note"}, [])

    def test_codes_and_quantities_stay_findable(self):
        status = self.example("HTTP status handling", "Private status sample")
        codes = self.example("HTTP-200 HTTP-500", "Private code sample")
        self._check_example_selection("Compare HTTP-200 and HTTP-500 status counts.",
                                      {status: "Private status sample", codes: "Private code sample"}, [])
        cache = self.example('"HTTP-200" (200): proxy caching', "Private caching sample")
        for query in ('Inspect proxy caching for "HTTP-200" (200)', "200（HTTP-200） inspect proxy caching"):
            with self.subTest(query=query):
                self._check_example_selection(query, {cache: "Private caching sample"}, [])
        model = self.example('Screen model S120 (120"): bracket alignment', "Private screen size")
        self._check_example_selection('Check screen S120 (120") installation.', {model: "Private screen size"}, [])

    def test_fused_word_keeps_compound_alias_terms_in_the_same_group(self):
        alias = self.example("OpenTelemetry collector batching", "Private batching note",
                             "--alias", "open-telemetry")
        plain = self.example("Telemetry collector buffering", "Private buffering note")
        for query in ("Inspect telemetry collector defaults.", "Inspect open-telemetry collector defaults.",
                      "OpenTelemetry: Inspect open-telemetry collector defaults."):
            with self.subTest(query=query):
                self._check_example_selection(query, {alias: "Private batching note",
                                                      plain: "Private buffering note"}, [])

    def test_middle_dot_separates_two_independent_words_in_context_and_alias(self):
        dotted = self.example("A first synthetic example", "First synthetic example details",
                              "--alias", "산출물·영수증")
        spaced = self.example("A second synthetic example", "Second synthetic example details",
                              "--alias", "산출물 영수증")
        for query in ("게시 전에 산출물 영수증 검증", "게시 전에 산출물·영수증 검증"):
            with self.subTest(query=query):
                output = self.find(query, "--reader", "worker")
                self.assertIn(dotted, output)
                self.assertIn(spaced, output)
        route = self.iso.root / "middle-dot-route.json"
        route.write_text(json.dumps({"field": "code", "nodes": []}))
        args = SimpleNamespace(worker_type="stage", unit="qa/code-review", completion_gate=None,
                               worktree=str(self.proj), attempt_id="middle-dot-test", artifact_root=None,
                               route_file=str(route), owner_route_binding=None)
        text = worker.unit_bootstrap_prompt(args, "게시 전에 산출물·영수증 검증", self.iso.env(), root=ROOT)
        self.assertIn(dotted, text)
        self.assertIn(spaced, text)

    def test_hyphen_underscore_and_slash_read_like_spaces(self):
        rid = self.example("Artifact-receipt filing", "Synthetic filing details")
        for query in ("artifact_receipt", "artifact/receipt", "check the receipt of each artifact"):
            with self.subTest(query=query):
                self._check_example_selection(query, {rid: "Synthetic filing details"}, [])
        self._check_example_selection("artifact artifact Artifact", {}, [rid])

    def test_late_alias_is_searchable(self):
        aliases = ("bootstrap-context replay for registered worker prompt preparation",
                   "cross-harness assignment owners switch route capability selection",
                   "projection validation follows generation and compares framework templates across shipped adapters",
                   "manifest archive")
        flags = [item for alias in aliases for item in ("--alias", alias)]
        rid = self.example("Stabilize the headless reporting fixtures", "A longer alias synthetic example", *flags)
        self.assertIn(rid, self.find("Check manifest archive totals before moving the bundle"))

    def test_cjk_index_restoration_excludes_examples(self):
        for name in ("청람색", "황토색"):
            self.seed(f"{name}으로 본문을 확인한다. 이 문장은 순위를 재는 합성 시험용이다.",
                      "--headline", f"Synthetic review policy {name}", rtype="preference")
        query = ("recall", "청람 황토", "--json", "--limit", "2", "--no-touch")
        before = [row["id"] for row in json.loads(self.ok(*query).stdout)["results"]]
        self.assertEqual(2, len(before))
        for n in range(3):
            self.example(f"Synthetic color example {n}", f"청람색 합성 시험 사례 {n}의 출력 본문이다.")
        self.ok("index", "--rebuild", extra={"MEM_NO_TRIGRAM": "1"})
        # This ordinary recall is the first default-environment command, so its
        # schema opening itself recreates the CJK index before ranking.
        restored = self.ok("recall", "청람 황토", "--json", "--limit", "2")
        self.assertEqual(before, [row["id"] for row in json.loads(restored.stdout)["results"]])
        self.assertEqual([], self.sql("SELECT id FROM records_cjk WHERE id IN (SELECT id FROM records WHERE type='personal-example')"))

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
            self.assertIn('mem examples "<context>" --topic <label>', bootstrap.read_text())


class PersonalExampleImmediateCliTest(LegacyExamplesFixture):
    def test_default_result_is_one_line_with_exact_multiline_body_and_lookup(self):
        body = ("Synthetic receipt retry preserves the first line.\n    And preserves this second line."
                "\u0085Next line.\u2028The third line.\u2029The final line.")
        title = "Receipt\u2028retry manifest"
        result = self.ok("add", "durable", "personal-example", body,
                         "--headline", title, "--topic", "field:code")
        self.assertEqual(1, len(result.stdout.splitlines()))
        saved = json.loads(result.stdout.removeprefix("[example] "))
        self.assertEqual(body, saved["body"])
        self.assertEqual(title, saved["query"])
        self.assertEqual("project", saved["scope"])
        self.assertEqual(body, self.row(saved["id"])["body"])
        opened = self.ok("examples", saved["query"], "--topic", saved["topics"][0],
                         "--open", saved["id"], "--with-scope")
        self.assertIn(body, opened.stdout)
        self.assertIn("scope: project", opened.stdout)

    def test_compound_title_and_body_are_checked_separately_on_save_and_retry(self):
        title = "Artifact-retry artifact-receipt"
        body = "The artifact was checked again before shipping."
        args = ("add", "durable", "personal-example", "--headline", title,
                "--topic", "field:code", "--", body)
        first = json.loads(self.ok(*args).stdout.removeprefix("[example] "))
        retry = json.loads(self.ok(*args).stdout.removeprefix("[example] "))
        self.assertEqual(("saved", "existing"), (first["status"], retry["status"]))
        self.assertEqual(first["id"], retry["id"])
        for result in (first, retry):
            self.assertEqual(body, result["body"])
            self.assertEqual("project", result["scope"])
            opened = self.ok("examples", result["query"], "--topic", result["topics"][0],
                             "--open", result["id"], "--with-scope")
            self.assertIn(body, opened.stdout)
            self.assertIn("scope: project", opened.stdout)

    def test_retry_matches_context_combining_title_and_body_without_changing_record(self):
        body = "The manifest was checked before shipping and later archived."
        first = self.ok("add", "durable", "personal-example", body, "--headline", "Manifest checksum",
                        "--topic", "field:code")
        original = json.loads(first.stdout.removeprefix("[example] "))
        before = self.snapshot()
        args = ("add", "durable", "personal-example", body, "--headline", "Checksum receipt",
                "--topic", "field:code")
        result = json.loads(self.ok(*args).stdout.removeprefix("[example] "))
        self.assertEqual(("existing", original["id"], body, "project"),
                         (result["status"], result["id"], result["body"], result["scope"]))
        opened = self.ok("examples", result["query"], "--topic", result["topics"][0],
                         "--open", result["id"], "--with-scope")
        self.assertIn(body, opened.stdout)
        self.assertIn("scope: project", opened.stdout)
        self.assertNotEqual(0, self.mem(*args, "--example-context", "Checksum receipt").returncode)
        self.assertEqual(before, self.snapshot())

    def test_default_save_explains_missing_label_and_unsearchable_title(self):
        body = "Synthetic receipt retry compared manifest checksums before publication."
        for extra in (("--headline", "Receipt manifest"),
                      ("--headline", "Code fixture", "--topic", "field:code")):
            result = self.mem("add", "durable", "personal-example", body, *extra)
            self.assertNotEqual(0, result.returncode)
            self.assertIn("two independent search words and a work label", result.stderr)
            self.assertNotIn("[example]", result.stdout)

    def test_exact_repeat_keeps_original_record_and_capsule(self):
        body = "Synthetic receipt retry compared manifest checksums before publication."
        original = self.seed(body, "--headline", "Receipt retry manifest", "--topic", "field:code",
                             rtype="personal-example")
        before = self.row(original)
        result = self.ok("add", "durable", "personal-example", body, "--headline", "Changed title",
                         "--topic", "field:code")
        self.assertIn(original, result.stdout)
        after = self.row(original)
        for field in ("body", "headline", "topics", "scope", "strength"):
            self.assertEqual(before[field], after[field])
        opened = self.ok("examples", "receipt retry manifest", "--topic", "field:code",
                         "--open", original, "--with-scope").stdout
        self.assertIn("scope: project", opened)
        self.assertIn(body, opened)

    def test_same_body_in_distinct_scopes_remains_distinct(self):
        body = "Synthetic receipt retry compared manifest checksums before publication."
        args = ("add", "durable", "personal-example", body, "--headline", "Receipt retry manifest",
                "--topic", "field:code")
        project = self.ok(*args).stdout
        global_out = self.ok(*args, "--scope", "global").stdout
        self.assertNotEqual(project, global_out)
        rows = self.sql("SELECT id, scope FROM records WHERE type='personal-example' AND status='active'")
        self.assertEqual({row[1] for row in rows}, {"project", "global"})
        for rid, scope in rows:
            opened = self.ok("examples", "receipt retry manifest", "--topic", "field:code", "--open", rid,
                             "--with-scope").stdout
            self.assertIn("scope: " + scope, opened)
        other = self.iso.root / "other-immediate-project"
        other.mkdir()
        found = self.ok("examples", "receipt retry manifest", "--topic", "field:code", "--cwd", str(other)).stdout
        self.assertIn(next(rid for rid, scope in rows if scope == "global"), found)
        self.assertNotIn(next(rid for rid, scope in rows if scope == "project"), found)

    def test_exact_example_dedup_preserves_code_whitespace_and_metadata(self):
        first = "def announce_ready(verified):\n    if verified:\n        print('receipt approved')\n        print('release announced')\n"
        second = "def announce_ready(verified):\n    if verified:\n        print('receipt approved')\n    print('release announced')\n"
        args = ("add", "durable", "personal-example", "--headline", "Receipt release control",
                "--topic", "field:code")
        a = self.ok(*args, first).stdout
        b = self.ok(*args, second).stdout
        rows = self.sql("SELECT id, body, headline, topics, strength FROM records WHERE type='personal-example' AND status='active'")
        self.assertEqual(2, len(rows), rows)
        self.assertEqual({first, second}, {row[1] for row in rows})
        original = next(row for row in rows if row[1] == first)
        again = self.ok(*args, first).stdout
        self.assertIn(original[0], a)
        self.assertIn(original[0], again)
        self.assertNotIn(original[0], b)
        self.assertEqual(original, next(row for row in self.sql(
            "SELECT id, body, headline, topics, strength FROM records WHERE type='personal-example' AND status='active'")
            if row[0] == original[0]))

    def test_ordinary_record_dedup_keeps_its_existing_whitespace_behavior(self):
        first = "Synthetic ordinary receipt\n  review keeps the prior behavior."
        second = "Synthetic ordinary receipt review keeps the prior behavior."
        rid = self.seed(first, rtype="decision")
        result = self.ok("add", "durable", "decision", second)
        self.assertIn("[reinforce]", result.stdout)
        self.assertIn(rid, result.stdout)
        self.assertEqual(1, len(self.sql("SELECT id FROM records WHERE type='decision' AND status='active'")))

    def test_new_example_cannot_overwrite_a_different_body_on_id_collision(self):
        from test_tidy_apply import load_fresh_mem
        with self.iso.patched_environ():
            mem = load_fresh_mem("mem_example_exact_collision")
            with mock.patch.object(mem, "default_record_id", return_value="synthetic-fixed-id"):
                a = mem.write_record("durable", "project", "personal-example", "First synthetic receipt keeps its own content.",
                                     headline="Receipt manifest first", topics=["field:code"], preserve_duplicate=True)
                b = mem.write_record("durable", "project", "personal-example", "Second synthetic receipt keeps different content.",
                                     headline="Receipt manifest second", topics=["field:code"], preserve_duplicate=True)
        self.assertNotEqual(a, b)
        self.assertEqual({"First synthetic receipt keeps its own content.", "Second synthetic receipt keeps different content."},
                         {r[0] for r in self.sql("SELECT body FROM records WHERE type='personal-example'")})

    def test_unsearchable_new_title_is_refused_without_a_record(self):
        body = "Synthetic fixture kept generated receipts separate from tracked files."
        result = self.mem("add", "durable", "personal-example", body, "--headline", "Code-review fixture",
                          "--topic", "unit:qa/code-review")
        self.assertNotEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertNotIn("[write]", result.stdout)
        self.assertEqual([], self.sql("SELECT id FROM records WHERE type='personal-example'"))
        field = self.mem("add", "durable", "personal-example", body, "--headline", "Code fixture",
                         "--topic", "field:code")
        self.assertNotEqual(0, field.returncode, field.stdout + field.stderr)
        self.assertEqual([], self.sql("SELECT id FROM records WHERE type='personal-example'"))

    def test_bare_field_cannot_supply_the_second_match_after_indexing(self):
        title = "artifact code"
        body = "A synthetic release retry reconciled the local receipt list."
        for option in ("--alias", "--entity"):
            with self.subTest(option=option):
                attempt = self.mem("add", "durable", "personal-example", body, "--headline", title,
                                   option, "artifact manifest", "--topic", "field:code",
                                   "--example-context", "artifact manifest code")
                self.assertNotEqual(0, attempt.returncode)
                self.assertNotIn("[write]", attempt.stdout)
                self.assertIn("work fields: field:plan", attempt.stderr)
        self.assertEqual([], self.sql("SELECT id FROM records WHERE type='personal-example'"))
        # Only the opt-in writer requires the descriptive title. Legacy reads still work.
        rid = self.seed(body, "--headline", title, "--topic", "field:code", rtype="personal-example")
        self.assertIn(body, self.ok("examples", title, "--topic", "field:code", "--open", rid).stdout)

    def test_ordinary_retry_never_names_a_personal_successor(self):
        body = "Publish the synthetic manifest after verification."
        first = self.seed(body, "--topic", "field:code", rtype="decision")
        middle = self.seed("Publish the verified synthetic manifest with the receipts.", rtype="decision")
        hidden = self.seed("Quartzcanary retained the prior inspection report.",
                           "--headline", "Receipt manifest inspection", "--topic", "field:code",
                           "--tags=reach:search-only:done", rtype="personal-example")
        self.ok("supersede", first, "--by", middle)
        self.assertIn(middle, self.ok("add", "durable", "decision", body, "--topic", "field:code").stderr)
        self.ok("supersede", middle, "--by", hidden)
        self.assertEqual("", self.ok("examples", "Receipt manifest inspection", "--topic", "field:code",
                                     "--open", hidden).stdout)
        for original in (first, middle):
            with self.subTest(original=original):
                retry = self.ok("add", "durable", "decision", self.row(original)["body"])
                self.assertIn("already superseded", retry.stderr)
                for rid in (first, middle, hidden, "quartzcanary"):
                    self.assertNotIn(rid.casefold(), (retry.stdout + retry.stderr).casefold())
                self.assertEqual("superseded", self.row(original)["status"])

    def test_historical_example_retry_does_not_identify_a_hidden_successor(self):
        body = "Synthetic deployment sample retained the staging receipt."
        args = ("--headline", "Staging receipt manifest", "--topic", "field:code", "--topic", "staging-manifest")
        old = self.seed(body, *args, rtype="personal-example")
        hidden = self.seed("Quartzcanary kept an alternate receipt manifest.", *args,
                           "--tags=reach:search-only:done", rtype="personal-example")
        self.ok("supersede", old, "--by", hidden)
        self.assertEqual("", self.ok("examples", "Staging receipt manifest", "--topic", "field:code",
                                     "--open", hidden).stdout)
        ordinary = self.seed("A normal note about staging manifests.", "--topic", "staging-manifest",
                             rtype="decision")
        self.sql("UPDATE records SET injection_flag=1 WHERE id=?", (ordinary,))
        retry = self.mem("add", "durable", "personal-example", body, *args,
                         "--example-context", "unrelated font review")
        self.assertNotEqual(0, retry.returncode)
        self.assertIn("save was not confirmed", retry.stderr)
        for value in (ordinary, old, hidden, "quartzcanary", "[lookup]", "[existing]", "[write]"):
            self.assertNotIn(value.casefold(), (retry.stdout + retry.stderr).casefold())

    def test_reused_example_supplies_only_a_currently_visible_lookup_hint(self):
        body = "Synthetic manifest retry reconciliation kept recorded receipt entries separate."
        first = self.ok("add", "durable", "personal-example", body, "--headline", "Manifest retry reconciliation",
                        "--topic", "field:code").stdout
        import re
        rid = json.loads(first.removeprefix("[example] "))["id"]
        before = self.row(rid)
        again = self.ok("add", "durable", "personal-example", body, "--headline", "Publication digest inspection",
                        "--topic", "field:code", "--example-context",
                        "Inspect manifest retry reconciliation in the current work").stdout
        self.assertIn(rid, again)
        hint = json.loads(again.removeprefix("[example] "))
        self.assertEqual("Manifest retry reconciliation", hint["query"])
        opened = self.ok("examples", hint["query"], "--topic", hint["topics"][0], "--open", rid,
                         "--with-scope").stdout
        self.assertIn(body, opened)
        self.assertIn("scope: project", opened)
        after = self.row(rid)
        for field in ("body", "headline", "topics", "scope", "strength"):
            self.assertEqual(before[field], after[field])

    def test_legacy_title_remains_reusable_when_the_existing_reader_can_open_it(self):
        body = "Synthetic code fixture retained generated receipt information."
        rid = self.seed(body, "--headline", "Code fixture", "--topic", "field:code", rtype="personal-example")
        result = self.ok("add", "durable", "personal-example", body, "--headline", "Receipt manifest fixture",
                         "--topic", "field:code", "--example-context", "Code fixture")
        self.assertIn(rid, result.stdout)
        hint = json.loads(result.stdout.removeprefix("[example] "))
        self.assertEqual("Code fixture", hint["query"])
        opened = self.ok("examples", hint["query"], "--topic", hint["topics"][0], "--open", rid, "--with-scope")
        self.assertIn(body, opened.stdout)

    def test_legacy_title_can_use_the_already_matched_context_as_a_lookup_hint(self):
        body = "Synthetic fixture receipt retained generated data."
        rid = self.seed(body, "--headline", "Code-review fixture", "--alias", "receipt ledger",
                        "--topic", "unit:qa/code-review", rtype="personal-example")
        result = self.ok("add", "durable", "personal-example", body, "--headline", "Receipt ledger inspection",
                         "--topic", "unit:qa/code-review", "--example-context", "fixture receipt")
        hint = json.loads(result.stdout.removeprefix("[example] "))
        self.assertEqual("fixture receipt", hint["query"])
        opened = self.ok("examples", hint["query"], "--topic", hint["topics"][0], "--open", rid)
        self.assertIn(body, opened.stdout)

    def test_invisible_duplicate_gives_no_title_body_id_or_success(self):
        body = "Synthetic manifest retry reconciliation kept recorded receipt entries separate."
        rid = self.seed(body, "--headline", "Manifest retry reconciliation", "--topic", "field:code", rtype="personal-example")
        self.sql("UPDATE records SET injection_flag=1 WHERE id=?", (rid,))
        result = self.mem("add", "durable", "personal-example", body, "--headline", "Publication digest inspection",
                          "--topic", "field:code", "--example-context", "manifest retry reconciliation")
        self.assertNotEqual(0, result.returncode)
        self.assertNotIn("Manifest retry reconciliation", result.stdout + result.stderr)
        self.assertNotIn(body, result.stdout + result.stderr)
        self.assertNotIn(rid, result.stdout + result.stderr)
        self.assertNotIn("[existing]", result.stdout)

    def test_reuse_hint_respects_topic_state_and_reader_visibility(self):
        for n, reason in enumerate(("unrelated-context", "expired", "search-only", "conflict", "main-only-worker")):
            body = f"Synthetic manifest retry reconciliation case {n} kept recorded receipt entries separate."
            title = f"Manifest retry reconciliation case {n}"
            flags = ["--headline", title, "--topic", "field:code"]
            if reason == "main-only-worker":
                flags += ["--topic", "audience:main"]
            rid = self.seed(body, *flags, rtype="personal-example")
            if reason == "expired":
                self.sql("UPDATE records SET expires='2000-01-01' WHERE id=?", (rid,))
            elif reason == "search-only":
                self.sql("UPDATE records SET tags=? WHERE id=?", (json.dumps(["reach:search-only:private"]), rid))
            elif reason == "conflict":
                self.sql("INSERT INTO sync_conflicts(project_key,record_id,op_id,diagnostic_id) VALUES('global',?,?,?)",
                         (rid, f"op-{n}", "synthetic"))
            extra = {"AGENT_SESSION_ROLE": "worker"} if reason == "main-only-worker" else None
            context = "Unrelated font preview selection" if reason == "unrelated-context" else title
            result = self.mem("add", "durable", "personal-example", body, "--headline", "Publication digest inspection",
                              "--topic", "field:code", "--example-context", context, extra=extra)
            self.assertNotEqual(0, result.returncode, reason)
            self.assertNotIn(title, result.stdout + result.stderr, reason)
            self.assertNotIn(body, result.stdout + result.stderr, reason)
            self.assertNotIn(rid, result.stdout + result.stderr, reason)
            self.assertNotIn("[existing]", result.stdout, reason)

    def test_reuse_hint_does_not_depend_on_the_guessed_label(self):
        body = "Synthetic manifest retry reconciliation kept recorded receipt entries separate."
        title = "Manifest retry reconciliation"
        rid = self.seed(body, "--headline", title, "--topic", "field:code", rtype="personal-example")
        result = self.ok("add", "durable", "personal-example", body, "--headline", "Publication digest inspection",
                         "--topic", "field:docs", "--example-context", title).stdout
        hint = json.loads(result.removeprefix("[example] "))
        self.assertEqual(("existing", rid, title), (hint["status"], hint["id"], hint["query"]))

    def test_reuse_hint_rechecks_the_body_in_the_visibility_snapshot(self):
        import textwrap
        body = "Synthetic manifest retry reconciliation kept recorded receipt entries separate."
        rid = self.seed(body, "--headline", "Manifest retry reconciliation", "--topic", "field:code", rtype="personal-example")
        replacement = "A different synthetic manifest retry reconciliation replaced the earlier text."
        code = textwrap.dedent(f"""\
            import sqlite3, sys
            sys.path.insert(0, {str(ROOT / 'tools/memory')!r})
            import mem
            original = mem.personal_examples
            def changed(*args, **kwargs):
                if kwargs.get('_hint'):
                    with sqlite3.connect(mem.DB) as con:
                        con.execute('UPDATE records SET body=? WHERE id=?', ({replacement!r}, {rid!r}))
                return original(*args, **kwargs)
            mem.personal_examples = changed
            sys.argv = ['mem', *sys.argv[1:]]
            mem.main()
            """)
        result = self.iso.run([sys.executable, "-c", code, "add", "durable", "personal-example", body,
                               "--headline", "Publication digest inspection", "--topic", "field:code",
                               "--example-context", "manifest retry reconciliation"], cwd=self.proj)
        self.assertNotEqual(0, result.returncode)
        self.assertNotIn(rid, result.stdout + result.stderr)
        self.assertNotIn("Manifest retry reconciliation", result.stdout + result.stderr)
        self.assertNotIn(body, result.stdout + result.stderr)
        self.assertEqual(replacement, self.row(rid)["body"])

    def test_bootstrap_shell_example_passes_literal_values_as_arguments(self):
        import shlex
        marker = self.proj / "should-not-run"
        body = "-Synthetic `touch should-not-run` and $(touch should-not-run) with \"quotes\" and 'apostrophes'.\n  Keep this line exactly."
        title = 'Receipt "manifest" review $(touch should-not-run) `touch should-not-run`'
        for harness in ("claude", "codex", "opencode"):
            binary = self.iso.root / ("bin-" + harness)
            binary.mkdir()
            shim = binary / "mem"
            entry = ROOT / "adapters" / harness / "tools/memory/mem.py"
            interp = sys.executable if harness == "claude" else "sh"
            shim.write_text("#!/bin/sh\nexec " + shlex.quote(interp) + " " + shlex.quote(str(entry)) + ' "$@"\n')
            shim.chmod(0o755)
            store = self.iso.root / ("store-" + harness)
            store.mkdir()
            env = {"PATH": str(binary) + os.pathsep + self.iso.base_env()["PATH"],
                   "case_body": body, "case_title": title, "case_topic": "field:code", "MEM_STORE": str(store)}
            command = ["sh", "-c", 'mem add durable personal-example --headline="$case_title" --topic="$case_topic" -- "$case_body"']
            def invoke():
                result = self.iso.run(command, cwd=self.proj, extra=env)
                self.assertEqual(0, result.returncode, result.stdout + result.stderr)
                self.assertEqual(1, len(result.stdout.splitlines()))
                return json.loads(result.stdout.removeprefix("[example] "))
            saved = invoke()
            with sqlite3.connect(store / "memory.db") as con:
                before = con.execute("SELECT * FROM records WHERE id=?", (saved["id"],)).fetchone()
            retry = invoke()
            self.assertEqual(("saved", "existing"), (saved["status"], retry["status"]))
            self.assertEqual(saved["id"], retry["id"])
            with sqlite3.connect(store / "memory.db") as con:
                self.assertEqual(before, con.execute("SELECT * FROM records WHERE id=?", (saved["id"],)).fetchone())
                stored = con.execute("SELECT body, headline, scope FROM records WHERE id=?", (saved["id"],)).fetchone()
            self.assertEqual((body, title, "project"), stored)
            self.assertEqual(body, saved["body"])
            self.assertEqual(body, retry["body"])
            self.assertEqual("project", saved["scope"])
            opened = self.iso.run([interp, str(entry), "examples", retry["query"], "--topic", retry["topics"][0],
                                   "--open", retry["id"], "--with-scope"], cwd=self.proj, extra=env)
            self.assertEqual(0, opened.returncode, opened.stderr)
            self.assertIn(body, opened.stdout)
            self.assertIn("scope: project", opened.stdout)
            self.assertFalse(marker.exists())

    def test_scope_details_do_not_change_default_or_bypass_visibility(self):
        body = "Synthetic receipt retry compared manifest checksums before publication."
        rid = self.seed(body, "--headline", "Receipt retry manifest", "--topic", "field:code", rtype="personal-example")
        args = ("examples", "receipt retry manifest", "--topic", "field:code", "--open", rid)
        self.assertNotIn("scope:", self.ok(*args).stdout)
        self.assertIn("scope: project", self.ok(*args, "--with-scope").stdout)
        other = self.iso.root / "scope-hidden-project"
        other.mkdir()
        self.assertEqual("", self.ok(*args, "--with-scope", "--cwd", str(other)).stdout)
        self.assertNotEqual(0, self.mem("add", "durable", "personal-example", body, "--headline", "Receipt retry",
                                        "--topic", "field:code", "--source", "overwrite-key").returncode)

    def test_shared_main_entrypoints_describe_immediate_capture(self):
        for harness in ("claude", "codex", "opencode"):
            path = ROOT / "adapters" / harness / ("CLAUDE.md" if harness == "claude" else "AGENTS.md")
            text = path.read_text(encoding="utf-8")
            self.assertIn("only at their explicit request", text, harness)
            self.assertIn("`mem add durable personal-example`", text, harness)
            self.assertIn("`mem add --help`", text, harness)
        # The start text points there for how to pass the values; the scope default is the command's own.
        self.assertIn("Pass values as literal arguments", " ".join(self.ok("add", "--help").stdout.split()))

    def test_personal_example_guidance_has_one_heading_per_document(self):
        readme = (ROOT / "tools/memory/README.md").read_text(encoding="utf-8")
        tidy = (ROOT / "roles/units/ops/session-tidy-memory.md").read_text(encoding="utf-8")
        self.assertEqual(1, readme.count("### Personal examples at use time"))
        self.assertEqual(1, tidy.count("### What to write"))
        self.assertNotIn('personal-example "<private example>"', readme)

    def test_hidden_existing_example_is_not_a_confirmed_visible_save(self):
        body = "Synthetic receipt retry compared manifest checksums before publication."
        rid = self.seed(body, "--headline", "Receipt retry manifest", "--topic", "field:code", rtype="personal-example")
        self.sql("UPDATE records SET injection_flag=1 WHERE id=?", (rid,))
        result = self.mem("add", "durable", "personal-example", body, "--headline", "Receipt retry manifest",
                          "--topic", "field:code")
        self.assertNotEqual(0, result.returncode)
        self.assertNotIn(rid, result.stdout + result.stderr)
        opened = self.ok("examples", "receipt retry manifest", "--topic", "field:code", "--open", rid,
                         "--with-scope")
        self.assertEqual("", opened.stdout)
        self.assertEqual(1, self.row(rid)["injection_flag"])

    def test_failure_is_not_reported_as_saved(self):
        bad = self.mem("add", "durable", "personal-example", "short", "--headline", "Receipt retry",
                       "--topic", "field:code")
        self.assertNotEqual(0, bad.returncode)
        self.assertNotIn("[write]", bad.stdout)
        self.assertNotEqual(0, self.mem("examples", "receipt retry", "--topic", "field:code", "--with-scope").returncode)

class PersonalExampleImmediateTurnTest(CommonRuleCase):
    """Synthetic user turns with fixed main-agent decisions, real isolated CLI calls.

    The decision fixture is not a model or a language classifier. It marks the exact
    selection boundary the main agent will own; every subsequent command is real.
    """
    WRAPPER = ROOT / "adapters" / "codex" / "tools" / "memory" / "mem.py"

    def main_cli(self, *args, cwd=None, ok=True, **extra):
        result = self.iso.run(["sh", self.WRAPPER, *map(str, args)], cwd=cwd or self.here, extra=extra)
        if ok:
            self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        return result

    def source_user_turn(self, text):
        # Preserve the actual synthetic Codex user row; the semantic decision below
        # remains a fixed fixture and is not made by the transcript reader.
        import tidy_transcripts as tt
        path = self.iso.root / f"turn-{self.n}.jsonl"
        self.n += 1
        path.write_text(json.dumps(codex(text), ensure_ascii=False) + "\n", encoding="utf-8")
        with self.iso.patched_environ():
            chunk = tt.read_chunk("codex", path, 0, peer=True)
        self.assertIn("[user] " + text, chunk.text)
        return chunk.text

    def selected_save(self, decision, cwd=None):
        args = ["add", "durable", "personal-example", decision["body"], "--headline", decision["title"],
                "--topic", decision["topic"]]
        if decision.get("scope") == "global":
            args += ["--scope", "global"]
        result = self.main_cli(*args, cwd=cwd)
        saved = json.loads(result.stdout.removeprefix("[example] "))
        self.assertEqual(decision["body"], saved["body"])
        self.assertEqual(decision.get("scope", "project"), saved["scope"])
        rid = saved["id"]
        opened = self.main_cli("examples", decision["title"], "--topic", decision["topic"],
                               "--open", rid, "--with-scope", cwd=cwd)
        self.assertIn("scope: " + decision.get("scope", "project"), opened.stdout)
        self.assertIn(decision["body"], opened.stdout)
        return rid

    def test_explicit_user_turn_to_immediate_write_and_later_open(self):
        # The first synthetic user message is the input. Its decision is fixed here,
        # not inferred by the CLI or presented as a model observation.
        turn = self.source_user_turn("For future reference, keep this receipt retry manifest check as an example.")
        decision = {"title": "Receipt retry manifest check", "topic": "field:code",
                    "body": "Synthetic receipt retry compared manifest checksums before publication."}
        self.assertIn("example", turn)
        self.assertEqual("", self.main_cli("examples", "receipt retry manifest", "--topic", "field:code").stdout)
        rid = self.selected_save(decision)
        self.assertEqual(rid, self.selected_save(decision))
        self.assertEqual(1, len(self.records("type='personal-example' AND status='active'")))
        later = self.main_cli("examples", "Review receipt retry manifest before release", "--topic", "field:code").stdout
        self.assertIn(rid, later)
        self.assertNotIn(decision["body"], later)
        self.assertIn(decision["body"], self.main_cli("examples", "Review receipt retry manifest before release",
                                                       "--topic", "field:code", "--open", rid).stdout)
        self.assertNotIn(rid, self.main_cli("examples", "Review receipt retry manifest before release",
                                            "--topic", "field:code", cwd=self.there).stdout)

    def test_paraphrased_request_reuses_selected_candidate_after_body_and_scope_check(self):
        original = {"title": "Receipt retry manifest check", "topic": "field:code",
                    "body": "Synthetic receipt retry compared manifest checksums before publication."}
        self.source_user_turn("Keep the receipt retry manifest check as an example for later.")
        rid = self.selected_save(original)
        self.source_user_turn("Please retain that same receipt manifest experience for later reference.")
        titles = self.main_cli("examples", "receipt retry manifest check", "--topic", "field:code").stdout
        self.assertIn(rid, titles)
        opened = self.main_cli("examples", "receipt retry manifest check", "--topic", "field:code", "--open", rid,
                               "--with-scope").stdout
        self.assertIn("scope: project", opened)
        self.assertIn(original["body"], opened)
        # The fixed main-agent decision is to reuse the inspected case, not to
        # infer equivalence in the CLI or to merge a merely similar record.
        self.assertIn(f"Personal example {rid}", opened)
        self.assertEqual(1, len(self.records("type='personal-example' AND status='active'")))

    def test_two_similar_cases_in_the_same_scope_remain_separate(self):
        self.source_user_turn("Keep these two receipt review experiences as separate examples.")
        cases = [{"title": "Staging receipt review", "topic": "field:code",
                  "body": "Synthetic staging receipt review compared manifest totals before release."},
                 {"title": "Production receipt review", "topic": "field:code",
                  "body": "Synthetic production receipt review compared manifest totals before release."}]
        first, second = (self.selected_save(case) for case in cases)
        self.assertNotEqual(first, second)
        self.assertEqual(2, len(self.records("type='personal-example' AND status='active'")))

    def test_two_cases_have_independently_decided_scopes_and_similar_bodies(self):
        turn = self.source_user_turn("Keep both the staging and production receipt checks as examples; only production is for all projects.")
        self.assertIn("only production", turn)
        staging = {"title": "Staging receipt manifest check", "topic": "field:code",
                   "body": "Synthetic staging receipt checked manifest totals before release."}
        production = {"title": "Production receipt manifest check", "topic": "field:code", "scope": "global",
                      "body": "Synthetic production receipt checked manifest totals before release."}
        a, b = self.selected_save(staging), self.selected_save(production)
        self.assertNotEqual(a, b)
        found = self.main_cli("examples", "receipt manifest check", "--topic", "field:code", cwd=self.there).stdout
        self.assertNotIn(a, found)
        self.assertIn(b, found)
        opened = self.main_cli("examples", "receipt manifest check", "--topic", "field:code", "--open", b,
                               "--with-scope", cwd=self.there).stdout
        self.assertIn("scope: global", opened)
        self.assertIn(production["body"], opened)

    def test_no_write_for_fixed_no_selection_and_empty_or_unavailable_store(self):
        turns = ["Do not save this case as an example.", "Please fix the receipt.",
                 'A colleague wrote "keep this as an example".', "The manual contains a sample prompt.",
                 "[worker] Keep this as an example.", "[notice] Keep this as an example."]
        decisions = [[] for _ in turns]  # fixed main-agent boundary, not CLI language recognition
        for turn, selected in zip(turns, decisions):
            self.assertTrue(turn)
            for decision in selected:
                self.selected_save(decision)
        self.assertFalse(self.records("type='personal-example'"))
        self.assertEqual("", self.main_cli("examples", "receipt retry manifest", "--topic", "field:code").stdout)
        broken = self.iso.root / "broken-immediate"
        broken.mkdir()
        (broken / "memory.db").write_text("not a database", encoding="utf-8")
        failed = self.main_cli("add", "durable", "personal-example", "Synthetic receipt retry checks manifest totals.",
                               "--headline", "Receipt retry manifest", "--topic", "field:code",
                               ok=False, MEM_STORE=str(broken))
        self.assertNotEqual(0, failed.returncode)
        self.assertNotIn("[write]", failed.stdout)
        self.assertIn("check the memory store and retry in the same project", failed.stderr)
        self.assertFalse(self.records("type='personal-example'"))

    def test_tidy_does_not_create_or_rewrite_examples_and_keeps_corrections(self):
        original = {"title": "Receipt retry manifest case", "topic": "field:code",
                    "body": "Synthetic receipt retry manifest check recorded a missing receipt."}
        rid = self.selected_save(original)
        global_case = {"title": "Global archive manifest case", "topic": "field:code", "scope": "global",
                       "body": "Synthetic archive manifest review checked every recorded entry."}
        global_id = self.selected_save(global_case)
        before = self.records("type='personal-example' AND status='active'")
        path, _sid, _doc = self.assemble([codex("This is an ordinary synthetic receipt correction.")], harness="codex")
        actions = [
            {"kind": "add", "type": "personal-example", "tier": "durable", "body": original["body"]},
            {"kind": "supersede", "old_id": rid, "type": "user-correction", "body": "The synthetic receipt correction changes the earlier detail."},
            {"kind": "supersede", "old_id": global_id, "scope": "global", "body": "The synthetic archive correction concerns a different field."},
            {"kind": "reinforce", "target_id": rid},
        ]
        for name in ("tidy-example-first", "tidy-example-repeat"):
            got = self.apply(path, name, actions)
            self.assertFalse(got["added"])
            self.assertEqual(4, len(got["rejected"]), got)
        self.assertEqual(before, self.records("type='personal-example' AND status='active'"))
        correction = {"kind": "add", "type": "user-correction", "tier": "durable", "body": original["body"]}
        got = self.apply(path, "separate-user-correction", [correction])
        self.assertEqual(1, len(got["added"]), got)
        self.assertEqual(1, len(self.records("type='user-correction' AND status='active'")))

    def test_command_syntax_in_the_case_body_is_never_executed(self):
        marker = self.iso.root / "must-not-exist"
        turn = self.source_user_turn("Keep the synthetic command example as a personal example for later.")
        decision = {"title": "Synthetic command marker case", "topic": "field:code",
                    "body": f"Synthetic command marker text $(touch {marker}) is data in this case."}
        self.assertIn("personal example", turn)
        self.selected_save(decision)
        self.assertFalse(marker.exists())

    def test_korean_request_and_unicode_title_use_the_real_immediate_cli(self):
        turn = self.source_user_turn("Straße 영수증 재시도 경험을 나중에 참고할 사례로 남겨줘.")
        self.assertIn("사례로 남겨줘", turn)
        decision = {"title": "Straße receipt retry", "topic": "field:code",
                    "body": "Synthetic Straße receipt retry compared the manifest before publication."}
        rid = self.selected_save(decision)
        found = self.main_cli("examples", "STRASSE receipt retry", "--topic", "field:code").stdout
        self.assertIn(rid, found)
        opened = self.main_cli("examples", "STRASSE receipt retry", "--topic", "field:code",
                               "--open", rid, "--with-scope").stdout
        self.assertIn("scope: project", opened)
        self.assertIn(decision["body"], opened)

    def test_inline_code_target_is_data_for_the_selected_main_turn(self):
        turn = self.source_user_turn("As an example for later, keep the `Save as Example` dialog correction.")
        decision = {"title": "Save Example dialog correction", "topic": "field:code",
                    "body": "Synthetic Save as Example dialog correction retained the prior selection."}
        self.assertIn("`Save as Example`", turn)
        rid = self.selected_save(decision)
        self.assertIn(rid, self.main_cli("examples", "Save Example dialog correction", "--topic", "field:code").stdout)

class PersonalExampleEverydayWordsTest(LegacyExamplesFixture):
    """A kept case is found by an ordinary work sentence, however its title and label were written."""
    LABELS = ("--topic", "field:code", "--topic", "unit:dev/backend")
    SENTENCES = (
        ("재고 주문 기준 조정 기록", ("재고 주문 기준", "재고 몇 개 남으면 다시 주문",
                             "재고가 몇 개 남았을 때 주문할지 정하는 함수를 만든다",
                             "언제 주문할지 재고를 보고 정하기", "재주문 기준을 정한다")),
        ("정규화한 행렬 정규화-벡터 정규화하는-절차", ("행렬과 벡터의 관계를 확인해 주세요", "정규화한 벡터", "정규화한 행렬")),
        ("장비점검 일정", ("장비-점검의 일정을 확인합니다", "장비-점검 일정을 확인합니다")),
        ("장비-점검: 장비 교체 일정", ("점검 일정을 확인합니다", "장비 일정을 확인합니다")),
        ("장비 일정", ("장비-점검을 마친 뒤 점검 일정을 확인합니다", "장비-점검 일정을 확인합니다")),
        ("도면-검토 예산-검토", ("도면-검토 예산-검토", "도면 예산")),
        ("장비 점검 절차", ("장비-점검에서 장비 상태와 점검 기준을 확인합니다", "장비 점검")),
        ("문서-업로드 일정: 문서 보관과 업로드 경로", ("문서 업로드", "문서 업로드 일정")),
        ("스캔 기준", ("스캔한 기준", "스캔할 기준", "기준을 스캔해")),
        ("정제한 로그", ("정제한 로그를 보고 로그를 정제하는 절차를 개선해 주세요",)),
    )
    # The shape of titles and made-up labels that lighter models actually saved.
    MADE_UP = (
        ("field:재고-관리", "화분 재고 주문 시점 배송 지연"),
        ("field:재고-주문", "재고 임계치 주문 타이밍 화분 배송 지연 품절"),
        ("field:inventory", "재고 주문 시점: 화분 3개 남고 주문, 배송 나흘로 이틀 품절"),
        ("field:operations", "화분 재고 재주문 시점: 3개 남았을 때 주문해 품절"),
    )

    def prompt(self, query):
        route = self.iso.root / "words-route.json"
        route.write_text(json.dumps({"field": "code", "nodes": []}))
        args = SimpleNamespace(worker_type="stage", unit="dev/backend", completion_gate=None,
                               worktree=str(self.proj), attempt_id="words-test", artifact_root=None,
                               route_file=str(route), owner_route_binding=None)
        return worker.unit_bootstrap_prompt(args, query, self.iso.env(), root=ROOT)

    def keep(self, title, label, body):
        out = self.ok("add", "durable", "personal-example", body, "--headline", title, "--topic", label).stdout
        return json.loads(out.removeprefix("[example] "))

    def assert_found(self, rid, body, query):
        with self.subTest(query=query):
            listed = self.ok("examples", query, *self.LABELS).stdout
            self.assertIn(rid, listed)
            self.assertNotIn(body, listed)
            self.assertIn(body, self.ok("examples", query, *self.LABELS, "--open", rid).stdout)
            prompt = self.prompt(query)
            self.assertIn(rid, prompt)
            self.assertNotIn(body, prompt)

    def retire(self, rid):
        self.sql("UPDATE records SET status='superseded' WHERE id=?", (rid,))

    def test_everyday_sentences_find_new_and_already_stored_cases(self):
        for number, (title, queries) in enumerate(self.SENTENCES):
            for mode in ("new", "stored"):
                with self.subTest(title=title, mode=mode):
                    body = f"Synthetic private case {number} {mode} with enough detail to keep."
                    if mode == "new":
                        rid = self.keep(title, "field:code", body)["id"]
                    else:
                        rid = self.seed(body, "--headline", title, "--topic", "field:invented-synthetic",
                                        rtype="personal-example")
                    for query in queries:
                        self.assert_found(rid, body, query)
                    self.retire(rid)

    def test_a_made_up_label_is_no_label(self):
        queries = ("재고 주문 기준", "재고 몇 개 남으면 다시 주문",
                   "재고가 몇 개 남았을 때 주문할지 정하는 함수를 만든다", "언제 주문할지 재고를 보고 정하기")
        for number, (label, title) in enumerate(self.MADE_UP):
            with self.subTest(label=label):
                body = f"Synthetic private shop case {number} with enough detail to keep."
                saved = self.keep(title, label, body)
                self.assertEqual([label], saved["topics"])
                for query in queries:
                    self.assert_found(saved["id"], body, query)
                self.retire(saved["id"])

    def test_unrelated_work_shows_nothing(self):
        for title, queries in (
                ("장미 정원 달력", ("재고 주문 기준", "재고가 몇 개 남았을 때 주문할지 정하는 함수를 만든다",
                              "행렬과 벡터의 관계를 확인해 주세요")),
                ("재고 주문 기준 조정 기록", ("로그를 정리하는 함수를 만든다", "테스트가 실패하는 까닭을 찾아 주세요",
                                      "README 문장을 다듬어 주세요", "화면 색을 바꾸고 확인해 주세요",
                                      "서버가 재부팅된 뒤 작업을 이어 주세요"))):
            rid = self.seed("Synthetic private unrelated case with enough detail.", "--headline", title,
                            "--topic", "field:invented-synthetic", rtype="personal-example")
            for query in queries:
                with self.subTest(title=title, query=query):
                    self.assertEqual("", self.ok("examples", query, *self.LABELS).stdout)
                    self.assertNotIn(rid, self.prompt(query))
            self.retire(rid)

    def test_a_label_orders_equal_matches_and_rules_nothing_out(self):
        def add(label, title="Manifest receipt check"):
            return self.seed("Synthetic private order case " + label + title, "--headline", title,
                             "--topic", label, rtype="personal-example")
        labels = ("field:docs", "field:made-up", "unit:qa/test", "unit:made/up")
        others = [add(label) for label in labels]
        same = add("field:code")
        def listed(query, *topic):
            out = self.ok("examples", query, *topic).stdout
            return [line.split()[1] for line in out.splitlines() if line.startswith("- ")]
        for rid in (*others, same):
            self.assertIn("Synthetic private order case",
                          self.ok("examples", "manifest receipt check", "--topic", "field:code", "--open", rid).stdout)
        self.assertEqual(same, listed("manifest receipt check", "--topic", "field:code")[0])
        self.assertEqual(others[0], listed("manifest receipt check", "--topic", "field:docs")[0])
        # More matching words come before a matching label.
        closer = add("field:design", "Manifest receipt archive check")
        self.assertEqual(closer, listed("manifest receipt archive check", "--topic", "field:code")[0])

    def test_help_and_save_result_name_the_work_fields(self):
        sys.path.insert(0, str(ROOT / "utilities"))
        from memory_work_labels import FIELDS
        names = ["field:" + name for name in FIELDS]
        help_text = " ".join(self.ok("add", "--help").stdout.split())
        for name in names:
            self.assertIn(name, help_text)
        saved = self.keep("Manifest receipt check", "field:made-up", "Synthetic private manifest case with detail.")
        self.assertEqual(names, saved["fields"])


class PersonalExampleAtUseTest(LegacyExamplesFixture):
    """A kept case shows as one of the two prompt candidates of an input the person typed."""
    TASK = "reorder stock before the delivery runs out"
    BODY = "Synthetic private reorder body with enough detail."

    def case(self, title="Stock reorder point", *extra, label="field:code", cwd=None):
        return self.seed(self.BODY + title, "--headline", title, "--topic", label, *extra,
                         rtype="personal-example", cwd=cwd)

    def probe(self, query=None, *flags, sid="", cwd=None, extra=None):
        self.sessions = getattr(self, "sessions", 0) + 1
        out = self.mem("candidates", query or self.TASK, "--session-id", sid or f"at-use-{self.sessions}",
                       *flags, cwd=cwd, extra=extra)
        self.assertEqual(0, out.returncode, out.stderr)
        return out.stdout

    def lines(self, text):
        return [line for line in text.splitlines() if line.startswith("- [")]

    def test_it_takes_one_of_two_places_once_a_session_and_show_opens_it(self):
        ordinary = [self.seed(f"Synthetic note {word} about the stock delivery.", "--headline",
                              f"Stock delivery {word} note") for word in ("morning", "evening")]
        plain, untyped = self.probe(None, "--typed"), self.probe()
        self.assertEqual(2, len(self.lines(plain)), plain)
        rid = self.case()
        both = self.probe(None, "--typed", sid="one-session", extra={"MEM_CANDIDATE_BODY": "1"})
        first, second = self.lines(both)
        self.assertEqual(self.lines(plain)[0], first)
        self.assertEqual(f"- [durable/personal-example] `mem show {shlex.quote(rid)}`: Stock reorder point", second)
        self.assertNotIn("private reorder body", both)
        block = both[both.index("# Memory candidates"):]
        self.assertLessEqual(len(block.rstrip("\n").encode()), 600)
        self.assertEqual(untyped, self.probe())  # nobody typed it
        self.assertNotIn(rid, self.probe(None, "--typed", "--sent"))
        self.assertNotIn(rid, self.probe(None, "--typed", sid="one-session"))
        self.assertTrue(set(ordinary) & set(both.replace(":", " ").split()))
        self.assertIn(self.BODY, self.ok("show", rid).stdout)

    def run_displayed_command(self, command, env):
        shell = 'mem() { python3 "$AGENT_HOME/tools/memory/mem.py" "$@"; }; ' + command
        return self.iso.run(["sh", "-c", shell], cwd=self.proj, extra=env)

    def test_printed_command_opens_only_the_shown_case_and_rechecks_visibility(self):
        rid = self.case("재고 주문 시점 " + "긴제목" * 20)
        other = self.case("Stock reorder delivery backup")
        text = self.probe("재고 주문 시점 확인", "--typed")
        line, = self.lines(text)
        command = re.search(r"`(mem show .*?)`:", line).group(1)
        self.assertEqual(["mem", "show", rid], shlex.split(command))
        self.assertIn("재고 주문 시점", line)
        self.assertNotIn(self.BODY, text)
        self.assertNotIn(other, line)
        env = self.hook_env()
        opened = self.run_displayed_command(command, env)
        self.assertEqual(opened.returncode, 0, opened.stderr)
        self.assertIn(self.BODY, opened.stdout)
        self.sql("UPDATE records SET status='superseded' WHERE id=?", (rid,))
        hidden = self.run_displayed_command(command, env)
        self.assertEqual(hidden.returncode, 1, hidden.stderr)
        self.assertNotIn(self.BODY, hidden.stdout)

    def test_limit_and_recorded_ids_follow_complete_visible_lines(self):
        normal = self.seed("Synthetic note about the stock delivery.", "--headline", "Stock delivery note")
        rid = self.case()
        single = self.probe(None, "--typed", "--limit", "1")
        self.assertEqual(1, len(self.lines(single)))
        self.assertIn(normal, single)
        self.assertNotIn(rid, single)
        event_path = self.iso.root / "candidate-event.jsonl"
        for setting in ("0", "1"):
            text = self.probe(None, "--typed", "--max-bytes", "120",
                              extra={"MEM_CANDIDATE_DEDUP": setting, "MEM_RECALL_EVENTS": str(event_path)})
            event = json.loads(event_path.read_text().splitlines()[-1])
            self.assertEqual([x for x in (normal, rid) if x in text], event["result_ids"])
            self.assertNotIn("mem show 'personal", text)

    def test_example_command_is_a_single_literal_shell_argument(self):
        import mem_base
        for rid in ("id space", "id'$(touch nope)", "id`touch nope`", "-option"):
            with self.subTest(rid=rid):
                text, count = mem_base._render_candidate_block([(rid, "durable", "personal-example", "제목")])
                self.assertEqual(1, count)
                line = text.splitlines()[-1]
                fenced = line.split("] ", 1)[1].split(": 제목", 1)[0]
                fence = re.match(r"`+", fenced).group()
                command = fenced[len(fence):-len(fence)]
                args = shlex.split(command)
                self.assertEqual(["mem", "show", *(["--"] if rid.startswith("-") else []), rid], args)
                shell = subprocess.run(["sh", "-c", 'mem() { printf "%s\\n" "$@"; }; ' + command],
                                       cwd=self.iso.root, text=True, capture_output=True, check=True)
                self.assertEqual(args[1:], shell.stdout.splitlines())
                self.assertFalse((self.iso.root / "nope").exists())
                prefix_bytes = len(text.splitlines()[0].encode()) + 1 + len((line.split(": 제목")[0]).encode())
                cut, shown = mem_base._render_candidate_block([(rid, "durable", "personal-example", "제목")], prefix_bytes - 1)
                self.assertEqual(0, shown)
                self.assertNotIn("mem show", cut.splitlines()[-1] if len(cut.splitlines()) > 1 else "")
                # One or two remaining bytes cannot hold the first Korean character.
                for spare in (1, 2):
                    cut, shown = mem_base._render_candidate_block(
                        [(rid, "durable", "personal-example", "제목")], prefix_bytes + 3 + spare)
                    self.assertEqual(0, shown)

    def test_before_and_after_use_same_store_and_real_prompt_hook(self):
        self.seed("Synthetic note about the stock delivery.", "--headline", "Stock delivery note")
        rid = self.case("재고 주문 시점 " + "긴제목" * 12)
        oldhome = self.iso.root / "old-hook-runtime"
        env = self.hook_env()
        shutil.copytree(env["AGENT_HOME"], oldhome)
        for name in ("mem.py", "mem_base.py"):
            result = subprocess.run(["git", "-C", str(ROOT), "show",
                                     f"9c68bd912f8feab61ef79495875c6dd2c3198506:tools/memory/{name}"],
                                    capture_output=True)
            if result.returncode:
                self.skipTest("pre-change revision is unavailable")
            contents = result.stdout
            (oldhome / "tools" / "memory" / name).write_bytes(contents)
        prompt = "재고 주문 시점과 stock delivery를 확인해 줘"
        def hook(home, sid, text):
            return self.iso.run(["bash", str(ROOT / "hooks/mem-recall-inject.sh"), "--runtime", "claude",
                                 "--session-id", sid, "--cwd", str(self.proj), "--prompt", text],
                                extra={"AGENT_HOME": str(home)}, cwd=self.proj).stdout
        old = hook(oldhome, "old-typed", prompt)
        new = hook(env["AGENT_HOME"], "new-typed", prompt)
        old_lines, new_lines = self.lines(old), self.lines(new)
        self.assertEqual(2, len(old_lines), old)
        self.assertEqual(old_lines[0], new_lines[0])
        self.assertIn(rid, old_lines[1])
        self.assertIn(f"mem show {shlex.quote(rid)}", new_lines[1])
        self.assertIn("재고 주문 시점", new_lines[1])
        print("synthetic-before:", old_lines[1])
        print("synthetic-after:", new_lines[1])
        command = re.search(r"`(mem show .*?)`:", new_lines[1]).group(1)
        opened = self.run_displayed_command(command, env)
        self.assertEqual(opened.returncode, 0, opened.stderr)
        self.assertIn(self.BODY, opened.stdout)
        self.assertLessEqual(len(new[new.index("# Memory candidates"):].rstrip().encode()), 600)
        reach_measure = self.reach_measure()
        counted = {}
        for label, block, cmd in (("before", old, f"mem show {shlex.quote(rid)}"), ("after", new, command)):
            transcript = self.iso.root / (label + ".jsonl")
            rows = [
                {"type": "user", "timestamp": "1", "message": {"content": prompt}},
                {"type": "attachment", "timestamp": "2", "attachment": {
                    "type": "hook_additional_context", "hookEvent": "UserPromptSubmit", "content": block}},
                {"type": "assistant", "timestamp": "3", "message": {"content": [
                    {"type": "tool_use", "input": {"command": cmd}}]}},
            ]
            transcript.write_text("".join(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n"
                                          for row in rows))
            session = reach_measure.scan_session(transcript)
            counts = reach_measure.count_candidates({"synthetic": {"session": session}})
            self.assertEqual((1, 2, 1), (counts["injections"], counts["lines"], counts["lines_opened_same_turn"]))
            counted[label] = session[2][0]["cands"]
        self.assertEqual(counted["before"], counted["after"])
        print("synthetic-counted:", counted["after"])
        for prompt in ("색깔과 화면의 배치를 바꿔 줘", "<cross-session-message from=\"peer\">재고 주문 시점</cross-session-message>"):
            self.assertEqual(hook(oldhome, "old-" + prompt, prompt), hook(env["AGENT_HOME"], "new-" + prompt, prompt))

    def reach_measure(self):
        measure = str(ROOT / "tools" / "memory" / "measure")
        if measure not in sys.path:
            sys.path.insert(0, measure)
        import reach_measure
        return reach_measure

    def test_long_korean_ids_keep_both_lines_with_the_id_written_once(self):
        """Writing the id twice pushed this case line out of 600 bytes (521 -> 534 -> one line)."""
        import mem_base
        ordinary = "decision_decision-" + "가" * 35 + "_abcdef"
        rid = "personal-example_personal-example-" + "나" * 31 + "_abcdef"
        rows = [(ordinary, "durable", "decision", "다" * 30), (rid, "durable", "personal-example", "라" * 30)]
        text, shown = mem_base._render_candidate_block(rows)
        self.assertEqual(2, shown, text)
        self.assertLessEqual(len(text.encode()), 600)
        line = text.splitlines()[-1]
        self.assertEqual(1, line.count(rid))
        head = f"- [durable/personal-example] `mem show {shlex.quote(rid)}`: 라"
        self.assertTrue(line.startswith(head), line)
        self.assertEqual(("durable", "personal-example", rid), self.reach_measure().candidate_of(line)[:3])
        twice = head.replace("] `", f"] {rid}: `").replace("`: ", "` ")
        self.assertGreater(len((text[:text.index(line)] + twice).encode()), 600)

    def test_example_lookup_uses_the_probe_deadline(self):
        self.seed("Synthetic note about the stock delivery.", "--headline", "Stock delivery note")
        self.case()
        code = '''import sys
sys.path.insert(0, sys.argv[1])
import mem
from unittest.mock import patch
now = [100.0]
mem._probe_clock = lambda: now[0]
real_connect = mem.sqlite3.connect
timeouts = []
def connect(*args, **kwargs):
    timeouts.append(kwargs["timeout"])
    return real_connect(*args, **kwargs)
with patch.object(mem.sqlite3, "connect", side_effect=connect):
    mem.personal_examples("stock reorder point", (), project=mem.project_key(), _lead=True, deadline=100.05)
assert timeouts and 0 < timeouts[0] <= 0.05, timeouts
def slow(*args, **kwargs):
    assert kwargs["deadline"] == 100.05
    now[0] = 100.06
    return ("fake", "durable", "personal-example", "Stock reorder point")
now[0] = 100.0
with patch.object(mem, "personal_examples", side_effect=slow):
    shown = mem.candidates("stock delivery note", typed=True, session_id="late-case",
                           project=mem.project_key(), deadline=100.05)
assert [row[3] for row in shown] == ["Stock delivery note"], shown
'''
        result = self.iso.run([sys.executable, "-c", code, str(ROOT / "tools/memory")], cwd=self.proj)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Stock delivery note", result.stdout)
        self.assertNotIn("personal-example", result.stdout)

    def test_locked_native_identity_cannot_spend_the_example_deadline(self):
        self.case()
        home = self.iso.root / "codex-state"
        home.mkdir()
        db = sqlite3.connect(home / "state_1.sqlite")
        try:
            db.execute("CREATE TABLE threads (id TEXT PRIMARY KEY)")
            db.execute("CREATE TABLE thread_spawn_edges (parent_thread_id TEXT, child_thread_id TEXT)")
            db.execute("INSERT INTO threads VALUES ('synthetic-root')")
            db.commit()
            db.execute("BEGIN EXCLUSIVE")
            code = '''import sys, time, sqlite3
sys.path.insert(0, sys.argv[1])
import mem
from unittest.mock import patch
identity = mem._session_identity()
assert "codex" in identity.session_ids()
waits, real = [], sqlite3.connect
def connect(target, *args, **kwargs):
    if "state_1.sqlite" in str(target):
        waits.append(kwargs["timeout"])
    return real(target, *args, **kwargs)
with patch.object(identity.sqlite3, "connect", side_effect=connect):
    start = time.monotonic()
    result = mem.personal_examples("stock reorder point", (), project="synthetic", _lead=True,
                                   deadline=start + 0.05)
    elapsed = time.monotonic() - start
    assert result == "", result
    assert elapsed < 0.4, elapsed
    assert len(waits) == 1 and 0 < waits[0] <= 0.05, waits
    # A longer allowance, or none, keeps the lookup's own half second; unreadable stays worker scope.
    assert mem._example_worker_reader(time.monotonic() + 30) is True
    assert mem._example_worker_reader() is True
    assert waits[1:] == [0.5, 0.5], waits
    # A spent deadline reads nothing and grants no scope.
    assert mem._example_worker_reader(time.monotonic() - 1) is None
    assert len(waits) == 3, waits
print("locked identity elapsed seconds:", round(elapsed, 3))
'''
            result = self.iso.run([sys.executable, "-c", code, str(ROOT / "tools/memory")], cwd=self.proj,
                                  extra={"CODEX_HOME": str(home), "CODEX_THREAD_ID": "synthetic-root"})
            self.assertEqual(result.returncode, 0, result.stderr)
            print(result.stdout.strip())
        finally:
            db.close()

    def test_labels_and_shapes_already_stored_show_without_a_label(self):
        shapes = (("field:재고-관리", "화분 재고 주문 시점 배송 지연"),
                  ("field:재고-주문", "재고 임계치 주문 타이밍 배송 지연 품절"),
                  ("field:inventory", "재고 주문 시점: 배송 나흘로 이틀 품절"),
                  ("field:operations", "화분 재고 재주문 시점: 남았을 때 주문해 품절"),
                  ("field:docs", "Stock reorder point"))
        korean = "몇 개 남았을 때 재고를 주문할지 정하는 함수를 만든다"
        for label, title in shapes:
            with self.subTest(label=label):
                rid = self.case(title, label=label)
                query = self.TASK if label == "field:docs" else korean
                self.assertIn(rid, self.probe(query, "--typed"))
                # A title moved into another language shares no word: the known limit.
                if label == "field:docs":
                    self.assertNotIn(rid, self.probe(korean, "--typed"))
                self.sql("UPDATE records SET status='superseded' WHERE id=?", (rid,))

    def test_no_match_and_another_project_leave_the_output_as_it_was(self):
        self.seed("Synthetic note about the stock delivery.", "--headline", "Stock delivery note")
        unrelated = "change the button color and check the screen"
        other = self.iso.root / "at-use-other"
        other.mkdir()
        before = [self.probe(None, "--typed"), self.probe(unrelated, "--typed"),
                  self.probe(None, "--typed", cwd=other)]
        rid = self.case()
        self.assertEqual(before[1], self.probe(unrelated, "--typed"))
        self.assertEqual(before[2], self.probe(None, "--typed", cwd=other))
        self.assertIn(rid, self.probe(None, "--typed"))
        self.sql("UPDATE records SET expires='2000-01-01' WHERE id=?", (rid,))
        self.assertEqual(before[0], self.probe(None, "--typed"))

    def test_the_prompt_hook_adds_it_to_typed_words_only(self):
        rid = self.case()
        env = self.hook_env()
        def hook(sid, prompt):
            return self.iso.run(["bash", str(ROOT / "hooks" / "mem-recall-inject.sh"), "--runtime", "claude",
                                 "--session-id", sid, "--cwd", str(self.proj), "--prompt", prompt],
                                extra=env, cwd=self.proj).stdout
        self.assertIn(rid, hook("typed", self.TASK))
        sent = f'<cross-session-message from="peer">{self.TASK}</cross-session-message>'
        self.assertNotIn(rid, hook("sent", sent))

    def test_who_saved_it_is_not_a_word_of_the_case(self):
        rid = self.case("Stock reorder point", "--entity", "maker-session:claude:synthetic-window")
        self.assertNotIn(rid, self.probe("check the claude maker session", "--typed"))
        self.assertIn(rid, self.probe(None, "--typed"))

    def test_save_help_keeps_the_users_words(self):
        self.assertIn("in the user's own words and language (do not translate them)",
                      " ".join(self.ok("add", "--help").stdout.split()))


class PersonalExampleTidyTest(CommonRuleCase):
    def test_common_rule_is_not_suppressed_by_same_example(self):
        result = self.mem("add", "durable", "personal-example", RULE, "--scope", "global",
                          "--headline", "Date column example", "--topic", "field:docs")
        example = json.loads(result.stdout.removeprefix("[example] "))["id"]
        got, _ = self.tidy("example-and-rule", [codex(SAID)], harness="codex", body=RULE)
        self.assertEqual(1, len(got["common"]))
        preference = got["common"][0]
        self.assertNotEqual(example, preference)
        self.assertEqual("preference", self.records("id=?", preference)[preference]["type"])
        again, _ = self.tidy("duplicate-rule", [codex(SAID)], harness="codex", body=RULE + " ", source_key="other-purpose")
        self.assertTrue(set(item["reason"] for item in again["skipped"]) & {"duplicate", "source-exists"})
        self.assertEqual(1, len(self.records("type='preference' AND status='active'")))


if __name__ == "__main__":
    unittest.main()
