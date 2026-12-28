#!/usr/bin/env python3
"""The parts of a project (memory-system D-89..D-92) and of the records of every project (D-103): the user's
list, the local table that files records under it (D-104: a new one by the next conversation tidy), undo, reads, and
what must not change (automatic outputs,
topics, other projects, older releases).

Every command runs in ``tidy_isolation`` with synthetic records only.
"""

from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import json
from pathlib import Path
import re
import sqlite3
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import test_mem_structure as base  # noqa: E402
from test_mem_structure import structure  # noqa: E402

LIST = """project-parts
The parts of this project. Records are filed under these names.
- Lanes view: the list of lanes, its colours
- Notes, letters and calls: what is written to people
- Kiln: firing and glaze
"""
TABLES = ("structure_inferred", "structure_review", "structure_part", "structure_part_review")


class PartsCase(base.StructureCase):

    def set_list(self, body=LIST, cwd=None):
        self.ok("add", "durable", "convention", body, "--source", "project-parts", "--tags",
                "reach:search-only:parts-list", cwd=cwd)

    def off_index(self, outputs):
        """The outputs with the memory index (D-105), which counts what is filed, taken out of the summary."""
        summary, *rest = outputs
        plain = re.sub(r"## Memory index .*\n(?:  .*\n)+\n", "", summary)
        self.assertNotEqual(plain, summary)
        return [plain, *rest]

    def names(self, cwd=None):
        con = self.db()
        try:
            key = self.sql("SELECT cwd_origin FROM records WHERE source='project-parts' ORDER BY rowid")
            return [entry["part"] for entry in structure.part_list(self.module(), con, key[0][0])] if key else []
        finally:
            con.close()

    def module(self):
        import mem
        return mem

    def parts(self, rid=None):
        try:
            query = "SELECT record_id, part, batch FROM structure_part"
            return sorted(self.sql(query + (" WHERE record_id=?" if rid else ""), (rid,) if rid else ()))
        except sqlite3.OperationalError:
            return []

    def input_doc(self, *args, fill="", listed=None, **kw):
        doc = super().input_doc(*args, **kw)
        listed = self.names() if listed is None else listed
        if listed:
            doc["project_parts"] = [{"part": name} for name in listed]
        if fill:
            doc["fill"] = fill
        return doc

    def file(self, rid, parts, batch=None, topics=(), **kw):
        kw.setdefault("mode", "structure")
        return self.apply([{"kind": "classify", "record_id": rid, "topics": list(topics), "parts": parts}],
                          self.input_doc(records=[rid], **kw), batch=batch)

    def tables(self, *names):
        """The local rows, table by table (an absent table reads as no rows)."""
        out = {}
        for table in names or TABLES:
            try:
                out[table] = sorted(self.sql(f"SELECT * FROM {table}"), key=repr)
            except sqlite3.OperationalError:
                out[table] = []
        return out

    def shown(self, rid):
        """The parts ``mem show`` names."""
        lines = [line for line in self.ok("show", rid, "--no-touch").stdout.splitlines() if line.startswith("parts: ")]
        full = [line for line in self.ok("show", rid).stdout.splitlines() if line.startswith("parts: ")]
        return (full or lines or [""])[0]


