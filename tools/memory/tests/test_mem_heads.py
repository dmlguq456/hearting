#!/usr/bin/env python3
"""The memory index (memory-system D-105, ``heads.py``): the heads a list and the ``field:`` labels give, one head's
records, and the lines of a session start; and what a list that says where its parts belong must not change.

Every command runs in ``tidy_isolation`` on synthetic records only.
"""

from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import json
from pathlib import Path
import re
import unicodedata
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "tools" / "memory"))

from test_mem_reach import ReachCase, ELSEWHERE  # noqa: E402
import structure  # noqa: E402

TITLE = ("## Memory index — before you start work in a field or part below, read its records closest to that work: "
         "`mem recall \"<the work>\" --head \"<field or part>\"`")
LEFT_OUT = "(omitted by session-start cap:"
PLAIN = """project-parts
The parts of the shared records.
- Working habits (was: Manners): when to stop and ask
- Letters, calls: what is written to people
- Slides: talks and posters
- Machines: where things are kept
"""
PLACED = """project-parts
The parts of the shared records.
## Any work
- Working habits (was: Manners): when to stop and ask
## Around the desk
- Letters, calls: what is written to people
## 분야: docs, field:design
- Slides: talks and posters
## Around the desk
- Machines: where things are kept
"""
MINE = "project-parts\n- Kiln: firing\n- Glaze: colours\n"


class HeadsCase(ReachCase):
    def set_list(self, body, *flags):
        self.ok("add", "durable", "convention", body, *flags, "--source", "project-parts", "--tags",
                "reach:search-only:parts-list")

    def file(self, rid, part, owner=None):
        import mem
        con = self.db()
        try:
            found = structure.add_parts(mem, con, rid, "batch-" + part, project_key=owner or self.project,
                                        mode="structure", basis=structure.record_basis(con, rid), parts=[part])
            self.assertEqual(found["parts"], [part], found)
            con.commit()
        finally:
            con.close()

    def fill(self, shared=PLAIN):
        """Four labelled records, six filed ones (two of them labelled too) and two under no head."""
        self.set_list(shared, "--scope", "global")
        self.set_list(MINE)
        self.docs = self.put("docs rule", scope="global", topics=["field:docs", "unit:editorial/write"], back=3)
        self.both = self.put("docs and code rule", scope="global", topics=["field:docs", "field:code"], back=2)
        self.slide = self.put("a slide has one message", scope="global", topics=["field:docs"], back=1)
        self.poster = self.put("a poster is read standing", scope="global", rtype="lesson")
        self.habit = self.put("stop and ask", scope="global")
        self.letter = self.put("a letter starts with its request", scope="global")
        self.here = self.put("a code decision of this project", rtype="decision", topics=["field:code"])
        self.kiln = self.put("the kiln cools overnight", rtype="decision")
        self.loose = [self.put("no head, shared", scope="global", rtype="lesson"),
                      self.put("no head, of this project", rtype="lesson")]
        for rid, part in ((self.slide, "Slides"), (self.poster, "Slides"), (self.habit, "Working habits"),
                          (self.letter, "Letters, calls")):
            self.file(rid, part, "global")
        self.file(self.kiln, "Kiln")

    def heads(self, *args):
        return json.loads(self.ok("topics", "--heads", *args, "--json").stdout)

    def ids(self, head, *args):
        return [row["id"] for row in self.heads(head, *args)["records"]]


