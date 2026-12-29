"""A labelled folder at two paths is one project, and path-named memories move to it and back (D-96)."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import unittest

from helpers import git
import test_mem_sync_v2 as fixtures

LABEL = "seminar-2f81"
MARK = ".claude-project-id"


def path_name(folder):
    return re.sub(r"[/._]", "-", str(folder))


class LabelledFolders:
    """Two stores and one synchronized folder at a different path on each device."""

    tearDown = fixtures.MemTwoServerSyncTest.tearDown
    _environment = fixtures.MemTwoServerSyncTest._environment
    _activate_fresh = fixtures.MemTwoServerSyncTest._activate_fresh
    _written_id = staticmethod(fixtures.MemTwoServerSyncTest._written_id)

    def setUp(self):
        fixtures.MemTwoServerSyncTest.setUp(self)
        self.folders = {"a": self.root / "disk one" / "work_docs", "b": self.root / "cloud" / "Docs"}
        for folder in self.folders.values():
            (folder / "2026.12" / "talk").mkdir(parents=True)

    def _mem(self, name, *args, remote=False, cwd=None):
        folder = cwd or getattr(self, "folders", {}).get(name, self.project)
        return subprocess.run([sys.executable, str(fixtures.MEM), *args], cwd=folder,
                              env=self._environment(name, remote=remote), text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)

    def _ok(self, name, *args, **options):
        result = self._mem(name, *args, **options)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        return result

    def _exchange(self, *names):
        for name in names or ("a", "b", "a"):
            self._ok(name, "sync", "--json", remote=True)

    def _label(self, text=LABEL, *names):
        for name in names or self.folders:
            (self.folders[name] / MARK).write_text(text + "\n", encoding="utf-8")

    def _add(self, name, body, *args, **options):
        return self._written_id(self._ok(name, "add", "durable", "decision", body, "--headline", body, *args, **options))

    def _sees(self, name, rid, word, **options):
        return rid in self._ok(name, "recall", word, **options).stdout

    def _names(self, name="a"):
        with sqlite3.connect(self.stores[name] / "memory.db") as con:
            return dict(con.execute("SELECT id,cwd_origin FROM records"))

    def _records(self, name):
        with sqlite3.connect(self.stores[name] / "memory.db") as con:
            return con.execute("SELECT id,tier,scope,type,cwd_origin,created,updated,source,tags,links,body,"
                               "strength,delivery_state,status,headline FROM records ORDER BY id").fetchall()

    def _keys(self, *folders):
        script = ("import json,sys\nfrom pathlib import Path\nsys.path.insert(0,sys.argv[1])\nimport mem\n"
                  "print(json.dumps([mem.project_key(Path(p),seed=bool(s)) for p in sys.argv[2:] for s in (0,1)]))")
        result = subprocess.run([sys.executable, "-c", script, str(fixtures.MEMORY_DIR), *map(str, folders)],
                                env=self._environment("a"), text=True, capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def _move(self, name="a", *args, **options):
        return json.loads(self._ok(name, "reattribute", "--folder", "--apply", "--json", *args, **options).stdout)


class FolderLabelMoveTest(LabelledFolders, unittest.TestCase):
    # --- two devices -----------------------------------------------------

    def test_one_labelled_folder_at_two_paths_is_one_project_after_an_exchange(self):
        self._label()
        first = self._add("a", "orchid schedule was settled for the talk")
        second = self._add("b", "orchid slides use the short title", cwd=self.folders["b"] / "2026.12")
        self.assertFalse(self._sees("b", first, "orchid"))
        self._exchange()
        for name in self.folders:
            for rid in (first, second):
                self.assertTrue(self._sees(name, rid, "orchid"))
                self.assertTrue(self._sees(name, rid, "orchid", cwd=self.folders[name] / "2026.12" / "talk"))
        self.assertEqual(set(self._names("b").values()), {"id:" + LABEL})

    def test_moving_path_names_shows_them_on_both_devices_and_undo_restores_them(self):
        sub = self.folders["a"] / "2026.12"
        top_id = self._add("a", "orchid budget was approved for the talk")
        sub_id = self._add("a", "orchid venue changed to the second hall", cwd=sub)
        other = self._add("a", "orchid belongs to another folder entirely", cwd=self.root / "cloud")
        self._exchange()
        before = {name: self._records(name) for name in self.stores}
        self.assertFalse(self._sees("b", top_id, "orchid"))

        refused = self._mem("a", "reattribute", "--folder")
        self.assertEqual(refused.returncode, 1)
        self.assertIn("no-one-line-folder-label", refused.stderr)
        self._label()
        self.assertFalse(self._sees("a", top_id, "orchid"))
        plan = self._ok("a", "reattribute", "--folder").stdout
        self.assertIn("nothing was changed", plan)
        self.assertIn("planned: 1 records from " + path_name(sub), plan)
        self.assertIn("can stop its memory exchange for every project", plan)
        self.assertEqual(self._records("a"), before["a"])

        result = self._ok("a", "reattribute", "--folder", "--apply", "--json")
        receipt = json.loads(result.stdout)
        self.assertIn("can stop its memory exchange for every project", receipt["warning"])
        for item in receipt["migrations"]:       # known even if the command ends before its summary
            self.assertRegex(result.stderr, rf"\[rekey\] 1 records {re.escape(item['from'])}→.*migration={item['migration_id']}")
        self.assertEqual((receipt["state"], receipt["to"]), ("applied", "id:" + LABEL))
        self.assertEqual({(item["from"], item["record_count"]) for item in receipt["migrations"]},
                         {(path_name(self.folders["a"]), 1), (path_name(sub), 1)})
        self.assertEqual(len(list(self.stores["a"].glob("memory-rekey-*.bak"))), 1)
        self.assertEqual(self._move()["state"], "no-op")
        self._exchange()
        for name in self.folders:
            self.assertTrue(self._sees(name, top_id, "orchid"))
            self.assertTrue(self._sees(name, sub_id, "orchid"))
            self.assertFalse(self._sees(name, other, "orchid"))
        self.assertEqual(self._records("a"), self._records("b"))
        # Two old names under one label stay writable, on either device.
        self._ok("b", "reinforce", self._add("b", "orchid catering is ordered for forty people"))
        self._exchange("b", "a", "b")
        self.assertEqual(self._records("a"), self._records("b"))

        ids = [item["migration_id"] for item in receipt["migrations"]]
        undone = self._ok("a", "reattribute", "--undo", *ids, "--json").stdout.splitlines()
        self.assertEqual([json.loads(line)["state"] for line in undone], ["undone", "undone"])
        again = self._ok("a", "reattribute", "--undo", *ids, "--json").stdout.splitlines()
        self.assertEqual([json.loads(line)["state"] for line in again], ["already-undone"] * 2)
        self._exchange("a", "b", "a")
        old = {row[0] for row in before["a"]}
        for name in self.stores:
            self.assertEqual([row for row in self._records(name) if row[0] in old], before[name])
        for folder in self.folders.values():
            (folder / MARK).unlink()
        self.assertTrue(self._sees("a", top_id, "orchid"))
        self.assertFalse(self._sees("b", top_id, "orchid"))
        # Moving again after an undo works and stays writable.
        self._label()
        self.assertEqual(self._move()["state"], "applied")
        self._ok("a", "reinforce", top_id)
        self._exchange()
        self.assertEqual(self._records("a"), self._records("b"))

    def test_undo_refuses_a_move_whose_record_changed_and_still_undoes_the_other(self):
        sub = self.folders["a"] / "2026.12"
        top_id = self._add("a", "orchid budget was approved for the talk")
        sub_id = self._add("a", "orchid venue changed to the second hall", cwd=sub)
        self._label(LABEL, "a")
        ids = {item["from"]: item["migration_id"] for item in self._move()["migrations"]}
        self._ok("a", "reinforce", top_id)
        result = self._mem("a", "reattribute", "--undo", *ids.values(), "--json")
        self.assertEqual(result.returncode, 1)
        states = {line["migration_id"]: line["state"] for line in map(json.loads, result.stdout.splitlines())}
        self.assertEqual(states, {ids[path_name(self.folders["a"])]: "refused", ids[path_name(sub)]: "undone"})
        names = self._names()
        self.assertEqual((names[top_id], names[sub_id]), ("id:" + LABEL, path_name(sub)))

    # --- names whose folder is not here ----------------------------------

    def test_a_name_from_another_device_moves_only_when_asked_for(self):
        rid = self._add("a", "orchid budget was approved for the talk")
        self._exchange("a", "b")
        self.folders["a"].rename(self.root / "disk one" / "moved away")
        old = path_name(self.folders["a"])
        self._label(LABEL, "b")
        live = self.root / "cloud"
        self._add("b", "orchid belongs to another folder entirely", cwd=live)
        self.assertEqual(self._move("b")["state"], "no-op")
        for asked, reason in ((path_name(live), "another-project-on-this-device"), ("-never-stored", "no-records"),
                              ("git:example.invalid/team/project", "no-records")):
            result = self._mem("b", "reattribute", "--folder", "--apply", "--json", "--from", old, "--from", asked)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(json.loads(result.stdout)["refused"], {asked: reason})
            self.assertEqual(self._names("b")[rid], old)
        self.assertEqual(self._move("b", "--from", old)["state"], "applied")
        self.assertTrue(self._sees("b", rid, "orchid"))

    def test_split_git_repository_moves_only_when_named_and_is_shared_and_undoable(self):
        old_folder = self.folders["a"]
        address = self._address(old_folder, "old")
        rid = self._add("a", "orchid split repository decision")
        self._exchange()
        before = {name: self._records(name) for name in self.stores}
        shutil.rmtree(old_folder)
        for folder in self.folders.values():
            folder.mkdir(parents=True, exist_ok=True)
            (folder / MARK).write_text(LABEL + "\n", encoding="utf-8")
            for child in ("one", "two"):
                (folder / child).mkdir(exist_ok=True)
                (folder / child / MARK).write_text(LABEL + "\n", encoding="utf-8")
                git(folder / child, "init")
        plan = self._ok("a", "reattribute", "--folder", "--json").stdout
        self.assertNotIn(address, plan)
        plan = self._ok("a", "reattribute", "--folder", "--from", address).stdout
        self.assertIn("planned: 1 records from " + address, plan)
        self.assertIn("other copies", plan)
        result = self._move("a", "--from", address)
        self.assertEqual([(m["from"], m["to"]) for m in result["migrations"]], [(address, "id:" + LABEL)])
        self.assertIn("other copies", result["copy_warning"])
        self._exchange()
        for name, folder in self.folders.items():
            for location in (folder, folder / "one", folder / "two"):
                self.assertTrue(self._sees(name, rid, "orchid", cwd=location))
        for folder in self.folders.values():
            git(folder / "one", "remote", "add", "origin", "https://example.invalid/team/new.git")
        for name, folder in self.folders.items():
            for location in (folder, folder / "one", folder / "two"):
                self.assertTrue(self._sees(name, rid, "orchid", cwd=location))
        self._ok("a", "reattribute", "--undo", result["migrations"][0]["migration_id"])
        self._exchange()
        for name in self.stores:
            self.assertEqual(self._records(name), before[name])

    def test_git_source_requires_real_label_and_mixed_sources_stay_under_label(self):
        folder = self.folders["a"]
        address = self._address(folder, "old")
        rid = self._add("a", "orchid former repository")
        git(folder, "remote", "set-url", "origin", "https://example.invalid/team/new.git")
        refused = self._mem("a", "reattribute", "--folder", "--from", address)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("at the top of the repository first (outside Git, in the project folder)", refused.stderr)
        self._label(LABEL, "a")
        path_id = self._raw("orchid old path", folder)
        result = self._move("a", "--from", address)
        self.assertEqual({self._names()[rid], self._names()[path_id]}, {"id:" + LABEL})
        self.assertTrue(all(m["to"] == "id:" + LABEL for m in result["migrations"]))
        self.assertEqual(len(result["migrations"]), 2)

    def test_a_labelled_folder_that_gains_a_git_address_can_take_its_memories_along(self):
        folder = self.folders["a"]
        old_id = self._add("a", "orchid budget was approved for the talk")
        sub_id = self._add("a", "orchid venue changed to the second hall", cwd=folder / "2026.12")
        self._label(LABEL, "a")
        self._move()
        git(folder, "init")
        self.assertEqual(self._keys(folder), ["id:" + LABEL] * 2)
        git(folder, "remote", "add", "origin", "https://example.invalid/team/talk.git")
        self.assertTrue(self._sees("a", old_id, "orchid"))      # read under the label (test_folder_label_address.py)
        self.assertEqual({self._names()[rid] for rid in (old_id, sub_id)}, {"id:" + LABEL})
        preview = json.loads(self._ok("a", "reattribute", "--folder", "--json").stdout)
        receipt = self._move()
        self.assertEqual((preview["copy_warning"], receipt["copy_warning"]), ("other folders with the same .claude-project-id stop seeing these memories once they move to this address",) * 2)
        self.assertEqual([(item["from"], item["record_count"]) for item in receipt["migrations"]],
                         [("id:" + LABEL, 2)])
        self.assertEqual(receipt["to"], "git:example.invalid/team/talk")
        self.assertEqual({self._names()[rid] for rid in (old_id, sub_id)}, {receipt["to"]})
        for rid in (old_id, sub_id):
            self.assertTrue(self._sees("a", rid, "orchid"))
        self._ok("a", "reinforce", sub_id)
        self._add("a", "orchid catering is ordered for forty people")
        self._exchange()
        self.assertEqual(self._records("a"), self._records("b"))

    def _address(self, folder, name="talk"):
        git(folder, "init")
        git(folder, "remote", "add", "origin", f"https://example.invalid/team/{name}.git")
        return f"git:example.invalid/team/{name}"

    def _raw(self, body, folder):
        """A record as releases before this one stored `--cwd-origin <path>`: under the path itself."""
        script = ("import sys\nsys.path.insert(0,sys.argv[1])\nimport mem\n"
                  "print(mem.write_record('durable','project','decision',sys.argv[2],cwd_origin=sys.argv[3],quiet=True))")
        result = subprocess.run([sys.executable, "-c", script, str(fixtures.MEMORY_DIR), body, str(folder)], cwd=self.root,
                                env=self._environment("a"), text=True, capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip().splitlines()[-1]

    def test_path_names_reach_the_address_of_an_unlabelled_repository(self):
        folder = self.folders["a"]
        top_id = self._add("a", "orchid budget was approved for the talk")
        sub_id = self._add("a", "orchid venue changed to the second hall", cwd=folder / "2026.12")
        raw_id = self._raw("orchid was stored under the path as written", folder)
        other = self._add("a", "orchid belongs to another folder entirely", cwd=self.root / "cloud")
        address = self._address(folder)
        self.assertFalse(self._sees("a", top_id, "orchid"))
        plan = self._ok("a", "reattribute", "--folder").stdout
        for old in (folder, path_name(folder), path_name(folder / "2026.12")):
            self.assertIn(f"planned: 1 records from {old}", plan)
        self.assertNotIn(path_name(self.root / "cloud") + " ", plan)
        result = self._ok("a", "reattribute", "--folder", "--apply").stdout
        self.assertIn("applied: 3 records from id:address-", result)
        undo = re.search(r"undo: mem reattribute --undo (.*)", result).group(1).split()
        self.assertEqual(len(undo), 1)                    # the way back ends at the name between the two moves
        self.assertEqual(self._move()["state"], "no-op")
        for rid in (top_id, sub_id, raw_id):
            self.assertTrue(self._sees("a", rid, "orchid"))
            self.assertEqual(self._names()[rid], address)
        self.assertFalse(self._sees("a", other, "orchid"))
        self._ok("a", "reinforce", top_id)
        self._exchange()
        self.assertEqual(self._records("a"), self._records("b"))

    def test_the_way_back_from_an_address_can_be_taken_and_repeated(self):
        folder = self.folders["a"]
        rid = self._add("a", "orchid budget was approved for the talk")
        address = self._address(folder)
        last = self._move()["migrations"][-1]
        self.assertEqual((last["to"], last["record_count"]), (address, 1))
        self._ok("a", "reattribute", "--undo", last["migration_id"])
        self.assertEqual(self._names()[rid], last["from"])
        self.assertEqual([item["from"] for item in self._move()["migrations"]], [last["from"]])
        self.assertTrue(self._sees("a", rid, "orchid"))
        self._exchange()
        self.assertEqual(self._records("a"), self._records("b"))

    def test_a_copy_that_gains_an_address_leaves_the_memories_with_the_original(self):
        folder, copy = self.folders["a"], self.root / "copy of the talk"
        self._label(LABEL, "a")
        rid = self._add("a", "orchid budget was approved for the talk")
        shutil.copytree(folder, copy)
        self._address(copy)
        self._ok("a", "recall", "orchid", cwd=copy)
        self._add("a", "orchid catering is ordered for the copy", cwd=copy)
        self._ok("a", "sync", "--json", remote=True, cwd=copy)
        self.assertEqual(self._names()[rid], "id:" + LABEL)
        self.assertTrue(self._sees("a", rid, "orchid"))

    def test_a_folder_named_by_its_path_is_stored_for_its_project(self):
        self._label(LABEL, "a")
        repo = self.root / "repo"
        repo.mkdir()
        address = self._address(repo, "tool")
        gone = self.root / "gone folder"
        for value, name in ((self.folders["a"] / "2026.12", "id:" + LABEL), (repo, address), (gone, path_name(gone)),
                            ("./repo", address), ("..", path_name(self.root.parent)), ("id:some-label", "id:some-label")):
            rid = self._add("a", f"orchid note for {name} by {value}", "--cwd-origin", str(value), cwd=self.root)
            self.assertEqual(self._names()[rid], name)

    def test_command_arguments_that_do_not_belong_together_are_refused(self):
        for args in ((), ("some-id", "--folder"), ("some-id", "--apply"), ("--undo", "0" * 64, "--from", "-x")):
            self.assertEqual(self._mem("a", "reattribute", *args).returncode, 2, args)


if __name__ == "__main__":
    unittest.main()