class ListedNamesOnlyTest(PartsCase):
    """No name outside this project's list is ever filed, whatever the worker writes."""

    def test_only_listed_names_are_filed_in_the_lists_own_spelling_and_at_most_two(self):
        self.set_list()
        rid = self.seed("The lanes keep their colour when a window closes.")
        doc, batch = self.file(rid, ["Glaze room", " lanes   VIEW ", "field:code", 7, None, "Kiln",
                                     "Notes, letters and calls"])
        self.assertEqual(self.parts(), [(rid, "Kiln", batch), (rid, "Lanes view", batch)])
        self.assertEqual(sorted(d["reason"] for d in doc["dropped"]), ["not-in-list"] * 4 + ["per-action-cap"])
        self.assertNotIn("Glaze", json.dumps(doc["dropped"]))
        self.assertEqual(doc["parts"], 2)
        # A third part over two batches is refused by the table's own writer.
        doc, _ = self.file(rid, ["Notes, letters and calls"])
        self.assertEqual([d["reason"] for d in doc["dropped"]], ["record-part-cap"])
        self.assertEqual(len(self.parts()), 2)

    def test_a_new_record_and_a_replacement_take_listed_parts_too(self):
        self.set_list()
        old = self.seed("Glaze is mixed on Monday.")
        self.file(old, ["Kiln"])
        doc, batch = self.apply([
            {"kind": "add", "type": "decision", "tier": "durable", "body": "Letters go out before noon.",
             "parts": ["Notes, letters and calls", "Post office"]},
            {"kind": "supersede", "old_id": old, "body": "Glaze is mixed on Tuesday."}],
            self.input_doc(existing=[old]))
        added, replaced = doc["added"][0], doc["superseded"][0]["new"]
        self.assertEqual(self.parts(added), [(added, "Notes, letters and calls", batch)])
        self.assertEqual(self.parts(replaced), [])                 # not copied: the worker repeats what still fits
        self.assertEqual([d["reason"] for d in doc["dropped"]], ["not-in-list"])
        self.assertIn("부분 1", doc["summary"])

    def test_the_list_in_the_input_is_never_trusted_over_the_stored_one(self):
        self.set_list()
        rid = self.seed("A record offered with a made-up list.")
        doc, _ = self.file(rid, ["Invented"], listed=["Invented", "Kiln"])
        self.assertEqual((self.parts(), [d["reason"] for d in doc["dropped"]]), ([], ["not-in-list"]))

    def test_without_a_list_only_topics_are_kept_and_no_table_is_made(self):
        rid = self.seed("A record of a project without a list.")
        doc, _ = self.file(rid, ["Kiln"], topics=["kiln-notes"])
        self.assertEqual([v for _r, _k, v, _b in self.inferred(rid)], ["kiln-notes"])
        self.assertEqual([d["reason"] for d in doc["dropped"]], ["not-in-list"])
        self.assertEqual(self.sql("SELECT name FROM sqlite_master WHERE name='structure_part'"), [])

    def test_a_tidy_batch_cannot_write_replace_or_file_the_list(self):
        self.set_list()
        listed = self.sql("SELECT id, body FROM records WHERE source='project-parts'")
        rid = listed[0][0]
        doc, _ = self.apply([
            {"kind": "add", "type": "convention", "tier": "durable", "body": "- Invented part: of a worker",
             "source_key": "project-parts"},
            {"kind": "supersede", "old_id": rid, "body": "- Invented part: of a worker"},
            {"kind": "reinforce", "target_id": rid},
            {"kind": "classify", "record_id": rid, "parts": ["Kiln"]}], self.input_doc(existing=[rid]))
        self.assertEqual(self.reasons(doc), ["source-reserved"] + ["parts-list-protected"] * 3)
        self.assertEqual(self.sql("SELECT id, body FROM records WHERE status='active'"), listed)


    def test_only_the_users_own_record_is_the_list(self):
        """An older release's tidy knows no reserved source; what it can write there is no list."""
        self.set_list()
        listed = self.names()
        for tier, tags in (("working", ()), ("working", ("--tags", "reach:search-only:parts-list")), ("durable", ())):
            self.ok("add", tier, "convention", f"- Invented by a {tier} worker {len(tags)}: x", "--source",
                    "project-parts" if tier == "working" else "project-parts-2", *tags)
        self.sql("UPDATE records SET source='project-parts' WHERE source='project-parts-2'")
        self.assertEqual(self.names(), listed)
        rid = self.seed("A record for an invented part.")
        doc, _ = self.file(rid, ["Invented by a working worker 0"])
        self.assertEqual((self.parts(), [d["reason"] for d in doc["dropped"]]), ([], ["not-in-list"]))

    def test_a_preference_is_not_filed_in_any_tier(self):
        self.set_list()
        doc, _ = self.apply([{"kind": "add", "type": "preference", "tier": "working", "parts": ["Kiln"],
                              "body": "Keep the kiln reports short this week."}], self.input_doc())
        self.assertEqual((len(doc["added"]), self.parts(), doc["dropped"][0]["reason"]), (1, [], "preference-excluded"))
        self.assertIn("  (no part): 0", self.ok("topics").stdout)

    def test_the_lines_of_a_list_as_people_write_them(self):
        self.set_list("Prose, and a line about - dashes.\n- **Bold name**: x\n- c （Was: old c；d）: about c\n"
                      "- 가마：굽는 일\n- e:\n- f: about f (이전: old f; g (h))\n  - nested: detail\n* C* star\n"
                      "- c: again\n- " + "long" * 20 + ": x\n")
        con = self.db()
        try:
            found = structure.part_list(self.module(), con, self.pkey())
        finally:
            con.close()
        self.assertEqual([(e["part"], e["about"], e["former"]) for e in found], [
            ("Bold name", "x", []), ("c", "about c", ["old c；d"]), ("가마", "굽는 일", []), ("e", "", []),
            ("f", "about f", ["old f", "g (h)"]), ("C* star", "", [])])

    def test_a_list_that_cannot_be_read_says_so(self):
        self.set_list()
        self.ok("add", "durable", "convention", LIST + "- Weather: sun\n", "--source", "project-parts")   # the tag is gone
        self.assertEqual(self.names(), [])
        self.assertIn("# parts (no part read from the list (project-parts): it needs", self.ok("topics").stdout)
        self.set_list(LIST + "- Weather: rain\n")
        self.assertIn("  Weather: 0\n", self.ok("topics").stdout)


