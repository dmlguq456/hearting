#!/usr/bin/env python3
"""User-selected part replacement in a synthetic isolated memory store."""
from __future__ import annotations

import os
import json
import sqlite3
import sys
import unittest
from pathlib import Path

if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)),
             "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_tidy_user_list import ListCase, claude, structure


class RefileTest(ListCase):
    def setUp(self):
        super().setUp()
        self.mem("add", "durable", "convention", "## General\n- Alpha: first\n## Window (audience:main)\n- Beta: second\n- Gamma: third",
                 "--scope", "global", "--source", "project-parts", "--tags", "reach:search-only:parts-list")
        self.rid = self.seed("preference", "Always make the example decision carefully.")
        with sqlite3.connect(self.iso.mem_store / "memory.db") as con:
            structure._ensure_part_tables(con)
            con.execute("INSERT INTO structure_part VALUES (?,?,?,?,?,?,?,?)",
                        (self.rid, "Alpha", "alpha", "earlier", "global", "structure",
                         structure.record_basis(con, self.rid), "2026-01-01"))

    def refile(self, parts):
        return {**self.reach(self.rid), "kind": "refile", "parts": parts}

    def parts(self):
        with sqlite3.connect(self.iso.mem_store / "memory.db") as con:
            names = structure.part_names(structure.part_list(__import__("mem"), con, "global"))
            return [part for part, _ in structure.parts_of(con, self.rid, names)]

    def test_replace_and_undo(self):
        self.assertEqual(self.parts(), ["Alpha"])
        self.choose("refile", self.refile(["Beta", "Gamma"]))
        self.assertEqual(self.parts(), ["Beta", "Gamma"])
        self.mem("tidy-undo", "refile")
        self.assertEqual(self.parts(), ["Alpha"])

    def test_window_index_view_and_undo(self):
        def snapshot():
            return (self.mem("bootstrap-context", "--cwd", str(self.here), "--topic", "field:code").stdout,
                    self.mem("inject").stdout, self.mem("view", "list", "--global").stdout)

        before = snapshot()
        self.assertIn("Always make the example", before[0])
        self.assertIn("Alpha 1", before[1])
        self.assertNotIn("Beta 1", before[1])
        self.choose("refile", self.refile(["Beta"]))
        after = snapshot()
        self.assertNotIn("Always make the example", after[0])
        self.assertEqual(self.parts(), ["Beta"])
        view = json.loads(after[2])
        record = next(row for row in view["records"] if row["id"] == self.rid)
        self.assertEqual(record["parts"], ["Beta"])
        self.assertNotIn("Alpha 1", after[1])
        self.assertIn("Beta 1", after[1])
        self.assertNotEqual(before[1], after[1])
        self.mem("tidy-undo", "refile")
        self.assertEqual(snapshot(), before)

    def test_invalid_entries_never_write_partial_parts(self):
        for n, parts in enumerate((["Beta", "Missing"], ["Beta", "beta"])):
            result = self.choose(f"bad{n}", self.refile(parts))
            self.assertEqual(len(result["skipped"]), 1)
            self.assertEqual(self.parts(), ["Alpha"])
        command = self.write("cap", self.refile(["Alpha", "Beta", "Gamma"]))
        self.assertEqual(self.mem(*command, ok=False).returncode, 2)
        stale = self.refile(["Beta"])
        stale["basis"] = "old"
        self.assertEqual(self.choose("stale", stale)["skipped"][0]["reason"], "target-changed")
        with sqlite3.connect(self.iso.mem_store / "memory.db") as con:
            other = self.seed("decision", "A decision from a different project.", scope="project")
            con.execute("UPDATE records SET cwd_origin='other-project' WHERE id=?", (other,))
        action = {**self.reach(other), "kind": "refile", "parts": ["Beta"]}
        self.assertEqual(self.choose("other", action)["skipped"][0]["reason"], "other-project")
        list_id = next(rid for rid, row in self.records().items() if row["source"] == "project-parts")
        action = {**self.reach(list_id), "kind": "refile", "parts": ["Beta"]}
        self.assertEqual(self.choose("list", action)["skipped"][0]["reason"], "parts-list-protected")
        self.assertEqual(self.parts(), ["Alpha"])

    def test_selected_parts_beat_automatic_rows_and_follow_a_carried_basis(self):
        self.choose("refile", self.refile(["Beta"]))
        _path, _sid, doc = self.assemble([claude("Please consider this example.")])
        self.assertNotIn(self.rid, {card["id"] for card in doc.get("common_unfiled", [])})
        with sqlite3.connect(self.iso.mem_store / "memory.db") as con:
            mem = __import__("mem")
            basis = structure.record_basis(con, self.rid)
            self.assertNotIn(self.rid, structure.select_without_part(mem, con, "global"))
            result = structure.add_parts(mem, con, self.rid, "automatic", project_key="global",
                                         mode="structure", basis=basis, parts=["Gamma"])
            self.assertEqual(result["parts"], [])
            listed = con.execute("SELECT body FROM records WHERE source='project-parts' AND scope='global'").fetchone()[0]
            con.execute("UPDATE records SET body=? WHERE source='project-parts' AND scope='global'",
                        (listed.replace("- Beta: second\n", ""),))
            self.assertNotIn(self.rid, structure.select_without_part(mem, con, "global"))
            con.execute("UPDATE records SET body=? WHERE source='project-parts' AND scope='global'", (listed,))
            con.execute("UPDATE records SET body=body||' changed' WHERE id=?", (self.rid,))
            structure.carry_basis(mem, con, self.rid, basis)
        self.assertEqual(self.parts(), ["Beta"])
        self.mem("tidy-undo", "refile")
        self.assertEqual(self.parts(), ["Alpha"])

    def test_older_reader_sees_both_old_and_new_rows(self):
        self.choose("refile", self.refile(["Beta"]))
        with sqlite3.connect(self.iso.mem_store / "memory.db") as con:
            basis = structure.record_basis(con, self.rid)
            rows = con.execute("SELECT part_key, batch FROM structure_part WHERE record_id=? AND basis=? "
                               "ORDER BY created, rowid", (self.rid, basis)).fetchall()
        self.assertEqual({key for key, _batch in rows}, {"alpha", "beta"})

    def test_project_record_uses_its_own_list_and_later_choice_survives_earlier_undo(self):
        self.mem("add", "durable", "convention", "- Local one: first\n- Local two: second", "--scope", "project",
                 "--source", "project-parts", "--tags", "reach:search-only:parts-list")
        rid = self.seed("decision", "A decision belonging to this project.", scope="project")
        action = {**self.reach(rid), "kind": "refile", "parts": ["Local one"]}
        self.assertEqual(self.choose("local1", action)["skipped"], [])
        action["parts"] = ["Local two"]
        self.assertEqual(self.choose("local2", action)["skipped"], [])
        self.mem("tidy-undo", "local1")
        project = self.records()[rid]["cwd_origin"]
        view = json.loads(self.mem("view", "list", "--project", project).stdout)
        self.assertEqual(next(row for row in view["records"] if row["id"] == rid)["parts"], ["Local two"])
        self.mem("tidy-undo", "local2")
        view = json.loads(self.mem("view", "list", "--project", project).stdout)
        self.assertEqual(next(row for row in view["records"] if row["id"] == rid)["parts"], [])


if __name__ == "__main__":
    unittest.main()
