"""Path names that fit several folders, and one move made on two devices (memory-system D-96)."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import json
import unittest

from helpers import git
import test_folder_label_move as moves
from test_folder_label_move import LABEL, MARK, path_name


class FolderNameOverlapTest(moves.LabelledFolders, unittest.TestCase):
    def _folder(self, *parts):
        folder = self.root.joinpath("x", *parts)
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def test_a_neighbour_whose_path_makes_the_same_name_keeps_its_memories(self):
        work = self._folder("work")
        inside, neighbour = self._folder("work", "notes"), self._folder("work_notes")
        name = path_name(neighbour)
        self.assertEqual(name, path_name(inside))
        own = self._add("a", "orchid budget was approved for the talk", cwd=work)
        theirs = self._add("a", "orchid notes belong to the neighbour", cwd=neighbour)
        (work / MARK).write_text(LABEL + "\n")
        plan = self._ok("a", "reattribute", "--folder", cwd=work).stdout
        self.assertIn(f"overlap, not moved: 1 records from {name}", plan)
        for folder in (inside, neighbour):
            self.assertIn(str(folder), plan)
        receipt = self._move("a", cwd=work)
        self.assertEqual([item["from"] for item in receipt["migrations"]], [path_name(work)])
        self.assertEqual([(item["from"], item["record_count"]) for item in receipt["overlaps"]], [(name, 1)])
        self.assertEqual(self._names()[own], "id:" + LABEL)
        self.assertTrue(self._sees("a", theirs, "orchid", cwd=neighbour))
        # Nothing but the overlap is left: still shown, still not moved.
        self.assertEqual(self._move("a", cwd=work)["state"], "no-op")
        self.assertEqual(self._names()[theirs], name)
        # A person who knows whose they are can name them.
        self.assertEqual(self._move("a", "--from", name, cwd=work)["state"], "applied")
        self.assertTrue(self._sees("a", theirs, "orchid", cwd=inside))

    def test_a_labelled_folder_can_move_its_own_name_when_a_neighbour_shares_it(self):
        docs, neighbour = self._folder("work_docs"), self._folder("work", "docs")
        own = self._add("a", "orchid budget was approved for the talk", cwd=docs)
        (docs / MARK).write_text(LABEL + "\n")
        self.assertEqual(self._move("a", cwd=docs)["state"], "no-op")
        self.assertEqual(self._names()[own], path_name(docs))
        self.assertEqual(self._move("a", "--from", path_name(docs), cwd=docs)["state"], "applied")
        self.assertTrue(self._sees("a", own, "orchid", cwd=docs))
        self.assertFalse(self._sees("a", own, "orchid", cwd=neighbour))

    def test_folders_of_one_project_that_share_a_name_are_not_an_overlap(self):
        work = self._folder("work")
        self._folder("work", "a_b")
        self._folder("work", "a", "b")
        rid = self._add("a", "orchid budget was approved for the talk", cwd=work / "a_b")
        (work / MARK).write_text(LABEL + "\n")
        self.assertEqual(self._move("a", cwd=work)["state"], "applied")
        self.assertEqual(self._names()[rid], "id:" + LABEL)

    def test_one_move_made_on_two_devices_is_undone_and_moved_again(self):
        # Two devices that see the folder at the same path, each moving before it hears of the other.
        folder = self.folders["b"] = self.folders["a"]
        ids = [self._add("a", "orchid budget was approved for the talk"),
               self._add("a", "orchid venue changed to the second hall"),
               self._add("a", "orchid slides use the short title", cwd=folder / "2026.12")]
        self._exchange("a", "b")
        before = self._records("a")
        self._label(LABEL, "a")
        receipts = [self._move(name) for name in ("a", "b")]
        first, second = ([item["migration_id"] for item in receipt["migrations"]] for receipt in receipts)
        self.assertEqual((len(first), first), (2, second))
        self._exchange("a", "b", "a")
        self.assertEqual(self._records("a"), self._records("b"))
        self.assertEqual({self._names("b")[rid] for rid in ids}, {"id:" + LABEL})

        undone = self._ok("b", "reattribute", "--undo", *first, "--json").stdout.splitlines()
        self.assertEqual([json.loads(line)["state"] for line in undone], ["undone"] * 2)
        self._exchange("b", "a", "b")
        for name in ("a", "b"):
            self.assertEqual(self._records(name), before)
            again = self._ok(name, "reattribute", "--undo", *first, "--json").stdout.splitlines()
            self.assertEqual([json.loads(line)["state"] for line in again], ["already-undone"] * 2)

        # The same again, and this time the folder then gains a git address.
        for name in ("a", "b"):
            self.assertEqual(self._move(name)["state"], "applied")
        self._exchange("a", "b", "a")
        git(folder, "init")
        git(folder, "remote", "add", "origin", "https://example.invalid/team/talk.git")
        receipt = self._move("b")
        self.assertEqual((receipt["state"], receipt["to"]), ("applied", "git:example.invalid/team/talk"))
        self._ok("b", "reattribute", "--undo", receipt["migrations"][0]["migration_id"])
        self.assertEqual({self._names("b")[rid] for rid in ids}, {"id:" + LABEL})
        self.assertEqual(self._move("b")["state"], "applied")
        self._exchange("b", "a", "b")
        self.assertEqual(self._records("a"), self._records("b"))
        self.assertTrue(self._sees("a", ids[2], "orchid"))

    def test_a_record_changed_after_two_devices_moved_it_is_not_undone(self):
        self.folders["b"] = self.folders["a"]
        rid = self._add("a", "orchid budget was approved for the talk")
        self._exchange("a", "b")
        self._label(LABEL, "a")
        migration = [self._move(name)["migrations"][0]["migration_id"] for name in ("a", "b")][0]
        self._exchange("a", "b", "a")
        self._ok("a", "reinforce", rid)
        result = self._mem("a", "reattribute", "--undo", migration, "--json")
        self.assertEqual((result.returncode, json.loads(result.stdout)["reason"]), (1, "affected-record-changed"))
        self.assertEqual(self._names()[rid], "id:" + LABEL)


if __name__ == "__main__":
    unittest.main()