class ProjectsApartTest(PartsCase):
    """A project's list files its own records only; a record of every project is never filed."""

    def test_another_projects_list_and_records_do_not_mix(self):
        other = self.iso.root / "other"
        other.mkdir()
        self.set_list("- Harbour: boats and tides\n- Kiln: another kiln\n", cwd=other)
        theirs = self.seed("Boats wait for the tide.", cwd=other)
        mine = self.seed("A record of the project without a list.")
        doc, _ = self.file(mine, ["Harbour", "Kiln"], listed=["Harbour", "Kiln"])
        self.assertEqual((self.parts(), [d["reason"] for d in doc["dropped"]]), ([], ["not-in-list"] * 2))
        self.set_list("- Mill: grain\n- Kiln: my kiln\n")
        doc, _ = self.file(mine, ["Harbour", "Kiln"], listed=["Harbour", "Kiln"])
        self.assertEqual([p for _r, p, _b in self.parts()], ["Kiln"])
        doc, _ = self.file(theirs, ["Mill"], listed=["Mill"])
        self.assertEqual((self.reasons(doc), len(self.parts())), (["other-project"], 1))
        self.assertNotIn("Harbour", self.ok("topics").stdout)
        self.assertIn("  Kiln: 0", self.ok("topics", cwd=other).stdout)
        # The one writer refuses a record of another project by itself.
        con = self.db()
        try:
            con.execute("BEGIN")
            done = structure.add_parts(self.module(), con, theirs, "b", project_key=self.key(mine), mode="structure",
                                       basis=structure.record_basis(con, theirs), parts=["Mill"])
            self.assertEqual((done["error"], done["parts"]), ("other-project", []))
            con.rollback()
        finally:
            con.close()

    def key(self, rid):
        return self.sql("SELECT cwd_origin FROM records WHERE id=?", (rid,))[0][0]

    def test_a_record_of_every_project_is_neither_offered_nor_filed(self):
        self.set_list()
        shared = self.seed("Every report starts with its result.", "--scope", "global", rtype="lesson")
        mine = self.seed("The kiln cools overnight.")
        con = self.db()
        try:
            self.assertEqual(structure.select_without_part(self.module(), con, self.key(mine)), [mine])
        finally:
            con.close()
        doc, _ = self.file(shared, ["Kiln"])
        self.assertEqual((self.reasons(doc), self.parts()), (["global-protected"], []))
        # A shared record that carries the list's source is no list either.
        self.ok("add", "durable", "convention", "- Shared: for all of them\n- Second one: too", "--scope", "global",
                "--source", "project-parts")
        self.assertEqual(self.names(), ["Lanes view", "Notes, letters and calls", "Kiln"])