class IndexTest(HeadsCase):
    def test_a_list_that_says_nothing_of_places_still_gives_an_index(self):
        self.fill()
        index = self.heads()
        self.assertEqual([(field["head"], field["count"], field["parts"]) for field in index["fields"]],
                         [("field:docs", 3, []), ("field:code", 2, [])])
        self.assertEqual(index["fields"][0]["units"], [{"head": "unit:editorial/write", "count": 1}])
        self.assertEqual(index["every_project"]["groups"], [{"group": None, "parts": [
            {"head": "Working habits", "count": 1}, {"head": "Letters, calls", "count": 1},
            {"head": "Slides", "count": 2}, {"head": "Machines", "count": 0}]}])
        self.assertEqual(index["this_project"]["groups"], [{"group": None, "parts": [
            {"head": "Kiln", "count": 1}, {"head": "Glaze", "count": 0}]}])
        self.assertEqual((index["every_project"]["no_head"], index["project_key"], index["unread"]),
                         (1, self.project, []))

    def test_a_placed_list_hangs_its_parts_from_fields_and_groups(self):
        self.fill(PLACED)
        index = self.heads()
        slides = [{"head": "Slides", "count": 2}]
        self.assertEqual([(field["head"], field["count"], field["parts"]) for field in index["fields"]],
                         [("field:docs", 4, slides), ("field:code", 2, []), ("field:design", 2, slides)])
        self.assertEqual([(group["group"], [part["head"] for part in group["parts"]])
                          for group in index["every_project"]["groups"]],
                         [("Any work", ["Working habits"]), ("Around the desk", ["Letters, calls", "Machines"])])
        self.assertCountEqual(self.ids("docs"), [self.docs, self.both, self.slide, self.poster])
        self.assertEqual(self.sql("SELECT COUNT(*) FROM record_topics WHERE topic='field:design'"), [(0,)])  # no label is written
        text = self.ok("topics", "--heads").stdout
        for line in ("  field:docs: 4\n    Slides: 2\n    units: editorial/write 1\n",
                     "  Around the desk\n    Letters, calls: 1\n    Machines: 0\n", "  (no head): 1\n"):
            self.assertIn(line, text)

    def test_a_place_typed_on_a_mac_reads_the_same(self):
        self.fill(PLACED.replace("## 분야", unicodedata.normalize("NFD", "## 분야")))
        self.assertEqual([part["head"] for field in self.heads()["fields"] for part in field["parts"]], ["Slides"] * 2)

    def test_a_wrong_place_leaves_the_part_in_the_index(self):
        for heading in ("## field: dosc", "## field:", "## " + "long " * 20, "## \u202ehidden", "## "):
            with self.subTest(heading=heading):
                self.set_list(PLAIN.replace("- Slides", heading + "\n- Slides"), "--scope", "global")
                index = self.heads()
                self.assertEqual([part["head"] for group in index["every_project"]["groups"] if not group["group"]
                                  for part in group["parts"]], ["Working habits", "Letters, calls", "Slides", "Machines"])
                self.assertEqual(index["unread"], ["dosc"] if "dosc" in heading else [])
        self.set_list(PLAIN.replace("- Slides", "## field: dosc, docs\n- Slides"), "--scope", "global")
        self.assertEqual([field["parts"][0]["head"] for field in self.heads()["fields"]], ["Slides"])
        self.assertIn("(the list names no such field: dosc)", self.ok("topics", "--heads").stdout)

    def test_a_group_marked_for_the_persons_window_keeps_its_name(self):
        def answers():
            return (self.heads(), self.ok("topics", "--heads").stdout, self.ids("around the desk"), self.text(),
                    self.ok("view", "list", "--global", "--json").stdout)

        self.fill(PLACED)
        unmarked = answers()
        for mark in (" (audience:main)", "(Audience: Main)", " （audience：main）"):
            with self.subTest(mark=mark):
                self.set_list(PLACED.replace("## Around the desk", "## **Around the desk**" + mark), "--scope", "global")
                self.assertEqual(self.places(), {"Working habits": ("Any work", False), "Slides": ("", False),
                                                 "Letters, calls": ("Around the desk", True),
                                                 "Machines": ("Around the desk", True)})
                self.assertEqual(answers(), unmarked)
        # a mark with no name marks parts of no group; a field line takes none
        self.set_list(PLACED.replace("## Around the desk", "## (audience:main)")
                      .replace("field:design", "field:design (audience:main)"), "--scope", "global")
        self.assertEqual(self.places(), {"Working habits": ("Any work", False), "Letters, calls": ("", True),
                                         "Slides": ("", False), "Machines": ("", True)})
        self.assertEqual(self.heads()["unread"], ["(audience:main)"])

    def places(self):
        import mem
        con = self.db()
        try:
            return {place["part"]: (place["group"], place["main"])
                    for place in structure.part_places(mem, con, structure.EVERY_PROJECT)}
        finally:
            con.close()

    def test_places_change_no_other_reading_of_the_list(self):
        import mem
        answers = []
        for body in (PLAIN, PLACED):
            self.set_list(body, "--scope", "global")
            con = self.db()
            try:
                parts = structure.part_list(mem, con, structure.EVERY_PROJECT)
            finally:
                con.close()
            answers.append((parts, structure.offered_parts(parts), self.ok("view", "list", "--global", "--json").stdout,
                            self.ok("topics").stdout))
        self.assertEqual(answers[0], answers[1])
        self.assertEqual([entry["part"] for entry in answers[0][0]], ["Working habits", "Letters, calls", "Slides", "Machines"])
        self.assertEqual(answers[0][0][0], {"part": "Working habits", "about": "when to stop and ask", "former": ["Manners"]})


    def test_a_project_with_two_names_is_one_project(self):
        """A labelled folder that got a git address is read under both names (D-96), so its lists are too."""
        import heads
        import mem
        self.fill()
        named = type("Named", (str,), {"label": "old"})(self.project)
        kept = self.put("kept under the label", rtype="decision", project="id:old", topics=["field:code"])
        glaze = self.put("a glaze kept under the label", rtype="decision", project="id:old")
        listed = self.put("project-parts\n- Glaze: colours\n- Shelf: what dries\n", rtype="convention", project="id:old",
                          tags=["reach:search-only:parts-list"], source="project-parts")
        self.file(glaze, "Glaze", "id:old")
        con = self.db()
        try:
            index = heads.read(mem, con, named)
        finally:
            con.close()
        self.assertEqual(index["project"], [("", [("Kiln", {self.kiln}), ("Glaze", {glaze}), ("Shelf", set())])])
        self.assertIn(kept, index["names"]["code"]["field:code"])
        self.assertIn(listed, index["total"]["project"])


