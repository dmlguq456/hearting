"""A labelled folder that gains a git address still reads what it kept under its label (D-96).

Nothing is moved: a copy of the folder carries the same label, so both folders go on reading it.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import json
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path

from helpers import MEMORY_DIR, git
from test_folder_label_move import LABEL, MARK, LabelledFolders

UTILITIES = Path(__file__).resolve().parents[3] / "utilities"
sys.path.append(str(UTILITIES))
import mem_base  # noqa: E402
from test_tidy_common_rules import CommonRuleCase, claude  # noqa: E402

ADDRESS = "git:example.invalid/team/docs"
KEPT = "id:" + LABEL
PROMISE = "unresolved-obligation"
# What a panel, a running worker and the browse page read, in one process of the folder.
IN_PROCESS = """
import json, sqlite3, sys
from pathlib import Path
import mem, worker_bootstrap
folder, rid = Path(sys.argv[1]), sys.argv[2]
project = mem.project_key(folder)
visible, changed = mem.reference_view([{"id": rid, "body_sha256": "0" * 64}], project=project, labels=["field:docs"])
evidence = mem.record_evidence([rid], project=project)[rid]
state = worker_bootstrap.memory_record_states([{"id": rid}], labels=["field:docs"], worktree=folder)[rid]
mem._embedding_encode = lambda texts: [[mem._EMBEDDING_DIM ** -0.5] * mem._EMBEDDING_DIM for _ in texts]
con = mem.get_con()
near = mem._embedding_neighbors_inner("orchid", set(), con, tier=None, scope=None, cwd=project,
                                      include_superseded=False, topic=None)
topics = mem._browse_cooc(con, [{"id": rid, "updated": "", "entities": []}])["topics"]
print(json.dumps({"visible": list(visible), "changed": [c["id"] for c in changed], "evidence": evidence["state"],
                  "history": [h["body"] for h in evidence["history"]], "state": state,
                  "neighbors": [row[0] for row in near], "browse": sorted(t["name"] for t in topics)}))