class EveryProjectTest(PartsCase):
    """The records of every project have a list of their own, and only an input the runtime makes for them files
    them: the batch of ``session_tidy structure --global``, or the ones a conversation's input asks about."""

    SHARED = """project-parts
- Working habits: how the work is done · when to stop and ask
- Letters: what is written to people
- Machines, storage: where things are kept
"""

    def setUp(self):
        super().setUp()
        self.mine = self.seed("The kiln of this project cools overnight.")
        self.other = self.iso.root / "other"
        self.other.mkdir()
        self.rules = [self.seed("Every report starts with its result.", "--scope", "global", rtype="preference"),
                      self.seed("Glaze runs when it is thin, whichever kiln it is.", "--scope", "global", rtype="lesson",
                                cwd=self.other)]

    def set_shared(self, body=SHARED):
        self.ok("add", "durable", "convention", body, "--scope", "global", "--source", "project-parts", "--tags",
                "reach:search-only:parts-list")
        return self.sql("SELECT id FROM records WHERE scope='global' AND source='project-parts'")[0][0]

    def every(self, actions, batch=None, **extra):
        """One batch of parts alone for the records of every project."""
        ids = [action["record_id"] for action in actions]
        return self.apply(actions, {**self.input_doc(records=ids, mode="structure", fill="parts",
                                                     listed=["Working habits", "Letters", "Machines, storage"]),
                                    "project_key": "global", **extra}, batch=batch)

    def offered(self):
        con = self.db()
        try:
            return structure.select_without_part(self.module(), con, structure.EVERY_PROJECT)
        finally:
            con.close()

    def test_the_runtimes_batch_files_them_and_any_folder_takes_it_back(self):
        self.assertEqual(self.offered(), [])                                       # no list, nothing to ask for
        listed = self.set_shared()
        self.assertEqual(sorted(self.offered()), sorted(self.rules))               # a preference included
        kept, odd = (self.seed(f"A record for every project of a type tidy never touches, {n}.", "--scope", "global")
                     for n in range(2))
        self.sql("UPDATE records SET type='profile' WHERE id=?", (kept,))
        self.sql("UPDATE records SET type='HANDOFF ' WHERE id=?", (odd,))
        self.assertEqual(sorted(self.offered()), sorted(self.rules))
        store, empty = self.snapshot(), self.tables()
        result, batch = self.every([
            {"kind": "classify", "record_id": self.rules[0], "topics": ["sneaked-in"], "short_title": "A title",
             "parts": ["letters", " working  HABITS", "Machines, storage"]},
            {"kind": "classify", "record_id": self.rules[1], "parts": ["Kiln", "Machines, storage"]},
            *({"kind": "classify", "record_id": rid, "parts": ["Letters"]} for rid in (self.mine, kept, odd, listed))])
        self.assertEqual(self.parts(), sorted([(self.rules[0], "Letters", batch), (self.rules[0], "Working habits", batch),
                                               (self.rules[1], "Machines, storage", batch)]))
        self.assertEqual(sorted(d["reason"] for d in result["dropped"]),
                         ["not-in-list", "parts-only-batch", "parts-only-batch", "per-action-cap"])
        self.assertEqual(self.reasons(result), ["other-project", "profile-protected", "type-protected", "parts-list-protected"])
        self.assertEqual(self.snapshot(), store)                                   # no record, index or operation
        self.assertEqual({row[4] for row in self.tables("structure_part")["structure_part"]}, {"global"})
        self.assertEqual(self.tables("structure_inferred", "structure_review"), {"structure_inferred": [], "structure_review": []})
        self.assertIn("parts: inferred(", self.shown(self.rules[1]))
        self.assertEqual(self.offered(), [])
        self.assertIn("부분 3", self.ok("tidy-undo", batch, cwd=self.other).stdout)
        self.assertEqual((self.tables(), self.snapshot()), (empty, store))
        self.assertEqual(sorted(self.offered()), sorted(self.rules))

    def test_no_other_batch_gives_them_a_part_or_a_topic(self):
        self.set_shared()
        self.set_list("- Letters: of this project\n- Kiln: firing\n")              # a name both lists hold
        doc, _ = self.file(self.rules[1], ["Letters"], topics=["kiln-glaze"])      # a project's structure batch
        self.assertEqual(self.reasons(doc), ["global-protected"])
        doc, _ = self.file(self.rules[1], ["Letters"], fill="parts")
        self.assertEqual(self.reasons(doc), ["global-protected"])
        doc, _ = self.apply([{"kind": "classify", "record_id": self.rules[1], "topics": ["kiln-glaze"], "parts": ["Letters"]}],
                            self.input_doc(recent=[self.rules[1]]))                # a conversation's tidy
        self.assertEqual(self.reasons(doc), ["global-protected"])
        doc, _ = self.every([{"kind": "classify", "record_id": self.rules[1], "topics": ["kiln-glaze"], "parts": ["Letters"]}],
                            fill="")                                               # every project's, but not of parts alone
        self.assertEqual(self.reasons(doc), ["global-protected"])
        doc, _ = self.every([{"kind": "classify", "record_id": self.rules[1], "topics": ["kiln-glaze"]}])
        self.assertEqual((self.reasons(doc), [d["reason"] for d in doc["dropped"]]), (["nothing-valid"], ["parts-only-batch"]))
        self.assertEqual((self.parts(), self.inferred()), ([], []))
        con = self.db()
        try:                                                                       # nor do the writers by themselves
            for rid, key, why in ((self.rules[1], self.pkey(), "global-protected"), (self.mine, "global", "other-project")):
                con.execute("BEGIN")
                done = structure.add_parts(self.module(), con, rid, "b", project_key=key, mode="structure",
                                           basis=structure.record_basis(con, rid), parts=["Letters"])
                self.assertEqual((done["error"], done["parts"]), (why, []))
                con.rollback()
            self.assertEqual(structure.select_unclassified(self.module(), con, structure.EVERY_PROJECT, limit=9), [])
        finally:
            con.close()

    def asked(self, actions, ids, **answer):
        """A conversation's tidy whose input asks a part for ``ids``; ``answer``: what else the worker wrote."""
        doc = self.input_doc(recent=[self.mine])
        doc.update(common_unfiled=[{"id": rid} for rid in ids], bases=self.bases([self.mine, *ids]),
                   common_parts=[{"part": name} for name in ("Working habits", "Letters", "Machines, storage")])
        return self.apply(actions, doc, **answer)

    def test_a_conversation_files_only_the_ones_its_input_asks_about_with_a_part_alone(self):
        self.set_list("- Letters: of this project\n- Kiln: firing\n")
        listed = self.set_shared()
        asked, other = self.rules
        store, before = self.snapshot(), self.tables()
        result, batch = self.asked(
            [{"kind": "classify", "record_id": asked, "topics": ["sneaked-in"], "candidates": [self.mine],
              "short_title": "A title", "parts": ["Kiln", "letters"], "project_key": self.pkey()},
             {"kind": "classify", "record_id": other, "topics": ["sneaked-in"], "parts": ["Letters"], "project_key": "global"},
             {"kind": "classify", "record_id": self.mine, "topics": ["kiln-care"], "parts": ["Kiln", "Working habits"]}],
            [asked], project_key="global", mode="structure", fill="parts", common_unfiled=[{"id": other}],
            common_parts=[{"part": "Kiln"}], records=[{"id": other}])
        self.assertEqual(self.parts(), sorted([(asked, "Letters", batch), (self.mine, "Kiln", batch)]))
        self.assertEqual(self.reasons(result), ["not-in-input"])
        self.assertEqual(sorted((d["field"], d["reason"]) for d in result["dropped"]), [
            ("candidates", "parts-only-batch"), ("parts", "not-in-list"), ("parts", "not-in-list"),
            ("short_title", "parts-only-batch"), ("topics", "parts-only-batch")])
        self.assertEqual([value for _r, _k, value, _b in self.inferred()], ["kiln-care"])
        self.assertEqual({(row[0], row[4]) for row in self.tables("structure_part")["structure_part"]},
                         {(asked, "global"), (self.mine, self.pkey())})
        self.assertEqual((self.snapshot(), self.offered()), (store, [other]))
        self.assertIn("부분 2", self.ok("tidy-undo", batch).stdout)
        self.assertEqual((self.tables(), sorted(self.offered())), (before, sorted(self.rules)))
        # An input that asks about what is never filed is refused by the record itself.
        kept = self.seed("A record for every project of a type tidy never touches.", "--scope", "global")
        self.sql("UPDATE records SET type='HANDOFF ' WHERE id=?", (kept,))
        result, _ = self.asked([{"kind": "classify", "record_id": rid, "parts": ["Letters"]}
                                for rid in (kept, listed, self.mine)], [kept, listed, self.mine])
        self.assertEqual((self.reasons(result), self.parts()),
                         (["type-protected", "parts-list-protected", "other-project"], []))

    def test_one_no_part_fits_or_left_unanswered_twice_is_not_asked_about_again(self):
        self.set_shared()
        self.asked([], self.rules, unclassified=[{"record_id": self.rules[0], "reason": "none fits"}])
        self.assertEqual(self.offered(), [self.rules[1]])
        self.asked([], [self.rules[1]])
        self.assertEqual((self.offered(), self.parts()), ([], []))
        self.set_shared(self.SHARED + "- Weather: sun\n")
        self.assertEqual(sorted(self.offered()), sorted(self.rules))              # a list that names another part

    def test_the_two_lists_stay_apart(self):
        self.set_shared()
        doc, _ = self.file(self.mine, ["Letters"], listed=["Letters"])             # the project itself has none
        self.assertEqual((self.parts(), [d["reason"] for d in doc["dropped"]]), ([], ["not-in-list"]))
        self.assertNotIn("Letters", self.ok("topics").stdout)
        self.set_list("- Letters: of this project\n")
        self.file(self.mine, ["Letters"])
        doc, _ = self.every([{"kind": "classify", "record_id": self.rules[0], "parts": ["Letters"]}])
        con = self.db()
        try:
            self.assertEqual([structure.part_members(self.module(), con, key)["Letters"]
                              for key in (self.pkey(), structure.EVERY_PROJECT)], [[self.mine], [self.rules[0]]])
            self.assertEqual(structure.part_counts(self.module(), con, structure.EVERY_PROJECT),
                             {"parts": 3, "withPart": 1, "largestPart": 1, "withoutPart": {"toOffer": 1}})
        finally:
            con.close()

    def test_their_list_shows_nowhere_by_itself(self):
        """It stands in every project, so a session start, a prompt or a worker's first text would carry it there."""
        self.seed("Letters about the kiln go out weekly.")
        words = "working habits, letters written to people, machines and storage, when to stop and ask"

        def automatic(cwd):
            return [self.ok(*args, cwd=cwd).stdout for args in (
                ("inject",), ("candidates", words, "--max-bytes", "4000", "--limit", "6"),
                ("bootstrap-context", "--query", words, "--max-bytes", "60000", "--limit", "50"),
                ("bootstrap-context", "--topic", "unit:docs/write", "--topic", "Letters"), ("topics",))]
        folders = (self.proj, self.other)
        for cwd in folders:
            automatic(cwd)
        before = [automatic(cwd) for cwd in folders]
        listed = self.set_shared()
        self.assertEqual([automatic(cwd) for cwd in folders], before)
        self.assertNotIn(listed, json.dumps(before))
        self.assertIn(listed, self.ok("recall", "machines storage kept", "--no-touch").stdout)   # found when looked for
        self.every([{"kind": "classify", "record_id": rid, "parts": ["Letters"]} for rid in self.rules])
        after = [automatic(cwd) for cwd in folders]
        self.assertEqual([self.off_index(outputs) for outputs in after], before)
        self.assertNotIn(listed, json.dumps(after))

    def test_a_list_taken_away_or_unreadable_hides_the_parts_and_a_new_one_brings_them_back(self):
        listed = self.set_shared()
        self.every([{"kind": "classify", "record_id": self.rules[0], "parts": ["Letters"]}])
        rows = self.tables("structure_part")
        self.ok("delete", listed)
        self.assertEqual((self.shown(self.rules[0]), self.offered(), self.tables("structure_part")), ("", [], rows))
        self.set_shared(self.SHARED + "- Weather: sun\n")
        self.assertIn("Letters", self.shown(self.rules[0]))
        self.sql("UPDATE records SET tags='[]' WHERE scope='global' AND source='project-parts'")
        con = self.db()
        try:
            self.assertEqual(structure.part_list(self.module(), con, structure.EVERY_PROJECT), [])
            self.assertIn("needs tier durable, the tag", structure.part_list_problem(
                self.module(), con, structure.EVERY_PROJECT))
            self.assertEqual(structure.part_list_problem(self.module(), con, self.pkey()), "")
        finally:
            con.close()


