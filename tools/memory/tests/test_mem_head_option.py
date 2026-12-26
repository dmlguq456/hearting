#!/usr/bin/env python3
"""``mem add`` and ``mem note`` put a record under a head as they write it (``--head``, memory-system D-106).

Every command runs in ``tidy_isolation`` on synthetic records only.
"""

from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import json
from pathlib import Path
import re
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1] / "memory"))

from test_mem_heads import HeadsCase, PLACED  # noqa: E402
import structure  # noqa: E402

KILN = "the kiln is opened below eighty degrees, never warmer"
# `mem` as a command, with one place failing: PLACE is (when, module, name), ERROR the exception raised there.
FAILING = """
import sqlite3, sys
from unittest import mock
sys.path.insert(0, {memory!r})
import heads, mem, structure
when, place, error = {when!r}, {place}, {error}
step = getattr(mem, when)
def failing(*args, **kw):
    with mock.patch.object(*place, side_effect=error):
        return step(*args, **kw)
setattr(mem, when, failing)
sys.argv = ["mem", *{args!r}]
mem.main()
"""
UNDO = re.compile(r"mem tidy-undo (h-\S+)")
WRITTEN = re.compile(r"(?:→|incremented strength:) (\S+)")


class HeadOptionCase(HeadsCase):
    def write(self, *args, heads=(), **kw):
        """``(id, the "[head]" lines of stdout, those of stderr)`` of one ``mem add`` or ``mem note``."""
        done = self.ok(*args, *(word for head in heads for word in ("--head", head)), **kw)
        return (WRITTEN.search(done.stdout).group(1), *([line for line in text.splitlines() if line.startswith("[head]")]
                                                      for text in (done.stdout, done.stderr)))

    def topics(self, rid):
        return json.loads(self.row(rid)["topics"])

    def view_parts(self, rid, *whose):
        listed = json.loads(self.ok("view", "list", *(whose or ("--project", self.project)), "--json").stdout)
        return next(row["parts"] for row in listed["records"] if row["id"] == rid)

    def to_offer(self, project=None):
        import mem
        con = self.db()
        try:
            return structure.select_without_part(mem, con, project or self.project)
        finally:
            con.close()


class UnderAHeadTest(HeadOptionCase):
    def test_a_name_puts_the_record_where_the_index_finds_it(self):
        self.fill(PLACED)
        shared = ("add", "durable", "lesson", "a letter is read twice before it is sent", "--scope", "global")
        for args, asked, head, label, part, whose in (
                (("note", "the glaze recipe moved to the second page"), " DOCS ", "field:docs", "field:docs", None, ()),
                (("note", "the review of the recipe is still open"), "field: Plan", "field:plan", "field:plan", None, ()),
                (("note", "the recipe is tried on three tiles first"), "qa/test", "unit:qa/test", "unit:qa/test", None, ()),
                (("note", KILN), "  kiln", "Kiln", None, "Kiln", ()),
                (shared, "letters,  CALLS", "Letters, calls", None, "Letters, calls", ("--global",)),
                (("add", "durable", "preference", "leave when the guests are tired", "--scope", "global"), "manners",
                 "Working habits", None, "Working habits", ("--global",))):
            with self.subTest(asked=asked):
                rid, stands, left = self.write(*args, heads=[asked])
                for name in (head, asked):              # what was typed reads it back as well
                    self.assertIn(rid, self.ids(name))
                self.assertEqual(self.topics(rid), [label] if label else [])
                self.assertEqual(self.view_parts(rid, *whose), [part] if part else [])
                self.assertEqual((len(stands), left), (1, []))
                self.assertTrue(stands[0].startswith(f"[head] {rid} is under {head}"), stands)
                self.assertEqual(bool(UNDO.search(stands[0])), bool(part))

    def test_two_heads_and_no_third(self):
        self.fill()
        rid, stands, left = self.write("note", KILN, heads=["code", "Kiln", "code", "Glaze"])
        self.assertEqual((self.topics(rid), self.view_parts(rid)), (["field:code"], ["Kiln"]))
        self.assertIn("is under field:code · Kiln", stands[0])
        self.assertEqual(left, ['[head] written, but not put under "Glaze": a record gets two heads at most'])
        rid, _stands, left = self.write("note", "a glaze is weighed before it is fired", heads=["Glaze", "Kiln"])
        self.assertEqual((self.view_parts(rid), left), (["Kiln", "Glaze"], []))

    def test_what_has_no_such_head_is_written_all_the_same(self):
        self.fill(PLACED)
        note, shared = ("note",), ("add", "durable", "lesson", "--scope", "global")
        for n, (command, heads, why) in enumerate((
                (note, ["nothing of the kind"], "no such field, unit or part for a record of this project"),
                (note, ["Slides"], "no such field, unit or part for a record of this project"),
                (note, ["any work"], "no such field, unit or part"), (note, ["unit:qa/_notes"], "no such field"),
                (note, [""], "no such field"),
                (shared, ["Kiln"], "no such field, unit or part for the records of every project"),
                (("add", "working", "Handoff"), ["docs", "Kiln"], "this type of record goes under no head"),
                (("add", "durable", "profile", "--scope", "global"), ["Slides"], "this type of record goes under no head"),
                (("note", "--requires-consume"), ["Kiln"], "pending-protected"),
                (("add", "durable", "preference"), ["Kiln"], "preference-excluded"))):
            with self.subTest(command=command, heads=heads):
                body = f"a line number {n} that is kept whatever its head"
                rid, stands, left = self.write(*command, body, heads=heads)
                self.assertEqual((self.row(rid)["body"], self.topics(rid), stands), (body, [], []))
                self.assertEqual(self.sql("SELECT COUNT(*) FROM structure_part WHERE record_id=?", (rid,)), [(0,)])
                self.assertEqual(len(left), 1)
                self.assertIn(why, left[0])
        rid, stands, left = self.write("note", "one name is known and the other is not", heads=["dosc", "docs"])
        self.assertEqual((self.topics(rid), len(stands), len(left)), (["field:docs"], 1, 1))

    def test_the_users_list_stays_as_it_is(self):
        self.fill()
        before = self.sql("SELECT id, topics FROM records WHERE source='project-parts' ORDER BY id")
        body = "project-parts\n- Kiln: firing\n- Glaze: colours\n"
        for source in (("--source", "project-parts", "--tags", "reach:search-only:parts-list"), ()):  # by its key, and by its text
            _rid, stands, left = self.write("add", "durable", "convention", body, *source, heads=["docs"])
            self.assertEqual((stands, len(left)), ([], 1))
        self.assertEqual(self.sql("SELECT id, topics FROM records WHERE source='project-parts' ORDER BY id"), before)

    def test_a_first_memory_knows_the_fields_of_the_routing(self):
        self.sql("DELETE FROM records")
        rid, _stands, left = self.write("note", "the first line of an empty memory", heads=["research", "Kiln"])
        self.assertEqual((self.topics(rid), len(left)), (["field:research"], 1))


