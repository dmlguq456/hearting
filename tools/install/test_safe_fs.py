#!/usr/bin/env python3
"""Regression tests for destructive authority, stable locks, and CAS rollback."""

from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import multiprocessing
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

try:
    import resource
except ImportError:  # pragma: no cover - Windows has no RLIMIT_NOFILE.
    resource = None

import safe_fs


def _lock_worker(target: str, marker: str, delay: float) -> None:
    with safe_fs.TargetLock(Path(target)):
        path = Path(marker)
        before = path.read_text(encoding="utf-8") if path.exists() else ""
        time.sleep(delay)
        path.write_text(before + "x", encoding="utf-8")


class SafeFsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()

    def tearDown(self) -> None:
        self.temp.cleanup()

    def auth(self, path: Path, state: safe_fs.PathState | None = None) -> safe_fs.Authority:
        return safe_fs.authority(
            path,
            owner="test-manifest:exact",
            allowed_roots=(self.root,),
            expected=state,
        )

    def test_rejects_root_home_prefix_and_symlink_parent(self) -> None:
        with self.assertRaisesRegex(safe_fs.SafetyError, "unsafe-ambient-path"):
            safe_fs.authority(Path("/"), owner="x", allowed_paths=(Path("/"),))
        home = Path(os.environ["HOME"]).resolve()
        with self.assertRaisesRegex(safe_fs.SafetyError, "unsafe-ambient-path"):
            safe_fs.authority(home, owner="x", allowed_paths=(home,))
        outside = self.root.with_name(self.root.name + "-lookalike") / "file"
        with self.assertRaisesRegex(safe_fs.SafetyError, "ownership-unproved"):
            safe_fs.authority(outside, owner="x", allowed_roots=(self.root,))
        real = self.root / "real"
        real.mkdir()
        link = self.root / "link"
        link.symlink_to(real, target_is_directory=True)
        with self.assertRaisesRegex(safe_fs.SafetyError, "unsafe-ambient-path"):
            safe_fs.authority(link / "victim", owner="x", allowed_roots=(self.root,))

    def test_atomic_file_and_symlink_transitions_have_exact_state(self) -> None:
        target = self.root / "entry"
        missing = safe_fs.capture_state(target)
        file_state = safe_fs.atomic_write_bytes(
            self.auth(target, missing), b"file", 0o640
        )
        self.assertEqual(file_state.kind, "file")
        self.assertEqual(target.read_bytes(), b"file")
        link_state = safe_fs.atomic_write_symlink(
            self.auth(target, file_state), "vendor/codex"
        )
        self.assertEqual(link_state.kind, "symlink")
        self.assertEqual(os.readlink(target), "vendor/codex")
        removed = safe_fs.remove_exact(self.auth(target, link_state))
        self.assertEqual(removed.kind, "missing")

    def test_atomic_replacement_never_exposes_an_existing_leaf_as_missing(self) -> None:
        target = self.root / "atomic-leaf"
        target.write_bytes(b"before")
        before = safe_fs.capture_state(target)
        observations: list[bool] = []
        real_replace = os.replace

        def observed_replace(source, destination):
            if Path(destination) == target:
                observations.append(os.path.lexists(destination))
            return real_replace(source, destination)

        with mock.patch.object(safe_fs.os, "replace", side_effect=observed_replace):
            file_state = safe_fs.atomic_write_bytes(
                self.auth(target, before), b"after", 0o600
            )
            safe_fs.atomic_write_symlink(
                self.auth(target, file_state), "vendor-successor"
            )
        self.assertEqual(observations, [True, True])

    def test_atomic_write_returns_its_own_postimage_when_a_successor_arrives(self) -> None:
        target = self.root / "entry"
        before = safe_fs.capture_state(target, include_payload=True)
        original = os.replace

        def replace_then_edit(source, destination):
            original(source, destination)
            if Path(destination) == target:
                target.write_bytes(b"user successor")

        with mock.patch.object(safe_fs.os, "replace", side_effect=replace_then_edit):
            postimage = safe_fs.atomic_write_bytes(self.auth(target, before), b"installer", 0o600)
        self.assertNotEqual(postimage, safe_fs.capture_state(target))
        with self.assertRaisesRegex(safe_fs.SafetyError, "concurrent-successor"):
            safe_fs.cas_restore(self.auth(target), before, postimage)
        self.assertEqual(target.read_bytes(), b"user successor")

    def test_tracked_transaction_does_not_seal_successors_after_partial_failure(self) -> None:
        first, second = self.root / "render", self.root / "receipt"
        first.write_bytes(b"old")
        authorities = {"render": self.auth(first), "receipt": self.auth(second)}
        with safe_fs.transaction(authorities) as transaction:
            transaction.seal(postimages=transaction.preimages)
            transaction.write_bytes("render", b"ours", 0o600)
            second.write_bytes(b"user receipt")
            with self.assertRaisesRegex(safe_fs.SafetyError, "expected-state-mismatch"):
                transaction.write_bytes("receipt", b"ours", 0o600)
            with self.assertRaisesRegex(safe_fs.SafetyError, "concurrent-successor"):
                transaction.restore()
        self.assertEqual(first.read_bytes(), b"ours")
        self.assertEqual(second.read_bytes(), b"user receipt")

    # destructive-ok: reason=construct a same-byte successor inode; boundary=one target below self.root in this TemporaryDirectory
    def test_cas_restore_preserves_unrelated_and_same_byte_successors(self) -> None:
        target = self.root / "profile"
        target.write_bytes(b"before")
        pre = safe_fs.capture_state(target, include_payload=True)
        post = safe_fs.atomic_write_bytes(self.auth(target, pre), b"ours", 0o600)
        target.write_bytes(b"successor")
        with self.assertRaisesRegex(safe_fs.SafetyError, "concurrent-successor"):
            safe_fs.cas_restore(self.auth(target), pre, post)
        self.assertEqual(target.read_bytes(), b"successor")

        # Same bytes through a new inode are still a successor.
        target.unlink()
        target.write_bytes(b"ours")
        with self.assertRaisesRegex(safe_fs.SafetyError, "concurrent-successor"):
            safe_fs.cas_restore(self.auth(target), pre, post)
        self.assertEqual(target.read_bytes(), b"ours")

    def test_transaction_restores_file_symlink_and_missing(self) -> None:
        file_path = self.root / "file"
        link_path = self.root / "link"
        missing_path = self.root / "missing"
        file_path.write_bytes(b"old")
        link_path.symlink_to("old-target")
        authorities = {
            name: self.auth(path)
            for name, path in {
                "file": file_path,
                "link": link_path,
                "missing": missing_path,
            }.items()
        }
        with safe_fs.transaction(authorities) as tx:
            file_post = safe_fs.atomic_write_bytes(
                authorities["file"].with_expected(tx.preimages["file"]), b"new", 0o600
            )
            link_post = safe_fs.atomic_write_symlink(
                authorities["link"].with_expected(tx.preimages["link"]), "new-target"
            )
            missing_post = safe_fs.atomic_write_bytes(
                authorities["missing"].with_expected(tx.preimages["missing"]), b"new", 0o600
            )
            self.assertEqual({file_post.kind, link_post.kind, missing_post.kind}, {"file", "symlink"})
            tx.seal()
            tx.restore()
        self.assertEqual(file_path.read_bytes(), b"old")
        self.assertEqual(os.readlink(link_path), "old-target")
        self.assertFalse(missing_path.exists())

    def test_transaction_successor_blocks_every_rollback_leaf(self) -> None:
        first = self.root / "first"
        second = self.root / "second"
        first.write_bytes(b"before-first")
        second.write_bytes(b"before-second")
        authorities = {"first": self.auth(first), "second": self.auth(second)}
        with safe_fs.transaction(authorities) as transaction:
            first_post = safe_fs.atomic_write_bytes(
                authorities["first"].with_expected(transaction.preimages["first"]),
                b"ours-first",
                0o600,
            )
            safe_fs.atomic_write_bytes(
                authorities["second"].with_expected(transaction.preimages["second"]),
                b"ours-second",
                0o600,
            )
            transaction.seal()
            # destructive-ok: reason=construct one unrelated successor; boundary=first below self.root in this TemporaryDirectory
            first.unlink()
            first.write_bytes(b"successor-first")
            with self.assertRaisesRegex(safe_fs.SafetyError, "concurrent-successor"):
                transaction.restore()
            self.assertNotEqual(safe_fs.capture_state(first), first_post)
            self.assertEqual(second.read_bytes(), b"ours-second")

    def test_lock_root_resolves_symlinked_system_temp(self) -> None:
        # macOS ships /tmp as a symlink to /private/tmp; the lock parent must be
        # the resolved real directory, not rejected as an unsafe symlink parent.
        real_tmp = self.root / "real-tmp"
        real_tmp.mkdir()
        link_tmp = self.root / "link-tmp"
        link_tmp.symlink_to(real_tmp, target_is_directory=True)
        self.assertTrue(link_tmp.is_symlink())
        with mock.patch.object(safe_fs.os, "name", "posix"), mock.patch.object(
            safe_fs, "_POSIX_TEMP_ROOT", str(link_tmp)
        ):
            root = safe_fs._lock_root()
        self.assertEqual(root.parent, real_tmp)
        self.assertTrue(root.is_dir())
        self.assertFalse(root.is_symlink())

    def _hold_locks_under_limit(self, count: int, soft: int, hard: int | None) -> subprocess.CompletedProcess:
        # The limit is lowered in a child so this process keeps its own.
        script = (
            "import resource, sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "import safe_fs\n"
            "soft, hard = int(sys.argv[3]), int(sys.argv[4])\n"
            "if hard < 0:\n"
            "    hard = resource.getrlimit(resource.RLIMIT_NOFILE)[1]\n"
            "resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))\n"
            "targets = [f'{sys.argv[2]}/target-{index}' for index in range(int(sys.argv[5]))]\n"
            "try:\n"
            "    with safe_fs.TargetLocks(targets):\n"
            "        print(resource.getrlimit(resource.RLIMIT_NOFILE)[0])\n"
            "except safe_fs.SafetyError as exc:\n"
            "    print(exc)\n"
            "    sys.exit(3)\n"
        )
        return subprocess.run(
            [sys.executable, "-c", script, str(Path(safe_fs.__file__).parent), str(self.root),
             str(soft), str(-1 if hard is None else hard), str(count)],
            capture_output=True, text=True, timeout=60,
        )

    @unittest.skipIf(resource is None, "POSIX open-file limit required")
    def test_lock_set_raises_a_low_soft_open_file_limit_within_the_hard_limit(self) -> None:
        # macOS starts every process (launchd jobs too) at a soft limit of 256.
        hard = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
        if hard != resource.RLIM_INFINITY and hard < 512:
            self.skipTest("hard open-file limit too low to raise")
        held = self._hold_locks_under_limit(150, 64, None)
        self.assertEqual(held.returncode, 0, held.stdout + held.stderr)
        self.assertGreaterEqual(int(held.stdout), 150)
        # A limit that cannot be raised fails exactly as before.
        capped = self._hold_locks_under_limit(150, 64, 64)
        self.assertEqual(capped.returncode, 3, capped.stdout + capped.stderr)
        self.assertIn("cannot open target lock", capped.stdout)

    @unittest.skipIf(safe_fs.fcntl is None, "POSIX flock required")
    def test_replaced_lock_path_is_rejected(self) -> None:
        target = self.root / "replaced-lock-target"
        path = safe_fs.lock_path(target)
        real_open = os.open
        replaced = False

        def replacing_open(candidate, flags, mode=0o777, **kwargs):
            nonlocal replaced
            descriptor = real_open(candidate, flags, mode, **kwargs)
            if Path(candidate) == path and not replaced:
                replaced = True
                # destructive-ok: reason=inject a replaced lock pathname; boundary=one safe_fs lock leaf selected for this fixture target
                path.unlink()
                path.write_bytes(b"replacement")
            return descriptor

        with mock.patch.object(safe_fs.os, "open", side_effect=replacing_open):
            with self.assertRaisesRegex(safe_fs.SafetyError, "lock identity is unsafe"):
                with safe_fs.TargetLock(target):
                    pass
        self.assertTrue(replaced)

    @unittest.skipIf(safe_fs.fcntl is None, "POSIX flock required")
    def test_target_lock_is_shared_and_pathname_remains_stable(self) -> None:
        target = self.root / "shared"
        marker = self.root / "marker"
        lock = safe_fs.lock_path(target)
        processes = [
            multiprocessing.Process(
                target=_lock_worker, args=(str(target), str(marker), 0.03)
            )
            for _ in range(4)
        ]
        for process in processes:
            process.start()
        for process in processes:
            process.join(5)
            self.assertEqual(process.exitcode, 0)
        self.assertEqual(marker.read_text(encoding="utf-8"), "xxxx")
        self.assertTrue(lock.is_file())
        first = lock.stat()
        with safe_fs.TargetLock(target):
            second = lock.stat()
        self.assertEqual((first.st_dev, first.st_ino), (second.st_dev, second.st_ino))


if __name__ == "__main__":
    unittest.main()