class OneHeadTest(HeadsCase):
    def test_every_name_of_a_head_finds_it(self):
        self.fill(PLACED)
        for names, expected in ((("field:code", "code", " CODE "), [self.both, self.here]),
                                (("unit:editorial/write", "editorial/write"), [self.docs]),
                                (("working  habits", "Manners"), [self.habit]), (("any work",), [self.habit]),
                                (("around the desk", "Letters, calls"), [self.letter]), (("Kiln",), [self.kiln])):
            for name in names:
                with self.subTest(name=name):
                    self.assertCountEqual(self.ids(name), expected)
        self.assertEqual(self.ids("Glaze"), [])                     # on the list, and empty
        missing = self.mem("topics", "--heads", "nothing of the kind")
        self.assertEqual((missing.returncode, missing.stdout), (1, ""))
        self.assertIn("no such head", missing.stderr)

    def test_a_piece_of_a_name_finds_the_one_head_that_holds_it(self):
        self.fill(PLACED)
        self.assertCountEqual(self.ids("calls"), [self.letter])
        self.assertIn(self.letter, self.mem("recall", "letter", "--head", "calls").stdout)
        self.assertIn("no such head", self.mem("topics", "--heads", "i").stderr)      # several hold it

    def test_the_records_are_those_mem_view_shows_masked_and_newest_first(self):
        self.fill(PLACED)
        secret = "aB3" + "dE5fG7hJ9" * 4
        masked = self.put("the word is " + secret, scope="global", topics=["field:docs"], back=9)
        for n, columns in enumerate(({"injection_flag": 1}, {"status": "superseded"}, {"rtype": "profile"},
                                     {"scope": "project", "project": ELSEWHERE})):
            self.put(f"not to be shown {n}", **{"scope": "global", "topics": ["field:docs"], **columns})
        answer = self.heads("docs")
        self.assertEqual([row["id"] for row in answer["records"]], [self.poster, self.slide, self.both, self.docs, masked])
        self.assertEqual(answer["count"], 5)
        self.assertEqual(answer["records"][-1]["title"], "the word is [redacted]")
        listed = {row["id"]: row for whose in (("--global",), ("--project", self.project))
                  for row in json.loads(self.ok("view", "list", *whose, "--json").stdout)["records"]}
        for row in answer["records"]:
            self.assertEqual({key: listed[row["id"]][key] for key in ("title", "short_title", "type", "tier", "updated")},
                             {key: row[key] for key in ("title", "short_title", "type", "tier", "updated")})
        few = self.ok("topics", "--heads", "docs", "--limit", "2").stdout.splitlines()
        self.assertEqual((few[0], len(few)), ("# field:docs (2 of 5, newest first)", 3))

    def test_a_head_larger_than_the_old_limit_lists_whole_and_the_defaults_stay(self):
        made = [self.put(f"lab note {n}", scope="global", topics=["field:lab"]) for n in range(105)]
        self.ok("index")
        self.assertEqual(len(self.heads("field:lab")["records"]), 30)          # the default is unchanged
        whole = self.heads("field:lab", "--limit", "105")
        self.assertEqual((whole["count"], len(whole["records"])), (105, 105))
        self.assertEqual({row["id"] for row in whole["records"]}, set(made))
        text = self.ok("topics", "--heads", "field:lab", "--limit", "105").stdout.splitlines()
        self.assertEqual(text[0], "# field:lab (105, newest first)")
        self.assertEqual(len(self.heads("field:lab", "--limit", "500")["records"]), 105)
        self.assertEqual(self.mem("topics", "--limit", "101").returncode, 2)   # plain topics keeps its ceiling
        self.assertEqual(self.mem("topics", "--heads", "field:lab", "--limit", "0").returncode, 2)

    def test_a_short_title_is_the_line(self):
        import mem
        self.fill()
        con = self.db()
        try:
            structure.add_title(mem, con, self.kiln, "batch-titles", project_key=self.project, mode="structure",
                                basis=structure.record_basis(con, self.kiln), title="Overnight cooling")
            con.commit()
        finally:
            con.close()
        self.assertEqual(self.ok("topics", "--heads", "Kiln").stdout.splitlines()[1],
                         f"  [durable/project/decision] {self.kiln}: Overnight cooling")

    def test_reading_writes_nothing(self):
        self.fill(PLACED)
        def files():
            return {path: path.read_bytes() for path in self.iso.root.rglob("*") if path.is_file() and path.suffix != ".db-shm"
                    and not path.name.endswith("-shm")}
        before = files()
        self.heads()
        self.heads("docs")
        self.assertEqual(files(), before)
        for wrong in (("topics", "--json"), ("topics", "--heads", "--include-superseded")):
            self.assertEqual(self.mem(*wrong).returncode, 2, wrong)