class UndoTest(PartsCase):
    """Undoing a batch takes back its own parts and nothing else."""

    def test_undoing_a_parts_batch_leaves_topics_reviews_and_other_batches_alone(self):
        self.set_list()
        a, b, c = (self.seed(f"Record {name} of the undo check.") for name in "abc")
        self.classify(a, ["topic-one"], batch="old-topics", mode="structure")
        self.file(b, ["Kiln"], batch="s-both", topics=["topic-two"])
        before, ops = self.tables(), self.snapshot()
        self.apply([{"kind": "classify", "record_id": a, "parts": ["Kiln"], "topics": ["sneaked-in"], "candidates": [b]},
                    {"kind": "classify", "record_id": c, "parts": ["Lanes view", "Kiln"]}],
                   self.input_doc(records=[a, c], mode="structure", fill="parts"), batch="s-fill")
        self.assertEqual([(r, p) for r, p, n in self.parts() if n == "s-fill"],
                         sorted([(a, "Kiln"), (c, "Kiln"), (c, "Lanes view")]))
        # A parts batch cannot add a topic, a link or a topic review.
        self.assertEqual(self.tables("structure_inferred", "structure_review"),
                         {k: before[k] for k in ("structure_inferred", "structure_review")})
        self.assertEqual(self.snapshot(), ops)                      # no record row, index or operation changed
        line = self.ok("tidy-undo", "s-fill").stdout
        self.assertIn("부분 3", line)
        self.assertEqual(self.tables(), before)
        self.assertEqual(self.mem("tidy-undo", "s-fill").returncode, 0)   # again: nothing left, nothing touched
        self.assertEqual(self.tables(), before)
        # A batch that gave both takes both back, and only its own.
        self.ok("tidy-undo", "s-both")
        self.assertEqual([v for _r, _k, v, _b in self.inferred()], ["topic-one"])
        self.assertEqual(self.parts(), [])

    def test_a_topic_batch_undone_later_offers_its_record_for_topics_again(self):
        self.set_list()
        rid = self.seed("Topics first, its part afterwards.")
        self.classify(rid, ["first-topic"], batch="s-topics", mode="structure")
        self.file(rid, ["Kiln"], fill="parts", batch="s-fill")
        self.ok("tidy-undo", "s-topics", "--classification-only")
        self.assertEqual(json.loads(self.ok("structure", "select", "--json").stdout), [rid])
        self.assertEqual([p for _r, p, _b in self.parts(rid)], ["Kiln"])

    def test_a_record_whose_part_was_undone_is_offered_again_even_if_a_later_batch_named_it_too(self):
        self.set_list()
        rid = self.seed("Two batches agree on this record.")
        self.file(rid, ["Kiln"], batch="s-first")
        self.apply([{"kind": "classify", "record_id": rid, "parts": ["Kiln"]}], self.input_doc(recent=[rid]), batch="later")
        self.ok("tidy-undo", "s-first")
        con = self.db()
        try:
            self.assertEqual(structure.select_without_part(self.module(), con, self.pkey()), [rid])
        finally:
            con.close()

    def test_another_projects_parts_are_not_undone_from_here(self):
        self.set_list()
        rid = self.seed("A record filed here.")
        _doc, batch = self.file(rid, ["Kiln"], batch="s-here")
        other = self.iso.root / "other"
        other.mkdir()
        result = self.mem("tidy-undo", batch, "--classification-only", cwd=other)
        self.assertEqual((result.returncode, len(self.parts())), (1, 1))
        self.assertIn(batch, self.ok("structure", "batches").stdout)
        self.assertNotIn(batch, self.ok("structure", "batches", cwd=other).stdout)


