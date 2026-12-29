"""A new folder outside Git gets its label with its first memory, and only next to another project (D-96)."""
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

    def _repository(self, folder):
        (folder / ".git").mkdir(parents=True, exist_ok=True)
        (folder / ".git" / "HEAD").write_text("ref: refs/heads/main\n")

    def _work(self, folder):
        """A new folder where projects are kept: another project is next to it."""
        (folder / "figures").mkdir(parents=True)
        (folder / "script.md").write_text("draft\n")
        self._repository(folder.parent / "other project")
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

    def test_a_new_folder_next_to_a_project_gets_its_own_label_whatever_it_holds(self):
        folders = [self.root / place / "talk" for place in ("one", "two", "three")]
        for folder in folders:                            # empty, but for the last one's only subfolder
            folder.mkdir(parents=True)
        (folders[2] / "01_자료").mkdir()
        (folders[2] / "demo" / ".git").mkdir(parents=True)  # empty: no repository
        self._repository(self.root / "one" / "tool")
        (self.root / "two" / "report").mkdir()
        (self.root / "two" / "report" / MARK).write_text("report-1\n")
        (self.root / "three" / "worktree").mkdir()
        (self.root / "three" / "worktree" / ".git").write_text("gitdir: /elsewhere/.git/worktrees/x\n")
        names = self._json("print(json.dumps([write(f) for f in sys.argv[1:]]))", *folders)
        self.assertEqual(names, ["id:" + self._label_of(folder) for folder in folders])
        self.assertEqual(len(set(names)), 3)

    def test_the_first_memory_of_a_new_store_names_the_folder_and_a_refused_store_does_not(self):
        folder = self.folders["a"]
        env = {**self._environment("a"), "XDG_DATA_HOME": str(self.root / "data")}
        env.pop("MEM_STORE")
        add = [sys.executable, "-c", PRELUDE + "sys.argv[0]='mem'\nmem.main()", str(fixtures.MEMORY_DIR), "add", "durable",
               "decision", "orchid schedule was settled for the talk"]
        refused = subprocess.run(add, cwd=folder, env=env, text=True, capture_output=True, timeout=60)
        self.assertEqual(refused.returncode, 2, refused.stderr)
        self.assertFalse((folder / MARK).exists())
        first = subprocess.run(add, cwd=folder, env={**env, "MEM_INIT": "1"}, text=True, capture_output=True, timeout=60)
        self.assertEqual(first.returncode, 0, first.stderr)
        with sqlite3.connect(self.root / "data" / "hearting" / "memory" / "memory.db") as con:
            self.assertEqual(con.execute("SELECT cwd_origin FROM records").fetchall(), [("id:" + self._label_of(folder),)])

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
            "good={'kind':'add','type':'lesson','tier':'durable','body':'orchid lesson about the talk schedule'}\n"
            "rule={**good,'type':'preference'}\n"
            "for n,(doc,digest) in enumerate((({'actions':[]},None),({'actions':[rule,{**good,'body':'too short'}]},None),"
            "({'actions':[good],'input_digest':'x'},'y'))):\n"
            "    done=tidy_apply.apply_batch(mem,{'batch_id':f'b-none{n}',**doc},{},cwd,digest)\n"
            "    assert (done['status'],done['added'])==('applied',[]), done\n"
            "    assert len(done['rejected'])+len(done['skipped'])==len(doc['actions']), done\n"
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

    def test_a_tidy_batch_names_the_folder_with_its_first_record(self):
        # Each kind of record a batch writes, as the first memory of its own new folder; all can be undone.
        for kind in ("choice", "lesson", "rule"):
            folder = self._work(self.root / "x" / kind)
            done, undone = self._json(
                "import tidy_apply\ncwd,kind=sys.argv[1:3]\nos.chdir(cwd)\n"
                "said='always put the date in the second column'\n"
                "actions={'choice':[],'lesson':[{'kind':'add','type':'lesson','tier':'durable',"
                "'body':'orchid lesson about the talk schedule'}],'rule':[{'kind':'add','type':'preference','tier':'durable',"
                "'body':'orchid tables keep the date in the second column','origin':'direct',"
                "'evidence':{'session':'s1','quote':said}}]}[kind]\n"
                "source={'sessions':[{'harness':'codex','sid':'s1','text':'[user] '+said+'\\n'}],'user_choices':"
                "[{'question':'which orchid hall for the talk?','answers':['the second']}] if kind=='choice' else []}\n"
                "done=tidy_apply.apply_batch(mem,{'batch_id':'b-'+kind,'actions':actions},source,cwd)\n"
                "print(json.dumps([done,tidy_apply.undo_batch(mem,'b-'+kind)]))", folder, kind)
            with self.subTest(kind):
                name = "id:" + self._label_of(folder)
                self.assertEqual((done["status"], done["project_key"]), ("applied", name), done)
                (rid,) = done["added"] + done["choice_added"]
                self.assertEqual(self._names()[rid], name)
                self.assertEqual(undone[0], 0, undone)

    def test_a_rule_tidy_keeps_for_every_project_names_no_folder(self):
        folder = self._work(self.root / "x" / "common")
        done, undone = self._json(
            "import tidy_apply\ncwd=sys.argv[1]\nos.chdir(cwd)\n"
            "said='always put the date in the second column'\n"
            "actions=[{'kind':'add','type':'preference','tier':'durable','scope':'global',"
            "'body':'orchid tables keep the date in the second column','origin':'direct',"
            "'evidence':{'session':'s1','quote':said}}]\n"
            "source={'sessions':[{'harness':'codex','sid':'s1','text':'[user] '+said,'said':[[0,'']],'own':[0]}]}\n"
            "done=tidy_apply.apply_batch(mem,{'batch_id':'b-common','actions':actions},source,cwd)\n"
            "print(json.dumps([done,tidy_apply.undo_batch(mem,'b-common')]))", folder)
        (rid,) = done["common"]
        self.assertEqual((done["status"], self._names()[rid], undone[0]), ("applied", "global", 0), (done, undone))
        self.assertFalse((folder / MARK).exists())

    def test_a_record_of_a_gone_folder_moved_here_names_the_folder(self):
        folder = self.folders["a"]
        moved = self._json(
            "write(sys.argv[1],cwd_origin='-gone-talk-folder')\ncon=mem.get_con()\n"
            "rid=con.execute('SELECT id FROM records').fetchone()[0]\ncon.execute('DELETE FROM sync_frontier')\n"
            "con.commit()\ncon.close()\nstart=time.monotonic()\nok=mem.reattribute(rid)\n"
            "print(json.dumps([rid,ok,time.monotonic()-start]))", folder)
        self.assertTrue(moved[1])
        self.assertEqual(self._names()[moved[0]], "id:" + self._label_of(folder))
        self.assertLess(moved[2], 4)                       # it does not wait for its own transaction

    # --- a folder that is not a project of its own -------------------------

    def test_a_folder_many_things_go_into_keeps_its_path_name(self):
        top = self.root / "disk" / "me"
        places = {name: top / "shared-folder" / name for name in ("inbox", "archive", "areas", "refs")}
        for folder in (*places.values(), places["inbox"] / "2026-08_과제 문서", places["inbox"] / "slides 미분류",
                       places["areas"] / "admin", places["areas"] / "templates", places["refs"] / "papers"):
            folder.mkdir(parents=True)
        (places["inbox"] / "일정.docx").write_text("x")
        (places["areas"] / "README.md").write_text("what goes here\n")
        # What a synchronizer left of a repository: an empty .git is none.
        (places["areas"] / "seminars" / ".git").mkdir(parents=True)
        self._repository(top / "repositories" / "tool")
        project = self._work(top / "shared-folder" / "projects" / "2026-12_새 일")
        (top / "notes").mkdir()
        (top / "notes" / "todo.md").write_text("x")
        folders = [top, top / "shared-folder", top / "repositories", top / "notes", project.parent, *places.values(),
                   places["areas"] / "admin", places["areas"] / "templates", places["inbox"] / "slides 미분류"]
        got = self._json("print(json.dumps([write(f) for f in sys.argv[1:]]))", *folders, project)
        for folder, name in zip(folders, got):
            with self.subTest(str(folder.relative_to(top))):
                self.assertEqual(name, path_name(folder))
                self.assertFalse((folder / MARK).exists())
        self.assertEqual(got[-1], "id:" + self._label_of(project))

    def test_a_subfolder_of_a_new_project_gets_no_label_of_its_own(self):
        folder = self.folders["a"]
        name = self._json("print(json.dumps(write(sys.argv[1])))", folder / "figures")
        self.assertEqual(name, path_name(folder / "figures"))
        self.assertEqual(list(folder.rglob(MARK)), [])

    def test_a_folder_without_a_project_next_to_it_is_not_searched(self):
        folder = self.root / "x" / "data" / "new"
        (folder / "figures").mkdir(parents=True)
        for number in range(120):
            (folder.parent / f"d{number}").mkdir()
        name, looked = self._json(
            "looked=[]\nlook=mem_base._is_project\n"
            "mem_base._is_project=lambda f: looked.append(str(f)) or look(f)\n"
            "print(json.dumps([write(sys.argv[1]),looked]))", folder)
        self.assertEqual(name, path_name(folder))
        self.assertLessEqual(len(looked), 100)
        self.assertEqual({os.path.dirname(path) for path in looked}, {str(folder.parent)})

    def test_a_folder_that_a_label_would_mix_keeps_its_path_name(self):
        home, root = self.root / "home", self.root
        self._environment("a")
        refused = {"directly in home": self._work(home / "talk"),
                   "hidden": self._work(root / "x" / ".notes" / "talk"),
                   "temporary": self._work(root / "tmp" / "talk"),
                   "the store": self.stores["a"], "inside Hearting": self._work(root / "agent-home" / "docs")}
        repos = refused["repository two levels down"] = self._work(root / "x" / "zoo")
        self._repository(repos / "personal" / "tool")
        labelled = refused["labelled folder below"] = self._work(root / "x" / "projects")
        (labelled / "one").mkdir()
        (labelled / "one" / MARK).write_text("one-1\n")
        big = refused["too many folders to tell"] = self._work(root / "x" / "data")
        for number in range(100):
            (big / f"d{number}").mkdir()
        data = refused["too many files to tell"] = self._work(root / "x" / "recordings")
        for number in range(1000):
            (data / ("figures" if number % 2 else "") / f"{number}.wav").touch()
        broken = refused["a repository git cannot answer for"] = self._work(root / "x" / "broken")
        (broken / ".git").write_text("gitdir: /gone/worktrees/x\n")
        fine = self._work(root / "x" / "talk")
        for number in range(400):
            (fine / "figures" / f"{number}.png").touch()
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
            "p=mem_base._never_named_place\nhere=Path(sys.argv[1])\nmem_base.os.path.ismount=lambda f: f==here\n"
            "mounted=p(here,mem.HOME,())\nmem_base.os.path.ismount=lambda f: False\nfree=p(here,mem.HOME,())\n"
            "print(json.dumps([mounted,free,p(here,here,())]))", folder)
        self.assertEqual(checks, [True, False, True])        # the last one is a home folder
        real = self._json("print(json.dumps([mem_base._never_named_place(Path(p),mem.HOME,()) for p in "
                          "('/opt/tool/docs','/usr/share/doc/x','/tmp/a/b','/var/www/site','/data/me/talk')]))",
                          KEEP_SYSTEM_ROOTS="1")
        self.assertEqual(real, [True, True, True, True, False])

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
                "look=mem._holds_a_project\ndef raced(folder):\n    found=look(folder)\n    " + start + "\n"
                "    return found\nmem._holds_a_project=raced\nprint(json.dumps(write(sys.argv[1])))", folder)
            self.assertEqual(name, "id:theirs-1")
            self.assertEqual(self._label_of(folder), "theirs-1")
        waiting = self._work(self.root / "x" / "half")
        name = self._json("mark=Path(sys.argv[1])/'" + MARK + "'\nmark.touch()\n"
                          "threading.Timer(0.3,lambda: mark.write_text('theirs-2\\n')).start()\n"
                          "print(json.dumps(write(sys.argv[1])))", waiting)
        self.assertEqual(name, "id:theirs-2")


if __name__ == "__main__":
    unittest.main()