class SameRecordTest(HeadOptionCase):
    def test_a_head_given_later_joins_what_the_record_has(self):
        self.fill()
        rid = self.seed(KILN, "--topic", "firing", "--topic", "field:lab")
        again, stands, left = self.write("add", "durable", "decision", KILN, heads=["code", "Kiln"])
        self.assertEqual((again, self.topics(rid), self.view_parts(rid)), (rid, ["firing", "field:lab", "field:code"], ["Kiln"]))
        again, stands, left = self.write("add", "durable", "decision", KILN, heads=["Kiln"])
        self.assertEqual((again, stands, left), (rid, [f"[head] {rid} is under Kiln"], []))

    def test_a_field_given_as_a_head_or_as_a_topic_is_one_rule(self):
        rule = ("add", "durable", "preference", "Put the date in the first column.", "--scope", "global", "--source",
                "date column", "--tags", "preference-origin:direct", "--links", "evidence:session")
        ids = {self.write(*rule, "--topic", "field:docs")[0], self.write(*rule, heads=["docs"])[0]}
        self.assertEqual(len(ids), 1)

    def test_nothing_is_filed_when_nothing_was_written(self):
        self.fill()
        old, new = self.seed(KILN), self.seed("the kiln is opened below sixty degrees")
        self.ok("supersede", old, "--by", new)
        done = self.ok("add", "durable", "decision", KILN, "--head", "code", "--head", "Kiln")
        self.assertIn("already superseded", done.stderr)
        self.assertEqual((self.topics(new), self.view_parts(new)), ([], []))


class TakenBackTest(HeadOptionCase):
    def test_one_command_takes_the_part_back_and_the_tidy_asks_again(self):
        self.fill()
        for command, part, owner, whose in (
                (("note", KILN), "Kiln", self.project, ()),
                (("add", "durable", "preference", "a letter is answered the same day", "--scope", "global"),
                 "Letters, calls", structure.EVERY_PROJECT, ("--global",))):
            with self.subTest(part=part):
                rid, stands, _left = self.write(*command, heads=["code", part])
                self.assertNotIn(rid, self.to_offer(owner))
                before = self.row(rid)
                self.ok("tidy-undo", UNDO.search(stands[0]).group(1))
                self.assertEqual((self.view_parts(rid, *whose), self.row(rid)), ([], before))
                self.assertIn(rid, self.to_offer(owner))

    def test_a_record_of_another_folder_says_where_to_take_it_back(self):
        self.fill()
        elsewhere = self.iso.root / "elsewhere"
        elsewhere.mkdir()
        _rid, stands, _left = self.write("add", "durable", "decision", KILN, "--cwd-origin", str(self.proj),
                                         heads=["Kiln"], cwd=elsewhere)
        batch = UNDO.search(stands[0]).group(1)
        self.assertIn("in that project's folder", stands[0])
        self.assertNotEqual(self.mem("tidy-undo", batch, cwd=elsewhere).returncode, 0)
        self.ok("tidy-undo", batch)