class ChangedListTest(PartsCase):
    """One edited record is the whole change: a kept name follows, a dropped one is hidden and offered again."""

    def offered(self):
        con = self.db()
        try:
            return structure.select_without_part(self.module(), con, self.pkey())
        finally:
            con.close()

    def test_a_rename_follows_and_a_removed_or_split_name_is_offered_again(self):
        self.set_list()
        a = self.seed("The kiln is lined with new brick.")
        b = self.seed("The lanes view scrolls by itself.")
        self.file(a, ["Kiln"])
        self.file(b, ["Lanes view"])
        rows = self.tables("structure_part")
        self.set_list("- Lanes view: the list of lanes\n- Firing (이전: Kiln; Oven): firing and glaze\n")
        self.assertIn("Firing", self.shown(a))
        self.assertEqual(self.offered(), [])
        # Two parts claim the old name (a split), and the other name is gone: neither is guessed.
        self.set_list("- Bricks (was: Kiln): the lining\n- Glaze (was: Kiln): the colours\n")
        self.assertEqual((self.shown(a), self.shown(b)), ("", ""))
        self.assertEqual(self.offered(), [a, b])
        self.assertIn("  (no part): 2", self.ok("topics").stdout)
        self.assertEqual(self.tables("structure_part"), rows)       # hidden, not deleted
        self.file(a, ["Bricks"])
        self.assertIn("Bricks", self.shown(a))
        # A name that comes back brings its records back.
        self.set_list("- Bricks: the lining\n- Lanes view: the list of lanes, again\n")
        self.assertEqual(self.offered(), [])

    def test_a_record_no_part_fitted_waits_for_a_longer_list(self):
        self.set_list()
        rid = self.seed("The weather was fine all week.")
        self.apply([], self.input_doc(records=[rid], mode="structure", fill="parts"), unclassified=[{"record_id": rid}])
        self.assertEqual(self.offered(), [])
        self.set_list(LIST + "- Weather: sun and rain\n")
        self.assertEqual(self.offered(), [rid])

    def test_a_changed_record_loses_its_part_until_it_is_filed_again(self):
        self.set_list()
        rid = self.seed("The kiln door is green.", "--source", "door")
        self.file(rid, ["Kiln"])
        self.seed("The kiln door is blue.", "--source", "door")
        self.assertEqual((self.shown(rid), self.offered()), ("", [rid]))

    def test_an_unanswered_record_is_offered_twice_and_a_wrong_name_counts_as_unanswered(self):
        self.set_list()
        rid = self.seed("A record the worker forgets.")
        self.apply([], self.input_doc(records=[rid], mode="structure", fill="parts"))
        self.assertEqual(self.offered(), [rid])
        self.file(rid, ["No such part"], fill="parts")
        self.assertEqual(self.offered(), [])