"""


def give_address(folder, name="docs"):
    git(folder, "init")
    git(folder, "remote", "add", "origin", f"git@example.invalid:team/{name}.git")


class AddressCase(LabelledFolders, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self._label()
        self.folder = self.folders["a"]

    def add(self, body, tier="durable", rtype="decision", *args, **options):
        return self._written_id(self._ok("a", "add", tier, rtype, body, "--headline", body, *args, **options))

    def out(self, *args, **options):
        return self._ok("a", *args, **options).stdout

    def sql(self, query, params=(), name="a"):
        with sqlite3.connect(self.stores[name] / "memory.db") as con:
            return con.execute(query, params).fetchall()

    def held(self, rid, *columns, name="a"):
        return self.sql(f"SELECT {','.join(columns)} FROM records WHERE id=?", (rid,), name)[0]


class ReadTest(AddressCase):
    def test_every_reader_shows_what_the_folder_kept_before_its_address(self):
        promise = self.add("orchid promise to send the venue list is still open", rtype=PROMISE)
        rule = self.add("orchid tables put the date in the first column", rtype="user-correction")
        note = self.add("orchid catering draft is being compared today", tier="working", rtype="note")
        topic = self.add("orchid seats are kept in one list", rtype="convention")
        labelled = self.add("orchid worker rule keeps the short title", "durable", "convention", "--topic", "field:docs",
                            "--topic", "orchid-seats")
        kept = {promise, rule, note, topic, labelled}
        before = self.out("inject")
        self.assertTrue(all(rid[-6:] in before for rid in (promise, rule, note)), before)

        give_address(self.folder)
        self.assertEqual(self._keys(self.folder), [ADDRESS] * 2)
        self.assertEqual(self.out("inject"), before)
        self.assertTrue(all(self._sees("a", rid, "orchid") for rid in kept))
        for deep in (self.folder / "2026.12" / "talk",):
            self.assertTrue(self._sees("a", promise, "orchid", cwd=deep))
        self.assertIn(labelled, self.out("recall", "orchid", "--topic", "orchid-seats"))
        self.assertIn(labelled, self.out("recall", "", "--topic", "orchid-seats"))
        self.assertIn("orchid promise", self.out("recall", "orchid", "--full"))
        self.assertIn(labelled, self.out("topics", "orchid-seats"))
        self.assertIn("orchid-seats: 1", self.out("topics"))
        self.assertIn("orchid promise", self.out("show", promise, "--no-touch"))
        self.assertIn(promise, self.out("candidates", "orchid promise venue list"))
        self.assertIn(labelled, self.out("bootstrap-context", "--cwd", self.folder, "--topic", "field:docs"))
        self.assertIn(rule, self.out("bootstrap-context", "--cwd", self.folder, "--query", "orchid tables date column"))
        snapshot = self.out("curate-snapshot")
        self.assertTrue(all(f"[{rid}]" in snapshot for rid in kept), snapshot)
        self.assertIn(rule, self.out("promote-candidates"))
        self.assertIn("[project] 5 records", self.out("project"))

        fresh = self.add("orchid parking is booked for the talk", "durable", "decision", "--topic", "orchid-seats")
        self.assertEqual(self._names(), {**dict.fromkeys(kept, KEPT), fresh: ADDRESS})
        self.assertRegex(self._ok("a", "add", "durable", "decision", "orchid chairs arrive one day early",
                                  "--topic", "orchid-seats").stderr, rf"same topic: .*{labelled}")
        self.assertTrue(self._sees("a", fresh, "orchid") and self._sees("a", promise, "orchid"))

    def test_what_reads_the_store_without_a_command_knows_the_kept_records_too(self):
        rule = self.add("orchid worker rule keeps the short title", "durable", "convention", "--topic", "field:docs",
                        "--topic", "orchid-title", "--source", "orchid-rule")
        self.add("orchid worker rule keeps the long title", "durable", "convention", "--topic", "field:docs",
                 "--topic", "orchid-title", "--source", "orchid-rule")
        give_address(self.folder)
        result = subprocess.run([sys.executable, "-c", IN_PROCESS, str(self.folder), rule], cwd=self.folder,
                                env={**self._environment("a"), "PYTHONPATH": f"{MEMORY_DIR}:{UTILITIES}"},
                                text=True, capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        got = json.loads(result.stdout)
        self.assertEqual((got["visible"], got["changed"]), ([rule], [rule]))
        self.assertEqual((got["evidence"], got["history"]), ("active", ["orchid worker rule keeps the short title"]))
        self.assertTrue(got["state"].endswith("; still qualifies for this recipient"), got["state"])
        self.assertEqual((got["neighbors"], got["browse"]), ([rule], ["field:docs", "orchid-title"]))

    def test_a_topic_someone_wrote_under_the_label_comes_before_an_inferred_part(self):
        kept = self.add("orchid cabinet key hangs by the door", "durable", "decision", "--topic", "cabinet")
        give_address(self.folder)
        self._ok("a", "add", "durable", "convention", "- Cabinet: where things are kept\n- Workbench: tools",
                 "--source", "project-parts", "--tags", "reach:search-only:parts-list")
        filed = self.add("orchid boxes are stacked by size")
        script = ("import mem, structure, sys\ncon, rid = mem.get_con(), sys.argv[1]\n"
                  "done = structure.add_parts(mem, con, rid, 'b1', project_key=sys.argv[2], mode='structure', "
                  "basis=structure.record_basis(con, rid), parts=['Cabinet'])\nassert done['parts'], done\ncon.commit()\n")
        subprocess.run([sys.executable, "-c", script, filed, ADDRESS], cwd=self.folder, check=True, timeout=60,
                       env={**self._environment("a"), "PYTHONPATH": str(MEMORY_DIR)})
        found = self.out("recall", "orchid", "--topic", "cabinet")
        self.assertIn(kept, found)
        self.assertNotIn(filed, found)
        self._ok("a", "delete", kept)
        self.assertIn(filed, self.out("recall", "orchid", "--topic", "cabinet"))

    def test_a_worktree_reads_the_label_of_its_main_repository(self):
        promise = self.add("orchid promise to send the venue list is still open", rtype=PROMISE)
        give_address(self.folder)
        git(self.folder, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "--allow-empty", "-m", "x")
        tree = self.root / "elsewhere" / "tree"
        git(self.folder, "worktree", "add", "--detach", str(tree))
        self.assertFalse((tree / MARK).exists())
        self.assertTrue(self._sees("a", promise, "orchid", cwd=tree))
        # The label of the worktree's own folder, or of a subfolder, is not the repository's.
        (tree / MARK).write_text("other\n")
        (self.folder / "2026.12" / MARK).write_text("other\n")
        for folder in (tree, self.folder / "2026.12"):
            self.assertTrue(self._sees("a", promise, "orchid", cwd=folder))

    def test_a_copy_reads_the_same_records_and_takes_none(self):
        promise = self.add("orchid promise to send the venue list is still open", rtype=PROMISE)
        rule = self.add("orchid tables put the date in the first column", rtype="user-correction")
        copy = self.root / "copy" / "Docs"
        shutil.copytree(self.folder, copy)
        give_address(copy)
        shown = self.out("inject")
        own = self.add("orchid copy keeps its own page numbers", cwd=copy)
        again = self._ok("a", "add", "durable", "user-correction", "orchid tables put the date in the first column",
                         cwd=copy).stdout
        self.assertIn(f"[reinforce] existing record recurred; incremented strength: {rule}", again)
        for rid in (promise, rule, own):
            self.assertTrue(self._sees("a", rid, "orchid", cwd=copy))
        self.assertEqual(self.out("inject"), shown)
        self.assertFalse(self._sees("a", own, "orchid"))
        self.assertIn("not found", self._mem("a", "show", own, "--no-touch").stdout)
        self.assertEqual(self._names(), {promise: KEPT, rule: KEPT, own: ADDRESS})

    def test_other_labels_and_repositories_without_one_read_what_they_read(self):
        kept = self.add("orchid promise to send the venue list is still open", rtype=PROMISE)
        for case, mark in (("labelled", "another-name\n"), ("plain", None), ("empty", "\n")):
            folder = self.root / "repos" / case
            folder.mkdir(parents=True)
            give_address(folder)
            if mark:
                (folder / MARK).write_text(mark)
            with self.subTest(case):
                self.assertFalse(self._sees("a", kept, "orchid", cwd=folder))
                self.assertIn("refused (other-project)", self._mem("a", "reinforce", kept, cwd=folder).stdout)
        # A labelled folder around a repository is another project, and a path name is never added.
        inner = self.folder / "code"
        inner.mkdir()
        give_address(inner, "code")
        self.assertFalse(self._sees("a", kept, "orchid", cwd=inner))
        (self.folder / MARK).unlink()
        by_path = self.add("orchid path name record stays under its path")
        self._label()
        give_address(self.folder)
        self.assertTrue(self._sees("a", kept, "orchid"))
        self.assertFalse(self._sees("a", by_path, "orchid"))

    def test_a_repository_the_folder_does_not_name_never_reads_its_label(self):
        kept = self.add("orchid promise to send the venue list is still open", rtype=PROMISE)
        give_address(self.folder)
        self.assertTrue(self._sees("a", kept, "orchid"))
        bare = self.folder / "tool.git"         # it has no .git of its own: git answers for the folder itself
        git(self.folder, "init", "--bare", str(bare))
        git(bare, "remote", "add", "origin", "git@example.invalid:team/tool.git")
        self.assertEqual(self._keys(bare), ["git:example.invalid/team/tool"] * 2)
        for folder in (bare, bare / "refs"):
            self.assertFalse(self._sees("a", kept, "orchid", cwd=folder))
        other = self.root / "other"
        other.mkdir()
        give_address(other, "other")
        plain = self._environment
        for name in ("GIT_DIR", "GIT_COMMON_DIR"):
            with self.subTest(name):
                self._environment = lambda *a, **k: {**plain(*a, **k), name: str(other / ".git")}
                try:
                    self.assertEqual(self._keys(self.folder), ["git:example.invalid/team/other"] * 2)
                    self.assertFalse(self._sees("a", kept, "orchid"))
                finally:
                    self._environment = plain

    def test_the_label_costs_no_git_call(self):
        self.add("orchid promise to send the venue list is still open", rtype=PROMISE)
        give_address(self.folder)
        log, real = self.root / "git-calls", shutil.which("git")
        shim = self.root / "bin" / "git"
        shim.parent.mkdir()
        shim.write_text(f"#!/bin/sh\necho \"$*\" >> '{log}'\nexec '{real}' \"$@\"\n")
        shim.chmod(0o755)
        plain = self._environment

        def counted(name, **options):
            env = plain(name, **options)
            return {**env, "PATH": f"{shim.parent}:{env['PATH']}"}

        def calls(*args):
            log.write_text("")
            self._environment = counted
            try:
                self.assertIn("orchid", self.out(*args))
            finally:
                self._environment = plain
            return log.read_text().splitlines()

        for args in (("inject",), ("candidates", "orchid promise venue list")):
            self.assertEqual(calls(*args), ["remote get-url origin"], args)


class ChangeTest(AddressCase):
    def test_a_kept_promise_is_closed_from_the_address_on_every_device(self):
        promise = self.add("orchid promise to send the venue list is still open", rtype=PROMISE)
        self._exchange()
        give_address(self.folder)
        done = self.add("orchid venue list was sent to everyone today")
        self.assertIn(promise[-6:], self.out("inject"))
        self.assertIn(f"[supersede] {promise} → {done}", self.out("supersede", promise, "--by", done))
        self.assertNotIn(promise[-6:], self.out("inject"))
        self.assertFalse(self._sees("a", promise, "orchid"))
        closed = ("superseded", done, KEPT)
        self.assertEqual(self.held(promise, "status", "superseded_by", "cwd_origin"), closed)
        self.assertEqual(self.held(done, "status", "cwd_origin"), ("active", ADDRESS))
        # The other device still has the folder without an address.
        self._exchange()
        self.assertEqual(self.held(promise, "status", "superseded_by", "cwd_origin", name="b"), closed)
        self.assertEqual(self._records("a"), self._records("b"))
        self.assertEqual(self.sql("SELECT COUNT(*) FROM sync_applied WHERE result NOT IN ('local','folded')", name="b"),
                         [(0,)])
        self.assertFalse(self._sees("b", promise, "orchid"))
        # Closing is taken back the usual way.
        self._ok("a", "delete", done)
        self.assertIn(f"[activate] {promise}", self.out("activate", promise))
        self.assertIn(promise[-6:], self.out("inject"))
        self._exchange()
        self.assertEqual(self.held(promise, "status", "cwd_origin", name="b"), ("active", KEPT))

    def test_a_kept_record_can_be_changed_like_any_other_and_keeps_its_name(self):
        one = self.add("orchid first draft of the seating plan", tier="working", rtype="note")
        two = self.add("orchid second draft of the seating plan", tier="working", rtype="note")
        handoff = self.add("orchid handoff: finish the seating plan", tier="working", rtype="handoff")
        status = self.add("orchid status is waiting for the hall", "durable", "decision", "--source", "orchid-status")
        self._ok("a", "add", "durable", "decision", "orchid status is settled with the hall", "--source", "orchid-status")
        give_address(self.folder)
        self.assertIn(f"[reinforce] {one}", self.out("reinforce", one))
        self.assertIn(f"[graduate] {one}", self.out("graduate", one))
        self.assertIn(f"[consume] {handoff}", self.out("consume", handoff))
        self.assertIn(f"[prune] {two} (graveyarded)", self.out("prune", two))
        self.assertIn(f"[restore] {two}", self.out("restore", two))
        self.assertIn("orchid status is waiting", self.out("history", status, "--show", "1"))
        self.assertIn(f"[history] restored entry 1 of {status}", self.out("history", status, "--restore", "1"))
        self.assertIn(f"[merge] {one}", self.out("merge", "--canonical", one, one, two))
        fresh = self.add("orchid third draft of the seating plan")
        self.assertIn("use mem supersede", self._mem("a", "merge", "--canonical", fresh, fresh, one).stdout)
        self.assertEqual(self._names(), {one: KEPT, handoff: KEPT, status: KEPT, fresh: ADDRESS})
        self._exchange()
        self.assertEqual(self._records("a"), self._records("b"))

    def test_the_same_text_is_kept_once_and_a_source_key_starts_anew(self):
        body = "orchid tables put the date in the first column"
        kept = self.add(body)
        status = self.add("orchid status is waiting for the hall", "durable", "decision", "--source", "orchid-status")
        give_address(self.folder)
        self.assertEqual(self.add(body), kept)
        self.assertEqual(self.held(kept, "strength", "cwd_origin"), (2, KEPT))
        # New words never land under the label, where a folder with the same label would read them.
        renewed = self.add("orchid status is settled with the hall", "durable", "decision", "--source", "orchid-status")
        self.assertEqual(self._names(), {kept: KEPT, status: KEPT, renewed: ADDRESS})
        self.assertEqual(self.held(status, "body"), ("orchid status is waiting for the hall",))

    def test_a_conflict_kept_under_the_label_is_listed_and_settled(self):
        rid = self.add("orchid hall is the small one", "durable", "decision", "--source", "orchid-hall")
        self._exchange()
        for name, body in (("a", "orchid hall is the large one"), ("b", "orchid hall is the round one")):
            self._ok(name, "add", "durable", "decision", body, "--source", "orchid-hall")
        for name in ("a", "b", "a"):
            self._mem(name, "sync", "--json", remote=True)      # reports the conflict it leaves
        give_address(self.folder)
        listed = json.loads(self.out("conflicts", "--json"))["conflicts"]
        self.assertEqual([(item["record_id"], item["project_key"]) for item in listed], [(rid, KEPT)])
        heads = [item["op_id"] for item in json.loads(self.out("show-conflict", rid, "--json"))["variants"]]
        self._ok("a", "resolve", rid, "orchid hall is the large one", "--parents", *heads)
        self.assertEqual(self.held(rid, "body", "cwd_origin"), ("orchid hall is the large one", KEPT))
        self._exchange()
        self.assertEqual(self._records("a"), self._records("b"))


class TidyTest(CommonRuleCase):
    """A session tidy stays with the one name, in what its worker is shown and in what it may change."""

    def setUp(self):
        super().setUp()
        (self.here / MARK).write_text(LABEL + "\n")
        self.kept = {body: self.seed(rtype, body, scope="project") for rtype, body in (
            (PROMISE, "orchid promise to send the venue list is still open"),
            ("decision", "orchid tables put the date in the first column of every page and keep the short title at the top, "
                         "then the seats"),
            ("decision", "orchid tables put the date in the first column of every page and keep the short title at the top, "
                         "then the seats too"))}
        give_address(self.here)
        self.own = self.seed("decision", "orchid parking is booked for the talk", scope="project")

    def test_what_a_worker_writes_is_kept_and_it_is_offered_only_what_it_may_change(self):
        said = "orchid venue list was sent, the tables keep the date column and parking moved to the north gate"
        path, _sid, doc = self.assemble([claude(said)])
        self.assertEqual([row["id"] for row in doc["existing_records"]], [self.own])
        self.assertEqual(doc["duplicate_groups"], [])
        self.assertLessEqual(set(doc["bases"]), {self.own})
        # A worker updates a listed record and adds what no listed record says.
        news = {"orchid promise": "orchid venue list was sent to everyone today",
                "orchid parking": "orchid parking moved to the north gate"}
        actions = []
        for start, body in news.items():
            old = [row["id"] for row in doc["existing_records"] if row["headline"].startswith(start)]
            actions.append({"type": "decision", "tier": "durable", "body": body,
                            **({"kind": "supersede", "old_id": old[0]} if old else {"kind": "add"})})
        got = self.apply(path, "orchid", actions)
        self.assertEqual(got["rejected"], [])
        rows = {row["body"]: (row["status"], row["cwd_origin"]) for row in self.records("scope='project'").values()}
        for body in news.values():
            self.assertEqual(rows.get(body), ("active", ADDRESS))
        for body in self.kept:
            self.assertEqual(rows[body], ("active", KEPT))
        self.assertEqual(self.records()[self.own]["status"], "superseded")

    def test_a_text_kept_under_the_label_is_stored_again_when_a_tidy_adds_it(self):
        body = "orchid promise to send the venue list is still open"
        path, _sid, _doc = self.assemble([claude("orchid venue list")])
        self.apply(path, "again", [{"kind": "add", "type": PROMISE, "tier": "durable", "body": body}])
        self.assertEqual(sorted(row["cwd_origin"] for row in self.records("body=?", body).values()), [ADDRESS, KEPT])

    def test_the_manual_pass_lists_both_names_because_its_commands_take_both(self):
        listed = self.mem("curate-snapshot").stdout.split("IDS: ")[1].split("\n")[0].split()
        self.assertEqual(set(listed), {self.own, *self.kept.values()})
        self.assertIn("[prune]", self.mem("prune", next(iter(self.kept.values()))).stdout)


class NamesTest(unittest.TestCase):
    def test_a_name_written_out_reads_only_itself(self):
        for name in (ADDRESS, KEPT, "root:-tmp-x", "-tmp-x"):
            self.assertEqual(mem_base.with_former_names([name], {}), [name])

    def test_the_label_is_found_the_way_git_finds_the_repository(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw).resolve()
            (root / MARK).write_text("outer\n")
            real = root / "real"
            (real / "deep").mkdir(parents=True)
            self.assertEqual(mem_base._repository_label(real), "")       # no repository: another rule names it
            git(real, "init")
            self.assertEqual(mem_base._repository_label(real / "deep"), "")
            (real / MARK).write_text("real\n")
            self.assertEqual(mem_base._repository_label(real / "deep"), "real")
            apart = root / "apart"          # its git folder is kept somewhere else, as a submodule's is
            apart.mkdir()
            (root / "store").mkdir()
            git(root, "init", "--separate-git-dir", str(root / "store" / "apart"), str(apart))
            (apart / MARK).write_text("apart\n")
            self.assertEqual(mem_base._repository_label(apart), "apart")
            inside = root / "real" / ".git"
            self.assertEqual(mem_base._repository_label(inside / "hooks"), "real")
            self.assertEqual(mem_base._repository_label(root / "store" / "apart"), "")
            (real / "deep" / ".git").mkdir()        # broken, so git goes on to the repository around it
            (real / "deep" / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
            (real / "deep" / MARK).write_text("deep\n")
            self.assertEqual(mem_base._repository_label(real / "deep"), "real")
            (apart / ".git").write_text("gitdir: /gone/worktrees/x\n")
            self.assertEqual(mem_base._repository_label(root / "nowhere"), "")


if __name__ == "__main__":
    unittest.main()
