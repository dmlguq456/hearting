#!/usr/bin/env python3
"""Release pruning reads macOS processes the way it reads Linux `/proc` (2026-12-10).

On a Mac every update kept every old release and its pycache (`proc-unreadable`):
there is no `/proc`, so the live-process scan could never prove a release unused.
The scan now reads the same facts -- environment, argv, cwd, executable, open
files -- through libproc (`utilities/process_row.py`) and judges them with the
one Linux verdict. The macOS side runs here on readings laid out at the offsets
measured on a Mac (MACOS-FACTS-1209); the Linux side runs the same table on real
processes. Tests marked "failed before the fix" fail on the code before it.
"""

from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import contextlib
import ctypes
import fcntl
import io
from pathlib import Path
import shutil
import stat
import struct
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "utilities"))
import distribution  # noqa: E402
import fixture_env  # noqa: E402
import process_row  # noqa: E402

UID = os.getuid()
START = 1796801414  # a pbi_start_tvsec measured on the Mac
WAIT = "import sys; print('ready', flush=True); sys.stdin.readline()"


def bsdinfo(pid: int, uid: int, start: int) -> bytes:
    """PROC_PIDTBSDINFO at the measured offsets: pid 12, uid 20, start 120."""
    raw = bytearray(136)
    struct.pack_into("=I", raw, 4, 3)
    struct.pack_into("=III", raw, 12, pid, 1, uid)
    struct.pack_into("=II", raw, 108, 0xFFFFFFFF, 0)
    struct.pack_into("=QQ", raw, 120, start, 0)
    return bytes(raw)


def at(size: int, offset: int, path: str, mode: int | None = None) -> bytes:
    raw = bytearray(size)
    encoded = path.encode()
    raw[offset:offset + len(encoded)] = encoded
    if mode is not None:
        struct.pack_into("=H", raw, 28, mode)
    return bytes(raw)


class Process:
    """One process as libproc answers for it.

    `read`: "all"; "identity" (its owner reads, nothing else does: a same-user
    process that cannot be inspected, or one that ended after its first read);
    "none" (nothing reads: another user's process, measured, or one already gone).
    `withheld`: macOS gives argv but not the environment, as for its platform
    binaries (`/bin/zsh`, `/bin/sleep`, `ssh`: 402 of 454 own processes, 12-10).
    `stalled`: "cwd" or "files" -- that libproc read waits on a network mount
    that stopped answering (`FakeLibproc.answered`).
    """

    def __init__(self, *, argv=(b"python3",), env=(), cwd=None, exe=None, files=(),
                 uid=UID, start=START, read="all", withheld=False, stalled=None):
        self.argv, self.env, self.cwd, self.exe = list(argv), list(env), cwd, exe
        self.files, self.uid, self.start, self.read = list(files), uid, start, read
        self.withheld, self.stalled = withheld, stalled