class ReadTest(PartsCase):
    """Parts are for browsing and finding; nothing shown by itself changes."""

    def automatic(self):
        return [self.ok(*args).stdout for args in (
            ("inject",), ("candidates", "kiln lanes letters", "--max-bytes", "4000", "--limit", "6"),
            ("bootstrap-context", "--query", "kiln lanes"), ("bootstrap-context", "--topic", "unit:docs/write"),
            ("bootstrap-context", "--topic", "Kiln"), ("duplicates", "--summary"))]

    def seeded(self):
        a = self.seed("The kiln lanes are swept daily.", "--topic", "sweeping")
        b = self.seed("Letters about the kiln go out weekly.", "--topic", "unit:docs/write")
        c = self.seed("The kiln needs a new door.", tier="working", rtype="thread")
        self.classify(b, ["letters-out"])
        return a, b, c

    def test_automatic_outputs_are_the_same_with_and_without_parts(self):
        self.set_list()
        ids = self.seeded()
        self.ok("inject")
        before = self.automatic()
        for rid in ids:
            self.file(rid, ["Kiln"], fill="parts")
        self.assertEqual(len(self.parts()), 3)
        self.assertEqual(self.off_index(self.automatic()), before)

    def test_the_list_is_no_candidate_for_a_prompt_that_uses_its_words(self):
        self.seeded()
        prompt = "kiln firing and glaze, letters and calls written to people, colours of the lanes view"
        plain = self.candidates(prompt)
        self.set_list()
        self.assertIn("Kiln", self.names())
        self.assertEqual(self.candidates(prompt), plain)

    def test_topics_start_from_the_parts_and_a_part_opens_its_topics_and_records(self):
        a, b, c = self.seeded()
        plain = self.ok("topics").stdout
        self.assertNotIn("parts", plain)
        self.set_list()
        for rid in (a, b):
            self.file(rid, ["Kiln"], fill="parts")
        out = self.ok("topics").stdout
        self.assertEqual(out, "# parts (3, inferred)\n  Lanes view: 0\n  Notes, letters and calls: 0\n"
                              "  Kiln: 2 · letters-out 1, sweeping 1\n  (no part): 1\n" + plain)
        part = self.ok("topics", "kiln").stdout
        self.assertTrue(part.startswith("# part: Kiln (2, inferred)\n## topics\n  letters-out: 1\n  sweeping: 1\n"
                                        "  (no topic): 0\n## records (2 of 2, newest first)\n"), part)
        self.assertEqual((part.count(" · inferred\n"), c in part), (2, False))
        # A topic of the same name keeps its own output; the part follows it.
        self.seed("A record on kilns.", "--topic", "kiln")
        both = self.ok("topics", "kiln").stdout
        self.assertLess(both.index("# topic: kiln"), both.index("# part: Kiln"))
        self.assertIn("parts: inferred(", self.shown(a))

    def test_recall_can_search_inside_a_part_unless_a_topic_has_that_name(self):
        self.set_list()
        a, b, c = self.seeded()
        for rid in (a, b):
            self.file(rid, ["Kiln"], fill="parts")
        inside = self.ok("recall", "--topic", "Kiln", "--no-touch").stdout
        self.assertEqual([rid in inside for rid in (a, b, c)], [True, True, False])
        self.assertIn(" · inferred", inside)
        gone = self.seed("A record on kilns that was replaced.", "--topic", "kiln")
        self.ok("supersede", gone, "--by", c)
        self.assertEqual(self.ok("recall", "--topic", "Kiln", "--no-touch").stdout, inside)
        named = self.seed("A record on kilns.", "--topic", "kiln")
        topic = self.ok("recall", "--topic", "Kiln", "--no-touch").stdout
        self.assertEqual([rid in topic for rid in (named, a)], [True, False])

    def test_the_report_counts_parts_without_naming_them(self):
        a, _b, _c = self.seeded()
        self.set_list()
        self.file(a, ["Kiln", "Lanes view"], fill="parts")
        report = json.loads(self.ok("structure", "report", "--json").stdout)["structure"]
        self.assertEqual((report["projectActive"]["withPart"], report["parts"], report["largestPart"],
                          report["withoutPart"]), (1, 3, 1, {"toOffer": 2}))
        self.assertNotIn("Kiln", json.dumps(report))


