"""A new folder outside Git gets its label with its first memory, and only a folder that is one project (D-96)."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import json
import shutil
import sqlite3
import subprocess
import time
import unittest

import test_folder_label_move as moves
from test_folder_label_move import MARK, fixtures, path_name

# The fixture lives in a temporary folder, where nothing is named: the tool runs here with the
# fixed system places taken off its list and TMPDIR pointing at a folder of its own.
PRELUDE = ("import json,os,sys,threading,time\nfrom pathlib import Path\nsys.path.insert(0,sys.argv.pop(1))\n"
           "import mem,mem_base\nif not os.environ.get('KEEP_SYSTEM_ROOTS'): mem_base._SYSTEM_ROOTS=()\n")
WRITE = ("def write(folder, body='orchid schedule was settled for the talk', **more):\n"
         "    os.chdir(folder)\n"
         "    rid = mem.write_record('durable','project','decision',f'{body} {folder}',quiet=True,**more)\n"
         "    con = mem.get_con()\n"
         "    try: return con.execute('SELECT cwd_origin FROM records WHERE id=?',(rid,)).fetchone()[0]\n"
         "    finally: con.close()\n")


class NewFolderLabelTest(moves.LabelledFolders, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.root = self.root.resolve()
        self.folders = {"a": self.root / "disk one" / "2026-12_발표 자료", "b": self.root / "cloud" / "Talks" / "발표"}
        self._work(self.folders["a"])

    def _environment(self, name, *, remote=False):
        env = super()._environment(name, remote=remote)
        (self.root / "tmp").mkdir(exist_ok=True)
        env["TMPDIR"] = str(self.root / "tmp")
        return env

    def _mem(self, name, *args, remote=False, cwd=None):
        folder = cwd or getattr(self, "folders", {}).get(name, self.project)
        return self._run(name, "sys.argv[0]='mem'\nmem.main()", *args, cwd=folder, remote=remote)

    def _run(self, name, code, *args, cwd=None, remote=False, **env):
        return subprocess.run([sys.executable, "-c", PRELUDE + WRITE + code, str(fixtures.MEMORY_DIR), *map(str, args)],
                              cwd=cwd or self.root, env={**self._environment(name, remote=remote), **env}, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)

    def _json(self, code, *args, **options):
        result = self._run("a", code, *args, **options)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout.splitlines()[-1])

    def _work(self, folder):
        """A folder that is plainly one project: files of its own and a subfolder."""
        (folder / "figures").mkdir(parents=True)
        (folder / "script.md").write_text("draft\n")
        return folder

    def _label_of(self, folder):
        return (folder / MARK).read_text(encoding="utf-8").strip()

    # --- the first memory names the folder ---------------------------------

    def test_the_first_memory_follows_the_folder_to_another_device_and_path(self):
        here, there = self.folders["a"], self.folders["b"]
        first = self._add("a", "orchid schedule was settled for the talk")
        label = self._label_of(here)
        self.assertRegex(label, r"\A2026-12-발표-자료-[0-9a-f]{8}\Z")
        self.assertEqual(self._names()[first], "id:" + label)
        shutil.copytree(here, there)                      # what the file synchronizer does
        second = self._add("b", "orchid slides use the short title", cwd=there / "figures")
        self._exchange()
        for name, folder in self.folders.items():
            for rid in (first, second):
                self.assertTrue(self._sees(name, rid, "orchid"))
                self.assertTrue(self._sees(name, rid, "orchid", cwd=folder / "figures"))
            self.assertEqual([path.parent for path in folder.rglob(MARK)], [folder])
        moved = self.root / "new disk" / "renamed"
        moved.parent.mkdir()
        here.rename(moved)
        self.assertTrue(self._sees("a", first, "orchid", cwd=moved))

    def test_folders_of_one_name_get_different_labels_and_an_empty_folder_gets_one(self):
        folders = [self.root / place / "talk" for place in ("one", "two")]
        for folder in folders:
            folder.mkdir(parents=True)
        names = self._json("print(json.dumps([write(f) for f in sys.argv[1:]]))", *folders)
        self.assertEqual(names, ["id:" + self._label_of(folder) for folder in folders])
        self.assertEqual(len(set(names)), 2)

    def test_a_label_above_is_followed_and_an_empty_one_is_left_alone(self):
        folder = self.folders["a"]
        (folder / MARK).write_text("seminar-2f81\n")
        sub = folder / "figures"
        self.assertEqual(self._json("print(json.dumps(write(sys.argv[1])))", sub), "id:seminar-2f81")
        (folder / MARK).write_text("\n")
        self.assertEqual(self._json("print(json.dumps(write(sys.argv[1])))", sub), path_name(sub))
        self.assertFalse((sub / MARK).exists())
        self.assertEqual((folder / MARK).read_text(), "\n")

    # --- reading creates nothing -------------------------------------------

    def test_reading_and_refused_writes_create_no_label(self):
        folder = self.folders["a"]
        for args in (("recall", "orchid"), ("candidates", "orchid talk"), ("inject",), ("bootstrap-context", "--query", "orchid"),
                     ("topics",), ("stats",), ("orphans",), ("structure", "report"), ("curate-snapshot",),
                     ("reattribute", "--folder"), ("reattribute", "no-such-record"),
                     ("add", "durable", "decision", "x"), ("sync", "--json")):
            result = self._mem("a", *args)
            self.assertIn(result.returncode, (0, 1), (args, result.stderr))   # 2: the command did not run
            self.assertNotIn("Traceback", result.stderr, args)
            self.assertFalse((folder / MARK).exists(), args)
        # The tidy tools read under the project's name too, and may find nothing to write.
        read = self._json(
            "import tidy_apply,tidy_decisions as td\ncwd=sys.argv[1]\nos.chdir(cwd)\n"
            "assert str(td.st.state_root()).startswith(sys.argv[2]), td.st.state_root()\n"
            "name=td.project_origin(mem,cwd)\nassert td.drain_pending(mem,cwd=cwd)['written']==0\n"
            "assert tidy_apply.apply_batch(mem,{'batch_id':'b-empty','actions':[]},{},cwd)['status']=='applied'\n"
            "refused=mem.write_preference('project','x',tags=['preference-origin:direct'],links=['evidence:t'],quiet=True)\n"
            "assert refused==(None,'quality'), refused\nprint(json.dumps(name))", folder, self.root)
        self.assertEqual(read, path_name(folder))
        self.assertFalse((folder / MARK).exists())
        self._add("a", "orchid schedule was settled for the talk")
        self.assertTrue((folder / MARK).exists())

    def test_waiting_answers_of_a_new_folder_are_all_written_under_its_new_name(self):
        folder = self.folders["a"]
        written = self._json(
            "import tidy_decisions as td\ncwd=sys.argv[1]\nos.chdir(cwd)\n"
            "for n in (1,2): td.save_pending(td.make_payload(f'orchid question {n} for the talk?',[f'answer {n}'],"
            "options=[],note='',origin={'kind':'transcript','harness':'claude','session':'x'},cwd=cwd))\n"
            "print(json.dumps(td.drain_pending(mem,cwd=cwd)))", folder)
        self.assertEqual((written["written"], written["kept"]), (2, 0))
        names = self._names()
        self.assertEqual({names[rid] for rid in written["ids"]}, {"id:" + self._label_of(folder)})

    # --- a folder that may hold several projects ---------------------------

    def test_a_folder_that_is_not_plainly_one_project_keeps_its_path_name(self):
        home, root = self.root / "home", self.root
        self._environment("a")
        refused = {"home": home, "directly in home": self._work(home / "talk"), "above home": root,
                   "hidden": self._work(root / "x" / ".notes" / "talk"),
                   "temporary": self._work(root / "tmp" / "talk"),
                   "the store": self.stores["a"], "inside Hearting": self._work(root / "agent-home" / "docs"),
                   "a drive's own folder": self._work(root / "x" / "OneDrive - 회사"),
                   "holds personal folders": self._work(root / "x" / "me")}
        (root / "x" / "me" / "바탕 화면").mkdir()
        repos = refused["repository two levels down"] = self._work(root / "x" / "zoo")
        (repos / "personal" / "tool" / ".git").mkdir(parents=True)
        labelled = refused["labelled folder below"] = self._work(root / "x" / "projects")
        (labelled / "one").mkdir()
        (labelled / "one" / MARK).write_text("one-1\n")
        shelf = refused["only subfolders"] = root / "x" / "doc"
        (shelf / "paper").mkdir(parents=True)
        big = refused["too many folders to tell"] = self._work(root / "x" / "data")
        for number in range(200):
            (big / f"d{number}").mkdir()
        broken = refused["a repository git cannot answer for"] = self._work(root / "x" / "broken")
        (broken / ".git").write_text("gitdir: /gone/worktrees/x\n")
        fine = self._work(root / "x" / "talk")
        got = self._json("print(json.dumps([write(f) for f in sys.argv[1:]]))", fine, *refused.values())
        self.assertEqual(got[0], "id:" + self._label_of(fine))
        for (why, folder), name in zip(refused.items(), got[1:]):
            with self.subTest(why):
                self.assertEqual(name, path_name(folder))
                self.assertFalse((folder / MARK).exists())

    def test_system_and_mounted_folders_are_never_named(self):
        # This whole fixture is under a temporary folder, so with the real list nothing here is named.
        folder = self.folders["a"]
        checks = self._json(
            "p=mem_base._place_holds_projects\nhere=Path(sys.argv[1])\nmem_base.os.path.ismount=lambda f: f==here\n"
            "mounted=p(here,mem.HOME,())\nmem_base.os.path.ismount=lambda f: False\nfree=p(here,mem.HOME,())\n"
            "print(json.dumps([mounted,free,p(here,here/'people'/'me',())]))", folder)
        self.assertEqual(checks, [True, False, True])        # the last one: a home folder is somewhere below
        real = self._json("print(json.dumps([mem_base._place_holds_projects(Path(p),mem.HOME,()) for p in "
                          "('/opt/tool/docs','/usr/share/doc/x','/tmp/a/b','/var/www/site','/data','/data/me/talk')]))",
                          KEEP_SYSTEM_ROOTS="1")
        self.assertEqual(real, [True, True, True, True, True, False])

    # --- memories already under a path name --------------------------------

    def test_a_folder_with_memories_under_a_path_name_is_left_to_a_person(self):
        base = self.root / "x"
        cases = {"its own name": lambda f: path_name(f), "a subfolder's": lambda f: path_name(f / "figures"),
                 "a subfolder that is gone": lambda f: path_name(f / "old"),
                 "from when it was a repository": lambda f: "root:" + path_name(f),
                 "only in an unsettled conflict": lambda f: "conflict"}
        folders = {why: self._work(base / f"case{number}") for number, why in enumerate(cases)}
        neighbour, fine = self._work(base / "talk-2"), self._work(base / "talk")
        stored = [[str(self.root), cases[why](folder), f"orchid {why} {folder.name}"] for why, folder in folders.items()
                  if why != "only in an unsettled conflict"]
        stored.append([str(self.root), path_name(neighbour), "orchid belongs to the neighbour"])
        with sqlite3.connect(self.stores["a"] / "memory.db") as con:
            con.execute("INSERT INTO sync_conflicts(project_key,record_id,op_id,diagnostic_id) VALUES(?,'r','o','d')",
                        (path_name(folders["only in an unsettled conflict"]),))
        got = self._json(
            "old=json.loads(sys.argv[1])\nfor cwd,name,body in old: write(cwd,body,cwd_origin=name)\n"
            "con=mem.get_con()\ncon.execute(\"UPDATE records SET status='superseded' WHERE cwd_origin=?\",(old[0][1],))\n"
            "con.commit()\ncon.close()\nprint(json.dumps([write(f) for f in sys.argv[2:]]))",
            json.dumps(stored), fine, *folders.values())
        for (why, folder), name in zip(folders.items(), got[1:]):
            with self.subTest(why):
                self.assertEqual(name, path_name(folder))
                self.assertFalse((folder / MARK).exists())
        self.assertEqual(got[0], "id:" + self._label_of(fine))   # a neighbour's longer name is not in the way
        self.assertIn("orchid", self._ok("a", "recall", "orchid", cwd=folders["its own name"]).stdout)

    # --- failures and two first writes at once -----------------------------

    @unittest.skipIf(os.geteuid() == 0, "root writes anywhere")
    def test_a_folder_that_cannot_be_written_to_still_stores_its_memory(self):
        folder = self.folders["a"]
        folder.chmod(0o555)
        try:
            rid = self._add("a", "orchid schedule was settled for the talk")
            self.assertEqual(self._names()[rid], path_name(folder))
            self.assertTrue(self._sees("a", rid, "orchid"))
        finally:
            folder.chmod(0o755)

    def test_a_label_that_cannot_be_filled_leaves_no_empty_file(self):
        folder = self.folders["a"]
        name = self._json("def full(*a,**k):\n    os.close(a[0])\n    raise OSError(28,'No space left on device')\n"
                          "mem_base.os.fdopen=full\nprint(json.dumps(write(sys.argv[1])))", folder)
        self.assertEqual(name, path_name(folder))
        self.assertFalse((folder / MARK).exists())

    def test_sessions_that_write_first_at_the_same_time_share_one_name(self):
        folder = self.folders["a"]
        env = self._environment("a")
        code = PRELUDE + WRITE + ("Path(sys.argv[2]).touch()\nwhile not Path(sys.argv[3]).exists(): time.sleep(0.002)\n"
                                  "print(write(sys.argv[1],'orchid '+sys.argv[2]))")
        go, ready = self.root / "go", [self.root / f"ready{n}" for n in range(4)]
        running = [subprocess.Popen([sys.executable, "-c", code, str(fixtures.MEMORY_DIR), str(folder), str(mark), str(go)],
                                    cwd=folder, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                   for mark in ready]
        try:
            for _ in range(2000):
                if all(mark.exists() for mark in ready):
                    break
                time.sleep(0.01)
            go.touch()
            results = [process.communicate(timeout=60) for process in running]
        finally:
            for process in running:
                process.kill()
        self.assertEqual([process.returncode for process in running], [0] * 4, results)
        self.assertEqual({out.strip() for out, _err in results}, {"id:" + self._label_of(folder)})

    def test_the_later_of_two_first_writes_takes_the_name_the_earlier_one_made(self):
        # Another session creates the file after this one looked, or has created it and not yet filled it.
        for start in ("mark.write_text('theirs-1\\n')", "fill()"):
            folder = self._work(self.root / "x" / f"talk{len(start)}")
            name = self._json(
                "mark=Path(sys.argv[1])/'" + MARK + "'\n"
                "def fill():\n    mark.touch()\n"
                "    threading.Timer(0.3,lambda: mark.write_text('theirs-1\\n')).start()\n"
                "look=mem._looks_like_one_project\ndef raced(folder):\n    found=look(folder)\n    " + start + "\n"
                "    return found\nmem._looks_like_one_project=raced\nprint(json.dumps(write(sys.argv[1])))", folder)
            self.assertEqual(name, "id:theirs-1")
            self.assertEqual(self._label_of(folder), "theirs-1")
        waiting = self._work(self.root / "x" / "half")
        name = self._json("mark=Path(sys.argv[1])/'" + MARK + "'\nmark.touch()\n"
                          "threading.Timer(0.3,lambda: mark.write_text('theirs-2\\n')).start()\n"
                          "print(json.dumps(write(sys.argv[1])))", waiting)
        self.assertEqual(name, "id:theirs-2")


if __name__ == "__main__":
    unittest.main()
