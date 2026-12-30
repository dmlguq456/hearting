#!/usr/bin/env python3
"""tools/fixture_processes.py — a detached writer is dead before its temp dir goes."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import importlib.util
import os
import json
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fixture_processes  # noqa: E402

# Detached, marker only in the ENVIRONMENT (like a `__watch-run` watcher), and it keeps
# writing into the fixture directory until killed.
_WRITER = (
    "import os,time\n"
    "d=os.environ['FIXTURE_DIR']\n"
    "open(os.path.join(d,'ready'),'w').close()\n"
    "i=0\n"
    "while True:\n"
    "    i+=1; open(os.path.join(d,'w%d'%i),'w').close(); time.sleep(0.005)\n"
)

_DESCENDANT = (
    "import os,time\n"
    "d=os.environ['FIXTURE_DIR']\n"
    "open(os.path.join(d,'descendant-ready'),'w').write(str(os.getpid()))\n"
    "i=0\n"
    "while True:\n"
    "    i+=1; open(os.path.join(d,'descendant-%d'%i),'w').close(); time.sleep(0.005)\n"
)

_PARENT = (
    "import os,subprocess,sys,time\n"
    "d=os.environ['FIXTURE_DIR']\n"
    "release=os.environ.get('FIXTURE_RELEASE_PATH')\n"
    "while release and not os.path.exists(release): time.sleep(0.005)\n"
    "p=subprocess.Popen([sys.executable,'-c',os.environ['FIXTURE_DESCENDANT']], "
    "env=os.environ.copy(),start_new_session=True,stdin=subprocess.DEVNULL)\n"
    "open(os.path.join(d,'descendant-pid'),'w').write(str(p.pid))\n"
    "deadline=time.monotonic()+10\n"
    "while not os.path.exists(os.path.join(d,'descendant-ready')) and time.monotonic()<deadline: "
    "time.sleep(0.005)\n"
    "if not os.path.exists(os.path.join(d,'descendant-ready')): raise SystemExit(4)\n"
)


class ReapDeadlineTest(unittest.TestCase):
    """A deadline is an error only while a pinned fixture process survives."""

    def setUp(self):
        patches = {
            "marked_processes": mock.patch.object(fixture_processes, "marked_processes"),
            "start": mock.patch.object(fixture_processes, "_start_ticks", return_value="101"),
            "state": mock.patch.object(fixture_processes, "_state", return_value="S"),
            "clock": mock.patch.object(fixture_processes.time, "monotonic", side_effect=[0, 10, 10]),
            "sleep": mock.patch.object(fixture_processes.time, "sleep"),
            "own_group": mock.patch.object(fixture_processes.os, "getpgrp", return_value=1),
            "group": mock.patch.object(fixture_processes.os, "getpgid", return_value=2),
            "kill": mock.patch.object(fixture_processes.os, "kill"),
            "killpg": mock.patch.object(fixture_processes.os, "killpg"),
        }
        for name, patch in patches.items():
            setattr(self, name, patch.start())
            self.addCleanup(patch.stop)

    def test_empty_initial_batch_at_deadline_is_a_no_op(self):
        self.marked_processes.return_value = {}
        self.assertEqual(fixture_processes.reap("private-marker"), [])
        self.kill.assert_not_called()
        self.killpg.assert_not_called()
        self.sleep.assert_not_called()

    def test_process_gone_at_deadline_is_not_a_survivor(self):
        self.marked_processes.side_effect = [{101: "101"}, {}]
        self.start.side_effect = ["101", None, None]
        self.assertEqual(fixture_processes.reap("private-marker"), [101])
        self.killpg.assert_called_once_with(2, signal.SIGKILL)
        self.sleep.assert_not_called()

    def test_live_writer_at_deadline_still_raises(self):
        self.marked_processes.return_value = {101: "101"}
        with self.assertRaisesRegex(TimeoutError, r"survived SIGKILL: \[101\]"):
            fixture_processes.reap("private-marker")
        self.killpg.assert_called_once_with(2, signal.SIGKILL)

    def test_pid_reused_before_signal_is_not_killed(self):
        self.marked_processes.side_effect = [{101: "old"}, {}]
        self.assertEqual(fixture_processes.reap("private-marker"), [])
        self.group.assert_not_called()
        self.kill.assert_not_called()
        self.killpg.assert_not_called()

    def test_pid_reused_after_signal_is_not_a_survivor(self):
        self.marked_processes.side_effect = [{101: "101"}, {}]
        self.start.side_effect = ["101", "new", "new"]
        self.assertEqual(fixture_processes.reap("private-marker"), [101])
        self.killpg.assert_called_once_with(2, signal.SIGKILL)

    def test_zombie_at_deadline_cannot_keep_writing(self):
        self.marked_processes.side_effect = [{101: "101"}, {}]
        self.state.return_value = "Z"
        self.assertEqual(fixture_processes.reap("private-marker"), [101])

    def test_callers_group_uses_only_the_pinned_process_signal(self):
        self.marked_processes.side_effect = [{101: "101"}, {}]
        self.group.return_value = 1
        self.start.side_effect = ["101", None, None]
        self.assertEqual(fixture_processes.reap("private-marker"), [101])
        self.kill.assert_called_once_with(101, signal.SIGKILL)
        self.killpg.assert_not_called()

    def test_second_scan_live_child_still_raises_after_first_process_exits(self):
        self.marked_processes.side_effect = [{101: "101"}, {102: "102"}]
        self.clock.side_effect = [0, 1, 1, 10]
        # Pin the first snapshot before its process disappears.
        starts = iter(["101", None, "102", None, "102"])
        self.start.side_effect = lambda pid: next(starts)
        with self.assertRaisesRegex(TimeoutError, r"survived SIGKILL: \[102\]"):
            fixture_processes.reap("private-marker")
        self.assertEqual(self.marked_processes.call_count, 2)
        self.assertEqual(self.killpg.call_count, 2)


class ReapTest(unittest.TestCase):
    def test_cleanup_subprocess_never_selects_its_caller_as_a_writer(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            probe = ("import json,os,sys;sys.path.insert(0,sys.argv[1]);"
                     "import fixture_processes;print(json.dumps(fixture_processes.marked_processes(sys.argv[2])))")
            parent = ("import json,os,subprocess,sys;"
                      "raw=subprocess.check_output([sys.executable,'-c',sys.argv[1],sys.argv[2],sys.argv[3]]);"
                      "print(json.dumps({'parent':os.getpid(),'marked':json.loads(raw)}))")
            result = subprocess.run([sys.executable, "-c", parent, probe,
                str(Path(__file__).resolve().parent), str(root)],
                env=dict(os.environ, FIXTURE_DIR=str(root)), capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            row = json.loads(result.stdout)
            self.assertNotIn(str(row["parent"]), row["marked"])

    def test_third_detached_generation_is_gone_before_directory_cleanup(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / "chain.py"
            script.write_text("import os,subprocess,sys,time\nfrom pathlib import Path\n"
                "root=Path(os.environ['FIXTURE_DIR']);level=int(sys.argv[1])\n"
                "(root/('ready-'+str(level))).write_text(str(os.getpid()))\n"
                "if level<2:\n"
                " while not (root/('release-'+str(level))).exists():time.sleep(.005)\n"
                " subprocess.Popen([sys.executable,__file__,str(level+1)],start_new_session=True)\n"
                "while True:time.sleep(.01)\n")
            parent = subprocess.Popen([sys.executable, str(script), "0"],
                env=dict(os.environ, FIXTURE_DIR=str(root)), start_new_session=True)
            scan = fixture_processes.marked_processes
            passes = 0
            def delayed_scan(marker):
                nonlocal passes
                batch = scan(marker); passes += 1
                if passes <= 2:
                    (root / f"release-{passes-1}").touch()
                    self.assertTrue(self._wait_for(root / f"ready-{passes}"))
                return batch
            try:
                self.assertTrue(self._wait_for(root / "ready-0"))
                with mock.patch.object(fixture_processes, "marked_processes", side_effect=delayed_scan):
                    killed = fixture_processes.reap(str(root))
                last = int((root / "ready-2").read_text())
                self.assertIn(last, killed)
                self.assertEqual(scan(str(root)), {})
            finally:
                fixture_processes.reap(str(root))
                parent.wait(timeout=5)

    def test_install_activation_cleanup_stops_writer_before_removal(self):
        root_dir = Path(__file__).resolve().parents[1]
        script = root_dir / "tools/install/runtime-activation.test.sh"
        prefix = script.read_text().split('\neval "$(python3', 1)[0]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); binary = root / "bin"; binary.mkdir()
            # This assertion shim sees the removal boundary; it does not fake
            # an installer outcome or suppress a failed deletion.
            rm = binary / "rm"
            rm.write_text("#!" + sys.executable + "\nimport json,os,sys\nfrom pathlib import Path\n"
                "root=Path(sys.argv[-1]);row=json.loads((root/'writer.json').read_text())\n"
                "try:\n"
                " fields=Path('/proc',str(row['pid']),'stat').read_text().rsplit(') ',1)[1].split()\n"
                " if fields[19]==row['start'] and fields[0] not in ('Z','X'):\n"
                "  print('fixture writer reached removal while live',file=sys.stderr);raise SystemExit(17)\n"
                "except FileNotFoundError:pass\n"
                "os.execv('/bin/rm',['/bin/rm',*sys.argv[1:]])\n")
            rm.chmod(0o700)
            body = "\npython3 - \"$TMP\" <<'PY'\n" + (
                "import json,os,subprocess,sys,time\nfrom pathlib import Path\n"
                "root=Path(sys.argv[1]);state=root/'home/.local/state/hearting/dispatch';state.mkdir(parents=True)\n"
                "p=subprocess.Popen([sys.executable,'-c'," + repr(_WRITER) + "],"
                "env=dict(os.environ,FIXTURE_DIR=str(state)),start_new_session=True,\n"
                "stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)\n"
                "deadline=time.monotonic()+5\n"
                "while not (state/'ready').exists() and time.monotonic()<deadline:time.sleep(.005)\n"
                "assert (state/'ready').exists()\n"
                "start=Path('/proc',str(p.pid),'stat').read_text().rsplit(') ',1)[1].split()[19]\n"
                "(root/'writer.json').write_text(json.dumps({'pid':p.pid,'start':start}))\n"
                "print('FIXTURE='+str(root),flush=True)\n") + "PY\n"
            try:
                result = subprocess.run(["sh", "-c", prefix + body, str(script)],
                    env=dict(os.environ, TMPDIR=str(root), PATH=str(binary) + os.pathsep + os.environ["PATH"]),
                    capture_output=True, text=True, timeout=20)
                fixture = next(Path(line[8:]) for line in result.stdout.splitlines() if line.startswith("FIXTURE="))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse(fixture.exists())
            finally:
                # All generated temporary directories are inside this test's
                # private root, including when the subprocess fails early.
                import shutil
                for fixture in root.glob("tmp.*"):
                    fixture_processes.reap(str(fixture))
                    if fixture.exists():
                        shutil.rmtree(fixture)

    @staticmethod
    def _wait_for(path, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if path.exists():
                return True
            time.sleep(0.01)
        return path.exists()

    def _spawn(self, root, *, detached=True):
        env = dict(os.environ, FIXTURE_DIR=str(root))
        proc = subprocess.Popen([sys.executable, "-c", _WRITER], env=env,
                                start_new_session=detached, stdin=subprocess.DEVNULL)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        deadline = time.monotonic() + 10
        while not (root / "ready").exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        return proc

    def _spawn_parent(self, root, *, release=None):
        env = dict(os.environ, FIXTURE_DIR=str(root), FIXTURE_DESCENDANT=_DESCENDANT)
        if release is not None:
            env["FIXTURE_RELEASE_PATH"] = str(release)
        return subprocess.Popen([sys.executable, "-c", _PARENT], env=env,
                                start_new_session=True, stdin=subprocess.DEVNULL)

    def test_an_environ_only_writer_is_killed_and_the_dir_removes_cleanly(self):
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        proc = self._spawn(root)
        self.assertNotIn(str(root).encode(), Path(f"/proc/{proc.pid}/cmdline").read_bytes())
        killed = fixture_processes.reap(str(root))
        self.assertIn(proc.pid, killed)
        proc.wait(timeout=5)
        tmp.cleanup()  # raises OSError(ENOTEMPTY) if a writer were still alive
        self.assertFalse(root.exists())

    def test_temporary_directory_settles_writer_before_removal(self):
        temporary = fixture_processes.TemporaryDirectory()
        root = Path(temporary.name)
        proc = self._spawn(root)
        rmtree = shutil.rmtree

        def remove(directory):
            self.assertIsNotNone(proc.poll(), "fixture writer is live at directory removal")
            rmtree(directory)

        try:
            with mock.patch.object(fixture_processes.shutil, "rmtree", side_effect=remove):
                temporary.cleanup()
            self.assertFalse(root.exists())
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
            temporary.cleanup()

    def test_temporary_directory_preserves_root_if_writers_do_not_settle(self):
        with tempfile.TemporaryDirectory() as parent:
            temporary = fixture_processes.TemporaryDirectory(dir=parent)
            with mock.patch.object(fixture_processes, "reap", side_effect=TimeoutError):
                with self.assertRaises(TimeoutError):
                    temporary.cleanup()
            self.assertTrue(Path(temporary.name).is_dir())

    def test_a_marked_child_in_the_callers_group_is_killed_without_killing_the_caller(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            proc = self._spawn(root, detached=False)
            self.assertEqual(os.getpgid(proc.pid), os.getpgrp())
            self.assertEqual(fixture_processes.reap(str(root)), [proc.pid])
            self.assertEqual(proc.wait(timeout=5), -signal.SIGKILL)

    def test_detached_grandchild_is_gone_before_fixture_directory_removal(self):
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        parent = self._spawn_parent(root)
        try:
            self.assertTrue(self._wait_for(root / "descendant-ready"), "detached grandchild did not start")
            child_pid = int((root / "descendant-ready").read_text())
            child_start = fixture_processes._start_ticks(child_pid)
            self.assertIsNotNone(child_start)
            self.assertNotIn(str(root).encode(), Path(f"/proc/{child_pid}/cmdline").read_bytes())
            self.assertEqual(parent.wait(timeout=5), 0)

            killed = fixture_processes.reap(str(root))

            self.assertIn(child_pid, killed)
            self.assertTrue(fixture_processes._gone(child_pid, child_start))
            self.assertEqual(fixture_processes.marked_processes(str(root)), {})
            tmp.cleanup()
            self.assertFalse(root.exists())
        finally:
            if parent.poll() is None:
                parent.kill()
                parent.wait(timeout=5)
            fixture_processes.reap(str(root))
            if root.exists():
                tmp.cleanup()

    def test_second_scan_reaps_a_detached_descendant_created_after_first_snapshot(self):
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        release = root / "release-parent"
        parent = self._spawn_parent(root, release=release)
        original_scan = fixture_processes.marked_processes
        first_snapshot = {}
        descendant = {}
        scans = 0

        def delayed_scan(marker):
            nonlocal scans
            batch = original_scan(marker)
            scans += 1
            if scans == 1:
                first_snapshot.update(batch)
                release.touch()
                self.assertTrue(self._wait_for(root / "descendant-ready"),
                                "delayed descendant did not cross the barrier")
                child_pid = int((root / "descendant-ready").read_text())
                child_start = fixture_processes._start_ticks(child_pid)
                self.assertIsNotNone(child_start)
                descendant.update(pid=child_pid, start=child_start)
                self.assertEqual(parent.wait(timeout=5), 0)
            return batch

        try:
            with mock.patch.object(fixture_processes, "marked_processes", side_effect=delayed_scan):
                killed = fixture_processes.reap(str(root))

            child_pid = descendant["pid"]
            self.assertIn(parent.pid, first_snapshot)
            self.assertNotIn(child_pid, first_snapshot)
            self.assertGreaterEqual(scans, 2)
            self.assertIn(child_pid, killed)
            self.assertTrue(fixture_processes._gone(child_pid, descendant["start"]))
            self.assertEqual(original_scan(str(root)), {})
            tmp.cleanup()
            self.assertFalse(root.exists())
        finally:
            if parent.poll() is None:
                parent.kill()
                parent.wait(timeout=5)
            fixture_processes.reap(str(root))
            if root.exists():
                tmp.cleanup()

    def test_reap_does_not_kill_a_writer_owned_by_another_fixture_root(self):
        first_tmp = tempfile.TemporaryDirectory()
        second_tmp = tempfile.TemporaryDirectory()
        first_root, second_root = Path(first_tmp.name), Path(second_tmp.name)
        first = self._spawn(first_root)
        second = self._spawn(second_root)
        second_start = fixture_processes._start_ticks(second.pid)
        try:
            self.assertTrue((first_root / "ready").exists())
            self.assertTrue((second_root / "ready").exists())
            killed = fixture_processes.reap(str(first_root))
            self.assertIn(first.pid, killed)
            self.assertNotIn(second.pid, killed)
            self.assertFalse(fixture_processes._gone(second.pid, second_start))
            self.assertIn(second.pid, fixture_processes.marked_processes(str(second_root)))
            self.assertEqual(first.wait(timeout=5), -signal.SIGKILL)
            self.assertIn(second.pid, fixture_processes.reap(str(second_root)))
            self.assertEqual(second.wait(timeout=5), -signal.SIGKILL)
        finally:
            for proc, root in ((first, first_root), (second, second_root)):
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                fixture_processes.reap(str(root))
            first_tmp.cleanup()
            second_tmp.cleanup()

    def test_nothing_marked_is_a_no_op(self):
        with tempfile.TemporaryDirectory() as name:
            self.assertEqual(fixture_processes.reap(name), [])


class UniqueAttemptIdTest(unittest.TestCase):
    def test_same_name_is_stable_within_a_run_and_differs_between_runs(self):
        first = fixture_processes.unique_attempt_id("att-watcher-owner")
        self.assertEqual(first, fixture_processes.unique_attempt_id("att-watcher-owner"))
        self.assertTrue(first.startswith("att-watcher-owner-"))
        self.assertNotEqual(first, fixture_processes.unique_attempt_id("att-other"))
        probe = ("import sys;sys.path.insert(0,sys.argv[1]);import fixture_processes;"
                 "print(fixture_processes.unique_attempt_id('att-watcher-owner'))")
        other = subprocess.run([sys.executable, "-c", probe, str(Path(__file__).resolve().parent)],
                               capture_output=True, text=True, check=True).stdout.strip()
        self.assertNotEqual(first, other)


class ShortTemporaryDirectoryTest(unittest.TestCase):
    """Making a window test's folder removes the unused ones killed runs left beside it."""

    def _folder(self, parent, name, hours):
        folder = parent / name
        (folder / "home").mkdir(parents=True)
        (folder / "home/state").write_text("x")
        changed = time.time() - hours * 3600
        for path in (folder / "home/state", folder / "home", folder):
            os.utime(path, (changed, changed))
        return folder

    def test_only_a_quiet_unused_folder_of_the_same_prefix_goes(self):
        with tempfile.TemporaryDirectory() as name:
            parent = Path(name)
            left = self._folder(parent, "ari-aaaaaaaa", 48)
            recent = self._folder(parent, "ari-bbbbbbbb", 2)
            written = self._folder(parent, "ari-cccccccc", 48)
            (written / "home/state").write_text("later")  # the folder itself still looks old
            os.utime(written / "home", (time.time() - 48 * 3600,) * 2)
            other = self._folder(parent, "hsp-aaaaaaaa", 48)
            named_by_hand = self._folder(parent, "ari-my-notes", 48)
            target = self._folder(parent, "elsewhere", 48)
            link = parent / "ari-dddddddd"
            link.symlink_to(target)
            held = {how: self._folder(parent, "ari-" + how * 8, 48) for how in "efgh"}
            code = "import sys,time;f=%s;print('ready',flush=True);time.sleep(60)"
            plain = [sys.executable, "-c", code % "0"]
            for argv, options in (
                    (plain, {"cwd": held["e"] / "home"}),
                    (plain, {"env": dict(os.environ, FIXTURE_DIR=str(held["f"]))}),
                    ([*plain, str(held["g"])], {}),
                    ([sys.executable, "-c", code % "open(sys.stdin.readline().strip())"], {})):
                proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, **options)
                self.addCleanup(proc.communicate)
                self.addCleanup(proc.kill)
                if not options and argv[-1] != str(held["g"]):
                    proc.stdin.write(str(held["h"] / "home/state") + "\n")
                    proc.stdin.flush()
                self.assertEqual(proc.stdout.readline(), "ready\n")

            made = fixture_processes.short_temporary_directory("ari-", parent=name)
            self.addCleanup(made.cleanup)

            self.assertFalse(left.exists())
            for kept in (recent, written, other, named_by_hand, link, target / "home/state", *held.values()):
                self.assertTrue(kept.exists(), kept)
            self.assertEqual(Path(made.name).parent, parent)
            self.assertTrue(Path(made.name).is_dir())

    def test_without_a_process_table_nothing_goes(self):
        with tempfile.TemporaryDirectory() as name:
            left = self._folder(Path(name), "ari-aaaaaaaa", 48)
            with mock.patch.object(fixture_processes.os, "listdir", side_effect=FileNotFoundError):
                fixture_processes.short_temporary_directory("ari-", parent=name).cleanup()
            self.assertTrue(left.exists())

    def test_every_window_test_makes_its_folder_here(self):
        class Asked(Exception):
            pass

        utilities = Path(__file__).resolve().parents[1] / "utilities"
        for file, case, prefix in (
                ("session_shell_pty.test.py", "SessionShellPTYTest", "hearting-shell-loop-"),
                ("session_shell_popup.test.py", "SessionShellPopupTest", "hsp-"),
                ("session_shell_route_popup_first_1118.test.py", "RoutePopupFirstTest", "hrpf-"),
                ("fixtures/session_shell_rig.py", "AnswerReachesIdleShellTest", "ari-")):
            with self.subTest(file=file), mock.patch.object(sys, "path", list(sys.path)), \
                    mock.patch.object(shutil, "which", return_value="/bin/true"), \
                    mock.patch.object(fixture_processes, "short_temporary_directory", side_effect=Asked) as make:
                spec = importlib.util.spec_from_file_location("window_test_folder", utilities / file)
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                with self.assertRaises(Asked):
                    getattr(module, case).setUpClass()
                make.assert_called_once_with(prefix)


if __name__ == "__main__":
    unittest.main()
