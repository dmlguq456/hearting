"""A project that changed its name, was split or was joined reads what it stored under its former names, and no record is rewritten (memory-system D-116)."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import unittest

from helpers import git, load_module
import test_folder_label_move as moves
import test_mem_preference_write as preferences
from test_folder_label_move import MARK, path_name
from test_mem_preference_write import convo, LAST, RULE, SAID, SAID_LAST, T1, T2
import test_mem_sync_v2 as fixtures
import test_repository_rename as renames

OLD, NEW = renames.OLD, renames.NEW
PARTS = "project parts\n\n- Venue: rooms and halls\n- Papers: what is written\n"
# What reads or writes the classification a tidy gives, as a separate process.
FILE = """
import json, sys
sys.path.insert(0, sys.argv[1])
import mem, structure
con = mem.get_con()
for rid, topic, part, title in json.loads(sys.argv[2]):
    project, basis = con.execute("SELECT cwd_origin FROM records WHERE id=?", (rid,)).fetchone()[0], structure.record_basis(con, rid)
    result = mem.structure_write("tidy-1", rid, project_key=sys.argv[3] or project, mode="structure", basis=basis,
                                 topics=[topic], parts=[part], short_title=title)
    assert not result["error"] and result["parts"] and result["topics"], result
"""
# A process that stays open while another one links: the write-ahead log starts over at the same length.
STAY = """
import subprocess, sys
sys.path.insert(0, sys.argv[1])
import mem
keep, con = mem.get_con(), mem.get_con()
con.execute("CREATE TABLE pad(x)")
for size in [9000] * 300 + [1]:
    if size == 1:
        con.execute("PRAGMA wal_checkpoint(RESTART)")
    con.execute("INSERT INTO pad VALUES(?)", ("x" * size,)); con.commit()
assert mem.project_names(sys.argv[2]) == [sys.argv[2]]
subprocess.run([sys.executable, sys.argv[1] + "/mem.py", "reattribute", "--folder", "--from", sys.argv[3], "--apply"],
               check=True, stdout=subprocess.DEVNULL)
print(mem.project_names(sys.argv[2]))
"""


class FormerNamesCase(moves.LabelledFolders, unittest.TestCase):
    maxDiff = None

    def setUp(self):
        super().setUp()
        self.old = self.root / "old-home"
        self.old.mkdir()

    def _environment(self, name, *, remote=False):
        env = super()._environment(name, remote=remote)
        if hasattr(self, "bin"):
            env["PATH"] = str(self.bin) + os.pathsep + env["PATH"]
        return env

    def repository(self, folder, address=None):
        folder.mkdir(parents=True, exist_ok=True)
        git(folder, "init", "-q")
        if address:
            git(folder, "remote", "add", "origin", "https://" + address.removeprefix("git:") + ".git")
        return folder

    def out(self, *args, cwd, name="a"):
        return self._ok(name, *args, cwd=cwd).stdout

    def sql(self, query, params=(), name="a"):
        with sqlite3.connect(self.stores[name] / "memory.db") as con:
            return con.execute(query, params).fetchall()

    def file(self, rows, project="", name="a"):
        subprocess.run([sys.executable, "-c", FILE, str(fixtures.MEMORY_DIR), json.dumps(rows), project],
                       env=self._environment(name), check=True, capture_output=True, text=True, timeout=60)

    def fill(self, folder, word="orchid"):
        """Memories of every kind a reader shows, classified as a tidy would."""
        add = lambda *args: self._written_id(self._ok("a", "add", *args, cwd=folder))
        ids = [add("durable", "decision", f"{word} hall is booked for the talk in May", "--headline", f"{word} hall booked",
                   "--topic", f"{word} venue", "--entity", "file:plan.md"),
               add("durable", "lesson", f"{word} tables need the date in the first column", "--headline", f"{word} table dates",
                   "--topic", f"{word} venue", "--entity", "file:plan.md"),
               add("durable", "unresolved-obligation", f"{word} promise to send the venue list is still open",
                   "--headline", f"{word} venue list promised"),
               add("durable", "preference", f"{word} slides always carry the page number", "--headline", f"{word} page numbers",
                   "--topic", "audience:all"),
               add("durable", "preference", f"{word} drafts go to the editor first", "--headline", f"{word} editor first",
                   "--topic", "field:docs"),
               add("working", "note", f"{word} seating plan is half finished", "--headline", f"{word} seating plan")]
        self._ok("a", "add", "durable", "convention", PARTS, "--source", "project-parts",
                 "--tags", "reach:search-only:parts-list", cwd=folder)
        self.file([(ids[0], f"{word} rooms", "Venue", f"{word} hall"), (ids[1], f"{word} rooms", "Papers", f"{word} dates"),
                   (ids[2], f"{word} lists", "Venue", f"{word} list")])
        return ids

    def reads(self, folder, name="a", word="orchid", only=None):
        """What a session, a worker and a person read of this folder's project; ``only`` one of the text queries."""
        read = lambda *args: self.out(*args, cwd=folder, name=name)
        asked = {
            "start": ("inject",),
            "worker": ("bootstrap-context", "--cwd", str(folder), "--topic", "field:docs", "--query", f"{word} venue list"),
            "find": ("recall", f"{word} hall", "--no-touch"), "topics": ("topics",), "topic": ("topics", f"{word} venue"),
            "inferred": ("topics", f"{word} rooms"), "part": ("topics", "Venue"), "heads": ("topics", "--heads", "--json"),
            "head": ("topics", "--heads", "Papers", "--json"), "unclassified": ("structure", "select")}
        if only:
            asked = {only: asked[only]}
        with ThreadPoolExecutor(4) as pool:
            answers = dict(zip(asked, pool.map(lambda args: read(*args), asked.values())))
        key = self.key(folder, name)
        shown = json.loads(read("view", "list", "--project", key))
        listed = {row["project_key"]: row["total"] for row in json.loads(read("view", "projects"))["projects"]}
        self.assertEqual(listed.get(key, shown["total"]), shown["total"])
        answers["view"] = {field: shown[field] for field in ("total", "parts", "records")}
        return {field: text.replace(key, "<project>") if isinstance(text, str) else text for field, text in answers.items()}

    def assertSameReads(self, folder, former, before, name="a"):
        """``folder`` reads what ``former`` (a folder of the former name, or a function that reads it) reads now, and
        what it read ``before``. One more record in the store may change the order of equally good finds."""
        now = self.reads(folder, name)
        self.assertEqual(now, former() if callable(former) else self.reads(former, name))
        for answers in (now := dict(now), before := dict(before)):
            answers["find"] = sorted(answers["find"].splitlines())
        self.assertEqual(now, before)

    def key(self, folder, name="a"):
        return json.loads(self.out("reattribute", "--folder", "--json", cwd=folder, name=name))["to"]

    def rows(self, name="a"):
        return self.sql("SELECT id, cwd_origin, body, updated, strength, status FROM records "
                        "WHERE source IS NOT 'project-names' ORDER BY id", name=name)

    def operations(self, name="a"):
        protocol = load_module("protocol_v2")
        return {op: protocol.canonical_loads(bytes(raw)) for op, raw in
                self.sql("SELECT op_id, payload_bytes FROM sync_objects", name=name)}

    def link(self, folder, *names, name="a"):
        """Link the former ``names`` and check that this wrote one operation, of the one record that says so."""
        rows, before = self.rows(name), self.operations(name)
        result = self._move(name, *(part for old in names for part in ("--from", old)), cwd=folder)
        self.assertEqual(result["state"], "applied")
        self.assertEqual(self.rows(name), rows)
        new = [payload for op, payload in self.operations(name).items() if op not in before]
        self.assertEqual([(op["kind"], len(op["mutations"])) for op in new], [("put", 1)])
        self.assertEqual(new[0]["mutations"][0]["post_state"]["source"], "project-names")
        return result