class FakeLibproc:
    """libproc and sysctl as `process_row` calls them through ctypes."""

    def __init__(self, processes: dict[int, Process], listed: bool = True, estimate=None):
        self.processes, self.listed, self.estimate = processes, listed, estimate
        self.answered, self.stalls = threading.Event(), []

    def _stall(self, pid, process, read):
        if process.stalled == read:
            self.stalls.append((pid, read))
            self.answered.wait(10)

    def _process(self, pid, identity=False):
        process = self.processes.get(ctypes.c_int(pid).value)  # a pid_t, as ctypes passes it
        if process is None or process.read == "none" or (
                process.read == "identity" and not identity):
            return None
        return process

    @staticmethod
    def _copy(buffer, raw: bytes, size: int) -> int:
        raw = raw[:size]
        ctypes.memmove(buffer, raw, len(raw))
        return len(raw)

    def proc_listallpids(self, buffer, size):
        if not self.listed:
            return 0
        pids = sorted(self.processes)
        if buffer is None:
            return len(pids) + 19 if self.estimate is None else self.estimate
        fit = pids[:size // ctypes.sizeof(ctypes.c_int)]
        for index, pid in enumerate(fit):
            buffer[index] = pid
        return len(fit)

    def proc_pidinfo(self, pid, flavor, _arg, buffer, size):
        process = self._process(pid, identity=flavor == 3)
        if process is None:
            return 0
        if flavor == 3:
            raw = bsdinfo(pid, process.uid, process.start)
        elif flavor == 9 and process.cwd:
            self._stall(pid, process, "cwd")
            raw = at(2352, 152, process.cwd)
        elif flavor == 1:
            raw = b"".join(struct.pack("=iI", fd, kind) for fd, kind, _path, _mode in process.files)
        else:
            return 0
        return self._copy(buffer, raw, size)

    def proc_pidpath(self, pid, buffer, size):
        process = self._process(pid)
        if process is None or not process.exe:
            return 0
        return self._copy(buffer, process.exe.encode(), size)

    def proc_pidfdinfo(self, pid, fd, flavor, buffer, size):
        process = self._process(pid)
        found = [entry for entry in (process.files if process else ()) if entry[0] == fd]
        if not found or flavor != 2 or found[0][1] != 1:
            return 0
        self._stall(pid, process, "files")
        return self._copy(buffer, at(1200, 176, found[0][2], found[0][3]), size)

    def sysctl(self, mib, _count, old, size, _new, _new_size):
        process = self._process(mib[2])
        if process is None or (mib[0], mib[1]) != (1, 49):
            return -1
        raw = (struct.pack("=i", len(process.argv)) + b"/usr/bin/python3\0" + b"\0" * 7
               + b"".join(word + b"\0" for word in process.argv)
               + b"".join(entry + b"\0" for entry in ([] if process.withheld else process.env))
               + b"\0" + b"ptr_munge=\0")
        if old is None:
            size._obj.value = len(raw) + 64
        else:
            ctypes.memmove(old, raw, len(raw))
            size._obj.value = len(raw)
        return 0


@contextlib.contextmanager
def as_macos(processes: dict[int, Process], *, listed: bool = True, reader=process_row):
    """Scan as macOS: libproc answers from `processes`, and there is no `/proc`."""
    fake = FakeLibproc(processes, listed)
    with _macos_patches(fake, reader):
        try:
            yield fake
        finally:
            # A stalled read answers when the scene ends. Its thread finishes the
            # process's other reads against this scene, not the next one.
            fake.answered.set()
            if fake.stalls:
                time.sleep(0.2)


@contextlib.contextmanager
def _macos_patches(fake, reader):
    real_iterdir = Path.iterdir

    def iterdir(path):
        if path == Path("/proc") or Path("/proc") in path.parents:
            raise FileNotFoundError(2, "No such file or directory", str(path))
        return real_iterdir(path)

    with mock.patch.dict(process_row._native, {"proc": fake, "c": fake}), \
            mock.patch.object(sys, "platform", "darwin"), \
            mock.patch.object(Path, "iterdir", iterdir), \
            mock.patch.object(distribution, "_process_row_module", return_value=reader,
                              create=True), \
            mock.patch.object(distribution, "_UNANSWERED_PATHS", set(), create=True), \
            mock.patch.object(distribution, "_PATH_WORKER", [], create=True):
        yield fake


@contextlib.contextmanager
def unanswered(prefix: str, *, within: float = 0.3, stall: float = 10.0):
    """`os.path.realpath` of paths under `prefix` does not answer for `stall` seconds.

    A stalled network mount; the scan's bound is shortened to `within`. Yields the
    list of paths asked. Leaving the block lets the stalled calls answer.
    """
    real_realpath = os.path.realpath
    answered, asked = threading.Event(), []

    def realpath(path, *args, **kwargs):
        if os.fspath(path).startswith(prefix):
            asked.append(os.fspath(path))
            answered.wait(stall)
        return real_realpath(path, *args, **kwargs)

    try:
        with mock.patch.object(os.path, "realpath", realpath), \
                mock.patch.object(distribution, "_PATH_ANSWER_SECONDS", within, create=True):
            yield asked
    finally:
        answered.set()


class ReleaseLivenessTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        environment = fixture_env.patched_environment(
            self.base / "fixture", Path(__file__).resolve().parents[2],
            base={"PATH": os.environ.get("PATH", "")})
        environment.__enter__()
        self.addCleanup(environment.__exit__, None, None, None)
        self.data = distribution.data_root()
        self.releases = self.data / "releases"
        self.old, self.new = self.releases / "v1.0.0", self.releases / "v1.1.0"
        for release in (self.old, self.new):
            (release / "utilities").mkdir(parents=True)
        (self.data / "current").symlink_to(self.new, target_is_directory=True)
        self.pid = 4242

    def held(self, processes, release=None, **options):
        with as_macos(processes, **options):
            return distribution._release_held_by_live_process(release or self.old)

    def naming(self, path: Path) -> dict[str, Process]:
        """One process per source, each naming `path` only there."""
        real = str(path)
        return {
            "environment": Process(env=[b"AGENT_HOME=" + real.encode()]),
            "argv": Process(argv=[b"python3", b"-c", b"pass", (real + "/notes").encode()]),
            "cwd": Process(cwd=real + "/utilities"),
            "executable": Process(exe=real + "/bin/tool"),
            "open file": Process(files=[(7, 1, real + "/.dispatch/jobs.log.lock", stat.S_IFREG)]),
            "cwd through the data volume": Process(cwd="/System/Volumes/Data" + real),
        }

    # -- the table, on macOS -------------------------------------------------
    def test_a_process_naming_the_release_keeps_it(self):
        # Failed before the fix: (True, "proc-unreadable") for every release.
        for source, process in self.naming(self.old).items():
            with self.subTest(source):
                self.assertEqual(self.held({self.pid: process}),
                                 (True, f"live-process:{self.pid}"))

    def test_with_no_process_naming_it_the_release_goes(self):
        # Failed before the fix: (True, "proc-unreadable").
        bystander = Process(argv=[b"python3", b"-c", b"pass"], env=[b"HOME=/Users/someone"],
                            cwd=str(self.base), exe="/usr/bin/python3",
                            files=[(0, 6, "", 0), (3, 1, "/dev/null", stat.S_IFCHR),
                                   (4, 1, str(self.new / "notes"), stat.S_IFREG)])
        self.assertEqual(self.held({self.pid: bystander, self.pid + 1: Process()}), (False, ""))

    def test_a_process_list_that_cannot_be_read_keeps_it(self):
        self.assertEqual(self.held({}, listed=False), (True, "proc-unreadable"))
        self.assertEqual(self.held({}, reader=None), (True, "proc-unreadable"))

    def test_another_users_process_is_skipped(self):
        # Failed before the fix. Measured: libproc reads nothing of another
        # user's process (pid 1 too); one that did read is skipped by its uid.
        named = [b"AGENT_HOME=" + str(self.old).encode()]
        self.assertEqual(self.held({1: Process(uid=0, env=named, read="none"),
                                    self.pid: Process(uid=UID + 1, env=named)}), (False, ""))

    def test_a_pid_gone_before_it_was_read_is_skipped(self):
        # Failed before the fix.
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.assertEqual(self.held({self.pid: Process(
                env=[b"AGENT_HOME=" + str(self.old).encode()], read="none")}), (False, ""))
        self.assertEqual(stderr.getvalue(), "")

    def test_a_same_user_process_that_cannot_be_read_is_counted_not_held(self):
        # Failed before the fix. Linux counts the same case (`(sd-pam)`).
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.assertEqual(self.held({self.pid: Process(read="identity")}), (False, ""))
        self.assertIn("1 own process(es) could not be inspected", stderr.getvalue())

    def test_only_the_scanners_exact_lock_descriptor_is_excluded(self):
        # Failed before the fix.
        jobs = self.old / ".dispatch" / "jobs.log"
        jobs.parent.mkdir(parents=True)
        lock = f"{jobs}.lock"
        with distribution._registry_lock(jobs):
            (owned,) = distribution._registry_lock_owned_fds()
            own = {os.getpid(): Process(files=[(owned, 1, lock, stat.S_IFREG)])}
            self.assertEqual(self.held(own), (False, ""))
            second = os.open(lock, os.O_RDONLY)
            try:
                own[os.getpid()].files.append((second, 1, lock, stat.S_IFREG))
                self.assertEqual(self.held(own), (True, f"live-process:{os.getpid()}"))
            finally:
                os.close(second)

    def test_a_process_started_through_current_is_placed_by_its_start_time(self):
        # Failed before the fix. The start is libproc's whole seconds since the epoch.
        moved = distribution._pointer_moved_at(self.data / "current")
        later = int(moved + distribution._POINTER_ROTATION_MARGIN_SECONDS) + 2
        argv = [b"python3", str(self.data / "current" / "utilities" / "runner.py").encode()]
        self.assertEqual(self.held({self.pid: Process(argv=argv, start=later)}), (False, ""))
        self.assertEqual(self.held({self.pid: Process(argv=argv, start=int(moved) - 600)}),
                         (True, f"live-process:{self.pid}:unsealed-projection"))

    def test_a_descriptor_on_a_release_directory_places_the_process(self):
        # Failed before the fix. The mode read from the descriptor says it is a directory.
        argv = [b"python3", str(self.data / "current" / "utilities" / "runner.py").encode()]
        for mode, expected in ((stat.S_IFDIR, (False, "")),
                               (stat.S_IFREG, (True, f"live-process:{self.pid}:unsealed-projection"))):
            with self.subTest(mode=stat.filemode(mode)):
                process = Process(argv=argv, start=1, files=[(9, 1, str(self.new), mode)])
                self.assertEqual(self.held({self.pid: process}), expected)

    def test_orphan_pycache_follows_the_same_table(self):
        # Failed before the fix: every orphan cache was retained (proc-unreadable).
        gone = self.releases / "v0.9.0"
        cache = distribution._release_pycache_path(gone)
        cases = [(f"named in its {source}", {self.pid: process}, True)
                 for source, process in self.naming(gone).items()]
        cases += [("named by no process", {self.pid: Process()}, False),
                  ("another user's process", {1: Process(uid=0, read="none", env=[
                      b"AGENT_HOME=" + str(gone).encode()])}, False),
                  ("a same-user process that cannot be read", {self.pid: Process(read="identity")}, False)]
        for name, processes, kept in cases:
            with self.subTest(name):
                (cache / "utilities").mkdir(parents=True, exist_ok=True)
                with as_macos(processes), contextlib.redirect_stderr(io.StringIO()) as stderr:
                    distribution._cleanup_orphan_release_pycache(self.releases, set(), [], ([], ""))
                self.assertEqual(cache.exists(), kept, stderr.getvalue())
                if kept:
                    self.assertIn(f"live process refers to it (live-process:{self.pid})",
                                  stderr.getvalue())
        (cache / "utilities").mkdir(parents=True, exist_ok=True)
        with as_macos({}, listed=False), contextlib.redirect_stderr(io.StringIO()) as stderr:
            distribution._cleanup_orphan_release_pycache(self.releases, set(), [], ([], ""))
        self.assertTrue(cache.exists())
        self.assertIn("(proc-unreadable)", stderr.getvalue())

    # -- what macOS does not show -------------------------------------------
    def test_a_process_whose_environment_macos_withholds_is_judged_by_its_other_facts(self):
        # Pins present behaviour (12-10, fix1): argv, cwd and open files still place it,
        # and an empty environment is a reading, not an unreadable process.
        real = str(self.old)
        cases = {
            "argv": Process(argv=[b"/bin/sh", (real + "/hooks/run.sh").encode()], withheld=True),
            "cwd": Process(argv=[b"/bin/zsh"], cwd=real + "/utilities", withheld=True),
            "open file": Process(argv=[b"/bin/sleep", b"60"], withheld=True,
                                 files=[(5, 1, real + "/notes", stat.S_IFREG)]),
        }
        for source, process in cases.items():
            with self.subTest(source), contextlib.redirect_stderr(io.StringIO()) as stderr:
                self.assertEqual(self.held({self.pid: process}),
                                 (True, f"live-process:{self.pid}"))
                self.assertNotIn("could not be inspected", stderr.getvalue())

    def test_known_limit_a_release_named_only_in_a_withheld_environment_is_not_seen(self):
        # Pins a known limit (12-10, fix1), not a goal: `AGENT_HOME` given to `/bin/sleep`
        # reads as no environment on macOS, so nothing names the release. On Linux the
        # same process holds it (the Linux table above).
        sleeper = Process(argv=[b"/bin/sleep", b"600"], withheld=True,
                          env=[b"AGENT_HOME=" + str(self.old).encode()])
        with contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(self.held({self.pid: sleeper}), (False, ""))
        self.assertEqual(stderr.getvalue(), "")

    # -- an argv path that does not answer (a stalled network mount) -----------
    def test_an_unanswered_argv_path_keeps_the_release_and_is_asked_once(self):
        # Failed before the fix: the scan waited as long as the path did, once per release.
        stalled = Process(argv=[b"/bin/zsh", b"/stalled/nas/project/run.sh"])
        with unanswered("/stalled/") as asked, as_macos({self.pid: stalled}):  # one update
            began = time.monotonic()
            verdicts = [distribution._release_held_by_live_process(release)
                        for release in (self.old, self.old, self.new)]
            took = time.monotonic() - began
        self.assertEqual(verdicts, [(True, f"live-process:{self.pid}:path-unanswered")] * 3)
        self.assertLess(took, 3)
        self.assertEqual(asked, ["/stalled/nas/project/run.sh"])

    def test_answering_paths_are_judged_as_before_beside_an_unanswered_one(self):
        # Passes before and after the fix: only a path that does not answer is bounded.
        local = Process(argv=[b"/bin/zsh", str(self.base / "project" / "run.sh").encode()])
        named = Process(argv=[b"python3", (str(self.old) + "/notes").encode()])
        with unanswered("/stalled/"):
            self.assertEqual(self.held({self.pid: local}), (False, ""))
            self.assertEqual(self.held({self.pid: local, self.pid + 1: named}),
                             (True, f"live-process:{self.pid + 1}"))

    def _older_releases(self) -> list[Path]:
        """Two releases older than `old`: the prune candidates (the two newest always stay)."""
        older = []
        for order, name in enumerate(("v0.8.0", "v0.9.0")):
            release = self.releases / name
            (release / "utilities").mkdir(parents=True, exist_ok=True)
            os.utime(release, (1_700_000_000 + order,) * 2)
            older.append(release)
        os.utime(self.old, (1_700_000_010,) * 2)
        return older

    def _prune_as_an_update(self, processes) -> tuple[float, str, list]:
        """Prune inside the distribution lock, as an update does: (seconds, stderr, stalls)."""
        with as_macos(processes) as fake, contextlib.redirect_stderr(io.StringIO()) as stderr:
            began = time.monotonic()
            with distribution._distribution_lock():
                distribution._cleanup_releases({self.new})
            took = time.monotonic() - began
            # Still inside the scene, so a stalled read still has not answered.
            for lock in (distribution.state_root() / "distribution.lock",
                         distribution.stable_state_root(os.environ) / "jobs.log.lock"):
                with open(lock, "a+b") as handle:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)  # raises if held
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            return took, stderr.getvalue(), list(fake.stalls)

    def test_pruning_does_not_hold_its_locks_on_an_unanswered_path(self):
        # Failed before the fix: about the stall times the releases, every lock held.
        older = self._older_releases()
        stalled = Process(argv=[b"/bin/zsh", b"/stalled/nas/project/run.sh"])
        with unanswered("/stalled/") as asked:
            took, stderr, _stalls = self._prune_as_an_update({self.pid: stalled})
        self.assertLess(took, 3)
        self.assertEqual(len(asked), 1)
        self.assertTrue(all(release.is_dir() for release in (*older, self.old, self.new)))
        # The two newest stay as always; each older one is kept for the unanswered path.
        self.assertEqual(stderr.count(f"(live-process:{self.pid}:path-unanswered)"), 2)

    def test_a_libproc_path_read_that_does_not_answer_keeps_the_release(self):
        # Failed before the fix (review 2026-12-11, 🟡1): libproc stats the cwd and each
        # open file, so a process working on a stalled mount held the update and its locks.
        older = self._older_releases()
        work = str(self.base / "nas" / "project")
        cases = {
            "cwd": Process(argv=[b"/bin/zsh"], cwd=work, stalled="cwd"),
            "open file": Process(argv=[b"/bin/sleep", b"600"], stalled="files",
                                 files=[(5, 1, work + "/notes", stat.S_IFREG)]),
        }
        for read, process in cases.items():
            with self.subTest(read), \
                    mock.patch.object(distribution, "_PATH_ANSWER_SECONDS", 0.3, create=True):
                took, stderr, stalls = self._prune_as_an_update({self.pid: process})
                self.assertLess(took, 3)
                self.assertEqual(len(stalls), 1)  # that pid is not asked again in the update
                self.assertTrue(all(release.is_dir() for release in (*older, self.old, self.new)))
                self.assertEqual(stderr.count(f"(live-process:{self.pid}:path-unanswered)"), 2)

    def test_following_a_projected_path_that_does_not_answer_keeps_the_release(self):
        # Failed before the fix (review 2026-12-11, 🟡4): the argv path answered, then
        # following it to `current` stalled.
        older = self._older_releases()
        argv = [b"python3", str(self.data / "current" / "utilities" / "runner.py").encode()]
        answered, asked = threading.Event(), []
        real_moved_at = distribution._pointer_moved_at

        def moved_at(pointer):
            asked.append(str(pointer))
            answered.wait(10)
            return real_moved_at(pointer)

        try:
            with mock.patch.object(distribution, "_pointer_moved_at", moved_at), \
                    mock.patch.object(distribution, "_PATH_ANSWER_SECONDS", 0.3, create=True):
                took, stderr, _stalls = self._prune_as_an_update(
                    {self.pid: Process(argv=argv, start=1)})
        finally:
            answered.set()
        self.assertLess(took, 3)
        self.assertEqual(len(asked), 1)
        self.assertTrue(all(release.is_dir() for release in (*older, self.old, self.new)))
        self.assertEqual(stderr.count(f"(live-process:{self.pid}:path-unanswered)"), 2)

    # -- the same table, on Linux ---------------------------------------------
    def _started(self, argv, **options):
        process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, **options)
        self.addCleanup(self._stop, process)
        self.assertEqual(process.stdout.readline().strip(), b"ready")
        return process

    @staticmethod
    def _stop(process) -> None:
        if process.poll() is None:
            try:
                process.communicate(b"\n", timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux /proc")
    def test_linux_reads_the_same_table_from_proc(self):
        # Passes before and after the fix: the Linux reading did not change.
        real = str(self.old)
        environment = {"PATH": os.environ.get("PATH", "")}
        # The copy keeps the name `sleep`: a multi-call coreutils picks its
        # program by that name (CI: "coreutils: unknown program 'sleeper'").
        sleeper = self.old / "bin" / "sleep"
        sleeper.parent.mkdir()
        shutil.copy2(shutil.which("sleep"), sleeper)
        opener = ("import sys; handle = open(sys.stdin.readline().strip()); "
                  "print('ready', flush=True); sys.stdin.readline()")
        cases = {
            "environment": lambda: self._started([sys.executable, "-c", WAIT],
                                                 env={**environment, "AGENT_HOME": real}),
            "argv": lambda: self._started([sys.executable, "-c", WAIT, real + "/notes"],
                                          env=environment),
            "cwd": lambda: self._started([sys.executable, "-c", WAIT], env=environment,
                                         cwd=self.old / "utilities"),
        }
        for source, start in cases.items():
            with self.subTest(source):
                process = start()
                self.assertEqual(distribution._release_held_by_live_process(self.old),
                                 (True, f"live-process:{process.pid}"))
                self._stop(process)
        with self.subTest("executable"):
            # argv names no path: only the executable is in the release.
            process = subprocess.Popen(["sleep", "60"], executable=sleeper, env=environment,
                                       stdin=subprocess.DEVNULL)
            self.addCleanup(lambda: (process.kill(), process.wait()))
            for _ in range(200):  # until exec has replaced the forked image
                if os.path.realpath(f"/proc/{process.pid}/exe") == str(sleeper):
                    break
                time.sleep(0.01)
            self.assertIsNone(process.poll(), "the copied sleep ended before the scan")
            self.assertEqual(distribution._release_held_by_live_process(self.old),
                             (True, f"live-process:{process.pid}"))
            process.kill()
            process.wait()
        with self.subTest("open file"):
            target = self.old / "notes"
            target.write_text("x")
            process = subprocess.Popen([sys.executable, "-c", opener], env=environment,
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            self.addCleanup(self._stop, process)
            process.stdin.write(f"{target}\n".encode())
            process.stdin.flush()
            self.assertEqual(process.stdout.readline().strip(), b"ready")
            self.assertEqual(distribution._release_held_by_live_process(self.old),
                             (True, f"live-process:{process.pid}"))
            self._stop(process)
        with self.subTest("named by no process"):
            self._started([sys.executable, "-c", WAIT], env=environment)
            self.assertEqual(distribution._release_held_by_live_process(self.old), (False, ""))
        with self.subTest("a process list that cannot be read"):
            real_iterdir = Path.iterdir

            def iterdir(path):
                if path == Path("/proc"):
                    raise PermissionError(13, "Permission denied", str(path))
                return real_iterdir(path)

            with mock.patch.object(Path, "iterdir", iterdir):
                self.assertEqual(distribution._release_held_by_live_process(self.old),
                                 (True, "proc-unreadable"))

    # -- where the macOS readings come from -----------------------------------
    def test_the_reader_is_the_release_own_process_row(self):
        # Failed before the fix (no loader).
        loaded = distribution._process_row_module.__wrapped__()
        self.assertTrue(callable(loaded.open_files))
        with mock.patch.object(distribution, "__file__", str(self.base / "hearting-bootstrap" / "distribution.py")):
            # install.sh's standalone copy has no release beside it: macOS keeps every release.
            self.assertIsNone(distribution._process_row_module.__wrapped__())

    def test_process_row_reads_paths_on_macos(self):
        # Failed before the fix (no such readers).
        many = {pid: Process() for pid in range(100, 300)}
        many[100] = Process(cwd="/Users/someone/work", exe="/usr/bin/python3", files=[
            (0, 6, "", 0), (3, 1, "/Users/someone/work", stat.S_IFDIR),
            (4, 1, "/Users/someone/work/notes", stat.S_IFREG)])
        with as_macos(many) as fake:
            fake.estimate = 1  # an estimate below the real count: the list grows until it fits
            self.assertEqual(process_row.pids(), list(range(100, 300)))
            self.assertEqual(process_row.cwd(100), "/Users/someone/work")
            self.assertEqual(process_row.executable(100), "/usr/bin/python3")
            self.assertEqual(process_row.open_files(100), [
                (3, "/Users/someone/work", True), (4, "/Users/someone/work/notes", False)])
            self.assertEqual((process_row.cwd(101), process_row.open_files(101)), (None, None))
            self.assertIsNone(process_row.executable(999))
            # A number past pid_t is no pid: ctypes would cut it to pid 100.
            for read in (process_row.cwd, process_row.executable, process_row.open_files):
                with self.subTest(read.__name__):
                    self.assertIsNone(read(2**32 + 100))

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux /proc")
    def test_process_row_reads_paths_on_linux(self):
        # Failed before the fix (no such readers).
        directory = os.open(self.base, os.O_RDONLY)
        self.addCleanup(os.close, directory)
        pid = os.getpid()
        self.assertIn(pid, process_row.pids())
        self.assertEqual(process_row.cwd(pid), os.getcwd())
        self.assertEqual(process_row.executable(pid), os.path.realpath(sys.executable))
        self.assertIn((directory, str(self.base), True), process_row.open_files(pid))


if __name__ == "__main__":
    unittest.main()
