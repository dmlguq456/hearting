#!/usr/bin/env python3
"""Retiring the `codex` wrapper an older release installed, from homes that release's own code wrote."""

from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import json
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE / "fixtures")]
import codex_launcher as launcher
import fixture_env
import safe_fs
import wrapped_codex

SHAPES = ("schema1", "schema2", "schema2-profile")


class Cut(BaseException):
    """The process ends here."""


class RetireTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()

    def _wrap(self, shape: str, name: str = "") -> None:
        """A new home in `shape`; the vendor's own `codex` stands later on PATH."""
        self.root = self.base / (name or shape)
        self.home = self.root / "home"
        self.codex_home = self.home / ".codex"
        self.real = self.root / "vendor" / "codex"
        self.real.parent.mkdir(parents=True)
        self.real.write_text('#!/bin/sh\necho "vendor $*"\n', encoding="utf-8")
        self.real.chmod(0o755)
        self.bin = self.home / ".local/bin" if shape == "schema1" else self.codex_home / ".harness/bin"
        environment = fixture_env.build_environment(
            self.root, HERE.parents[1], base={"PATH": os.environ["PATH"]})
        environment.update(HOME=str(self.home), CODEX_HOME=str(self.codex_home),
                           PATH=f"{self.bin}:{self.real.parent}:/usr/bin:/bin")
        patched = mock.patch.dict(os.environ, environment, clear=True)
        patched.start()
        self.addCleanup(patched.stop)
        self.wrapper, self.record = wrapped_codex.wrap(
            shape, home=self.home, codex_home=self.codex_home, bin_dir=self.bin, real=self.real)
        self.profile = self.home / ".bashrc"

    def _tree(self) -> dict:
        return {str(path): (path.lstat().st_ino, path.lstat().st_mtime_ns, path.lstat().st_mode,
                            os.readlink(path) if path.is_symlink() else path.read_bytes() if path.is_file() else None)
                for path in [self.root, *self.root.rglob("*")]}

    def _codex(self) -> str:
        return subprocess.run(["codex", "--version"], text=True, capture_output=True).stdout

    def _edit_record(self, **changes) -> None:
        self.record.write_text(json.dumps({**json.loads(self.record.read_text()), **changes}), encoding="utf-8")

    def _assert_retired(self, shape: str) -> None:
        self.assertEqual(self._codex(), "vendor --version\n")
        self.assertEqual([path.name for path in self.record.parent.iterdir() if path.name != "bin"], [])
        self.assertEqual(stat.S_IMODE(self.codex_home.stat().st_mode), 0o755)
        if shape == "schema1":
            self.assertEqual(os.readlink(self.wrapper), str(self.real))
        else:
            self.assertFalse(os.path.lexists(self.wrapper))
        if shape == "schema2-profile":
            self.assertEqual(self.profile.read_bytes(), b"export KEEP=1")
        else:
            self.assertFalse(self.profile.exists())

    def test_every_recorded_shape_ends_with_the_vendors_own_command(self) -> None:
        for shape in SHAPES:
            with self.subTest(shape):
                self._wrap(shape)
                self.assertEqual(self._codex(), "")  # the wrapper, whose projection is not here
                before = self._tree()
                self.assertEqual(launcher.uninstall(dry_run=True)["status"], "planned-restore")
                self.assertEqual(self._tree(), before)
                self.assertEqual(launcher.uninstall(), {
                    "action": "managed-launcher", "status": "restored", "target": str(self.wrapper)})
                self._assert_retired(shape)
                after = self._tree()
                self.assertEqual(launcher.uninstall()["status"], "not-installed")
                self.assertEqual(self._tree(), after)

    def test_a_run_cut_short_at_any_step_is_finished_by_the_next(self) -> None:
        writes = ((safe_fs, "remove_exact"), (safe_fs, "atomic_write_symlink"),
                  (safe_fs, "atomic_write_bytes"), (os, "chmod"))
        for shape in SHAPES:
            for done_first in (False, True):
                cut_at, finished = 0, False
                while not finished:
                    cut_at += 1
                    self._wrap(shape, f"{shape}-{done_first}-{cut_at}")
                    steps = []

                    def cutting(write):
                        def run(*args, **options):
                            steps.append(write)
                            if len(steps) == cut_at and not done_first:
                                raise Cut
                            result = write(*args, **options)
                            if len(steps) == cut_at:
                                raise Cut
                            return result
                        return run

                    patches = [mock.patch.object(where, name, cutting(getattr(where, name))) for where, name in writes]
                    try:
                        for patch in patches:
                            patch.start()
                        launcher.uninstall()
                        finished = True
                    except Cut:
                        pass
                    finally:
                        for patch in patches:
                            patch.stop()
                    with self.subTest(shape=shape, done_first=done_first, cut_at=cut_at):
                        launcher.uninstall()
                        self._assert_retired(shape)
                self.assertEqual(cut_at, 5 if shape == "schema2-profile" else 4)  # every write was cut once

    # destructive-ok: reason=replace one fixture file by a link; boundary=this test's TemporaryDirectory
    def test_what_a_person_changed_stays_as_it_is_and_the_reason_names_it(self) -> None:
        def rewrite(path, change):
            path.write_bytes(change(path.read_bytes()))

        def relink(path, target):
            path.unlink()
            path.symlink_to(target)

        def link_profile():
            self.profile.rename(self.home / "dotfiles-bashrc")
            self.profile.symlink_to(self.home / "dotfiles-bashrc")

        cases = {
            "an edited wrapper": (lambda: rewrite(self.wrapper, lambda old: old + b"# mine\n"), "refusing to overwrite.*/codex"),
            "another link": (lambda: relink(self.wrapper, "/bin/sh"), "refusing to overwrite.*/codex"),
            "a link to nothing": (lambda: relink(self.wrapper, self.root / "gone"), "refusing to overwrite.*/codex"),
            "an edited block": (lambda: rewrite(self.profile, lambda old: old.replace(b":$PATH", b":/mine:$PATH")), "block was changed.*bashrc"),
            "two blocks": (lambda: rewrite(self.profile, lambda old: old + old), "block was changed.*bashrc"),
            "half a block": (lambda: rewrite(self.profile, lambda old: old.replace(launcher.PROFILE_END, b"")), "block was changed.*bashrc"),
            "text after the end mark": (lambda: rewrite(self.profile, lambda old: old[:-1] + b" mine\n"), "block was changed.*bashrc"),
            "a linked profile": (link_profile, "is a link to"),
            "a profile others can write": (lambda: self.profile.chmod(0o666), "run chmod go-w"),
            "no profile path": (lambda: self._edit_record(profile={"policy": "manage"}), "lacks its recorded path"),
            "a record of another place": (lambda: self._edit_record(wrapper_path="bin/codex"), "different place"),
            "no record of what was there": (lambda: self._edit_record(previous_wrapper=None), "lacks restoration"),
            "a file whose bytes were never kept": (lambda: self._edit_record(previous_wrapper={"kind": "file"}), "lacks restoration"),
            "a later schema": (lambda: self._edit_record(schema=3), "unsupported"),
            "a record that is not JSON": (lambda: self.record.write_text("{"), "invalid"),
            "a linked record": (lambda: relink(self.record, "/dev/null"), "invalid"),
        }
        for number, (name, (change, reason)) in enumerate(cases.items()):
            with self.subTest(name):
                self._wrap("schema2-profile", str(number))
                change()
                before = self._tree()
                with self.assertRaisesRegex(launcher.CodexLauncherError, reason):
                    launcher.uninstall()
                self.assertEqual(self._tree(), before)

    def test_a_record_in_a_home_of_another_user_or_behind_a_link_is_not_followed(self) -> None:
        self._wrap("schema2")
        before = self._tree()
        with mock.patch.object(safe_fs, "TargetLock"), \
             mock.patch.object(launcher.os, "geteuid", return_value=os.geteuid() + 1), \
             self.assertRaisesRegex(launcher.CodexLauncherError, "not a real directory of the current user"):
            launcher.uninstall()
        self.assertEqual(self._tree(), before)
        linked = self.base / "linked"
        linked.symlink_to(self.codex_home)
        with self.assertRaisesRegex(launcher.CodexLauncherError, "symlink"):
            launcher.uninstall(codex_home=linked)
        self.assertEqual(self._tree(), before)

    # destructive-ok: reason=remove the fixture wrapper as a person would; boundary=this test's TemporaryDirectory
    def test_a_block_or_wrapper_already_removed_by_hand_does_not_hold_the_rest(self) -> None:
        self._wrap("schema2-profile")
        self.profile.write_bytes(b"export KEEP=1")
        launcher.uninstall()
        self._assert_retired("schema2-profile")
        self._wrap("schema1")
        self.wrapper.unlink()
        launcher.uninstall()
        self._assert_retired("schema1")

    def test_lines_written_after_the_block_stay_lines_of_their_own(self) -> None:
        self._wrap("schema2-profile")
        self.profile.write_bytes(self.profile.read_bytes() + b"export LATER=1\n")
        launcher.uninstall()
        self.assertEqual(self.profile.read_bytes(), b"export KEEP=1\nexport LATER=1\n")

    def test_a_startup_file_that_was_only_ours_goes_and_a_block_that_was_not_ours_stays(self) -> None:
        only_ours = {"schema": 1, "owned": True, "before_kind": "missing", "before_length": 0, "separator_hex": ""}
        for name, restore in (("ours", only_ours), ("not ours", {"schema": 1, "owned": False}), ("not said", None)):
            with self.subTest(name):
                self._wrap("schema2-profile", name)
                block = self.profile.read_bytes().removeprefix(b"export KEEP=1\n")
                self.profile.write_bytes(block)
                profile = json.loads(self.record.read_text())["profile"]
                self._edit_record(profile={**profile, "restore": restore})
                launcher.uninstall()
                self.assertEqual(self.profile.read_bytes() if self.profile.exists() else None, None if restore is only_ours else block)
                self.assertFalse(self.record.exists())

    # destructive-ok: reason=make the fixture home one never wrapped; boundary=this test's TemporaryDirectory
    def test_a_home_that_was_never_wrapped_gets_no_file_and_no_lock(self) -> None:
        self._wrap("schema2")
        for path in (self.wrapper, self.record, self.record.with_suffix(".lock")):
            path.unlink()
        before = self._tree()
        with mock.patch.object(safe_fs, "_lock_root", side_effect=AssertionError("a lock was made")):
            self.assertEqual(launcher.uninstall()["status"], "not-installed")
            self.assertEqual(launcher.uninstall(codex_home=self.root / "no-home")["status"], "not-installed")
        self.assertEqual(self._tree(), before)

    def test_runs_at_once_all_succeed_and_one_retires(self) -> None:
        self._wrap("schema2-profile")
        command = [sys.executable, str(HERE / "codex_launcher.py"), "--codex-home", str(self.codex_home)]
        runs = [subprocess.Popen(command, text=True, stdout=subprocess.PIPE) for _ in range(4)]
        said = [json.loads(run.communicate(timeout=60)[0])["status"] for run in runs]
        self.assertEqual([run.returncode for run in runs], [0] * 4)
        self.assertEqual(sorted(said), ["not-installed"] * 3 + ["restored"])
        self._assert_retired("schema2-profile")

    def test_the_command_line_says_why_it_was_refused_and_what_it_says_to_do_works(self) -> None:
        self._wrap("schema2")
        # A changed wrapper still runs through the record, so moving the wrapper aside is what is said first.
        self.wrapper.write_text(self.wrapper.read_text(encoding="utf-8") + "# mine\n", encoding="utf-8")
        run = subprocess.run([sys.executable, str(HERE / "codex_launcher.py")], text=True, capture_output=True)
        said = json.loads(run.stdout)
        self.assertEqual((run.returncode, said["status"]), (3, "blocked"))
        self.assertIn(f"{self.wrapper}; move it aside and run this again", said["detail"])
        self.assertTrue(said["detail"].endswith(f"keep it and delete {self.record}"), said["detail"])
        self.wrapper.rename(self.wrapper.with_name("codex.mine"))
        self.assertEqual(launcher.uninstall()["status"], "restored")
        self._assert_retired("schema2")


if __name__ == "__main__":
    unittest.main()