class SameReadsTest(FormerNamesCase):
    def test_a_split_repository_reads_everything_in_each_new_one_on_every_device(self):
        self.repository(self.old, OLD)
        self.fill(self.old)
        expected = self.reads(self.old)
        new = [self.repository(self.root / f"part-{n}") for n in range(3)]
        for folder in new:
            plan = self.out("reattribute", "--folder", "--from", OLD, cwd=folder)
            self.assertIn(f"planned: 7 records from {OLD}", plan)
            self.assertFalse((folder / MARK).exists())
            self.assertNotIn("orchid", self.out("inject", cwd=folder))
            self.link(folder, OLD)
            self.assertSameReads(folder, self.old, expected)
        self._exchange()
        copy = self.repository(self.root / "elsewhere")
        (copy / MARK).write_text((new[1] / MARK).read_text())
        there = self.reads(copy, "b")
        self.assertSameReads(copy, self.repository(self.root / "old-there", OLD), there, "b")
        self.assertIn("orchid", there["start"])
        self.assertEqual([len(there["view"]["records"]), there["part"].count("inferred")],
                         [len(expected["view"]["records"]), expected["part"].count("inferred")])

    def test_a_renamed_github_repository_follows_by_itself(self):
        renames.RepositoryRenameTest._repository(self)
        self.fill(self.project)
        expected, rows = self.reads(self.project), self.rows()
        self._exchange()
        there = self.reads(self.project, "b")
        git(self.project, "remote", "set-url", "origin", "https://github.com/example/new-name.git")
        before = self.operations()
        self._ok("a", "sync", "--json", remote=True, cwd=self.project)
        former = self.repository(self.root / "not-renamed-yet", OLD)
        self.assertSameReads(self.project, former, expected)
        self.assertEqual(self.rows(), rows)
        self.assertEqual([op["kind"] for rid, op in self.operations().items() if rid not in before], ["put"])
        self._ok("b", "sync", "--json", remote=True, cwd=self.project)
        self.assertSameReads(self.project, former, there, "b")
        self._ok("a", "sync", "--json", remote=True, cwd=self.project)
        self.assertEqual(len(self.operations()), len(before) + 1)

    def test_two_repositories_joined_in_one_read_as_both(self):
        first, second = self.repository(self.old, OLD), self.repository(self.root / "second", "git:github.com/example/second")
        self.fill(first)
        one = self.reads(first)
        self.fill(second, "tulip")
        two = self.reads(second, word="tulip")
        joined = self.repository(self.root / "joined", "git:github.com/example/joined")
        self.link(joined, OLD, "git:github.com/example/second")
        both = self.reads(joined)
        for kind in ("topic", "inferred"):
            self.assertEqual(both[kind], one[kind])
        self.assertEqual(self.reads(joined, word="tulip", only="inferred")["inferred"], two["inferred"])
        shown = {row["id"]: row for row in both["view"]["records"]}
        self.assertEqual(shown, {row["id"]: row for row in one["view"]["records"] + two["view"]["records"]})
        self.assertEqual([(part["name"], part["count"]) for part in both["view"]["parts"]], [("Venue", 4), ("Papers", 2)])
        for word in ("tulip", "orchid"):
            self.assertIn(f"{word} promise to send the venue list", both["start"])

    def test_a_path_name_is_read_under_the_label(self):
        folder = self.folders["a"]
        self.fill(folder)
        expected = self.reads_by_path(folder)
        self._label()
        self.assertNotIn("orchid", self.out("inject", cwd=folder))
        self.assertEqual(self.link(folder)["migrations"][0]["from"], path_name(folder))
        (folder / MARK).unlink()
        former = self.reads_by_path(folder)
        self._label()
        self.assertSameReads(folder, lambda: former, expected)
        self._exchange()
        self.assertEqual(self.reads(self.folders["b"], "b", only="topics")["topics"], expected["topics"])

    def reads_by_path(self, folder):
        """``reads`` of a folder that has no name but its path, which the listing command refuses to name."""
        self.key, key = (lambda _folder, _name="a": path_name(folder)), self.key
        try:
            return self.reads(folder)
        finally:
            self.key = key


