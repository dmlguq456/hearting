#!/usr/bin/env python3
"""Unit tests for interactive/pass-through Codex launcher routing."""

from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock


MODULE_PATH = Path(__file__).with_name("codex-launcher.py")
SPEC = importlib.util.spec_from_file_location("codex_launcher_runtime", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
launcher = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(launcher)


# Every AGENT_* switch this launcher reads. A dispatched worker runs with these set
# in its real environment, and every fixture below patches os.environ with
# `clear=False`, so without this scrub an ambient value silently decides
# `should_manage` or the re-entry guard.
AMBIENT_LAUNCHER_ENV = (
    "AGENT_CODEX_LAUNCHER_BYPASS",
    "AGENT_CODEX_LAUNCHER_GUARD_PID",
    "CODEX_HOME",
)


class LauncherTestCase(unittest.TestCase):
    """Run every case against a known environment, not the worker's ambient one."""

    def setUp(self) -> None:
        scrubbed = mock.patch.dict(os.environ, {}, clear=False)
        scrubbed.start()
        for name in AMBIENT_LAUNCHER_ENV:
            os.environ.pop(name, None)
        self.addCleanup(scrubbed.stop)


class CodexLauncherRuntimeTest(LauncherTestCase):
    def _state_fixture(self, root: Path, real: Path) -> Path:
        home = root / ".codex"
        harness = home / ".harness"
        harness.mkdir(parents=True)
        home.chmod(0o700)
        ingress = harness / "bin" / "codex"
        ingress.parent.mkdir()
        ingress.write_bytes(b"#!/bin/sh\n# protected ingress\n")
        ingress.chmod(0o755)
        (harness / "codex-launcher.json").write_text(json.dumps({
            "schema": 2, "phase": "installed", "real_command": str(real),
            "ingress_path": str(ingress), "wrapper_path": str(ingress),
        }), encoding="utf-8")
        (harness / "codex-launcher.json").chmod(0o600)
        return home

    def test_every_invocation_preserves_argv_after_vendor_replacement(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            real = root / "vendor" / "codex"
            real.parent.mkdir()
            real.write_text("#!/bin/sh\n", encoding="utf-8")
            home = self._state_fixture(root, real)
            replacement = root / "vendor" / "codex-v2"
            replacement.write_text("#!/bin/sh\n", encoding="utf-8")
            replacement.chmod(0o755)
            real.unlink()
            real.symlink_to(replacement)
            forms = [[name, "--fixture", "value"] for name in sorted(launcher.PASSTHROUGH_COMMANDS)]
            forms += [["login", "--device-auth"], ["logout"], ["update"], ["doctor"],
                      ["--help"], ["--version"], ["--remote", "unix:///private.sock"],
                      ["-h"], ["-V"], [], ["resume", "--last"], ["fork"]]
            for args in forms:
                with self.subTest(args=args), mock.patch.dict(
                    os.environ, {"CODEX_HOME": str(home), "HOME": str(root)}, clear=False
                ), mock.patch.object(launcher.os, "execv") as execv:
                    launcher.sys.argv = ["codex-launcher.py", *args]
                    self.assertIsNone(launcher.main())
                    execv.assert_called_once_with(str(real), [str(real), *args])
                    execv.reset_mock()

    def test_only_interactive_surfaces_are_managed(self) -> None:
        managed = (
            [],
            ["hello"],
            ["resume", "--last"],
            ["fork"],
            ["--model", "gpt-test", "resume", "thread-id"],
        )
        passed_through = (
            ["exec", "task"],
            ["--model", "gpt-test", "exec", "task"],
            ["plugin", "list"],
            # Non-interactive subcommands of codex 0.162.1/0.163.0. Managed entry
            # would run them against a private `--remote` server: `migrate-rollouts`
            # refuses `--remote`, `queue` would write to the wrong server, and
            # `agents` would list an empty one.
            ["agents"],
            ["queue", "list"],
            ["migrate-rollouts"],
            ["app-server", "--help"],
            ["--help"],
            ["resume", "--help"],
            ["--remote", "unix:///tmp/codex.sock"],
        )
        for args in managed:
            with self.subTest(args=args):
                self.assertTrue(launcher.should_manage(list(args)))
        for args in passed_through:
            with self.subTest(args=args):
                self.assertFalse(launcher.should_manage(list(args)))

    def test_bypass_environment_is_explicit(self) -> None:
        with mock.patch.dict(os.environ, {"AGENT_CODEX_LAUNCHER_BYPASS": "1"}):
            self.assertFalse(launcher.should_manage(["resume", "--last"]))

    def test_state_rejects_a_wrapper_real_command(self) -> None:
        # Binding to another install's ingress would exec this launcher forever.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = root / ".codex"
            state_dir = home / ".harness"
            state_dir.mkdir(parents=True)
            home.chmod(0o700)
            wrapper = root / "other" / "codex"
            wrapper.parent.mkdir()
            wrapper.write_bytes(
                b"#!/bin/sh\nexec python3 $HOME/.codex/hearting/utilities/"
                b"codex-launcher.py \"$@\"\n# hearting ingress\n"
            )
            wrapper.chmod(0o755)
            state = state_dir / "codex-launcher.json"
            state.write_text(
                '{"schema": 1, "phase": "installed", "real_command": "%s"}' % wrapper,
                encoding="utf-8",
            )
            state.chmod(0o600)
            with self.assertRaises(launcher.LauncherError):
                launcher._state(home)

    def test_reentry_guard_detects_a_circular_binding(self) -> None:
        with mock.patch.dict(
            os.environ,
            {"AGENT_CODEX_LAUNCHER_GUARD_PID": str(os.getpid())},
        ):
            with mock.patch.object(launcher.sys, "argv", ["codex-launcher.py", "--version"]):
                self.assertEqual(launcher.main(), 69)

    def test_private_runtime_home_falls_back_to_global_binding_only(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            private_home = root / "private-codex"
            private_home.mkdir()
            default_home = root / ".codex"
            state = default_home / ".harness" / "codex-launcher.json"
            state.parent.mkdir(parents=True)
            state.write_text("{}\n", encoding="utf-8")
            with mock.patch.object(launcher.Path, "home", return_value=root):
                self.assertEqual(launcher.launcher_state_home(private_home), default_home)

            private_state = private_home / ".harness" / "codex-launcher.json"
            private_state.parent.mkdir()
            private_state.write_text("{}\n", encoding="utf-8")
            with mock.patch.object(launcher.Path, "home", return_value=root):
                self.assertEqual(launcher.launcher_state_home(private_home), private_home)


REAL_CODEX_STUB = """#!/bin/sh
echo "REAL-CODEX $*"
"""


def _bubblewrap() -> str | None:
    return shutil.which("bwrap")


class ReadOnlyLauncherStateTest(LauncherTestCase):
    """SD-64: a nested reviewer sees CODEX_HOME through a read-only mount.

    The parent Codex process runs sandboxed; `~/.codex/.harness/dispatch` is a
    granted writable root but `~/.codex/.harness/codex-launcher.lock` is its
    sibling and is not. Every one of these cases exercises the installed state
    layout and the real operating system: only the *recorded Codex command* is a
    stub, so the launcher's state validation, lock protocol, and the filesystem's
    own read-only enforcement are the things under test.
    """

    def _installed_home(self, root: Path, *, lock: bool) -> Path:
        home = root / ".codex"
        harness = home / ".harness"
        harness.mkdir(parents=True)
        home.chmod(0o700)
        harness.chmod(0o700)
        real = root / "vendor" / "codex"
        real.parent.mkdir()
        real.write_text(REAL_CODEX_STUB, encoding="utf-8")
        real.chmod(0o755)
        ingress = harness / "bin" / "codex"
        ingress.parent.mkdir()
        ingress.write_bytes(b"#!/bin/sh\n# protected ingress\n")
        ingress.chmod(0o755)
        state = harness / "codex-launcher.json"
        state.write_text(
            json.dumps(
                {
                    "schema": 2,
                    "phase": "installed",
                    "real_command": str(real),
                    "ingress_path": str(ingress),
                    "wrapper_path": str(ingress),
                }
            ),
            encoding="utf-8",
        )
        state.chmod(0o600)
        if lock:
            # What `tools/install/codex_launcher.py::_LauncherLock` leaves behind.
            lock_file = harness / "codex-launcher.lock"
            lock_file.write_bytes(b"")
            lock_file.chmod(0o600)
        return home

    def _run(self, home: Path, args: list[str], *, readonly_root: Path | None):
        command = []
        if readonly_root is not None:
            command += [
                _bubblewrap(),
                "--unshare-user",
                "--dev-bind",
                "/",
                "/",
                "--ro-bind",
                str(readonly_root),
                str(readonly_root),
                "--",
            ]
        command += [sys.executable, str(MODULE_PATH), *args]
        environment = {
            **os.environ,
            "CODEX_HOME": str(home),
            "HOME": str(home.parent),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        for name in AMBIENT_LAUNCHER_ENV:
            if name not in {"CODEX_HOME"}:
                environment.pop(name, None)
        return subprocess.run(
            command,
            env=environment,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    @unittest.skipIf(_bubblewrap() is None, "bubblewrap is unavailable")
    def test_passthrough_survives_a_read_only_codex_home(self) -> None:
        # `codex exec` is exactly what the registered dispatch wrapper runs for a
        # nested Codex reviewer, and it never touches managed state.
        for lock in (True, False):
            with self.subTest(lock_file_present=lock), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                home = self._installed_home(root, lock=lock)
                result = self._run(home, ["exec", "--fixture"], readonly_root=root)
                if lock:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("REAL-CODEX exec --fixture", result.stdout)
                else:
                    # Missing readonly lock retains the original refusal. There
                    # must be no unlocked read of the install transaction.
                    self.assertEqual(result.returncode, 69, result.stderr)
                    self.assertIn("launcher lock unavailable", result.stderr)
                    self.assertNotIn("REAL-CODEX", result.stdout)

    @unittest.skipIf(_bubblewrap() is None, "bubblewrap is unavailable")
    def test_admin_surfaces_survive_a_read_only_codex_home(self) -> None:
        for args in (["--version"], ["app-server", "--help"], ["login", "--device-auth"]):
            with self.subTest(args=args), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                home = self._installed_home(root, lock=True)
                result = self._run(home, args, readonly_root=root)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("REAL-CODEX " + " ".join(args), result.stdout)

    @unittest.skipIf(_bubblewrap() is None, "bubblewrap is unavailable")
    def test_a_read_only_home_still_refuses_unsafe_recorded_state(self) -> None:
        # Read-only tolerance must not become "skip the checks".
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = self._installed_home(root, lock=True)
            state = home / ".harness" / "codex-launcher.json"
            state.chmod(0o644)
            result = self._run(home, ["exec", "--fixture"], readonly_root=root)
            self.assertEqual(result.returncode, 69)
            self.assertIn("permissions are unsafe", result.stderr)

    def test_a_writable_home_behaves_identically(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = self._installed_home(root, lock=False)
            result = self._run(home, ["exec", "--fixture"], readonly_root=None)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("REAL-CODEX exec --fixture", result.stdout)

    def test_reading_installed_state_writes_nothing(self) -> None:
        """The read path must not mutate the state tree even where it could.

        This is the root cause the read-only mount only made visible: the reader
        opened the lock for write and re-chmodded it on every single invocation.
        """
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = self._installed_home(root, lock=True)
            harness = home / ".harness"
            before = {
                path.name: path.stat()
                for path in sorted(harness.iterdir())
                if path.is_file()
            }
            result = self._run(home, ["exec", "--fixture"], readonly_root=None)
            self.assertEqual(result.returncode, 0, result.stderr)
            after = {
                path.name: path.stat()
                for path in sorted(harness.iterdir())
                if path.is_file()
            }
            self.assertEqual(sorted(before), sorted(after))
            for name, info in before.items():
                self.assertEqual(info.st_ctime_ns, after[name].st_ctime_ns, name)
                self.assertEqual(info.st_mtime_ns, after[name].st_mtime_ns, name)
                self.assertEqual(info.st_mode, after[name].st_mode, name)

    def test_the_reader_lock_is_shared_and_still_excludes_an_installer(self) -> None:
        """`tools/install/codex_launcher.py` takes LOCK_EX for its transaction.

        flock conflicts are per open file description, so a second descriptor in
        this same process is a faithful stand-in for the installer.
        """
        if launcher.fcntl is None:  # pragma: no cover - POSIX only
            self.skipTest("fcntl is unavailable")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = self._installed_home(root, lock=True)
            held = launcher._launcher_lock(home)
            self.assertIsNotNone(held)
            try:
                with (home / ".harness" / "codex-launcher.lock").open("r+b") as installer:
                    with self.assertRaises(BlockingIOError):
                        launcher.fcntl.flock(
                            installer.fileno(),
                            launcher.fcntl.LOCK_EX | launcher.fcntl.LOCK_NB,
                        )
                    # A second concurrent launcher must not be serialized.
                    launcher.fcntl.flock(
                        installer.fileno(),
                        launcher.fcntl.LOCK_SH | launcher.fcntl.LOCK_NB,
                    )
                    launcher.fcntl.flock(installer.fileno(), launcher.fcntl.LOCK_UN)
            finally:
                launcher._unlock(held)
            with (home / ".harness" / "codex-launcher.lock").open("r+b") as installer:
                launcher.fcntl.flock(
                    installer.fileno(), launcher.fcntl.LOCK_EX | launcher.fcntl.LOCK_NB
                )
                launcher.fcntl.flock(installer.fileno(), launcher.fcntl.LOCK_UN)

    def test_a_waiting_reader_never_returns_holding_a_discarded_lock(self) -> None:
        """Restore unlinks the lock it holds (`discard_pathname`) and the next
        install creates and holds a new one. A launcher that waited behind the
        restore must wait for the live lock, not return holding the old inode.
        """
        if launcher.fcntl is None:  # pragma: no cover - POSIX only
            self.skipTest("fcntl is unavailable")
        with tempfile.TemporaryDirectory() as temporary:
            home = self._installed_home(Path(temporary), lock=True)
            path = home / ".harness" / "codex-launcher.lock"
            restore = os.open(path, os.O_RDWR)
            launcher.fcntl.flock(restore, launcher.fcntl.LOCK_EX)
            held: list[int] = []
            reader = threading.Thread(
                target=lambda: held.append(launcher._launcher_lock(home)), daemon=True)
            reader.start()
            time.sleep(0.2)
            self.assertEqual(held, [])
            path.unlink()
            install = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
            launcher.fcntl.flock(install, launcher.fcntl.LOCK_EX)
            os.close(restore)
            reader.join(0.5)
            try:
                self.assertEqual(held, [], "the reader returned while the install held the live lock")
            finally:
                launcher.fcntl.flock(install, launcher.fcntl.LOCK_UN)
                os.close(install)
                reader.join(5)
            try:
                self.assertEqual(len(held), 1)
                self.assertEqual(os.fstat(held[0]).st_ino, path.stat().st_ino)
            finally:
                for descriptor in held:
                    launcher._unlock(descriptor)

    def test_a_missing_lock_is_created_only_where_the_tree_is_writable(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = self._installed_home(root, lock=False)
            path = home / ".harness" / "codex-launcher.lock"
            held = launcher._launcher_lock(home)
            try:
                self.assertIsNotNone(held)
                self.assertTrue(path.is_file())
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            finally:
                launcher._unlock(held)

    def test_lock_open_errors_never_remove_installer_synchronization(self) -> None:
        import errno
        lock = Path("/unused/codex-launcher.lock")
        for error in (errno.EACCES, errno.EPERM, errno.ENOSPC, errno.EDQUOT):
            with self.subTest(existing_lock_error=error):
                with mock.patch.object(launcher.os, "open", side_effect=OSError(error, "blocked")):
                    with self.assertRaises(launcher.LauncherError):
                        launcher._open_lock_descriptor(lock)
        for error in (errno.EACCES, errno.ELOOP, errno.ENOENT):
            with self.subTest(racing_reopen_error=error):
                with mock.patch.object(Path, "mkdir"), mock.patch.object(
                    launcher.os, "open", side_effect=[
                        FileNotFoundError(), FileExistsError(), OSError(error, "changed")
                    ]
                ):
                    with self.assertRaises(launcher.LauncherError):
                        launcher._open_lock_descriptor(lock)
        with mock.patch.object(Path, "mkdir"), mock.patch.object(
            launcher.os, "open", side_effect=[FileNotFoundError(), OSError(errno.EROFS, "readonly")]
        ):
            with self.assertRaises(launcher.LauncherError):
                launcher._open_lock_descriptor(lock)

    def test_a_symlinked_or_replaced_lock_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = self._installed_home(root, lock=False)
            path = home / ".harness" / "codex-launcher.lock"
            elsewhere = root / "elsewhere"
            elsewhere.write_bytes(b"")
            path.symlink_to(elsewhere)
            with self.assertRaises(launcher.LauncherError):
                launcher._launcher_lock(home)
            path.unlink()
            path.mkdir()
            with self.assertRaises(launcher.LauncherError):
                launcher._launcher_lock(home)

    def test_state_metadata_and_bytes_come_from_one_descriptor(self) -> None:
        """A concurrent installer replaces the pathname atomically.

        Checking the pathname and then reading it again could pair the old
        inode's permissions with the new inode's bytes; both must come from the
        descriptor the content is read from.
        """
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = self._installed_home(root, lock=True)
            state = home / ".harness" / "codex-launcher.json"
            self.assertEqual(
                launcher._state(home)["real_command"], str(root / "vendor" / "codex")
            )
            opened: list[int] = []
            real_open = launcher.os.open

            def counting_open(path, flags, *rest):
                descriptor = real_open(path, flags, *rest)
                if str(path) == str(state):
                    opened.append(descriptor)
                return descriptor

            with mock.patch.object(launcher.os, "open", counting_open):
                launcher._state(home)
            self.assertEqual(len(opened), 1)
            replacement = home / ".harness" / "replacement.json"
            replacement.write_text("{}\n", encoding="utf-8")
            replacement.chmod(0o644)
            os.replace(replacement, state)
            with self.assertRaises(launcher.LauncherError) as caught:
                launcher._state(home)
            self.assertIn("permissions are unsafe", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
