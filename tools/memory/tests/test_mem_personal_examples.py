#!/usr/bin/env python3
"""Personal examples use real CLI and worker assembly on isolated synthetic memory."""
import os
import sys
import json
import sqlite3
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
        for query in ("artifact-receipt", "artifact-receipt artifact-receipt", "artifact-receipt artifact",
                      "artifact-receipt artifactreceipt", "artifact/receipt artifact_receipt"):
            with self.subTest(negative=query):
                self.assertEqual("", self.find(query, "--reader", "worker"))
                self.assertEqual("", self.find(query, "--reader", "worker", "--open", with_alias))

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
        self._check_example_selection("git-hub git_hub github", {}, [alias, plain])

    def test_unit_basename_inside_an_identifier_does_not_split_it(self):
        topic = "unit:qa/test"
        bad = self.seed("A synthetic editor note.", "--headline", "snapshot_test_result: editor font alignment",
                        "--topic", topic, rtype="personal-example")
        good = self.seed("Synthetic queue note.", "--headline", "Event manifest queue check",
                         "--topic", topic, rtype="personal-example")
        for prefix in ("snapshot_test_result", "unit:qa/test", "_qa/test.md_"):
            with self.subTest(prefix=prefix):
                self._check_example_selection(prefix + ": Inspect event manifest.",
                                              {good: "Synthetic queue note."}, [bad], topic)

    def test_compound_numbers_are_not_independent_terms(self):
        wrong = self.example("Font-200 font-500 editor preview", "Private font sample")
        right = self.example("HTTP status handling", "Private status sample")
        codes = self.example("HTTP-200 HTTP-500", "Private code sample")
        self._check_example_selection("Compare HTTP-200 and HTTP-500 status counts.",
                                      {right: "Private status sample", codes: "Private code sample"}, [wrong])
        self._check_example_selection("Compare HTTP-200 and RPC-404 counts.", {}, [codes, wrong])

    def test_repeated_code_number_cannot_supply_another_clue(self):
        wrong = self.example("HTTP-200 (200): editor icon badge color", "Private badge sample")
        good = self.example("HTTP-200 (200): proxy caching", "Private caching sample")
        codes = self.example("HTTP-200 (200) and HTTP-500 (500)", "Private codes sample")
        for prefix in ("HTTP-200 (200)", "HTTP-200", "200 (HTTP_200)", "HTTP200 (200)"):
            with self.subTest(prefix=prefix):
                self._check_example_selection(prefix + ": inspect proxy caching.",
                                              {good: "Private caching sample"}, [wrong, codes])
        self._check_example_selection("HTTP-200 and HTTP-500", {codes: "Private codes sample"}, [])
        self._check_example_selection("HTTP-200 (200) and HTTP-500 (500)",
                                      {codes: "Private codes sample"}, [])
        quota = self.example("Quota 200", "Private quota sample")
        self._check_example_selection("Check quota 200 for batch-1200", {quota: "Private quota sample"}, [])

    def test_markup_does_not_separate_a_code_from_its_number(self):
        badge = self.example("`HTTP-200` (200) editor badge", "Private badge details")
        for prefix in ("`HTTP-200` (200)", "HTTP-200 (`200`)", "**HTTP-200** [200]", "200（HTTP-200）"):
            with self.subTest(prefix=prefix):
                self._check_example_selection(prefix + " inspect proxy caching", {}, [badge])

    def test_a_quantity_can_have_the_same_value_as_a_code(self):
        rate = self.example("HTTP-200 throughput 200 requests per second", "Private throughput note")
        badge = self.example("HTTP-200 (200): editor icon badge color", "Private editor note")
        for text in ("Validate HTTP-200 at 200 rps.", "Validate HTTP-200 (200 rps).",
                     "Validate HTTP-200 (200) at 200 rps.", "Validate 200 rps with HTTP-200."):
            with self.subTest(text=text):
                self._check_example_selection(text, {rate: "Private throughput note"}, [badge])
        self._check_example_selection("Validate HTTP-200 at 400 rps.", {}, [rate, badge])

    def test_leading_quantity_and_parenthetical_code_share_one_slot(self):
        with_code = self.example("Concurrency 200 (HTTP-200)", "Private concurrency example")
        plain = self.example("Concurrency 200", "Private plain count")
        badge = self.example("200 (HTTP-200) editor icon badge", "Private status icon")
        for text in ("Check concurrency 200.", "Check concurrency 200 (HTTP-200)."):
            with self.subTest(text=text):
                self._check_example_selection(text, {with_code: "Private concurrency example",
                                                     plain: "Private plain count"}, [badge])
        self._check_example_selection("200 (HTTP-200) inspect proxy caching", {}, [with_code, badge, plain])

    def test_quoted_codes_keep_a_single_vote(self):
        badge = self.example('"HTTP-200" (200): editor icon badge color', "Private status legend")
        cache = self.example("HTTP-200 proxy caching", "Private caching advice")
        for code in ('"HTTP-200" (200)', "'HTTP-200' (200)", '“HTTP-200” (200)', 'HTTP-200 ("200")'):
            with self.subTest(code=code):
                self._check_example_selection("Inspect proxy caching for " + code,
                                              {cache: "Private caching advice"}, [badge])

    def test_formatting_does_not_consume_a_unit_symbol(self):
        scale = self.example("Scale 200 percent", "Private scale detail")
        self._check_example_selection("Scale HTTP-200 (200%)", {scale: "Private scale detail"}, [])
        self._check_example_selection('Scale "HTTP-200" (200)', {}, [scale])

    def test_unpaired_measurement_mark_preserves_a_dimension(self):
        model = self.example('Screen model S120 (120"): bracket alignment', "Private screen size")
        plain = self.example("Screen 120 inches", "Private screen measurement")
        for query in ('Check screen mounting at 120 inches.', 'Check screen S120 (120") installation.',
                      'Check screen S120 (120 inches) installation.'):
            with self.subTest(query=query):
                self._check_example_selection(query, {model: "Private screen size",
                                                      plain: "Private screen measurement"}, [])
        for code in ('S120 ("120")', 'S120 (`120`)', 'S120 (“120”)'):
            with self.subTest(code=code):
                self._check_example_selection("Screen " + code, {model: "Private screen size"}, [plain])

    def test_fused_word_keeps_compound_alias_terms_in_the_same_group(self):
        alias = self.example("OpenTelemetry collector batching", "Private batching note",
                             "--alias", "open-telemetry")
        plain = self.example("Telemetry collector buffering", "Private buffering note")
        for query in ("Inspect telemetry collector defaults.", "Inspect open-telemetry collector defaults.",
                      "OpenTelemetry: Inspect open-telemetry collector defaults."):
            with self.subTest(query=query):
                self._check_example_selection(query, {alias: "Private batching note",
                                                      plain: "Private buffering note"}, [])
        self._check_example_selection("OpenTelemetry open-telemetry", {}, [alias, plain])

    def test_punctuation_variants_of_one_word_cannot_create_a_second_match(self):
        bad = self.example("Re-run: editor font preview", "An unrelated font example",
                           "--alias", "Re-run typography preview")
        good = self.example("Artifact receipt verification", "A relevant artifact example")
        query = "Re-run the artifact receipt validation. Re-run, then compare manifest totals."
        listed = self.find(query, "--reader", "worker")
        self.assertNotIn(bad, listed)
        self.assertIn(good, listed)
        route = self.iso.root / "punctuation-route.json"
        route.write_text(json.dumps({"field": "code", "nodes": []}))
        args = SimpleNamespace(worker_type="stage", unit="qa/code-review", completion_gate=None,
                               worktree=str(self.proj), attempt_id="punctuation-test", artifact_root=None,
                               route_file=str(route), owner_route_binding=None)
        assembled = worker.unit_bootstrap_prompt(args, query, self.iso.env(), root=ROOT)
        self.assertNotIn(bad, assembled)
        self.assertIn(good, assembled)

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

    def test_hyphen_variants_are_one_matching_word(self):
        bad = self.example("Re-run editor font preview", "A synthetic unrelated editor situation")
        good = self.example("Re-run artifact receipt quality", "A synthetic related receipt situation")
        query = "Re-run artifact receipt publishing"
        self.assertNotIn(bad, self.find(query, "--reader", "worker"))
        self.assertIn(good, self.find(query, "--reader", "worker"))
        fused = self.example("Rerun artifact quality", "Another related synthetic example")
        self.assertIn(fused, self.find("Re-run artifact", "--reader", "worker"))
        self.assertEqual("", self.find("Re-run rerun", "--reader", "worker"))
        route = self.iso.root / "hyphen-route.json"
        route.write_text(json.dumps({"field": "code", "nodes": []}))
        args = SimpleNamespace(worker_type="stage", unit="qa/code-review", completion_gate=None,
                               worktree=str(self.proj), attempt_id="hyphen-test", artifact_root=None,
                               route_file=str(route), owner_route_binding=None)
        assembled = worker.unit_bootstrap_prompt(args, query, self.iso.env(), root=ROOT)
        self.assertNotIn(bad, assembled)
        self.assertIn(good, assembled)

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
            self.assertIn('mem examples "<context>"', bootstrap.read_text())