class LinkTest(FormerNamesCase):
    def setUp(self):
        super().setUp()
        self.repository(self.old, OLD)
        self.new = self.repository(self.root / "new", NEW)

    def test_undo_works_whatever_was_written_since(self):
        ids = self.fill(self.old)
        self.link(self.new, OLD)
        self._ok("a", "reinforce", ids[0], cwd=self.new)
        own = self._add("a", "orchid catering is ordered for the talk", cwd=self.new)
        self.assertEqual(self.sql("SELECT cwd_origin FROM records WHERE id=?", (own,)), [(NEW,)])
        rows = self.rows()
        undone = self.out("reattribute", "--folder", "--undo", cwd=self.new)
        self.assertIn(f"{OLD} is no longer read here", undone)
        self.assertEqual(self.rows(), rows)
        shown = self.out("recall", "orchid", cwd=self.new)
        self.assertIn(own, shown)
        self.assertNotIn(ids[0], shown)
        self.assertIn("nothing to read together", self.out("reattribute", "--folder", "--undo", cwd=self.new))
        self.link(self.new, OLD)
        self.assertIn(ids[0], self.out("recall", "orchid", cwd=self.new))

    def test_records_of_a_former_name_are_changed_from_the_new_one(self):
        ids = self.fill(self.old)
        promise = self._add("a", "orchid invoice must be answered", "--requires-consume", cwd=self.old)
        self.link(self.new, OLD)
        newer = self._add("a", "orchid hall moved to the west wing", cwd=self.new)
        self._ok("a", "supersede", ids[0], "--by", newer, cwd=self.new)
        self._ok("a", "consume", promise, cwd=self.new)
        self._ok("a", "reinforce", ids[1], cwd=self.new)
        again = self._ok("a", "add", "durable", "lesson", "orchid tables need the date in the first column", cwd=self.new)
        self.assertEqual(again.stdout.split()[-1], ids[1])
        self._exchange()
        for name in ("a", "b"):
            held = {row[0]: row[1:] for row in self.sql(
                "SELECT id, cwd_origin, status, superseded_by, delivery_state, strength FROM records", name=name)}
            self.assertEqual(held[ids[0]][:3], (OLD, "superseded", newer))
            self.assertEqual(held[promise][3], "consumed")
            self.assertEqual(held[ids[1]][4], 3)

    def test_a_new_record_is_filed_by_the_list_of_the_former_name_and_undone_with_it(self):
        ids = self.fill(self.old)
        self.link(self.new, OLD)
        own = self._add("a", "orchid caterer signed the contract", cwd=self.new)
        self.file([(own, "orchid food", "Papers", "orchid caterer")], NEW)
        late = self._add("a", "orchid lamps are on loan", cwd=self.old)
        self.file([(late, "orchid light", "Venue", "orchid lamps")], NEW)    # a tidy that runs in the new repository
        self.assertEqual(self.sql("SELECT record_id, project_key FROM structure_part WHERE record_id IN (?,?) ORDER BY 1",
                                  (own, late)), sorted([(own, NEW), (late, OLD)]))
        self.assertIn(f"{own}", self.out("topics", "Papers", cwd=self.new))
        self.assertIn(f"{late}", self.out("topics", "Venue", cwd=self.old))
        self._exchange()
        self.assertIn(late, self.out("topics", "Venue", cwd=self.new, name="b"))
        self._ok("a", "tidy-undo", "tidy-1", cwd=self.new)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM structure_part"), [(0,)])
        self.assertNotIn(ids[0], self.out("topics", "Venue", cwd=self.new))

    def test_a_list_of_its_own_stands_before_the_former_one_and_hides_no_part(self):
        ids = self.fill(self.old)
        self._ok("a", "add", "durable", "convention", "project parts\n\n- Garden: plants\n- papers: read ones\n",
                 "--source", "project-parts", "--tags", "reach:search-only:parts-list", cwd=self.new)
        self.link(self.new, OLD)
        self.assertRegex(self.out("topics", cwd=self.new), r"# parts \(3, inferred\)\n  Garden: 0\n  papers: 1.*\n  Venue: 2")
        self.assertIn(ids[0], self.out("topics", "Venue", cwd=self.new))
        self.assertIn("# parts (2, inferred)", self.out("topics", cwd=self.old))

    def test_names_are_followed_through_every_change_and_a_circle_ends(self):
        first = self._add("a", "orchid began here", cwd=self.old)
        self.link(self.new, OLD)
        second = self._add("a", "orchid went on here", cwd=self.new)
        third = self.repository(self.root / "third", "git:github.com/example/third")
        self.link(third, NEW)
        self._move("a", "--from", "git:github.com/example/third", cwd=self.old)
        for folder in (self.old, self.new, third):
            shown = self.out("recall", "orchid", cwd=folder)
            self.assertIn(first, shown)
            self.assertIn(second, shown)
        self._ok("a", "reattribute", "--folder", "--undo", cwd=self.old)
        refused = self._mem("a", "reattribute", "--folder", "--undo", "--from", OLD, cwd=third)
        self.assertEqual(refused.returncode, 1)
        self.assertIn(f"{OLD}: read by way of {NEW}", refused.stderr)
        self._ok("a", "reattribute", "--folder", "--undo", "--from", NEW, cwd=third)
        self.assertNotIn(first, self.out("recall", "orchid", cwd=third))

    def test_labels_for_one_repository_hold_under_its_new_name(self):
        rule = self._written_id(self._ok("a", "add", "durable", "preference", "orchid pages are printed on both sides",
                                         "--scope", "global", "--topic", "repo:" + OLD, "--topic", "audience:all"))
        read = lambda folder: self.out("bootstrap-context", "--cwd", str(folder), "--topic", "field:docs", cwd=folder)
        self.assertIn(rule, read(self.old))
        self._add("a", "orchid began here", cwd=self.old)
        self.assertNotIn(rule, read(self.new))
        self.link(self.new, OLD)
        self.assertIn(rule, read(self.new))

    def test_two_devices_that_link_at_once_read_both_names(self):
        first = self._add("a", "orchid began here", cwd=self.old)
        other = self.repository(self.root / "other", "git:github.com/example/other")
        second = self._add("a", "orchid was also kept here", cwd=other)
        self._exchange()
        self.link(self.new, OLD)
        self.link(self.new, "git:github.com/example/other", name="b")
        self._exchange()
        for name in ("a", "b"):
            shown = self.out("recall", "orchid", cwd=self.new, name=name)
            self.assertIn(first, shown)
            self.assertIn(second, shown)
        self._ok("a", "reattribute", "--folder", "--undo", "--from", OLD, cwd=self.new)
        self._exchange()
        for name in ("a", "b"):
            self.assertEqual(self.sql("SELECT COUNT(*) FROM sync_conflicts WHERE resolved_by IS NULL", name=name), [(0,)])
            shown = self.out("recall", "orchid", cwd=self.new, name=name)
            self.assertNotIn(first, shown)
            self.assertIn(second, shown)

    def test_one_record_changed_on_two_devices_at_once_loses_no_name(self):
        ids = [self._add("a", "orchid began here", cwd=self.old)]
        others = [self.repository(self.root / name, f"git:github.com/example/{name}") for name in ("second", "third")]
        ids += [self._add("a", f"orchid was also kept in the {folder.name}", cwd=folder) for folder in others]
        self.link(self.new, OLD)
        self._exchange()
        self.link(self.new, "git:github.com/example/second")
        self.link(self.new, "git:github.com/example/third", name="b")
        for name in ("a", "b", "a"):
            self._mem(name, "sync", "--json", remote=True)
        for name in ("a", "b"):
            self.assertEqual(len(self.sql("SELECT 1 FROM sync_conflicts WHERE resolved_by IS NULL", name=name)) > 0, True)
            shown = self.out("recall", "orchid", cwd=self.new, name=name)
            self.assertEqual([rid in shown for rid in ids], [True] * 3)
        self._ok("a", "reattribute", "--folder", "--undo", "--from", OLD, cwd=self.new)      # one writer settles it
        self._exchange()
        for name in ("a", "b"):
            self.assertEqual(self.sql("SELECT 1 FROM sync_conflicts WHERE resolved_by IS NULL", name=name), [])
            shown = self.out("recall", "orchid", cwd=self.new, name=name)
            self.assertEqual([rid in shown for rid in ids], [False, True, True])

    def test_a_name_taken_back_is_not_linked_again_by_itself(self):
        renames.RepositoryRenameTest._repository(self)
        rid = self._add("a", "orchid began here", cwd=self.project)
        git(self.project, "remote", "set-url", "origin", "https://github.com/example/new-name.git")
        self._ok("a", "sync", "--json", remote=True, cwd=self.project)
        self.assertIn(rid, self.out("recall", "orchid", cwd=self.project))
        self._ok("a", "reattribute", "--folder", "--undo", "--from", OLD, cwd=self.project)
        self._ok("a", "sync", "--json", remote=True, cwd=self.project)
        self.assertNotIn(rid, self.out("recall", "orchid", cwd=self.project))
        self._ok("a", "reattribute", rid, cwd=self.project)      # a person asks for it again
        self.assertIn(rid, self.out("recall", "orchid", cwd=self.project))

    def test_what_cannot_be_linked_is_refused_without_a_trace(self):
        before = self.operations()
        refused = self._mem("a", "reattribute", "--folder", "--apply", "--from", "git:github.com/example/typo", cwd=self.new)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("git:github.com/example/typo: no-records", refused.stderr)
        plain = self.root / "plain"
        plain.mkdir()
        refused = self._mem("a", "reattribute", "--folder", "--from", OLD, cwd=plain)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("no-one-line-folder-label", refused.stderr)
        self.assertEqual(self.operations(), before)

    def test_the_record_of_names_is_shown_to_nobody_by_itself(self):
        self._add("a", "orchid began here", cwd=self.old)
        seen = subprocess.run([sys.executable, "-c", STAY, str(fixtures.MEMORY_DIR), NEW, OLD], cwd=self.new,
                              env=self._environment("a"), capture_output=True, text=True, timeout=60)
        self.assertEqual(seen.stdout.strip(), str([NEW, OLD]), seen.stderr)     # a process that stays open sees it too
        rid, = self.sql("SELECT id FROM records WHERE source='project-names'")[0]
        for args in (("inject",), ("topics",), ("topics", "--heads", "--json"), ("curate-snapshot",), ("structure", "select"),
                     ("view", "list", "--project", NEW), ("candidates", "names this project had before records read here")):
            self.assertNotIn(rid[-12:], self.out(*args, cwd=self.new), args)
        self.assertIn(OLD, self.out("show", rid, cwd=self.new))

    # --- keyed records ----------------------------------------------------

    def listed(self, body, cwd):
        self._ok("a", "add", "durable", "convention", body, "--source", "project-parts",
                 "--tags", "reach:search-only:parts-list", cwd=cwd)
        return self.sql("SELECT cwd_origin, body FROM records WHERE source='project-parts' AND status='active' ORDER BY 1")

    def test_a_list_of_parts_changes_in_place_and_can_be_restored(self):
        self.fill(self.old)
        self.link(self.new, OLD)
        shorter = PARTS.replace("- Papers: what is written\n", "")
        self.assertEqual(self.listed(shorter, self.new), [(OLD, shorter)])
        self.assertIn("# parts (1, inferred)\n  Venue: 2", self.out("topics", cwd=self.new))
        rid, = self.sql("SELECT id FROM records WHERE source='project-parts'")[0]
        self._ok("a", "history", rid, "--restore", "1", cwd=self.new)
        self.assertEqual(self.sql("SELECT cwd_origin, body FROM records WHERE source='project-parts'"), [(OLD, PARTS)])
        self.assertIn("# parts (2, inferred)", self.out("topics", cwd=self.new))
        self._exchange()
        self.assertIn("# parts (2, inferred)", self.out("topics", cwd=self.new, name="b"))

    def test_repositories_split_from_one_keep_apart_what_each_writes(self):
        self.fill(self.old)
        other = self.repository(self.root / "other", "git:github.com/example/other")
        self.link(self.new, OLD)
        self.link(other, OLD)
        before = self.reads(other)
        mine = "project parts\n\n- Garden: plants\n"
        self.assertEqual(self.listed(mine, self.new), [(NEW, mine), (OLD, PARTS)])
        after = self.reads(other)
        self.assertEqual(after, before)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM records WHERE source='project-names'"), [(2,)])

    def test_a_key_that_two_former_names_have_starts_anew(self):
        second = self.repository(self.root / "second", "git:github.com/example/second")
        for folder in (self.old, second):
            self._add("a", f"orchid status of {folder.name}", "--source", "status", cwd=folder)
        self.link(self.new, OLD, "git:github.com/example/second")
        self._add("a", "orchid status of both", "--source", "status", cwd=self.new)
        self._add("a", "orchid status of both, once more", "--source", "status", cwd=self.new)
        self.assertEqual(self.sql("SELECT cwd_origin, body FROM records WHERE source='status' ORDER BY 1"), sorted([
            (OLD, "orchid status of old-home"), ("git:github.com/example/second", "orchid status of second"),
            (NEW, "orchid status of both, once more")]))

    # --- lists of projects ------------------------------------------------

    def projects(self):
        answer = json.loads(self.out("view", "projects", "--folder", str(self.old), "--folder", str(self.new), cwd=self.new))
        self.assertEqual([row["project_key"] for row in answer["folders"]], [OLD, NEW])
        return {row["project_key"]: row["total"] for row in answer["projects"]}

    def test_a_name_another_project_reads_is_no_project_of_its_own(self):
        self._add("a", "orchid began here", cwd=self.old)
        self.assertEqual(self.projects(), {OLD: 1})
        self.link(self.new, OLD)
        self._add("a", "orchid went on here", cwd=self.new)
        self.assertEqual(self.projects(), {NEW: 2})
        self.assertEqual(json.loads(self.out("view", "list", "--project", OLD, cwd=self.new))["total"], 1)
        self.sql("UPDATE records SET created='2026-01-01' WHERE source='project-names'")
        self._move("a", "--from", NEW, cwd=self.old)        # renamed back: the name in use now is the one listed
        self.assertEqual(self.projects(), {OLD: 2})
        self._ok("a", "reattribute", "--folder", "--undo", cwd=self.old)
        self._ok("a", "reattribute", "--folder", "--undo", cwd=self.new)
        self.assertEqual(self.projects(), {OLD: 1, NEW: 1})

    def test_a_path_name_that_is_read_is_no_orphan(self):
        gone, lost = self.root / "gone away", self.root / "lost"
        for folder in (gone, lost):
            folder.mkdir()
            self._add("a", f"orchid was planned in the folder {folder.name}", cwd=folder)
            folder.rmdir()
        self.assertIn(path_name(gone), self.out("orphans", cwd=self.new))
        self.link(self.new, path_name(gone))
        listed = self.out("orphans", cwd=self.new)
        self.assertNotIn(path_name(gone), listed)
        self.assertIn(path_name(lost), listed)

    # --- what a tidy replaces ----------------------------------------------

    def tidy(self, batch, *actions, cwd=None, **more):
        """Apply ``actions`` as one tidy of the new repository → its result."""
        folder, state = cwd or self.new, self._environment("a").get("XDG_STATE_HOME")
        actions_file, input_file = self.root / f"{batch}.json", self.root / f"{batch}-input.json"
        actions_file.write_text(json.dumps({"schema_version": 1, "batch_id": batch, "actions": actions, **more}))
        input_file.write_text(json.dumps({"schema_version": 1, "sessions": [], "user_choices": []}))
        self._ok("a", "tidy-apply", str(actions_file), *([] if more else ["--input", str(input_file)]), "--cwd", str(folder),
                 cwd=folder)
        found, = (Path(state) if state else self.root).rglob(f"runs/{batch}/result.json")
        return json.loads(found.read_text())

    def whole(self):
        """Every column of every record a person or a tidy wrote, and what classifies them."""
        return (self.sql("SELECT * FROM records WHERE type<>'tidy-undo' AND source IS NOT 'project-names' "
                         "AND status='active' ORDER BY id"),
                *(self.sql(f"SELECT record_id, basis FROM {table} ORDER BY 1,2") for (table,) in self.sql(
                    "SELECT name FROM sqlite_master WHERE name IN ('structure_inferred','structure_part','structure_title')")))

    @staticmethod
    def replace(rid, body="orchid hall moved to the west wing in June", **more):
        return {"kind": "supersede", "old_id": rid, "type": "decision", "tier": "durable", "body": body, **more}

    def unlink(self):
        self._ok("a", "reattribute", "--folder", "--undo", cwd=self.new)

    def test_a_replacement_stands_where_the_replaced_record_is_and_is_undone_linked_or_not(self):
        ids = self.fill(self.old)
        other = self.repository(self.root / "other", "git:github.com/example/other")
        for folder in (self.new, other):
            self.link(folder, OLD)
        before = self.whole()
        lamps = {"kind": "add", "type": "decision", "tier": "durable", "new_ref": "n"}
        west = dict(topics=["orchid wings"], parts=["Papers"], short_title="west wing")
        for batch, linked, actions in (
                ("b1", True, (self.replace(ids[0], **west),)),
                ("b2", True, ({**lamps, "body": "orchid hall is in the west wing", "new_ref": "r"},
                              {"kind": "supersede", "old_id": ids[0], "new_ref": "r"})),
                ("b3", False, (self.replace(ids[0], "orchid talk is in the west wing after all", **west),))):
            with self.subTest(batch=batch, linked=linked):
                done = self.tidy(batch, *actions, {**lamps, "body": f"orchid lamps are on loan, list {batch}"}, {"kind": "reinforce", "target_id": ids[1]})
                new = done["superseded"][0]["new"]
                rows = dict(self.sql("SELECT id, cwd_origin FROM records WHERE status='active'"))
                self.assertEqual((rows[new], rows[done["added"][-1]]), (OLD, NEW))
                for folder in (self.new, other, self.old):      # whoever read the old words reads the new ones
                    shown = self.out("recall", "orchid west wing", "--no-touch", cwd=folder)
                    self.assertIn(new, shown)
                    self.assertNotIn(ids[0], shown)
                if not linked:
                    self.unlink()
                self._ok("a", "tidy-undo", batch, cwd=self.new)
                self.assertEqual(self.whole(), before)
                self.assertIn(ids[0], self.out("recall", "orchid hall", "--no-touch", cwd=self.old))
        self._exchange()
        self.assertIn(ids[0], self.out("recall", "orchid hall", "--no-touch", cwd=self.old, name="b"))

    def test_the_same_words_kept_under_two_names_become_one_text_and_two_again(self):
        self.fill(self.old)
        words = "orchid caterer signed the contract"
        kept = self._add("a", words, cwd=self.old)
        own = self._add("a", words, cwd=self.new)
        self.link(self.new, OLD)
        before = self.whole()
        for batch, linked in (("b1", True), ("b2", False)):
            with self.subTest(linked=linked):
                done = self.tidy(batch, {"kind": "add", "type": "decision", "tier": "durable", "new_ref": "r",
                                         "body": f"orchid caterer signed in May, copy {batch}"},
                                 *({"kind": "supersede", "old_id": rid, "new_ref": "r"} for rid in (kept, own)))
                self.assertEqual(len(done["superseded"]), 2, done)
                self.assertEqual(self.sql("SELECT cwd_origin FROM records WHERE id=?", (done["superseded"][0]["new"],)),
                                 [(NEW,)])
                if not linked:
                    self.unlink()
                self._ok("a", "tidy-undo", batch, cwd=self.new)
                self.assertEqual(self.whole(), before)

    def test_a_record_named_twice_is_replaced_by_the_first_text_alone(self):
        hall = self._add("a", "orchid hall is booked for May", cwd=self.old)
        self.link(self.new, OLD)
        moved, chairs = "orchid hall moved to June", "orchid chairs are on loan too"
        done = self.tidy("b1", *({"kind": "add", "type": "decision", "tier": "durable", "new_ref": body, "body": body}
                                 for body in (moved, chairs)),
                         *({"kind": "supersede", "old_id": hall, "new_ref": body} for body in (moved, chairs)))
        self.assertEqual([row["reason"] for row in done["rejected"]], ["old-used-in-batch"])
        self.assertEqual(dict(self.sql("SELECT body, cwd_origin FROM records WHERE status='active' AND type='decision'")),
                         {moved: OLD, chairs: NEW})

    def test_an_undo_that_cannot_bring_the_old_words_back_leaves_the_new_ones(self):
        ids = self.fill(self.old)
        self.link(self.new, OLD)
        new = self.tidy("b1", self.replace(ids[0]))["superseded"][0]["new"]
        stopped = subprocess.run([sys.executable, "-c", preferences.DRIVER, str(fixtures.MEM),
                                  "mem.activate = lambda *args, **more: False", "tidy-undo", "b1"], cwd=self.new,
                                 env=self._environment("a"), capture_output=True, text=True, timeout=60)
        self.assertEqual(stopped.returncode, 1, stopped.stderr)
        self.assertIn(new, self.out("recall", "orchid west wing", "--no-touch", cwd=self.new))
        self._ok("a", "tidy-undo", "b1", cwd=self.new)
        self.assertIn(ids[0], self.out("recall", "orchid hall", "--no-touch", cwd=self.new))

    def test_a_chosen_list_is_undone_after_the_name_was_taken_back(self):
        rid = self._add("a", "orchid tables are kept in data/old-tables", cwd=self.old)
        self.link(self.new, OLD)
        before = self.whole()[0]
        script = ("import sys\nsys.path.insert(0, sys.argv[1])\nimport mem, structure\n"
                  "print(structure.record_basis(mem.get_con(), sys.argv[2]))")
        basis = subprocess.run([sys.executable, "-c", script, str(fixtures.MEMORY_DIR), rid], env=self._environment("a"),
                               capture_output=True, text=True, check=True, timeout=60).stdout.strip()
        done = self.tidy("b1", {"kind": "place", "record_id": rid, "basis": basis, "old_place": "data/old-tables",
                                "new_place": "data/tables"}, mode="user-list",
                         answer={"question": "01ARZ3NDEKTSV4RRFFQ69G5FAV", "date": "2026-12-20"})
        self.assertEqual(done["skipped"], [])
        self.assertNotEqual(self.whole()[0], before)
        self.unlink()
        self._ok("a", "tidy-undo", "b1", cwd=self.new)
        self.assertEqual(self.whole()[0], before)


