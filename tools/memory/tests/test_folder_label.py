"""The project name of a folder: git address, label, then path (memory-system D-96)."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from helpers import MEMORY_DIR, git

LABEL = "seminar-2f81"
MARK = ".claude-project-id"


def path_name(folder):
    return re.sub(r"[/._]", "-", str(folder))


class FolderNameTest(unittest.TestCase):
    def setUp(self):
        tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(tempdir.cleanup)
        self.root = Path(tempdir.name).resolve()
        self.folder = self.root / "disk one" / "work_docs"
        (self.folder / "2026.12" / "talk").mkdir(parents=True)

    def _keys(self, *folders):
        script = ("import json,sys\nfrom pathlib import Path\nsys.path.insert(0,sys.argv[1])\nimport mem\n"
                  "print(json.dumps([mem.project_key(Path(p),seed=bool(s)) for p in sys.argv[2:] for s in (0,1)]))")
        result = subprocess.run([sys.executable, "-c", script, str(MEMORY_DIR), *map(str, folders)],
                                text=True, capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_names_without_a_label_and_names_of_repositories_do_not_change(self):
        plain = self.folder
        remote = self.root / "remote repo"
        local = self.root / "local repo"
        for repo in (remote, local):
            repo.mkdir()
            git(repo, "init")
        git(remote, "remote", "add", "origin", "git@example.invalid:team/kept.git")
        self.assertEqual(self._keys(plain, plain / "2026.12"),
                         [path_name(plain)] * 2 + [path_name(plain / "2026.12")] * 2)
        self.assertFalse((plain / MARK).exists())   # a temporary folder is never named (test_folder_label_new.py)
        before = self._keys(remote)
        self.assertEqual(before, ["git:example.invalid/team/kept"] * 2)
        unlabelled, seeded = self._keys(local)
        self.assertEqual(unlabelled, "root:" + path_name(local))
        self.assertTrue(seeded.startswith("id:"))
        # The same repositories inside a labelled folder keep their own names.
        (self.root / MARK).write_text("outer\n")
        self.assertEqual(self._keys(remote), before)
        self.assertEqual(self._keys(local), [seeded] * 2)
        (local / MARK).unlink()
        self.assertEqual(self._keys(local)[0], unlabelled)

    def test_the_closest_label_above_names_a_folder_and_its_subfolders(self):
        folder = self.folder
        deep = folder / "2026.12" / "talk"
        (self.folder / MARK).write_text(LABEL + "\n")
        self.assertEqual(self._keys(folder, deep), ["id:" + LABEL] * 4)
        self.assertFalse((deep / MARK).exists())
        (deep.parent / MARK).write_text("inner\n")
        self.assertEqual(self._keys(folder, deep), ["id:" + LABEL] * 2 + ["id:inner"] * 2)
        # A symbolic link is followed to the folder it names.
        link = self.root / "shortcut"
        link.symlink_to(deep, target_is_directory=True)
        self.assertEqual(self._keys(link), ["id:inner"] * 2)
        # An empty label names nothing and does not fall through to an outer one.
        (deep.parent / MARK).write_text("\n")
        self.assertEqual(self._keys(deep), [path_name(deep)] * 2)

    def test_a_repository_git_cannot_answer_for_ignores_the_outer_label(self):
        folder = self.folder
        (self.folder / MARK).write_text(LABEL + "\n")
        broken = folder / "2026.12"
        (broken / ".git").write_text("gitdir: /gone/worktrees/x\n")
        self.assertEqual(self._keys(broken), [path_name(broken)] * 2)
        (broken / ".git").unlink()
        (broken / ".git").mkdir()          # left behind empty: not a repository
        self.assertEqual(self._keys(broken), ["id:" + LABEL] * 2)


if __name__ == "__main__":
    unittest.main()