class NothingStopsTheWriteTest(HeadOptionCase):
    def failing(self, when, place, error, *args):
        return self.iso.run([sys.executable, "-c", FAILING.format(
            memory=str(HERE.parent), when=when, place=place, error=error, args=args)], cwd=self.proj)

    def test_a_head_that_fails_leaves_a_written_record_and_one_line(self):
        self.fill()
        busy = 'sqlite3.OperationalError("database is locked")'
        for n, (when, place, error, why) in enumerate((
                ("heads_to_write", '(heads, "to_write")', busy, "the heads could not be read"),
                ("heads_to_write", '(heads, "to_write")', 'RuntimeError("no")', "the heads could not be read"),
                ("heads_to_write", '(mem, "get_con")', busy, "the heads could not be read"),
                ("put_under_heads", '(structure, "record_basis")', busy, "failed (OperationalError)"),
                ("put_under_heads", '(mem, "get_con")', busy, "failed (OperationalError)"),
                ("put_under_heads", '(mem, "structure_write")', busy, '"Kiln": the store was busy'),
                ("put_under_heads", '(mem, "structure_write")', 'RuntimeError("no")', "failed (RuntimeError)"))):
            for command in (("note",), ("add", "durable", "lesson")):
                with self.subTest(when=when, place=place, error=error, command=command[0]):
                    write = (*command, f"a line number {n} written by {command[0]}", "--head", "Kiln", "--head", "code")
                    done = self.failing(when, place, error, *write)
                    self.assertEqual(done.returncode, 0, done.stderr)
                    rid = WRITTEN.search(done.stdout).group(1)
                    self.assertEqual(self.row(rid)["body"], write[len(command)])
                    # Only filing the part failed: the field stands, and that is said.
                    self.assertEqual("is under field:code\n" in done.stdout, "was busy" in why)
                    self.assertEqual(len(done.stderr.splitlines()), 1, done.stderr)
                    self.assertTrue(done.stderr.startswith("[head] written, but "), done.stderr)
                    self.assertIn(why, done.stderr)
                    again, _stands, left = self.write(*write)                    # and the same command again finishes it
                    self.assertEqual((again, self.topics(rid), self.view_parts(rid), left), (rid, ["field:code"], ["Kiln"], []))

    def test_a_name_is_masked_before_it_is_cut(self):
        self.fill()
        secret = "aB3" + "dE5fG7hJ9" * 4
        for name in (secret, "a name that goes on for a while before its word comes " + secret, "password=" + secret):
            _rid, stands, left = self.write("note", f"a line whose head has {len(name)} characters", heads=[name])
            self.assertEqual((stands, len(left)), ([], 1))
            self.assertNotIn(secret[:4], left[0])

    def test_a_caller_that_gives_labels_to_a_record_without_a_head(self):
        """``write_record`` itself keeps them off, whoever calls it: a new record, and one its source finds again."""
        listed = "project-parts\n- Kiln: firing\n"
        calls = [("durable", "global", "profile", "who the user is, in one line", {}),
                 ("working", "project", "Handoff", "what the next window has to know", {}),
                 ("durable", "project", "convention", listed, {"source": "project-parts"}),
                 ("durable", "project", "convention", listed + "- Glaze: colours\n", {"source": "project-parts"}),
                 ("durable", "project", "lesson", "a lesson takes its label as before", {})]
        done = self.iso.run([sys.executable, "-c", f"""import sys; sys.path.insert(0, {str(HERE.parent)!r}); import mem
for tier, scope, rtype, body, kw in {calls!r}: print('id', mem.write_record(tier, scope, rtype, body, quiet=True, labels=["field:docs"], **kw))
"""], cwd=self.proj)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual([self.topics(line.split()[1]) for line in done.stdout.splitlines()], [[], [], [], [], ["field:docs"]])


class HintTest(HeadOptionCase):
    def test_a_hint_names_only_options_of_its_own_command(self):
        for n, command in enumerate((("note",), ("add", "durable", "lesson"), ("note", "--type", "handoff"),
                                     ("add", "working", "handoff"))):
            with self.subTest(command=command):
                hint = [line for line in self.ok(*command, f"plain words, take number {n}").stderr.splitlines()
                        if line.startswith("[capsule]")]
                takes_a_head = "handoff" not in command
                self.assertEqual(len(hint), 0 if command[0] == "note" and not takes_a_head else 1)
                offered = set(re.findall(r"--[a-z-]+", " ".join(hint))) - {"--heads"}   # that one is of `mem topics`
                self.assertLessEqual(offered, set(re.findall(r"--[a-z-]+", self.ok(command[0], "--help").stdout)))
                self.assertEqual("--head" in offered, takes_a_head)

    def test_the_help_says_how_many_heads_a_record_gets(self):
        for command in ("note", "add"):
            self.assertIn("a record gets two heads at most", " ".join(self.ok(command, "--help").stdout.split()))

    def test_a_write_without_a_head_says_and_keeps_nothing_new(self):
        rid, stands, left = self.write("note", "plain words without a head")
        self.assertEqual((self.topics(rid), stands, left), ([], [], []))
        self.assertEqual(self.sql("SELECT name FROM sqlite_master WHERE name LIKE 'structure_%'"), [])
        self.assertNotIn("[capsule]", self.ok("note", "plain words with a head", "--head", "docs").stderr)


if __name__ == "__main__":
    unittest.main()