class RenamedRuleTest(unittest.TestCase):
    """The rules of a renamed repository change in place, whoever writes them."""

    harness = "claude"
    for _name in ("env", "mem", "add", "rows", "active", "tidy", "pref_action"):
        locals()[_name] = preferences.PreferenceWriteTest.__dict__[_name]
    del _name

    def setUp(self):
        preferences.PreferenceWriteTest.setUp(self)
        self.git("init", "-q")
        self.git("remote", "add", "origin", "https://github.com/example/old-name.git")

    def git(self, *args):
        git(self.root / "project", *args)

    def rename(self):
        self.git("remote", "set-url", "origin", "https://github.com/example/new-name.git")
        self.mem("reattribute", "--folder", "--from", OLD, "--apply")

    def only(self, rid, body):
        """The one rule in use, which is the one line about dates that a session starts with."""
        self.assertEqual([(key, row["body"]) for key, row in self.active().items()], [(rid, body)])
        lines = [line for line in self.mem("inject").stdout.splitlines() if "column of every table" in line]
        self.assertEqual(len(lines), 1, lines)
        self.assertIn(body[:30], lines[0])

    def test_a_rule_written_again_by_hand_is_one_rule_and_can_be_restored(self):
        for tags in ((), ("--tags", "preference-origin:direct")):
            with self.subTest(tags=tags):
                preferences.PreferenceWriteTest.setUp(self)
                RenamedRuleTest.git(self, "init", "-q")
                self.git("remote", "add", "origin", "https://github.com/example/old-name.git")
                self.add("--source", "dates", *tags, scope="project")
                rid, = self.active()
                self.rename()
                self.add("--source", "dates", *tags, scope="project", body=LAST)
                self.only(rid, LAST)
                self.mem("history", rid, "--restore", "1")
                self.only(rid, RULE)

    def test_a_rule_a_tidy_writes_again_is_one_rule_and_can_be_undone(self):
        rid, = self.tidy([self.pref_action(source_key="dates")], "b1", convo(("user", SAID, T1)))["added"]
        self.rename()
        later = convo(("user", SAID_LAST, T2))
        again = self.pref_action(body=LAST, quote=SAID_LAST)
        for batch, action in (("b2", {**again, "source_key": "dates"}),
                              ("b3", {**again, "kind": "supersede", "old_id": rid})):
            with self.subTest(action=action["kind"]):
                done = self.tidy([action], batch, later)
                self.assertEqual((done["added"], done["preference_updated"]), ([], [rid]), done)
                self.only(rid, LAST)
                self.mem("tidy-undo", batch)
                self.only(rid, RULE)

    def shown(self, folder):
        text = subprocess.run([sys.executable, str(preferences.MEM), "inject"], cwd=folder, env=self.env(), check=True,
                              capture_output=True, text=True, timeout=60).stdout
        return [body for line in text.splitlines() for body in (RULE, LAST) if body[:30] in line]

    def by_hand(self, body):
        self.add("--source", "dates", "--tags", "preference-origin:direct", scope="project", body=body)

    def each_way(self, rid, folders):
        """Change the rule by hand and by a tidy of each kind, and take each back: ``folders`` read one line of it."""
        later = convo(("user", SAID_LAST, preferences.FUTURE))
        again = self.pref_action(body=LAST, quote=SAID_LAST)
        for way, action in (("hand", None), ("add", {**again, "source_key": "dates"}),
                            ("supersede", {**again, "kind": "supersede", "old_id": rid})):
            if way not in self.ways:
                continue
            with self.subTest(way=way):
                self.tidy([action], "b-" + way, later) if action else self.by_hand(LAST)
                self.assertEqual([self.shown(folder) for folder in folders], [[LAST]] * len(folders))
                self.mem("tidy-undo", "b-" + way) if action else self.mem("history", rid, "--restore", "1")
                self.assertEqual([self.shown(folder) for folder in folders], [[RULE]] * len(folders))
                self.assertEqual(list(self.active()), [rid])

    ways = "hand", "add", "supersede"

    def test_a_rule_two_repositories_read_is_one_rule_for_both(self):
        self.by_hand(RULE)
        rid, = self.active()
        self.rename()
        other = self.root / "other"
        other.mkdir()
        git(other, "init", "-q")
        git(other, "remote", "add", "origin", "https://github.com/example/other.git")
        subprocess.run([sys.executable, str(preferences.MEM), "reattribute", "--folder", "--from", OLD, "--apply"], cwd=other,
                       env=self.env(), check=True, capture_output=True, timeout=60)
        self.each_way(rid, (self.root / "project", other))

    def test_a_rule_kept_under_the_label_stays_one_rule_once_there_is_an_address(self):
        self.git("remote", "remove", "origin")
        (self.root / "project" / MARK).write_text("talk-1a2b3c4d\n")
        self.by_hand(RULE)
        rid, = self.active()
        self.git("remote", "add", "origin", "https://github.com/example/talk.git")
        self.ways = "hand", "add"       # a tidy is not shown the label's records, so it never names one by its id
        self.each_way(rid, (self.root / "project",))

    def test_a_text_that_only_names_a_kept_rule_is_a_new_one(self):
        self.by_hand(RULE)
        rid, = self.active()
        self.rename()
        said, refused = convo(("user", SAID, T1)), {"kind": "supersede", "old_id": rid, "new_ref": "r"}
        for batch, actions in (
                ("b1", ({"kind": "add", "type": "decision", "tier": "durable", "new_ref": "r", "body": "The lamps are on loan."}, refused)),
                ("b2", ({**self.pref_action(source_key="charts", body="Charts carry the date below them."), "new_ref": "r"}, refused)),
                ("b3", (self.pref_action(kind="supersede", old_id=rid, source_key="slides", body="Slides carry no date."),))):
            with self.subTest(batch=batch):
                new, = self.tidy(list(actions), batch, said)["added"]
                with sqlite3.connect(self.root / "store" / "memory.db") as con:
                    self.assertEqual(dict(con.execute("SELECT id, cwd_origin FROM records WHERE status='active' AND id IN (?,?)",
                                                      (rid, new))), {rid: OLD, new: NEW})

    def test_a_rule_that_replaces_unkeyed_words_stands_where_they_are(self):
        self.add(scope="project", body="Tables carry the date first, someone once said.")
        rid, = self.active()
        self.rename()
        done = self.tidy([self.pref_action(kind="supersede", old_id=rid)], "b1", convo(("user", SAID, T1)))
        new, = self.active()
        self.assertEqual(done["superseded"], [{"old": rid, "new": new}])
        with sqlite3.connect(self.root / "store" / "memory.db") as con:
            self.assertEqual(con.execute("SELECT cwd_origin FROM records WHERE id=?", (new,)).fetchall(), [(OLD,)])
        self.mem("reattribute", "--folder", "--undo")
        self.mem("tidy-undo", "b1")
        self.assertEqual(list(self.active()), [rid])

    def test_a_tidy_does_not_bring_back_a_rule_retired_before_the_rename(self):
        rid, = self.tidy([self.pref_action(source_key="dates")], "b1", convo(("user", SAID, T1)))["added"]
        self.add("--source", "other", "--tags", "preference-origin:direct", scope="project", body="Tables carry no dates at all.")
        other, = set(self.active()) - {rid}
        self.mem("supersede", rid, "--by", other)
        self.rename()
        done = self.tidy([self.pref_action(source_key="dates", body=LAST, quote=SAID_LAST)], "b2",
                         convo(("user", SAID_LAST, T2)))
        self.assertEqual((done["added"], set(self.active())), ([], {other}))


if __name__ == "__main__":
    unittest.main()