class OlderReleaseTest(PartsCase):
    """A release that does not know the tables opens the same store."""

    RELEASE = "aa578e4cd963497404a99944e1bcfe9fe5015df1"  # v4.134.2, the last one before the parts

    def old_tree(self):
        with mock.patch.object(base, "BASE_COMMIT", self.RELEASE):
            return base.OlderReleaseTest.old_tree(self)

    def test_an_older_release_reads_lists_exchanges_and_undoes_as_before(self):
        old = self.old_tree()
        self.set_list()
        a = self.seed("A decision about the kiln for older readers.")
        b = self.seed("A second kiln decision for older readers.")
        self.classify(a, ["kiln-work"], batch="s-topics", mode="structure")

        def outputs():
            return [(r.returncode, r.stdout) for r in (self.mem(*args, mem=old) for args in (
                ("topics",), ("topics", "kiln-work"), ("candidates", "older kiln", "--max-bytes", "4000"),
                ("bootstrap-context", "--query", "kiln"), ("inject",), ("structure", "batches"),
                ("structure", "select", "--json"), ("structure", "report", "--json"), ("sync", "--json")))]

        outputs()
        before = outputs()
        self.assertEqual({code for code, _out in before}, {0}, before)
        self.file(a, ["Kiln"], fill="parts", batch="s-fill")
        self.assertEqual(outputs(), before)
        # Its undo knows no parts and leaves them; this release then takes them back, even of a batch the
        # older one called undone.
        held = self.tables()
        self.assertEqual(self.mem("tidy-undo", "s-fill", mem=old).returncode, 0)
        self.assertEqual(self.tables(), held)
        self.ok("tidy-undo", "s-fill")
        self.assertEqual(self.parts(), [])
        held = self.tables()
        self.file(b, ["Kiln"], topics=["kiln-work"], batch="s-both")
        self.assertEqual(self.mem("tidy-undo", "s-both", "--classification-only", mem=old).returncode, 0)
        self.assertEqual(len(self.parts(b)), 1)
        self.ok("tidy-undo", "s-both", "--classification-only")
        self.assertEqual(self.tables(), held)


if __name__ == "__main__":
    unittest.main()