class PersonalExampleCaptureTest(CommonRuleCase):
    # Fixed model response: transcript assembly and apply remain the product code.
    SAID_EXAMPLE = "For the artifact receipt retry, compare the manifest before publishing; keep this as an example for later."
    BODY = "For the artifact receipt retry, compare the manifest before publishing."
    TITLE = "Artifact receipt retry manifest"

    def proposal(self, sid, quote=None, **changes):
        action = {"kind": "add", "type": "personal-example", "tier": "durable",
                  "body": self.BODY, "headline": self.TITLE, "topics": ["field:code"],
                  "evidence": {"session": sid, "quote": quote or self.SAID_EXAMPLE}}
        action.update(changes)
        return action

    def test_conversation_capture_find_open_and_repeat(self):
        path, sid, _ = self.assemble([codex(self.SAID_EXAMPLE)], harness="codex")
        got = self.apply(path, "case-first", [self.proposal(sid)])
        self.assertEqual([], got["rejected"])
        self.assertEqual(1, len(got["added"]))
        rid = got["added"][0]
        row = self.records("id=?", rid)[rid]
        self.assertEqual("project", row["scope"])
        self.assertIn("field:code", json.loads(row["topics"]))
        args = ("examples", "Review artifact receipt retry before release", "--topic", "field:code")
        titles = self.mem(*args).stdout
        self.assertIn(rid, titles)
        self.assertNotIn(self.BODY, titles)
        self.assertIn(self.BODY, self.mem(*args, "--open", rid).stdout)
        self.assertNotIn(rid, self.mem(*args, cwd=self.there).stdout)
        path2, sid2, _ = self.assemble([codex(self.SAID_EXAMPLE)], harness="codex")
        again = self.apply(path2, "case-again", [self.proposal(sid2)])
        self.assertFalse(again["added"])
        self.assertEqual(1, len(self.records("type='personal-example' AND status='active'")))

    def test_first_project_name_is_used_for_the_saved_case(self):
        from test_tidy_apply import load_fresh_mem
        import tidy_apply
        _path, sid, doc = self.assemble([codex(self.SAID_EXAMPLE)], harness="codex")
        action = self.proposal(sid)
        with self.iso.patched_environ(), mock.patch.object(
                tidy_decisions, "project_origin", side_effect=lambda _mem, _cwd, seed=False:
                "id:new-project" if seed else "path:unnamed-project"):
            mem = load_fresh_mem("mem_example_project_name")
            result = tidy_apply.apply_batch(mem, {"schema_version": 1, "batch_id": "first-name",
                                                  "actions": [action]}, doc, str(self.here))
        self.assertEqual([], result["rejected"])
        rid, = result["added"]
        self.assertEqual("id:new-project", self.records("id=?", rid)[rid]["cwd_origin"])

    def test_korean_user_request_through_capture_and_lookup(self):
        said = "합성 영수증 재시도에서 발행 전에 장부를 대조한 일을 다음에도 참고할 사례로 남겨줘."
        body = "합성 영수증 재시도에서 발행 전에 장부를 대조했다."
        path, sid, _ = self.assemble([codex(said)], harness="codex")
        got = self.apply(path, "korean-case", [self.proposal(
            sid, quote=said, body=body, headline="합성 영수증 재시도 장부 대조")])
        self.assertEqual([], got["rejected"])
        rid, = got["added"]
        args = ("examples", "합성 영수증 재시도 장부 점검", "--topic", "field:code")
        self.assertIn(rid, self.mem(*args).stdout)
        self.assertIn(body, self.mem(*args, "--open", rid).stdout)

    def test_global_refusal_cannot_be_used_to_widen_scope(self):
        said = self.SAID_EXAMPLE + " Do not use this for all projects."
        path, sid, _ = self.assemble([codex(said)], harness="codex")
        result = self.apply(path, "refuse-global", [self.proposal(sid, quote=said, scope="global")])
        self.assertFalse(result["added"])
        self.assertEqual("example-global-unconfirmed", result["rejected"][0]["reason"])

    def test_reprocessing_one_user_turn_does_not_save_a_paraphrase_twice(self):
        path, sid, _ = self.assemble([codex(self.SAID_EXAMPLE)], harness="codex")
        self.assertEqual(1, len(self.apply(path, "first-paraphrase", [self.proposal(sid)])["added"]))
        second = self.apply(path, "second-paraphrase", [self.proposal(
            sid, quote="keep this as an example for later.",
            body="The manifest was compared before the artifact receipt retry was published.")])
        self.assertFalse(second["added"])
        self.assertEqual(1, len(self.records("type='personal-example' AND status='active'")))

    def test_global_requires_the_users_explicit_scope_and_undo_works(self):
        said = self.SAID_EXAMPLE + " Keep it for all projects."
        path, sid, _ = self.assemble([codex(said)], harness="codex")
        got = self.apply(path, "global-example", [self.proposal(sid, quote=said, scope="global",
                                                              scope_evidence={"session": sid, "quote": said})])
        self.assertEqual([], got["rejected"])
        rid, = got["added"]
        self.assertEqual("global", self.records("id=?", rid)[rid]["scope"])
        args = ("examples", "Check artifact receipt retry", "--topic", "field:code")
        self.assertIn(rid, self.mem(*args, cwd=self.there).stdout)
        self.mem("tidy-undo", "global-example")
        self.assertNotIn(rid, self.mem(*args, cwd=self.there).stdout)

    def test_same_body_preference_and_example_remain_separate(self):
        path, sid, _ = self.assemble([codex(self.SAID_EXAMPLE)], harness="codex")
        example, = self.apply(path, "case-and-rule", [self.proposal(sid)])["added"]
        # A separate user rule is not suppressed merely because its text matches a case.
        self.seed("preference", self.BODY, "--topic", "field:code", scope="project")
        self.assertEqual(1, len(self.records("type='preference' AND status='active'")))
        self.assertEqual(1, len(self.records("type='personal-example' AND status='active'")))
        path2, sid2, _ = self.assemble([codex(self.SAID_EXAMPLE + " Again.")], harness="codex")
        again = self.apply(path2, "same-body-case", [self.proposal(sid2, quote=self.SAID_EXAMPLE + " Again.")])
        self.assertFalse(again["added"])
        self.assertEqual("active", self.records("id=?", example)[example]["status"])

    def test_tidy_correction_is_not_suppressed_by_an_example(self):
        path, sid, _ = self.assemble([codex(self.SAID_EXAMPLE)], harness="codex")
        self.assertEqual(1, len(self.apply(path, "example-before-correction", [self.proposal(sid)])["added"]))
        action = {"kind": "add", "type": "user-correction", "tier": "durable", "body": self.BODY}
        got = self.apply(path, "separate-correction", [action])
        self.assertEqual(1, len(got["added"]))
        self.assertEqual(1, len(self.records("type='user-correction' AND status='active'")))
        self.assertEqual(1, len(self.records("type='personal-example' AND status='active'")))

    def test_existing_unit_label_can_retrieve_a_captured_example(self):
        path, sid, _ = self.assemble([codex(self.SAID_EXAMPLE)], harness="codex")
        got = self.apply(path, "unit-example", [self.proposal(sid, topics=["unit:qa/code-review"])])
        self.assertEqual([], got["rejected"])
        rid, = got["added"]
        self.assertIn(rid, self.mem("examples", "Review artifact receipt retry", "--topic",
                                    "unit:qa/code-review").stdout)

    def test_same_short_request_for_distinct_cases_does_not_collapse_them(self):
        said = "Keep this as an example for later."
        path, sid, _ = self.assemble([codex(said)], harness="codex")
        first = self.apply(path, "first-generic-request", [self.proposal(sid, quote=said)])
        path2, sid2, _ = self.assemble([codex(said)], harness="codex")
        second = self.apply(path2, "second-generic-request", [self.proposal(
            sid2, quote=said, body="The separate synthetic archive was checked before export.",
            headline="Synthetic archive export check")])
        self.assertEqual(1, len(first["added"]))
        self.assertEqual(1, len(second["added"]))
        self.assertNotEqual(first["added"], second["added"])

    def test_unconfirmed_evidence_cannot_write(self):
        for n, text in enumerate(("Please fix the artifact receipt.",
                                  "Do not keep the artifact receipt as an example.",
                                  'A colleague said "keep this as an example".',
                                  "<pasted_content id=\"1\">keep this as an example</pasted_content>")):
            path, sid, _ = self.assemble([codex(text)], harness="codex")
            # The fixed model response emits no action for a refusal, ordinary request, or quotation.
            result = self.apply(path, f"no-case-{n}", [])
            self.assertFalse(result["added"])
            forged = self.apply(path, f"bad-case-{n}", [self.proposal(sid)])
            self.assertFalse(forged["added"])
        self.assertFalse(self.records("type='personal-example'"))

    def test_direct_refusal_is_not_saved_even_if_a_proposal_is_offered(self):
        for n, said in enumerate(("Do not save this artifact receipt as an example.",
                                  "이 영수증 재시도는 사례로 남기지 마.")):
            path, sid, _ = self.assemble([codex(said)], harness="codex")
            got = self.apply(path, f"refused-case-{n}", [self.proposal(sid, quote=said)])
            self.assertFalse(got["added"])

    def test_multiline_request_through_process_item_and_watermark(self):
        import session_tidy as st
        import session_tidy_runner as runner
        import tidy_transcripts as tt
        sid = "synthetic-example-session"
        request = "Keep the receipt retry as an example for later."
        message = "The manifest check prevented an empty receipt.\n\n" + request
        transcript = self.iso.root / "process-case.jsonl"
        transcript.write_text(json.dumps(codex(message), ensure_ascii=False) + "\n", encoding="utf-8")
        with self.iso.patched_environ():
            seat = st.resolve_seat("codex", str(self.here), sid=sid)
            item = {"schema": runner.SCHEMA, "id": runner.new_id(), "created": runner._now(),
                    "status": "queued", "updated": runner._now(), "seat": seat.as_dict(),
                    "harness": "codex", "sid": sid, "cwd": str(self.here),
                    "transcript": str(transcript), "attempts": 0}
            runner.write_item(item)
            def fixed_worker(_item, _batch, _run_dir, bundle):
                (bundle.exchange / "actions.json").write_text(json.dumps({"actions": [self.proposal(
                    sid, quote=request, headline="Receipt retry manifest check",
                    body="The synthetic receipt retry checked the manifest before publication.")]}), encoding="utf-8")
                return {"attempt_id": "synthetic-fixed-response"}
            with mock.patch.object(runner, "artifact_root_for", return_value=self.iso.root / "artifacts"), \
                 mock.patch.object(runner, "dispatch_worker", side_effect=fixed_worker), \
                 mock.patch.object(runner, "wait_worker"), mock.patch.object(runner, "notify"), \
                 mock.patch.object(runner, "publish_memory"):
                runner.process_item(item)
            result = runner.read_item(item["id"])
            self.assertEqual("notified", result["status"], result)
            self.assertEqual("applied", result["result"])
            self.assertEqual("", tt.read_pending("codex", sid, str(transcript)).text)
        saved = self.records("type='personal-example' AND status='active'")
        self.assertEqual(1, len(saved))
        rid, = saved
        query = ("examples", "Check receipt retry manifest", "--topic", "field:code")
        self.assertIn(rid, self.mem(*query).stdout)
        self.assertIn("synthetic receipt retry", self.mem(*query, "--open", rid).stdout)

    def test_over_budget_case_keeps_the_source_transcript_unread(self):
        import session_tidy as st
        import session_tidy_runner as runner
        import tidy_transcripts as tt
        sid = "synthetic-over-budget"
        request = "Keep the synthetic ledger reconciliation as an example for later."
        transcript = self.iso.root / "budget-case.jsonl"
        transcript.write_text(json.dumps(codex(request)) + "\n", encoding="utf-8")
        with self.iso.patched_environ():
            seat = st.resolve_seat("codex", str(self.here), sid=sid)
            item = {"schema": runner.SCHEMA, "id": runner.new_id(), "created": runner._now(),
                    "status": "queued", "updated": runner._now(), "seat": seat.as_dict(),
                    "harness": "codex", "sid": sid, "cwd": str(self.here),
                    "transcript": str(transcript), "attempts": 0}
            runner.write_item(item)
            def fixed_worker(_item, _batch, _run_dir, bundle):
                actions = [{"kind": "add", "type": "lesson", "tier": "durable",
                            "body": f"A different synthetic budget lesson number {n} for this project."}
                           for n in range(10)]
                actions.append(self.proposal(sid, quote=request, headline="Synthetic ledger reconciliation",
                                             body="The synthetic ledger reconciliation checked both totals."))
                (bundle.exchange / "actions.json").write_text(json.dumps({"actions": actions}), encoding="utf-8")
                return {"attempt_id": "synthetic-fixed-response"}
            with mock.patch.object(runner, "artifact_root_for", return_value=self.iso.root / "artifacts"), \
                 mock.patch.object(runner, "dispatch_worker", side_effect=fixed_worker), \
                 mock.patch.object(runner, "wait_worker"), mock.patch.object(runner, "notify"), \
                 mock.patch.object(runner, "publish_memory"):
                runner.process_item(item)
            result = runner.read_item(item["id"])
            self.assertEqual("notified", result["status"], result)
            self.assertIn(request, tt.read_pending("codex", sid, str(transcript)).text)
        self.assertFalse(self.records("type='personal-example' AND status='active'"))

    def test_review_multiline_inline_code_and_positive_negation(self):
        cases = [
            ("The manifest check prevented an empty receipt.\n\nKeep the receipt retry as an example for later.",
             "Keep the receipt retry as an example for later."),
            ("The `git status` check helped. Keep this as an example for later.",
             "Keep this as an example for later."),
            ("Don't let this get lost, keep the artifact receipt retry as an example for later.",
             "Don't let this get lost, keep the artifact receipt retry as an example for later."),
            ("이 영수증 재시도는 나중에 참고할 사례로 남겨두는 걸 잊지 마.",
             "이 영수증 재시도는 나중에 참고할 사례로 남겨두는 걸 잊지 마."),
        ]
        for n, (said, quote) in enumerate(cases):
            path, sid, _ = self.assemble([codex(said)], harness="codex")
            action = self.proposal(sid, quote=quote, headline=f"Receipt retry synthetic case {n}",
                                   body=f"The synthetic receipt retry check {n} verified the manifest.")
            got = self.apply(path, f"review-paragraph-{n}", [action])
            self.assertEqual(1, len(got["added"]), got)

    def test_ambiguous_short_quote_reuses_matching_case_from_two_turns(self):
        first = "Keep this as an example for later."
        second = "Keep this as an example for later."
        path, sid, _ = self.assemble([codex(first, when="2099-01-01T09:00:00Z"),
                                      codex(second, when="2099-01-02T09:00:00Z")], harness="codex")
        action = self.proposal(sid, quote=first, headline="Receipt retry manifest comparison")
        self.assertEqual(1, len(self.apply(path, "ambiguous-first", [action])["added"]))
        repeated = self.proposal(sid, quote="this as an example for later.",
                                 headline="Receipt retry manifest comparison",
                                 body="The manifest was compared before the artifact receipt retry was published.")
        self.assertFalse(self.apply(path, "ambiguous-second", [repeated])["added"])

    def test_long_typed_context_does_not_hide_the_users_request(self):
        request = "Keep the receipt retry as an example for later."
        said = ("Synthetic receipt context and check.\n" * 500) + request
        self.assertGreater(len(said), 16000)
        path, sid, _ = self.assemble([codex(said)], harness="codex")
        got = self.apply(path, "long-context-case", [self.proposal(sid, quote=request)])
        self.assertEqual(1, len(got["added"]), got)

    def test_an_unrelated_refusal_does_not_cancel_the_explicit_case_request(self):
        said = "Do not save the temporary credentials, but keep the artifact receipt retry as an example for later."
        quote = "keep the artifact receipt retry as an example for later."
        path, sid, _ = self.assemble([codex(said)], harness="codex")
        result = self.apply(path, "unrelated-refusal", [self.proposal(sid, quote=quote)])
        self.assertEqual(1, len(result["added"]), result)

    def test_repeated_short_quote_in_two_turns_does_not_duplicate_the_same_case(self):
        first = "Keep the synthetic receipt retry as an example for later."
        second = "Keep this as an example for later."
        path, sid, _ = self.assemble([codex(first, when="2099-01-01T09:00:00Z"),
                                      codex(second, when="2099-01-02T09:00:00Z")], harness="codex")
        original = self.proposal(sid, quote=first, headline="Synthetic receipt retry manifest",
                                 body="The synthetic receipt retry compared manifest checksums before publishing.")
        repeated = self.proposal(sid, quote=second, headline="Synthetic receipt retry manifest",
                                 body="Before publishing the synthetic receipt retry, the manifest checksums were compared.")
        self.assertEqual(1, len(self.apply(path, "repeated-first", [original])["added"]))
        self.assertFalse(self.apply(path, "repeated-second", [repeated])["added"])

    def test_review_global_each_project_and_protected_target(self):
        said = "Keep the artifact receipt retry as an example and make it available in each project."
        path, sid, _ = self.assemble([codex(said)], harness="codex")
        action = self.proposal(sid, quote=said, scope="global", scope_evidence={"session": sid, "quote": said})
        got = self.apply(path, "review-global", [action])
        self.assertEqual(1, len(got["added"]), got)
        rid, = got["added"]
        next_path, _sid, _ = self.assemble([codex("The receipt correction concerns two registries.")], harness="codex")
        bad = {"kind": "supersede", "scope": "global", "old_id": rid,
               "body": "The correction concerns two registries rather than receipt order."}
        result = self.apply(next_path, "review-global-target", [bad])
        self.assertFalse(result["added"])
        self.assertEqual("personal-example-protected", result["rejected"][0]["reason"])

    def test_review_repetition_and_two_examples_in_one_turn(self):
        said = "Keep the synthetic manifest receipt comparison as an example for later."
        for n, body in enumerate(("For the synthetic manifest receipt, compare both checksums before publishing.",
                                  "Before publishing the synthetic manifest receipt, verify that the two checksums agree.")):
            path, sid, _ = self.assemble([codex(said)], harness="codex")
            got = self.apply(path, f"review-repeat-{n}", [self.proposal(sid, quote=said, body=body,
                                                                       headline="Synthetic manifest receipt comparison")])
            self.assertEqual(1 if n == 0 else 0, len(got["added"]), got)
        both = "Keep the receipt retry as an example for later. Keep the archive review as a separate example for later."
        path, sid, _ = self.assemble([codex(both)], harness="codex")
        actions = [self.proposal(sid, quote="Keep the receipt retry as an example for later.",
                                 headline="Receipt retry case", body="The synthetic receipt retry checked a failed publish."),
                   self.proposal(sid, quote="Keep the archive review as a separate example for later.",
                                 headline="Archive review case", body="The synthetic archive review checked the manifest count.")]
        self.assertEqual(2, len(self.apply(path, "review-two-cases", actions)["added"]))

    def test_same_request_with_related_title_and_paraphrased_body_is_not_duplicated(self):
        said = "Keep the synthetic manifest receipt comparison as an example for later."
        cases = [("Synthetic manifest receipt comparison", "For the synthetic manifest receipt, compare both checksums before publishing."),
                 ("Manifest receipt checksum review", "Before publishing the synthetic manifest receipt, verify that the two checksums agree.")]
        for n, (title, body) in enumerate(cases):
            path, sid, _ = self.assemble([codex(said)], harness="codex")
            got = self.apply(path, f"review-changed-title-{n}", [self.proposal(sid, quote=said, headline=title, body=body)])
            self.assertEqual(1 if n == 0 else 0, len(got["added"]), got)

    def test_same_title_with_different_cases_is_not_merged(self):
        said = "Keep this as an example for later."
        bodies = ("The synthetic receipt review repaired a blocked network connection.",
                  "The synthetic archive review adjusted the printed invoice font.")
        for n, body in enumerate(bodies):
            path, sid, _ = self.assemble([codex(said)], harness="codex")
            got = self.apply(path, f"same-title-distinct-{n}", [self.proposal(
                sid, quote=said, body=body, headline="Synthetic review example")])
            self.assertEqual(1, len(got["added"]), got)

    def test_similar_cases_from_distinct_requests_are_not_merged_by_title(self):
        requests = ("Keep the first manifest inspection as an example for later.",
                    "Keep the second manifest inspection as an example for later.")
        bodies = ("The first synthetic receipt review compared checksum totals before publishing.",
                  "The second synthetic receipt review compared checksum totals before publishing.")
        for n, (said, body) in enumerate(zip(requests, bodies)):
            path, sid, _ = self.assemble([codex(said)], harness="codex")
            got = self.apply(path, f"similar-distinct-{n}", [self.proposal(
                sid, quote=said, body=body, headline="Synthetic receipt review")])
            self.assertEqual(1, len(got["added"]), got)

    def test_review_example_shares_new_record_budget(self):
        said = "Keep the synthetic ledger reconciliation as an example for later."
        path, sid, _ = self.assemble([codex(said)], harness="codex")
        actions = [{"kind": "add", "type": "lesson", "tier": "durable",
                    "body": f"A different synthetic lesson number {n} for the project."} for n in range(10)]
        actions.append(self.proposal(sid, quote=said, headline="Synthetic ledger reconciliation",
                                     body="The synthetic ledger reconciliation checked both totals."))
        got = self.apply(path, "review-budget", actions)
        self.assertEqual(10, len(got["added"]), got)
        self.assertEqual(1, got["discarded_over_budget"])

    def test_unavailable_store_does_not_silently_save_a_case(self):
        path, sid, _ = self.assemble([codex(self.SAID_EXAMPLE)], harness="codex")
        broken = self.iso.root / "broken-capture-store"
        broken.mkdir()
        (broken / "memory.db").write_text("not a database", encoding="utf-8")
        argv = self.argv(path, "broken-capture", [self.proposal(sid)])
        result = self.iso.run([sys.executable, ROOT / "tools/memory/mem.py", *argv],
                              cwd=self.here, extra={"MEM_STORE": str(broken)})
        self.assertNotEqual(0, result.returncode)
        self.assertFalse(self.records("type='personal-example'"))

    def test_quoted_and_nonhuman_text_cannot_be_used_as_the_evidence(self):
        rows = [codex('A colleague said "keep this as an example".'),
                codex("Keep this as an example for later.", kinds=("agents_md.instructions",))]
        quotes = ['keep this as an example', 'Keep this as an example for later.']
        for n, (row, quote) in enumerate(zip(rows, quotes)):
            path, sid, _ = self.assemble([row], harness="codex")
            result = self.apply(path, f"non-own-{n}", [self.proposal(sid, quote=quote)])
            self.assertFalse(result["added"])
            self.assertIn("example-evidence-unconfirmed", [r["reason"] for r in result["rejected"]])

    def test_quoted_or_code_text_is_not_user_request_evidence(self):
        quoted = "Keep this as an example for later."
        rows = [f"A colleague wrote ＂{quoted}＂ in their note.",
                f"The manual shows `{quoted}` in a sample.",
                f"The document says 「{quoted}」 but gives no direction.",
                f"An unclosed quotation begins: \"{quoted}"]
        for n, said in enumerate(rows):
            path, sid, _ = self.assemble([codex(said)], harness="codex")
            got = self.apply(path, f"quoted-source-{n}", [self.proposal(sid, quote=quoted)])
            self.assertFalse(got["added"], got)
            self.assertEqual("example-evidence-unconfirmed", got["rejected"][0]["reason"])

    def test_review2_global_refusal_even_with_scope_evidence(self):
        said = ("Keep the artifact receipt retry as an example for later. "
                "Keep it only in this project. Do not use it for all projects.")
        path, sid, _ = self.assemble([codex(said)], harness="codex")
        action = self.proposal(sid, quote="Keep the artifact receipt retry as an example for later.", scope="global",
                               scope_evidence={"session": sid, "quote": "Keep it only in this project. Do not use it for all projects."})
        got = self.apply(path, "r2-global-refusal", [action])
        self.assertFalse(got["added"], got)

    def test_review2_global_scope_partial_refusal_and_nonexclusive_affirmation(self):
        negative = "Keep the receipt retry as an example. Do not make it available in all projects."
        path, sid, _ = self.assemble([codex(negative)], harness="codex")
        action = self.proposal(sid, quote="Keep the receipt retry as an example.", scope="global",
                               scope_evidence={"session": sid, "quote": "all projects"})
        self.assertFalse(self.apply(path, "r2-scope-partial", [action])["added"])
        positive = "Keep the receipt retry as an example. Do not restrict it only in this project; make it available in all projects."
        path, sid, _ = self.assemble([codex(positive)], harness="codex")
        action = self.proposal(sid, quote="Keep the receipt retry as an example.", scope="global",
                               scope_evidence={"session": sid, "quote": "Do not restrict it only in this project; make it available in all projects."})
        result = self.apply(path, "r2-scope-positive", [action])
        self.assertEqual(1, len(result["added"]), result)

    def test_two_ordinal_cases_in_one_sentence_are_both_kept(self):
        said = ("Keep the first manifest inspection as an example and keep the second manifest "
                "inspection as a separate example for later.")
        path, sid, _ = self.assemble([codex(said)], harness="codex")
        actions = [self.proposal(sid, quote=said, headline=f"{ordinal.title()} manifest inspection",
                                 body=f"The {ordinal} synthetic receipt review compared checksum totals before publishing.")
                   for ordinal in ("first", "second")]
        result = self.apply(path, "r2-ordinal-same-sentence", actions)
        self.assertEqual(2, len(result["added"]), result)

    def test_project_only_scope_is_not_global_in_korean_or_english(self):
        cases = [("Keep this case as an example. This project only.", "This project only."),
                 ("이 기록은 사례로 남겨줘. 이번 프로젝트에만 남겨줘.", "이번 프로젝트에만 남겨줘.")]
        for n, (said, scope) in enumerate(cases):
            path, sid, _ = self.assemble([codex(said)], harness="codex")
            action = self.proposal(sid, quote=said, scope="global",
                                   scope_evidence={"session": sid, "quote": scope})
            got = self.apply(path, f"project-only-{n}", [action])
            self.assertFalse(got["added"], got)

    def test_scope_statement_from_a_different_session_does_not_widen_the_case(self):
        request = "Keep the artifact receipt retry as an example for later."
        scope = "Make the other synthetic case available in every project."
        path, sid, doc = self.assemble([codex(request)], harness="codex")
        _other, other_sid, other_doc = self.assemble([codex(scope)], harness="codex")
        doc["sessions"].extend(other_doc["sessions"])
        path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        action = self.proposal(sid, quote=request, scope="global",
                               scope_evidence={"session": other_sid, "quote": scope})
        result = self.apply(path, "r2-cross-session-scope", [action])
        self.assertFalse(result["added"])
        self.assertEqual("example-global-unconfirmed", result["rejected"][0]["reason"])

    def test_review2_partial_citation_of_refusal_does_not_save(self):
        said = "Please do not save the artifact receipt retry as an example for later."
        path, sid, _ = self.assemble([codex(said)], harness="codex")
        got = self.apply(path, "r2-partial-refusal", [self.proposal(
            sid, quote="save the artifact receipt retry as an example for later.")])
        self.assertFalse(got["added"], got)

    def test_partial_refusal_is_not_overridden_by_a_different_positive_clause(self):
        said = ("Do not save the passwords as an example, but keep the artifact receipt retry "
                "as an example for later.")
        path, sid, _ = self.assemble([codex(said)], harness="codex")
        rejected = self.proposal(sid, quote="save the passwords as an example")
        result = self.apply(path, "r2-mixed-refusal", [rejected])
        self.assertFalse(result["added"], result)
        accepted = self.proposal(sid, quote="keep the artifact receipt retry as an example for later.")
        result = self.apply(path, "r2-mixed-positive", [accepted])
        self.assertEqual(1, len(result["added"]), result)

    def test_review2_paired_quotes_and_multibacktick_code_are_not_user_requests(self):
        quoted = "Keep the artifact receipt retry as an example for later."
        rows = [f"A colleague wrote «{quoted}» in the synthetic note.",
                f"The manual shows ``{quoted} This uses `receipt` inside.`` in the synthetic note."]
        for n, said in enumerate(rows):
            path, sid, _ = self.assemble([codex(said)], harness="codex")
            got = self.apply(path, f"r2-quoted-{n}", [self.proposal(sid, quote=quoted)])
            self.assertFalse(got["added"], got)

    def test_review2_headings_possessives_and_scope_qualified_affirmation(self):
        request = "Keep the artifact receipt retry as an example for later."
        rows = ["Outcome: The manifest check caught a missing receipt.\n\n" + request,
                "The reviewers' checklist caught the receipt mismatch.\n\n" + request,
                "Don't keep it only in this chat. " + request]
        for n, said in enumerate(rows):
            path, sid, _ = self.assemble([codex(said)], harness="codex")
            quote = said if n == 2 else request
            got = self.apply(path, f"r2-affirm-{n}", [self.proposal(
                sid, quote=quote, headline=f"Receipt synthetic case {n}",
                body=f"The synthetic receipt check number {n} verified the manifest.")])
            self.assertEqual(1, len(got["added"]), got)

    def test_repeated_request_citation_with_case_in_its_setup_is_one_case(self):
        said = "This case caught an empty receipt; keep this as an example for later."
        path, sid, _ = self.assemble([codex(said)], harness="codex")
        first = self.proposal(sid, quote=said, headline="Empty receipt case",
                              body="The synthetic publication lacked a receipt after the first check.")
        second = self.proposal(sid, quote="keep this as an example for later.", headline="Empty receipt case",
                               body="A later synthetic audit found the missing publication evidence.")
        self.assertEqual(1, len(self.apply(path, "case-setup-first", [first])["added"]))
        self.assertFalse(self.apply(path, "case-setup-repeat", [second])["added"])

    def test_review2_same_request_disjoint_paraphrase_and_two_named_cases(self):
        said = "Keep the artifact receipt retry as an example for later."
        path, sid, _ = self.assemble([codex(said)], harness="codex")
        title = "Artifact receipt retry manifest"
        bodies = ("Before publishing the receipt retry, compare both checksums in the manifest.",
                  "At re-release, verify the pair of digests written in the artifact manifest.")
        for n, body in enumerate(bodies):
            got = self.apply(path, f"r2-paraphrase-{n}", [self.proposal(sid, quote=said, headline=title, body=body)])
            self.assertEqual(1 if n == 0 else 0, len(got["added"]), got)
        both = ("Keep the first manifest inspection as an example for later. "
                "Keep the second manifest inspection as a separate example for later.")
        path, sid, _ = self.assemble([codex(both)], harness="codex")
        actions = [self.proposal(sid, quote=f"Keep the {ordinal} manifest inspection as " +
                                 ("an example" if ordinal == "first" else "a separate example") + " for later.",
                                 headline=f"{ordinal.title()} manifest inspection",
                                 body=f"The {ordinal} synthetic receipt review compared checksum totals before publishing.")
                   for ordinal in ("first", "second")]
        got = self.apply(path, "r2-two-cases", actions)
        self.assertEqual(2, len(got["added"]), got)

    def test_review3_global_scope_must_belong_to_the_same_case(self):
        request = "Keep the artifact receipt retry as an example for later."
        rows = [(request + " Save it for this project.", "Save it for this project.", False),
                ("Keep the artifact receipt retry as an example in this project only. Make the archive export case available in all projects.",
                 "Make the archive export case available in all projects.", False),
                (request + " Make it available in all projects and not just this project.",
                 "Make it available in all projects and not just this project.", True)]
        for n, (said, scope, allowed) in enumerate(rows):
            path, sid, _ = self.assemble([codex(said)], harness="codex")
            case = request if n != 1 else "Keep the artifact receipt retry as an example in this project only."
            got = self.apply(path, f"r3-scope-{n}", [self.proposal(
                sid, quote=case, scope="global", scope_evidence={"session": sid, "quote": scope},
                headline=f"Artifact receipt retry scope {n}", body=f"Synthetic artifact receipt retry scope fixture {n}.")])
            self.assertEqual(1 if allowed else 0, len(got["added"]), got)
            if allowed:
                rid, = got["added"]
                self.assertIn(rid, self.mem("examples", "artifact receipt retry scope", "--topic", "field:code", cwd=self.there).stdout)

    def test_global_scope_can_use_a_natural_universal_expression(self):
        said = "Keep the artifact receipt retry as an example for later. Make it universally available."
        path, sid, _ = self.assemble([codex(said)], harness="codex")
        action = self.proposal(sid, quote="Keep the artifact receipt retry as an example for later.",
                               scope="global", scope_evidence={"session": sid, "quote": "Make it universally available."})
        result = self.apply(path, "universal-scope", [action])
        self.assertEqual(1, len(result["added"]), result)

    def test_global_scope_cannot_use_a_pronoun_to_attach_another_named_case(self):
        said = ("Keep the artifact receipt retry as an example for later. "
                "Make it available for the archive export case in all projects.")
        path, sid, _ = self.assemble([codex(said)], harness="codex")
        action = self.proposal(sid, quote="Keep the artifact receipt retry as an example for later.",
                               scope="global", scope_evidence={"session": sid,
                               "quote": "Make it available for the archive export case in all projects."})
        result = self.apply(path, "pronoun-other-case", [action])
        self.assertFalse(result["added"], result)

    def test_generated_title_or_pronoun_cannot_attach_another_scope_subject(self):
        request = "Keep the artifact receipt retry as an example for later."
        scopes = ("Make the archive export case available in all projects.",
                  "Make it available for archive exports in all projects.")
        for n, scope in enumerate(scopes):
            path, sid, _ = self.assemble([codex(request + " " + scope)], harness="codex")
            action = self.proposal(sid, quote=request, headline="Artifact receipt and archive export",
                                   scope="global", scope_evidence={"session": sid, "quote": scope})
            result = self.apply(path, f"scope-title-or-pronoun-{n}", [action])
            self.assertFalse(result["added"], result)

    def test_global_scope_can_refer_to_the_case_across_future_work(self):
        said = "Keep the artifact receipt retry as an example for later. Make it accessible in all my future work."
        path, sid, _ = self.assemble([codex(said)], harness="codex")
        action = self.proposal(sid, quote="Keep the artifact receipt retry as an example for later.",
                               scope="global", scope_evidence={"session": sid,
                               "quote": "Make it accessible in all my future work."})
        result = self.apply(path, "future-work-scope", [action])
        self.assertEqual(1, len(result["added"]), result)

    def test_review3_process_item_preserves_provenance_and_scope(self):
        import session_tidy as st
        import session_tidy_runner as runner
        import tidy_transcripts as tt
        direct = "Please keep the `git status` manifest check as an example for later."
        excerpt = "Keep the artifact receipt retry as an example for later."
        scope_sentence = "Make the archive export case available in all projects."
        cases = [
            ("Outcome: The synthetic check succeeded.\n\n" + direct, direct, None, True),
            ("Manual excerpt: The following line is a sample prompt.\n\n" + excerpt, excerpt, None, False),
            ("Keep the artifact receipt retry as an example for later. " + scope_sentence,
             "Keep the artifact receipt retry as an example for later.", scope_sentence, False),
        ]
        for n, (said, quote, scope, should_add) in enumerate(cases):
            sid = f"synthetic-review3-process-{n}"
            transcript = self.iso.root / f"review3-process-{n}.jsonl"
            transcript.write_text(json.dumps(codex(said), ensure_ascii=False) + "\n", encoding="utf-8")
            with self.iso.patched_environ():
                seat = st.resolve_seat("codex", str(self.here), sid=sid)
                item = {"schema": runner.SCHEMA, "id": runner.new_id(), "created": runner._now(),
                        "status": "queued", "updated": runner._now(), "seat": seat.as_dict(),
                        "harness": "codex", "sid": sid, "cwd": str(self.here),
                        "transcript": str(transcript), "attempts": 0}
                runner.write_item(item)
                def fixed_worker(_item, _batch, _run_dir, bundle):
                    options = {"scope": "global", "scope_evidence": {"session": sid, "quote": scope}} if scope else {}
                    action = self.proposal(sid, quote=quote, headline=f"Synthetic receipt process case {n}",
                                           body=f"Synthetic receipt manifest process check number {n}.", **options)
                    (bundle.exchange / "actions.json").write_text(json.dumps({"actions": [action]}), encoding="utf-8")
                    return {"attempt_id": "synthetic-fixed-response"}
                before = len(self.records("type='personal-example' AND status='active'"))
                with mock.patch.object(runner, "artifact_root_for", return_value=self.iso.root / "artifacts"), \
                     mock.patch.object(runner, "dispatch_worker", side_effect=fixed_worker), \
                     mock.patch.object(runner, "wait_worker"), mock.patch.object(runner, "notify"), \
                     mock.patch.object(runner, "publish_memory"):
                    runner.process_item(item)
                result = runner.read_item(item["id"])
                self.assertEqual("notified", result["status"], result)
                self.assertEqual("applied", result["result"])
                self.assertEqual("", tt.read_pending("codex", sid, str(transcript)).text)
                after = len(self.records("type='personal-example' AND status='active'"))
                self.assertEqual(before + int(should_add), after)
        self.assertEqual("", self.mem("examples", "artifact receipt retry manifest", "--topic", "field:code", cwd=self.there).stdout)

    def test_korean_global_scope_is_bound_to_the_selected_case(self):
        first = "영수증 재시도를 사례로 남겨줘."
        other = "보관 문서 내보내기 사례는 모든 프로젝트에서 활용해줘."
        path, sid, _ = self.assemble([codex(first + " " + other)], harness="codex")
        action = self.proposal(sid, quote=first, body="합성 영수증 재시도에서 장부를 대조했다.",
                               headline="영수증 재시도 장부 대조", scope="global",
                               scope_evidence={"session": sid, "quote": other})
        result = self.apply(path, "korean-other-global", [action])
        self.assertFalse(result["added"], result)
        first = "영수증 재시도를 사례로 남겨줘."
        scope = "이 사례를 모든 프로젝트에서 참고해줘."
        path, sid, _ = self.assemble([codex(first + " " + scope)], harness="codex")
        action = self.proposal(sid, quote=first, body="합성 영수증 재시도에서 장부를 대조했다.",
                               headline="영수증 재시도 장부 대조", scope="global",
                               scope_evidence={"session": sid, "quote": scope})
        self.assertEqual(1, len(self.apply(path, "korean-global", [action])["added"]))

    def test_global_scope_with_unidentified_case_does_not_adopt_another_case_scope(self):
        request = "Keep this as an example for later."
        scope = "Make the archive export case available in all projects."
        path, sid, _ = self.assemble([codex(request + " " + scope)], harness="codex")
        action = self.proposal(sid, quote=request, headline="Example", scope="global",
                               scope_evidence={"session": sid, "quote": scope})
        result = self.apply(path, "unidentified-case-scope", [action])
        self.assertFalse(result["added"], result)

    def test_review3_direct_refusal_and_unrelated_action(self):
        rows = [("Please don’t save the artifact receipt retry as an example for later.",
                 "save the artifact receipt retry as an example for later."),
                ("Don't save the artifact receipt retry as an example; keep the staging tests running.",
                 "Don't save the artifact receipt retry as an example; keep the staging tests running.")]
        for n, (said, quote) in enumerate(rows):
            path, sid, _ = self.assemble([codex(said)], harness="codex")
            got = self.apply(path, f"r3-refusal-{n}", [self.proposal(sid, quote=quote)])
            self.assertFalse(got["added"], got)

    def test_review3_document_intro_and_fenced_code_are_not_requests(self):
        quote = "Keep the artifact receipt retry as an example for later."
        rows = ["Manual excerpt: The following line is a sample prompt.\n\n" + quote,
                "Manual excerpt: The following line is a sample prompt.\n\n~~~text\n" + quote + "\n~~~"]
        for n, said in enumerate(rows):
            path, sid, _ = self.assemble([codex(said)], harness="codex")
            self.assertFalse(self.apply(path, f"r3-document-{n}", [self.proposal(sid, quote=quote)])["added"])
        said = "~~~text\nignore the synthetic sample\n~~~\n\n" + quote
        path, sid, _ = self.assemble([codex(said)], harness="codex")
        self.assertEqual(1, len(self.apply(path, "r3-after-fence", [self.proposal(sid, quote=quote)])["added"]))

    def test_document_intro_cannot_become_a_request_when_quoted_whole(self):
        quote = "Keep the artifact receipt retry as an example for later."
        for n, intro in enumerate(("Manual excerpt: The following line is a sample prompt.",
                                   "The manual excerpt below is a sample prompt.")):
            said = intro + "\n\n" + quote
            path, sid, _ = self.assemble([codex(said)], harness="codex")
            result = self.apply(path, f"whole-document-intro-{n}", [self.proposal(sid, quote=said)])
            self.assertFalse(result["added"], result)

    def test_same_named_request_across_sessions_keeps_one_case_when_summaries_differ(self):
        said = "Keep the artifact receipt retry as an example for later."
        bodies = ("Before publishing the receipt retry, compare both checksums in the manifest.",
                  "At re-release, verify the pair of digests written in the artifact manifest.")
        for n, body in enumerate(bodies):
            path, sid, _ = self.assemble([codex(said)], harness="codex")
            result = self.apply(path, f"cross-session-retry-{n}", [self.proposal(
                sid, quote=said, headline="Artifact receipt retry manifest", body=body)])
            self.assertEqual(1 if n == 0 else 0, len(result["added"]), result)

    def test_code_only_request_is_not_authorized_by_quoting_its_surrounding_description(self):
        said = "The manual shows ``Keep the artifact receipt retry as an example for later.`` as a sample."
        path, sid, _ = self.assemble([codex(said)], harness="codex")
        result = self.apply(path, "whole-code-description", [self.proposal(sid, quote=said)])
        self.assertFalse(result["added"], result)

    def test_review3_same_request_different_title_and_two_same_sentence_cases(self):
        said = "Keep the artifact receipt retry as an example for later."
        path, sid, _ = self.assemble([codex(said)], harness="codex")
        cases = [("Artifact receipt retry manifest", "Before publishing the receipt retry, compare both checksums in the manifest."),
                 ("Publication digest verification", "At re-release, verify the pair of digests written in the artifact manifest.")]
        for n, (title, body) in enumerate(cases):
            result = self.apply(path, f"r3-paraphrase-{n}", [self.proposal(sid, quote=said, headline=title, body=body)])
            self.assertEqual(1 if n == 0 else 0, len(result["added"]), result)
        said = ("Keep the staging manifest inspection as an example and keep the production manifest "
                "inspection as a separate example for later.")
        path, sid, _ = self.assemble([codex(said)], harness="codex")
        actions = [self.proposal(sid, quote="Keep the staging manifest inspection as an example",
                                 headline="Staging manifest inspection",
                                 body="For staging releases, the synthetic receipt review compared checksum totals before publishing."),
                   self.proposal(sid, quote="keep the production manifest inspection as a separate example for later.",
                                 headline="Production manifest inspection",
                                 body="For production releases, the synthetic receipt review compared checksum totals before publishing.")]
        self.assertEqual(2, len(self.apply(path, "r3-two", actions)["added"]))

    def test_generic_followup_does_not_merge_a_different_named_case(self):
        first = "Keep the staging manifest inspection as an example for later."
        second = "Keep this as an example for later."
        path, sid, _ = self.assemble([codex(first, when="2099-01-01T09:00:00Z"),
                                      codex(second, when="2099-01-02T09:00:00Z")], harness="codex")
        first_action = self.proposal(sid, quote=first, headline="Staging manifest inspection",
                                     body="For staging releases, the synthetic receipt review compared checksum totals before publishing.")
        second_action = self.proposal(sid, quote=second, headline="Production manifest inspection",
                                      body="For production releases, the synthetic receipt review compared checksum totals before publishing.")
        self.assertEqual(1, len(self.apply(path, "generic-staging", [first_action])["added"]))
        result = self.apply(path, "generic-production", [second_action])
        self.assertEqual(1, len(result["added"]), result)

    def test_unicode_casefold_preserves_the_cited_source_span(self):
        said = "Keep the Straße receipt retry as an example for later."
        path, sid, _ = self.assemble([codex(said)], harness="codex")
        result = self.apply(path, "unicode-casefold", [self.proposal(
            sid, quote="KEEP THE STRASSE RECEIPT RETRY AS AN EXAMPLE FOR LATER.")])
        self.assertEqual(1, len(result["added"]), result)

    def test_identical_generic_requests_without_timestamps_keep_distinct_cases(self):
        said = "Keep this as an example for later."
        path, sid, _ = self.assemble([codex(said, when=None), codex(said, when=None)], harness="codex")
        actions = [self.proposal(sid, quote=said, headline="Staging receipt inspection",
                                 body="The staging synthetic receipt was inspected before publication."),
                   self.proposal(sid, quote=said, headline="Production archive review",
                                 body="The production synthetic archive was verified before retention.")]
        result = self.apply(path, "generic-no-timestamps", actions)
        self.assertEqual(2, len(result["added"]), result)

    def test_review3_inline_code_target_unicode_and_location_negation(self):
        rows = [("Outcome: The synthetic retry succeeded.\n\nPlease keep the `git status` manifest check as an example for later.",
                 "Please keep the `git status` manifest check as an example for later."),
                ("Keep the Straße receipt retry as an example for later.",
                 "Keep the Straße receipt retry as an example for later."),
                ("이 채팅에만 저장하지 말고 영수증 재시도를 다음에 참고할 사례로 남겨줘.",
                 "이 채팅에만 저장하지 말고 영수증 재시도를 다음에 참고할 사례로 남겨줘."),
                ("Don't keep it only in this chat—keep the artifact receipt retry as an example for later.",
                 "Don't keep it only in this chat—keep the artifact receipt retry as an example for later.")]
        for n, (said, quote) in enumerate(rows):
            path, sid, _ = self.assemble([codex(said)], harness="codex")
            got = self.apply(path, f"r3-direct-{n}", [self.proposal(
                sid, quote=quote, headline=f"Synthetic direct example {n}",
                body=f"Synthetic receipt and manifest check for direct example number {n}.")])
            self.assertEqual(1, len(got["added"]), got)

    def test_missing_labels_and_unconfirmed_global_are_refused(self):
        path, sid, _ = self.assemble([codex(self.SAID_EXAMPLE)], harness="codex")
        for n, change in enumerate(({"topics": []}, {"headline": ""}, {"scope": "global"},
                                    {"topics": ["unit:invented/missing"]}, {"evidence": None})):
            got = self.apply(path, f"bad-fields-{n}", [self.proposal(sid, **change)])
            self.assertFalse(got["added"])
        self.assertFalse(self.records("type='personal-example'"))

class PersonalExampleTidyTest(CommonRuleCase):
    def test_common_rule_is_not_suppressed_by_same_example(self):
        example = self.seed("personal-example", RULE, "--headline", "Date column example", "--topic", "field:docs")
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