class SessionStartTest(HeadsCase):
    def index(self, text):
        lines = text.splitlines()
        return lines[lines.index(TITLE):lines.index("", lines.index(TITLE))] if TITLE in lines else []

    def test_the_index_takes_the_place_of_the_count_of_what_was_left_out(self):
        self.fill(PLACED)
        self.open_items(12)
        with_index = self.text()
        self.assertEqual(self.index(with_index), [
            TITLE, "  fields: docs 4, code 2, design 2",
            "  every project: Any work (Working habits 1) | Around the desk (Letters, calls 1)",
            "  this project: Kiln 1"])            # an empty head takes no room here
        self.assertNotIn(LEFT_OUT, with_index)
        self.sql("DELETE FROM record_topics WHERE topic LIKE 'field:%'")
        self.sql("UPDATE records SET tags='[]' WHERE source='project-parts'")
        self.sql("UPDATE records SET injection_flag=1 WHERE source='project-parts'")      # neither a label nor a list
        without = self.text()
        self.assertIn(LEFT_OUT, without)
        block = "\n".join(self.index(with_index))
        left_out = next(line for line in without.splitlines() if line.startswith(LEFT_OUT))
        self.assertEqual(with_index.replace(block, left_out), without)                    # every other line is as it was

    def test_a_full_summary_keeps_its_lines_and_the_index_comes_on_top(self):
        long = "a rule with a long explanation after it " * 4
        for n in range(4):
            self.put(f"rule {n} {long}", scope="global" if n % 2 else "project")
        self.open_items(20, "item {} " + long)
        snug, tiny = {"MEM_INJECT_MAX_CHARS": "1400"}, {"MEM_INJECT_MAX_CHARS": "400"}
        before, cut = self.text(extra=snug), self.text(extra=tiny)
        self.assertLess(max(map(len, before.splitlines()[2:12])), 90)                     # its lines are shortened to fit
        self.put("quiet", scope="global", rtype="lesson", topics=["field:docs"])
        after = self.text(extra=snug)
        self.assertEqual(self.sections(after), self.sections(before))
        self.assertEqual(len(self.index(after)), 2)
        self.assertEqual(self.text(extra=tiny), cut)                                      # what is cut gets no index

    def test_a_long_line_ends_with_how_many_heads_are_not_on_it(self):
        for n in range(12):
            self.put(f"rule {n}", scope="global", topics=[f"field:a field with a rather long name, number {n}"])
        line = self.index(self.text())[1]
        self.assertLessEqual(len(line), 260)
        shown = len(re.findall(r"number \d+ 1", line))
        self.assertTrue(line.endswith(f", +{12 - shown} more"), line)

    def test_a_list_with_nothing_filed_changes_no_summary(self):
        self.put("a rule", scope="global")
        before = self.text()
        self.set_list(PLACED, "--scope", "global")
        self.set_list(MINE)
        after = self.text()
        self.assertEqual(self.index(after), [])
        self.assertEqual(self.sections(after), self.sections(before))

    def test_a_failing_index_leaves_the_summary_as_it_was(self):
        import heads
        import mem
        self.fill(PLACED)
        con = self.db()
        try:
            self.assertEqual(len(mem._inject_index(con, self.project)), 4)
            with mock.patch.object(heads, "read", side_effect=RuntimeError("no")):
                self.assertEqual(mem._inject_index(con, self.project), [])
        finally:
            con.close()

    def test_three_runtimes_show_the_same_index(self):
        self.fill(PLACED)
        home = self.hook_env()
        claude = self.iso.run([sys.executable, str(ROOT / "tools/memory/mem.py"), "inject", "--hook"], cwd=self.proj,
                              input=json.dumps({"session_id": "c-1", "source": "startup"}))
        expected = json.loads(claude.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(len(self.index(expected)), 4)
        for runtime in ("codex", "opencode"):
            out = self.iso.run(["bash", str(ROOT / "adapters" / runtime / "bin" / "preflight.sh"), "memory",
                                str(self.proj), f"{runtime}-1"], cwd=self.proj, extra=home)
            self.assertEqual(out.stdout.rstrip("\n"), expected, runtime)

    def test_a_worker_and_a_prompt_get_what_they_got(self):
        self.fill()
        self.seed("A poster is pinned at eye height.", "--scope", "global", "--topic", "field:docs", rtype="preference")
        asked = (("bootstrap-context", "--topic", "field:docs", "--topic", "unit:editorial/write"),
                 ("candidates", "at what height is the poster pinned"))
        before = [self.ok(*args).stdout for args in asked]
        self.assertTrue(all(before))
        self.set_list(PLACED, "--scope", "global")
        self.assertEqual([self.ok(*args).stdout for args in asked], before)


if __name__ == "__main__":
    unittest.main()
