#!/usr/bin/env python3
"""Incident regressions for invalid requests, profile races, and uninstall CAS."""

from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

from argparse import Namespace
from contextlib import ExitStack
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import codex_launcher  # noqa: E402
import fixture_env  # noqa: E402
import installer  # noqa: E402
import manifest  # noqa: E402
import distribution  # noqa: E402
import runtime_activation  # noqa: E402
import safe_fs  # noqa: E402
sys.path.append(str(Path(__file__).resolve().parents[2] / "utilities"))  # split_module_fixture
from split_module_fixture import patch_split  # noqa: E402


def _leaf_signature(path: Path) -> tuple[object, ...]:
    info = os.lstat(path)
    kind = stat.S_IFMT(info.st_mode)
    content = None
    if stat.S_ISREG(info.st_mode):
        content = hashlib.sha256(path.read_bytes()).hexdigest()
    elif stat.S_ISLNK(info.st_mode):
        content = os.readlink(path)
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_size,
        info.st_mtime_ns,
        kind,
        content,
    )


def _tree_signature(root: Path) -> tuple[tuple[object, ...], ...]:
    if not root.exists():
        return ()
    paths = [root, *sorted(root.rglob("*"), key=os.fspath)]
    return tuple((str(path.relative_to(root)), *_leaf_signature(path)) for path in paths)


def _profile_install_worker(
    fixture: str,
    profile_root: str,
    codex_home: str,
    bin_dir: str,
    vendor: str,
    queue: multiprocessing.Queue,
) -> None:
    os.environ.update(
        {
            "HEARTING_FIXTURE_ROOT": fixture,
            "HOME": str(Path(fixture) / "home"),
            "ZDOTDIR": profile_root,
            "SHELL": "/bin/zsh",
            "CODEX_HOME": codex_home,
            "HARNESS_BIN_DIR": bin_dir,
            "PATH": str(Path(vendor).parent),
        }
    )
    try:
        result = codex_launcher.install(
            codex_home=Path(codex_home),
            bin_dir=Path(bin_dir),
            real_command=vendor,
            profile_policy="manage",
        )
        queue.put(("ok", result["status"]))
    except Exception as exc:  # noqa: BLE001 - child result is asserted by parent.
        queue.put(("blocked", type(exc).__name__))


def _crash_lock_worker(target: str, ready: multiprocessing.Event) -> None:
    with safe_fs.TargetLock(target):
        ready.set()
        os._exit(91)


class DeletionSafetyTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name).resolve()
        self.fixture = self.base / "fixture"
        self.repo = Path(__file__).resolve().parents[2]
        self.environment = fixture_env.patched_environment(
            self.fixture,
            self.repo,
            base={"PATH": os.environ.get("PATH", "")},
        )
        self.environment.__enter__()
        self.addCleanup(self.environment.__exit__, None, None, None)

    def _runtime_args(self, **changes: object) -> Namespace:
        values: dict[str, object] = {
            "runtime": ["codex"],
            "runtime_command": "activate",
            "mode": "linked",
            "source": str(self.repo),
            "scope": "global",
            "strict": False,
            "report_bundle_root": None,
        }
        values.update(changes)
        return Namespace(**values)

    def test_invalid_requests_do_not_capture_lock_or_mutate_ambient_zdotdir(self) -> None:
        outside = self.base / "outside-zdotdir"
        outside.mkdir()
        canary = outside / ".zshrc"
        canary.write_bytes(b"synthetic outside canary\n")
        canary.chmod(0o640)
        os.environ.update({"SHELL": "/bin/zsh", "ZDOTDIR": str(outside)})

        invalid = (
            self._runtime_args(runtime=["invalid-runtime"]),
            self._runtime_args(mode="invalid-mode"),
            self._runtime_args(scope="project"),
            self._runtime_args(source=str(self.fixture / "missing-source")),
        )
        for args in invalid:
            with self.subTest(args=vars(args)):
                canary_before = _leaf_signature(canary)
                fixture_before = _tree_signature(self.fixture)
                with ExitStack() as stack:
                    launcher_capture = stack.enter_context(
                        mock.patch.object(
                            codex_launcher,
                            "capture_snapshot",
                            wraps=codex_launcher.capture_snapshot,
                        )
                    )
                    runtime_capture = stack.enter_context(
                        mock.patch.object(
                            runtime_activation,
                            "capture_runtime_state",
                            wraps=runtime_activation.capture_runtime_state,
                        )
                    )
                    mutation_spies = [
                        stack.enter_context(mock.patch.object(os, name, wraps=getattr(os, name)))
                        for name in ("unlink", "remove", "rmdir", "replace", "rename")
                    ]
                    mutation_spies.append(
                        stack.enter_context(mock.patch.object(shutil, "rmtree", wraps=shutil.rmtree))
                    )
                    mutation_spies.extend(
                        stack.enter_context(
                            mock.patch.object(tempfile, name, wraps=getattr(tempfile, name))
                        )
                        for name in ("mkstemp", "mkdtemp")
                    )
                    # The lock root is shared by every installer of this uid, so
                    # a concurrent test may add lock files there; ask whether
                    # this call reached a lock, not whether the directory moved.
                    lock_spies = [
                        stack.enter_context(
                            mock.patch.object(safe_fs, "_lock_root", wraps=safe_fs._lock_root)
                        ),
                        stack.enter_context(
                            mock.patch.object(
                                distribution,
                                "_standalone_lock_root",
                                wraps=distribution._standalone_lock_root,
                            )
                        ),
                    ]
                    result = installer.cmd_runtime(args)

                self.assertEqual(result["exit"], installer.EXIT_BLOCKED)
                self.assertIn("invalid-before-mutation", json.dumps(result))
                launcher_capture.assert_not_called()
                runtime_capture.assert_not_called()
                for spy in mutation_spies + lock_spies:
                    spy.assert_not_called()
                self.assertEqual(_leaf_signature(canary), canary_before)
                self.assertEqual(_tree_signature(self.fixture), fixture_before)

    def _run_profile_race(self, *, existing: bool) -> None:
        race_root = self.fixture / ("file-preimage" if existing else "missing-preimage")
        profile_root = race_root / "zdot"
        profile_root.mkdir(parents=True)
        profile = profile_root / ".zshrc"
        original = b"pre-existing profile\n"
        if existing:
            profile.write_bytes(original)
            profile.chmod(0o640)
        vendor = race_root / "vendor" / "codex"
        vendor.parent.mkdir(parents=True)
        vendor.write_bytes(b"#!/bin/sh\nexit 0\n")
        vendor.chmod(0o755)

        queue: multiprocessing.Queue = multiprocessing.Queue()
        processes = []
        for index in range(4):
            codex_home = race_root / f"codex-home-{index}"
            bin_dir = race_root / f"bin-{index}"
            process = multiprocessing.Process(
                target=_profile_install_worker,
                args=(
                    str(self.fixture),
                    str(profile_root),
                    str(codex_home),
                    str(bin_dir),
                    str(vendor),
                    queue,
                ),
            )
            processes.append(process)
            process.start()
        for process in processes:
            process.join(10)
            self.assertEqual(process.exitcode, 0)
        results = [queue.get(timeout=2) for _ in processes]
        self.assertEqual(sum(status == "ok" for status, _ in results), 1)
        self.assertTrue(profile.is_file())
        payload = profile.read_bytes()
        if existing:
            self.assertTrue(payload.startswith(original))
        self.assertEqual(payload.count(codex_launcher.PROFILE_START), 1)
        self.assertEqual(payload.count(codex_launcher.PROFILE_END), 1)

    @unittest.skipIf(safe_fs.fcntl is None, "POSIX flock required")
    def test_four_codex_homes_serialize_file_and_missing_profile_preimages(self) -> None:
        self._run_profile_race(existing=True)
        self._run_profile_race(existing=False)

    @unittest.skipIf(safe_fs.fcntl is None, "POSIX flock required")
    def test_crash_releases_target_lock_without_replacing_lock_inode(self) -> None:
        target = self.fixture / "crash-target"
        ready = multiprocessing.Event()
        process = multiprocessing.Process(
            target=_crash_lock_worker, args=(str(target), ready)
        )
        process.start()
        self.assertTrue(ready.wait(5))
        process.join(5)
        self.assertEqual(process.exitcode, 91)
        lock = safe_fs.lock_path(target)
        before = lock.stat()
        with safe_fs.TargetLock(target):
            during = lock.stat()
        self.assertEqual(
            (before.st_dev, before.st_ino), (during.st_dev, during.st_ino)
        )

    def _uninstall_fixture(self, *, modified_copy: bool, repointed_link: bool,
                           activation_preserved: bool = False,
                           dry_run: bool = False) -> tuple[dict, Path, Path]:
        runtime_home = self.fixture / "opencode-home"
        runtime_home.mkdir(parents=True, exist_ok=True)
        copy_path = runtime_home / "models.conf"
        canonical = b"canonical model config\n"
        copy_path.write_bytes(b"user modification\n" if modified_copy else canonical)
        source = self.fixture / "source" / "skill"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(b"skill\n")
        link = runtime_home / "skills" / "demo"
        link.parent.mkdir(parents=True)
        if repointed_link:
            successor = self.fixture / "user-successor"
            successor.write_bytes(b"successor\n")
            link.symlink_to(successor)
        else:
            link.symlink_to(source)
        manifest_path = self.fixture / "state" / "manifest.json"
        manifest._write_manifest(
            manifest_path,
            {
                "schema": 1,
                "runtime": "opencode",
                "scope": "global",
                "version": "fixture",
                "timestamp": "fixture",
                "files": {"models.conf": hashlib.sha256(canonical).hexdigest()},
            },
        )
        args = Namespace(
            runtimes=["opencode"], target="opencode", scope="global", dry_run=dry_run
        )
        plan = {
            "opencode": [
                {"action": "symlink", "dest": str(link), "source": str(source)}
            ]
        }
        with (
            mock.patch.object(runtime_activation, "validate_scope"),
            mock.patch.object(
                runtime_activation,
                "deactivate",
                return_value={
                    "status": "deactivated", "removed": [],
                    "preserved": [str(link)] if activation_preserved else [],
                },
            ),
            mock.patch.object(manifest, "_manifest_path", return_value=manifest_path),
            mock.patch.object(installer.paths, "runtime_home", return_value=runtime_home),
            mock.patch.object(installer.projector, "plan", return_value=plan),
        ):
            result = installer.cmd_uninstall(args)
        return result, copy_path, link

    def test_uninstall_preserves_modified_copy_once_file(self) -> None:
        result, copy_path, link = self._uninstall_fixture(
            modified_copy=True, repointed_link=False
        )
        self.assertEqual(result["exit"], installer.EXIT_OK)
        self.assertEqual(result["preserved"], [{"runtime": "opencode", "path": str(copy_path)}])
        self.assertIn(f"preserved user-changed: {copy_path}", result["lines"])
        self.assertEqual(copy_path.read_bytes(), b"user modification\n")
        self.assertFalse(link.is_symlink())

    def test_uninstall_preserves_repointed_projection(self) -> None:
        result, copy_path, link = self._uninstall_fixture(
            modified_copy=False, repointed_link=True
        )
        successor = os.readlink(link)
        self.assertEqual(result["exit"], installer.EXIT_OK)
        self.assertEqual(result["preserved"], [{"runtime": "opencode", "path": str(link)}])
        self.assertIn(f"preserved user-changed: {link}", result["lines"])
        self.assertFalse(copy_path.exists())
        self.assertEqual(os.readlink(link), successor)

    def test_activation_and_manifest_preservation_is_deduplicated(self) -> None:
        result, copy_path, link = self._uninstall_fixture(
            modified_copy=True, repointed_link=True, activation_preserved=True
        )
        self.assertEqual(result["exit"], installer.EXIT_OK)
        self.assertEqual(result["preserved"], [
            {"runtime": "opencode", "path": str(link)},
            {"runtime": "opencode", "path": str(copy_path)},
        ])
        self.assertEqual(sum(line == f"preserved user-changed: {link}" for line in result["lines"]), 1)
        self.assertEqual(copy_path.read_bytes(), b"user modification\n")
        self.assertTrue(link.is_symlink())

    def test_uninstall_dry_run_counts_only_removable_paths(self) -> None:
        result, copy_path, link = self._uninstall_fixture(
            modified_copy=True, repointed_link=True, dry_run=True
        )
        detail = next(check["detail"] for check in result["checks"]
                      if check["id"] == "opencode.uninstall")
        self.assertEqual(detail, "dry-run: would remove 0 copy-once file(s) and 0 symlink(s); preserved 2 user-changed path(s)")
        self.assertTrue(copy_path.exists())
        self.assertTrue(link.is_symlink())

    def test_full_uninstall_returns_success_result(self) -> None:
        args = Namespace(runtimes=["all"], target="all", scope="global", dry_run=False)
        with (
            mock.patch.object(installer, "resolve_runtimes", return_value=list(installer.RUNTIMES)),
            mock.patch.object(runtime_activation, "validate_scope"),
            mock.patch.object(codex_launcher, "uninstall", return_value={"status": "not-installed"}),
            mock.patch.object(runtime_activation, "deactivate", return_value={
                "status": "not-active", "removed": [], "preserved": []
            }),
            mock.patch.object(manifest, "load_ownership_manifest", return_value=(None, None)),
            mock.patch.object(installer.herdr_integration, "restore_history_key", return_value={"status": "retained"}),
            mock.patch.object(installer.bootstrap, "uninstall_compute_hosts", return_value={"status": "removed"}),
        ):
            result = installer.cmd_uninstall(args)
        self.assertIsInstance(result, dict)
        self.assertEqual(result["exit"], installer.EXIT_OK)
        self.assertEqual(result["preserved"], [])

    def test_corrupt_manifest_fails_closed(self) -> None:
        manifest_path = self.fixture / "corrupt-manifest.json"
        manifest_path.write_bytes(b"{not-json")
        with self.assertRaisesRegex(ValueError, "ownership-unproved"):
            manifest.load_ownership_manifest(manifest_path, "codex", "global")


class ReleaseScanSelectsRouteRecordsTest(unittest.TestCase):
    """One sidecar must not disable release pruning (measured 2026-09-06).

    `_open_route_launch_homes` globbed `*.json` in the routes directory and
    skipped only `.outcome.json`. The later `.gate-release.json` sidecar was
    therefore read as a route record, came back undecidable, and made the whole
    scan unreliable -- and an unreliable scan marks EVERY release in use. On
    this machine that held 20 releases and 606 MB with zero open attempts,
    behind one valid 354-byte sidecar.

    The fix selects by the name `canonical_route_path()` writes, so a sidecar
    shape nobody has invented yet cannot re-break it.
    """

    ROUTE_ID = "rt-da62cded1408b893"

    def _routes_dir(self, base: Path) -> Path:
        routes = base / ".agent_reports" / ".runtime" / "routes"
        routes.mkdir(parents=True)
        return routes

    def _record(self, path: Path, launch_home: str) -> None:
        path.write_text(json.dumps({
            "route_id": path.stem, "schema_version": 2,
            "launch_compatibility_tuple": {
                "launch_home": {"kind": "launch_home", "path": launch_home}},
        }), encoding="utf-8")

    def _scan(self, base: Path):
        with mock.patch.object(
            distribution, "_open_route_artifact_roots",
            return_value=([str(base / ".agent_reports")], [], ""),
        ):
            return distribution._open_route_launch_homes({})

    def test_a_gate_release_sidecar_does_not_make_the_scan_unreliable(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            routes = self._routes_dir(base)
            self._record(routes / f"{self.ROUTE_ID}.json", str(base / "release"))
            (routes / f"{self.ROUTE_ID}.gate-release.json").write_text(json.dumps({
                "route_id": self.ROUTE_ID, "schema_version": 1,
                "gate_releases": [{"gate": "frame-review", "decision": "proceed"}],
            }), encoding="utf-8")
            results, reason = self._scan(base)
            self.assertEqual(reason, "", "one sidecar must not poison the scan")
            self.assertEqual([route_id for route_id, _ in results], [self.ROUTE_ID])

    def test_paired_outcome_with_route_fields_keeps_what_it_names(self):
        # The record is closed by its outcome; the route-shaped outcome itself
        # is an open record under an unexpected name and keeps what it names.
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            routes = self._routes_dir(base)
            record = routes / f"{self.ROUTE_ID}.json"
            outcome = routes / f"{self.ROUTE_ID}.outcome.json"
            self._record(record, str(base / "release"))
            self._record(outcome, str(base / "other-release"))
            results, reason = self._scan(base)
            self.assertEqual(reason, "")
            self.assertEqual(results, [(outcome.stem, str(base / "other-release"))])

    def test_bad_canonical_base_cannot_hide_a_route_shaped_outcome(self):
        for base_kind in ("directory", "invalid-json"):
            with self.subTest(base_kind), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                routes = self._routes_dir(base)
                record = routes / f"{self.ROUTE_ID}.json"
                outcome = routes / f"{self.ROUTE_ID}.outcome.json"
                if base_kind == "directory":
                    record.mkdir()
                else:
                    record.write_text("{ invalid", encoding="utf-8")
                self._record(outcome, str(base / "release"))
                results, reason = self._scan(base)
                self.assertEqual(reason, "")
                self.assertEqual(results, [(outcome.stem, str(base / "release"))])

    def test_unpaired_outcome_shaped_route_keeps_what_it_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            routes = self._routes_dir(base)
            self._record(routes / f"{self.ROUTE_ID}.outcome.json", str(base / "release"))
            results, reason = self._scan(base)
            self.assertEqual(reason, "")
            self.assertEqual(results, [(f"{self.ROUTE_ID}.outcome", str(base / "release"))])

    def test_every_sidecar_shape_beside_a_route_record_is_ignored(self):
        # Not a denylist of the shapes we happen to know: anything that is not
        # `<route_id>.json` is not a route record.
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            routes = self._routes_dir(base)
            self._record(routes / f"{self.ROUTE_ID}.json", str(base / "release"))
            # Sidecars of a DIFFERENT route: an `.outcome.json` beside this
            # route's own record would (correctly) mark it closed, which is a
            # separate rule and not what this test is about.
            other = "rt-0000000000000000"
            for name in (
                f"{other}.outcome.json",
                f"{self.ROUTE_ID}.gate-release.json",
                f"{other}.superseded-20260904T000000Z.outcome.json",
                f"{self.ROUTE_ID}.some-future-sidecar.json",
                "notes.json",
                "rt-NOTHEX.json",
            ):
                (routes / name).write_text("{ not a route record", encoding="utf-8")
            results, reason = self._scan(base)
            self.assertEqual(reason, "")
            self.assertEqual([route_id for route_id, _ in results], [self.ROUTE_ID])

    def test_a_genuinely_unparsable_route_record_keeps_every_release_it_names(self):
        # The undecidable-is-in-use rule survives per release: the bytes still
        # name what the record holds, and only that is held.
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            routes = self._routes_dir(base)
            releases = base / "data" / "releases"
            for name in ("v4.70.3", "v4.70.30", "v4.71.0"):
                (releases / name).mkdir(parents=True)
            (routes / f"{self.ROUTE_ID}.json").write_text(
                '{ "launch_home": "' + str(releases) + '/v4.70.3", truncated',
                encoding="utf-8")
            with mock.patch.object(distribution, "data_root", return_value=base / "data"):
                results, reason = self._scan(base)
            self.assertEqual(reason, "")
            self.assertEqual(results, [(self.ROUTE_ID, str(releases / "v4.70.3"))])

    def test_an_unreadable_route_record_still_keeps_every_release(self):
        # Bytes that cannot be read name nothing we can bound: the scan stays
        # unreliable, which keeps every release.
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            routes = self._routes_dir(base)
            for name in (f"{self.ROUTE_ID}.json", "2026-08-13_wwd-eval-labels.json"):
                with self.subTest(name=name):
                    record = routes / name
                    self._record(record, str(base / "release"))
                    record.chmod(0)
                    try:
                        results, reason = self._scan(base)
                    finally:
                        record.chmod(0o600)
                        # destructive-ok: reason=remove this subtest's own fixture record; boundary=one route file under this test's TemporaryDirectory
                        record.unlink()
                    self.assertEqual(results, [])
                    self.assertTrue(reason.startswith("route-record-unreadable:"), reason)

    def test_an_unrecognised_open_route_record_is_never_skipped_silently(self):
        # Skipping a real route record removes a release's protection, and that
        # is the direction that deletes data. A name the reader does not know is
        # adjudicated by content, not waved through: it keeps what it names,
        # and no longer fails the scan for every other release.
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            routes = self._routes_dir(base)
            self._record(routes / f"{self.ROUTE_ID}.json", str(base / "release"))
            legacy = routes / "2026-08-13_wwd-eval-labels.json"
            self._record(legacy, str(base / "other-release"))
            results, reason = self._scan(base)
            self.assertEqual(reason, "")
            self.assertEqual(sorted(results), sorted([
                (self.ROUTE_ID, str(base / "release")),
                (legacy.stem, str(base / "other-release")),
            ]))

    def test_a_closed_record_under_a_legacy_name_costs_nothing(self):
        # 79 such records exist on this machine, all closed. A closed record's
        # launch_home is stale by definition, so it must not poison the scan.
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            routes = self._routes_dir(base)
            self._record(routes / f"{self.ROUTE_ID}.json", str(base / "release"))
            legacy = routes / "2026-08-13_wwd-eval-labels.json"
            self._record(legacy, str(base / "other-release"))
            legacy.with_name(legacy.stem + ".outcome.json").write_text("{}", encoding="utf-8")
            results, reason = self._scan(base)
            self.assertEqual(reason, "")
            self.assertEqual([route_id for route_id, _ in results], [self.ROUTE_ID])


class ReleaseHeldByLiveProcessTest(unittest.TestCase):
    """A release a live process runs out of is in use, however it was launched.

    Measured 2026-09-06: three managed codex sessions had
    `AGENT_HOME=<releases/v2.110.1>` and had been alive two days, while jobs.log
    held only `done` rows for it and no activation named it. Restoring release
    pruning without this source would have deleted that tree out from under
    them. The scan bug had been shielding them since 2026-09-04.
    """

    def test_this_process_holds_its_own_interpreter_tree(self):
        # A positive case that needs no fixture process: this very interpreter's
        # cmdline names the test file, so the repo root is "held".
        held, why = distribution._release_held_by_live_process(
            Path(__file__).resolve().parents[2])
        self.assertTrue(held)
        self.assertTrue(why.startswith("live-process:"), why)

    def test_an_unrelated_tree_is_not_held(self):
        with tempfile.TemporaryDirectory() as tmp:
            held, why = distribution._release_held_by_live_process(Path(tmp))
            self.assertFalse(held, why)

    def test_a_real_release_script_holds_its_release_but_not_the_family(self):
        # `harness update` starts the obligation runner from the new release's
        # real script path with `--service-current <data>/current`. Until it
        # opens its code-root descriptor, that projection argument made every
        # release in the family look in use, so the superseded release survived
        # the update (install-lifecycle CI, run 41586869055).
        import subprocess
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            releases = base / "releases"
            old, new = releases / "v-old", releases / "v-new"
            for release in (old, new):
                (release / "utilities").mkdir(parents=True)
                (release / "utilities" / "runner.py").write_text(
                    "import sys\nsys.stdin.readline()\n", encoding="utf-8")
            current = base / "current"
            current.symlink_to(new, target_is_directory=True)

            def started(script):
                process = subprocess.Popen(
                    [sys.executable, str(script), "--service-current", str(current)],
                    stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    cwd=tmp)
                self.addCleanup(process.wait, 5)
                self.addCleanup(process.communicate, b"\n")
                return process

            runner = started(new / "utilities" / "runner.py")
            self.assertEqual(distribution._release_held_by_live_process(old), (False, ""))
            held, why = distribution._release_held_by_live_process(new)
            self.assertTrue(held)
            self.assertEqual(why, f"live-process:{runner.pid}")
            # A projected script still holds the whole family: which release
            # it loaded cannot be recovered from argv.
            projected = started(current / "utilities" / "runner.py")
            self.assertEqual(distribution._release_held_by_live_process(old),
                             (True, f"live-process:{projected.pid}:unsealed-projection"))

    def _release_family(self, tmp):
        base = Path(tmp).resolve()
        releases = base / "releases"
        old, new = releases / "v-old", releases / "v-new"
        for release in (old, new):
            (release / "utilities").mkdir(parents=True)
            (release / "utilities" / "runner.py").write_text(
                "import sys\nsys.stdin.readline()\n", encoding="utf-8")
        current = base / "current"
        current.symlink_to(old, target_is_directory=True)
        return old, new, current

    def _started(self, argv, cwd):
        import subprocess
        process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, cwd=cwd)
        self.addCleanup(process.wait, 5)
        self.addCleanup(process.communicate, b"\n")
        return process

    def test_a_process_started_through_current_keeps_the_old_release_after_rotation(self):
        with tempfile.TemporaryDirectory() as tmp:
            old, new, current = self._release_family(tmp)
            # Started while current named the old release, then current moves.
            projected = self._started(
                [sys.executable, str(current / "utilities" / "runner.py")], tmp)
            rotated = current.with_name("current.next")
            rotated.symlink_to(new, target_is_directory=True)
            # destructive-ok: reason=rotate this test's temporary current pointer; boundary=current symlink under TemporaryDirectory
            os.replace(rotated, current)
            self.assertEqual(os.path.realpath(current), str(new))
            self.assertEqual(distribution._release_held_by_live_process(old),
                             (True, f"live-process:{projected.pid}:unsealed-projection"))

    def _starting_at(self, process, when: float):
        """Report `when` as this one process's start time."""
        real = distribution._process_started_at
        return mock.patch.object(
            distribution, "_process_started_at",
            side_effect=lambda entry: when if entry.name == str(process.pid) else real(entry))

    def test_a_process_started_through_current_after_it_moved_holds_only_its_target(self):
        # A merge-line run started through `current` minutes after an update
        # held every installed release (54 kept on 2026-11-04). Starting after
        # the pointer's last move means it could only load the present target.
        import time
        margin = distribution._POINTER_ROTATION_MARGIN_SECONDS
        with tempfile.TemporaryDirectory() as tmp:
            old, new, current = self._release_family(tmp)
            rotated = current.with_name("current.next")
            rotated.symlink_to(new, target_is_directory=True)
            # destructive-ok: reason=rotate this test's temporary current pointer; boundary=current symlink under TemporaryDirectory
            os.replace(rotated, current)
            moved = distribution._pointer_moved_at(current)
            projected = self._started(
                [sys.executable, str(current / "utilities" / "runner.py")], tmp)
            held = (True, f"live-process:{projected.pid}:unsealed-projection")
            with self._starting_at(projected, moved + margin + 1):
                self.assertEqual(distribution._release_held_by_live_process(old), (False, ""))
            # Within the margin of the move, or before it, the family stays held.
            with self._starting_at(projected, moved + margin - 1):
                self.assertEqual(distribution._release_held_by_live_process(old), held)
            # A move time set into the past is not when the link moved: the
            # rename set its ctime (review 2026-11-27, a skewed last move).
            earlier = time.time() - 3600
            os.utime(current, (earlier, earlier), follow_symlinks=False)
            with self._starting_at(projected, earlier + margin + 600):
                self.assertEqual(distribution._release_held_by_live_process(old), held)
            # Any other link into the family keeps it held whatever the times.
            other = Path(tmp).resolve() / "pinned"
            other.symlink_to(new, target_is_directory=True)
            linked = self._started(
                [sys.executable, str(other / "utilities" / "runner.py")], tmp)
            # `utime` changed the link's ctime too: place the first process after it.
            moved = distribution._pointer_moved_at(current)
            with self._starting_at(projected, moved + margin + 1):
                self.assertEqual(distribution._release_held_by_live_process(old),
                                 (True, f"live-process:{linked.pid}:unsealed-projection"))

    def test_an_update_keeps_where_current_pointed_before_it_moved_it(self):
        # The update moves `current` right before it prunes, so every process
        # started through it predates that move. Started after the move before
        # it (remembered first), such a process can only hold that previous
        # target or the new one (RV-BC-P4A R1).
        import time
        margin = distribution._POINTER_ROTATION_MARGIN_SECONDS
        with tempfile.TemporaryDirectory() as tmp:
            old, new, current = self._release_family(tmp)
            mid = old.parent / "v-mid"
            (mid / "utilities").mkdir(parents=True)
            (mid / "utilities" / "runner.py").write_text(
                "import sys\nsys.stdin.readline()\n", encoding="utf-8")
            step = current.with_name("current.next")
            step.symlink_to(mid, target_is_directory=True)
            # destructive-ok: reason=rotate this test's temporary current pointer; boundary=current symlink under TemporaryDirectory
            os.replace(step, current)
            projected = self._started(
                [sys.executable, str(current / "utilities" / "runner.py")], tmp)
            with mock.patch.dict(distribution._PRIOR_POINTER_MOVES, clear=True):
                distribution._remember_prior_pointer_move(current)
                remembered = distribution._PRIOR_POINTER_MOVES[str(current)][0]
                time.sleep(0.05)
                step.symlink_to(new, target_is_directory=True)
                # destructive-ok: reason=rotate this test's temporary current pointer; boundary=current symlink under TemporaryDirectory
                os.replace(step, current)
                moved = distribution._pointer_moved_at(current)
                self.assertLess(remembered, moved)
                # Started after the remembered move, before this one.
                with self._starting_at(projected, remembered + margin + (moved - remembered) / 2):
                    self.assertEqual(distribution._release_held_by_live_process(old), (False, ""))
                    held = (True, f"live-process:{projected.pid}:unsealed-projection")
                    self.assertEqual(distribution._release_held_by_live_process(mid), held)
                    distribution._PRIOR_POINTER_MOVES.clear()
                    # Without the remembered move the whole family stays held.
                    self.assertEqual(distribution._release_held_by_live_process(old), held)

    def test_an_update_keeps_where_each_projected_link_pointed_before_it_moved(self):
        # A hook runs through its own link (`<home>/hooks/x.py`), not through `hearting`.
        # One hook alive during an update kept every superseded release (2026-12-25).
        import time
        margin = distribution._POINTER_ROTATION_MARGIN_SECONDS

        def moved_to(home: Path, release: Path) -> None:
            source = home / ".harness" / "bundles" / release.name / "source"
            source.parent.mkdir(parents=True)
            source.symlink_to(release, target_is_directory=True)
            for link, target in ((home / "hooks" / "hook.py", source / "utilities" / "runner.py"),
                                 (home / "tools", source / "utilities")):
                step = link.with_name(link.name + ".next")
                step.symlink_to(target)
                # destructive-ok: reason=rotate this test's own projected link; boundary=links under TemporaryDirectory
                os.replace(step, link)

        for name, pointer in (("hooks/hook.py", "hooks/hook.py"), ("tools/runner.py", "tools")):
            with self.subTest(started=name), tempfile.TemporaryDirectory() as tmp:
                old, new, _current = self._release_family(tmp)
                mid = old.parent / "v-mid"
                (mid / "utilities").mkdir(parents=True)
                (mid / "utilities" / "runner.py").write_text(
                    "import sys\nsys.stdin.readline()\n", encoding="utf-8")
                home = Path(tmp).resolve() / "home"
                (home / "hooks").mkdir(parents=True)
                moved_to(home, mid)
                (home / "hooks" / "own.py").symlink_to(mid / "utilities" / "runner.py")   # not a bundle link
                hook = self._started([sys.executable, str(home / name)], tmp)
                held = (True, f"live-process:{hook.pid}:unsealed-projection")
                with mock.patch.dict(distribution._PRIOR_POINTER_MOVES, clear=True):
                    distribution._remember_prior_projection_moves(home)
                    self.assertEqual(set(distribution._PRIOR_POINTER_MOVES),
                                     {str(home / "hooks" / "hook.py"), str(home / "tools")})
                    remembered = distribution._PRIOR_POINTER_MOVES[str(home / pointer)][0]
                    time.sleep(0.05)
                    moved_to(home, new)
                    moved = distribution._pointer_moved_at(home / pointer)
                    with self._starting_at(hook, remembered + margin + (moved - remembered) / 2):
                        self.assertEqual(distribution._release_held_by_live_process(old), (False, ""))
                        # The release it runs from is a folder above the file its link names.
                        self.assertEqual(distribution._release_held_by_live_process(mid), held)
                        self.assertEqual(distribution._release_held_by_live_process(new), held)
                        distribution._PRIOR_POINTER_MOVES.clear()
                        self.assertEqual(distribution._release_held_by_live_process(old), held)
                    # Started well after the move, it holds the present release and only that one.
                    with self._starting_at(hook, moved + margin + 1):
                        self.assertEqual(distribution._release_held_by_live_process(new), held)
                        self.assertEqual(distribution._release_held_by_live_process(mid), (False, ""))

    @unittest.skipUnless(shutil.which("node"), "needs the host's Node")
    def test_the_design_server_started_through_its_link_holds_only_its_own_release(self):
        # Each Claude window runs `~/.claude/tools/design-mcp/server.js`. Holding
        # no descriptor on its release, it kept every superseded one (2026-12-29:
        # 121 releases, a disk at 99%).
        import subprocess
        source = Path(__file__).resolve().parents[1] / "design-mcp"
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            own, other = base / "releases" / "v-own", base / "releases" / "v-other"
            other.mkdir(parents=True)
            shipped = own / "tools" / "design-mcp"
            registered = own / "adapters" / "claude" / "tools" / "design-mcp"
            shipped.mkdir(parents=True)
            registered.mkdir(parents=True)
            for name in ("server.js", "browser.mjs", "package.json"):
                shutil.copyfile(source / name, shipped / name)
                (registered / name).symlink_to(Path("../../../../tools/design-mcp") / name)
            tools = base / "claude-home" / "tools"
            tools.parent.mkdir()
            tools.symlink_to(own / "adapters" / "claude" / "tools", target_is_directory=True)
            # Empty stand-ins for the packages; the transport reads input as the real one does.
            for name, body in {
                    "@modelcontextprotocol/sdk/server/mcp.js":
                        "export class McpServer { tool() {} async connect() { process.stdin.resume(); } }",
                    "@modelcontextprotocol/sdk/server/stdio.js": "export class StdioServerTransport {}",
                    "zod/index.js": "const any = new Proxy(() => any, { get: () => any }); export const z = any;",
                    "sharp/index.js": "export default 1;"}.items():
                module = base / "node_modules" / name
                module.parent.mkdir(parents=True, exist_ok=True)
                module.write_text(body, encoding="utf-8")
                package = name.split("/")[:2 if name.startswith("@") else 1]
                base.joinpath("node_modules", *package, "package.json").write_text(
                    '{"type": "module", "main": "index.js"}', encoding="utf-8")
            server = subprocess.Popen(
                ["node", str(tools / "design-mcp" / "server.js")], cwd=base, text=True,
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            self.addCleanup(server.communicate, timeout=10)
            self.assertIn("[design-mcp] ready", server.stderr.readline())
            self.assertEqual(distribution._release_held_by_live_process(other), (False, ""))
            self.assertEqual(distribution._release_held_by_live_process(own),
                             (True, f"live-process:{server.pid}"))

    def test_a_release_cairn_sync_names_is_an_external_pin(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            pinned, other = base / "releases" / "v3.29.2", base / "releases" / "v3.30.0"
            for release in (pinned, other):
                release.mkdir(parents=True)
            config = base / "config" / "cairn-sync" / "config.json"
            config.parent.mkdir(parents=True)
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(base / "config")}):
                self.assertEqual(distribution._release_external_pin(pinned), "")    # no file
                config.write_text(json.dumps({"hearting_home": str(pinned), "schema": "x"}))
                self.assertEqual(distribution._release_external_pin(pinned), "external-pin:cairn-sync")
                self.assertEqual(distribution._release_external_pin(other), "")
                config.write_text("{not json")
                self.assertEqual(distribution._release_external_pin(pinned), "")
                config.write_text(json.dumps(["not", "an", "object"]))
                self.assertEqual(distribution._release_external_pin(pinned), "")

    def test_bytecode_of_a_removed_source_tree_goes_after_one_quiet_hour(self):
        import time
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            state, data = base / "state", base / "data"
            cache = state / "pycache"
            live_source = base / "src" / "live"
            live_source.mkdir(parents=True)

            def cache_of(source: Path) -> Path:
                path = cache.joinpath(*source.parts[1:])
                path.mkdir(parents=True, exist_ok=True)
                (path / "mod.cpython-312.pyc").write_bytes(b"pyc")
                return path

            live = cache_of(live_source)
            gone_old = cache_of(base / "src" / "removed-worktree")
            # Twelve levels below `/`, inside a tree that still exists.
            deep_source = base / "deep"
            while len(deep_source.parts) - 1 < 12:
                deep_source /= "d"
            self.assertEqual(len(deep_source.parts) - 1, 12)
            deep_source.parent.mkdir(parents=True, exist_ok=True)
            gone_deep = cache_of(deep_source)
            gone_new = cache_of(base / "tmp-root-just-removed")
            release = cache_of(data / "releases" / "v-gone")
            now = time.time()
            for path, minutes in ((live, 120), (gone_old, 120), (gone_deep, 120),
                                  (release, 120), (gone_new, 30)):
                for changed in (*path.iterdir(), path):
                    os.utime(changed, (now - minutes * 60,) * 2)
            with patch_split(distribution, "state_root", return_value=state), \
                    mock.patch.object(distribution, "data_root", return_value=data):
                removed = distribution._cleanup_orphan_source_pycache()
            self.assertEqual(sorted(removed), sorted([gone_old, gone_deep]))
            self.assertFalse(gone_old.exists())
            self.assertFalse(gone_deep.exists())
            # A live source, a recently used cache and release caches (their own
            # pin rules) stay.
            self.assertTrue(live.exists())
            self.assertTrue(gone_new.exists())
            self.assertTrue(release.exists())

    def test_code_given_with_c_or_m_leaves_the_script_unknown(self):
        script = "/data/releases/v-new/utilities/runner.py"
        for argv in (["python3", "-c", "pass", script],
                     ["python3", "-cpass", script],
                     ["python3", "-Icpass", script],
                     ["python3", "-Ic", "pass", script],
                     ["python3", "-m", "runner", script],
                     ["python3", "-Bm", "runner", script],
                     ["sh", "-lc", "true", script]):
            with self.subTest(argv=argv):
                self.assertIsNone(distribution._interpreted_script(argv))
        self.assertEqual(distribution._interpreted_script(["python3", "-u", script]), script)
        with tempfile.TemporaryDirectory() as tmp:
            old, new, current = self._release_family(tmp)
            # Code passed inside a combined flag may import through current
            # (the old release here); the real path after it is only data.
            code = ("-Icimport sys; sys.path.insert(0, sys.argv[2] + '/utilities'); "
                    "sys.stdin.readline()")
            process = self._started(
                [sys.executable, code, str(new / "utilities" / "runner.py"), str(current)], tmp)
            self.assertEqual(distribution._release_held_by_live_process(old),
                             (True, f"live-process:{process.pid}:unsealed-projection"))

    def test_an_unreadable_process_does_not_mark_every_release_in_use(self):
        # Some of our own processes deny /proc entirely (`(sd-pam)`), and pid 1
        # belongs to another user. If either were treated as undecidable, every
        # release would be in use -- the exact bug this change repairs. They are
        # skipped and counted instead, so the scan still reaches a verdict.
        #
        # The uid filter is noise reduction, not a correctness gate: with
        # unreadable processes skipped, ownership changes no verdict. Saying so
        # here rather than pretending this test proves it.
        with tempfile.TemporaryDirectory() as tmp:
            held, why = distribution._release_held_by_live_process(Path(tmp))
        self.assertFalse(held, why)



class RouteStaleOpenMirrorTest(unittest.TestCase):
    """P2: an unclosed route whose attempts all finished must stop pinning.

    A release is retained by four reference sources. The registry source holds
    one only while a row is `open`. The route source held one until the route
    was **closed** -- and a route whose only attempt died is never closed,
    because nobody runs `close` on a route that failed to launch.

    Measured 2026-09-06 on this machine, before the fix: `rt-0319e7bd` pinned
    `v2.107.0` and `rt-1ccafd47` pinned `v2.109.1`, each with a single `done`
    row carrying a `dead-*` note, no completion marker, no live process, and no
    other reference source naming them. `open-route:` was the sole reason, and
    it would never have expired.

    The direction that deletes data is releasing a release that is still needed,
    so every unknown keeps the pin: no sealed registry, an unreadable one, a
    malformed row, or **no rows at all**.
    """

    ROUTE_ID = "rt-0319e7bdb6bede69"

    def _routes_dir(self, base: Path) -> Path:
        routes = base / ".agent_reports" / ".runtime" / "routes"
        routes.mkdir(parents=True, exist_ok=True)
        return routes

    def _record(
        self, path: Path, launch_home: str, jobs: str | None, *, direct: bool = False,
    ) -> None:
        tuple_: dict = {"launch_home": {"kind": "launch_home", "path": launch_home}}
        if jobs is not None:
            tuple_["jobs_path"] = {"kind": "jobs_path", "path": jobs}
        record = {
            "route_id": path.stem, "schema_version": 2,
            "launch_compatibility_tuple": tuple_,
        }
        if direct:
            tuple_["contract_version"] = 1
            record.update({
                "effective_intensity": "direct",
                "execution_topology": "inline",
                "owner_dispatch_depth": 0,
                "max_dispatch_depth": 0,
                "nodes": [{
                    "id": "inline", "kind": "capability-owner",
                    "dispatch_depth": 0, "execution_surface": "inline",
                    "registered_worker": False, "terminal": True,
                    "completion_gate": "inline-complete",
                    "terminal_gate": "inline-complete",
                }],
            })
        path.write_text(json.dumps(record), encoding="utf-8")

    def _registry(self, path: Path, rows) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = []
        for status, meta in rows:
            lines.append("\t".join(
                ["2026-09-06T00:00:00Z", status, "repo", "worktree", "slug", meta]))
        path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")

    def _scan(self, base: Path, environ: dict | None = None, inventory: dict | None = None):
        with mock.patch.object(
            distribution, "_open_route_artifact_roots",
            return_value=([str(base / ".agent_reports")], [], ""),
        ):
            # `{}` on purpose: `stable_state_root` reads only the passed
            # mapping, so an empty one resolves no veto registry and the suite
            # can never read the operator's live jobs.log.
            return distribution._open_route_launch_homes(environ or {}, inventory=inventory)

    def _direct_no_rows(self, base: Path, *, inventory: dict | None = None):
        routes = self._routes_dir(base)
        jobs = base / "state" / "dispatch" / "jobs.log"
        self._record(
            routes / f"{self.ROUTE_ID}.json", str(base / "release"), str(jobs), direct=True,
        )
        self._registry(jobs, [])
        environ = {
            "HARNESS_STATE_ROOT": str(base / "state"),
            "HOME": str(base / "home"),
            "AGENT_DISPATCH_JOBS": str(jobs),
        }
        return self._scan(base, environ, inventory), environ, jobs

    def _pins(self, rows, *, jobs="present", write_registry=True):
        """Return whether the route still pins its launch_home."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        routes = self._routes_dir(base)
        jobs_path = base / "state" / "jobs.log"
        self._record(
            routes / f"{self.ROUTE_ID}.json", str(base / "release"),
            str(jobs_path) if jobs == "present" else jobs,
        )
        if write_registry:
            self._registry(jobs_path, rows)
        results, reason = self._scan(base)
        self.assertEqual(reason, "", "the scan itself must stay reliable")
        return [route_id for route_id, _ in results] == [self.ROUTE_ID]

    # -- the measured case ---------------------------------------------------

    def test_a_route_whose_only_attempt_died_stops_pinning(self):
        self.assertFalse(self._pins([
            ("done", f"route_id={self.ROUTE_ID},route_node=one-shot,"
                     "attempt_id=att-75b90f34764c4d62,"
                     "note=dead-launch-runtime-root-mismatch"),
        ]))

    def test_a_route_whose_attempt_completed_normally_also_stops_pinning(self):
        self.assertFalse(self._pins([
            ("done", f"route_id={self.ROUTE_ID},attempt_id=att-1,note=completed-marker"),
        ]))

    # -- everything that must keep the pin -----------------------------------

    def test_a_live_attempt_keeps_the_pin(self):
        for status in ("open", "running"):
            with self.subTest(status):
                self.assertTrue(self._pins([
                    ("done", f"route_id={self.ROUTE_ID},attempt_id=att-1"),
                    (status, f"route_id={self.ROUTE_ID},attempt_id=att-2"),
                ]), f"a {status} attempt is not finished work")

    def test_no_rows_at_all_keeps_the_pin(self):
        # Absence of evidence is not evidence of completion. A route compiled
        # but not yet launched has no rows -- and so does one whose rows were
        # pruned out from under it.
        self.assertTrue(self._pins([]))
        self.assertTrue(self._pins([
            ("done", "route_id=rt-someotherroute,attempt_id=att-x"),
        ]))

    def test_exact_historical_direct_inline_route_without_registry_rows_releases(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        (results, reason), _environ, _jobs = self._direct_no_rows(Path(tmp.name))
        self.assertEqual(reason, "")
        self.assertEqual(results, [])

    def test_direct_inline_no_row_result_does_not_depend_on_cwd_presence_or_project(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        roots = (base / "current-project", base / "other-project")
        for cwd in (roots[0], roots[1], base / "missing-project"):
            with self.subTest(cwd=cwd):
                if cwd != base / "missing-project":
                    cwd.mkdir(parents=True)
                (results, reason), environ, _jobs = self._direct_no_rows(base)
                route_file = base / ".agent_reports" / ".runtime" / "routes" / f"{self.ROUTE_ID}.json"
                row = json.loads(route_file.read_text(encoding="utf-8"))
                row["cwd"] = str(cwd)
                route_file.write_text(json.dumps(row), encoding="utf-8")
                results, reason = self._scan(base, environ)
                self.assertEqual(reason, "")
                self.assertEqual(results, [])

    def test_direct_inline_no_row_exception_does_not_cover_staged_or_unknown_routes(self):
        for mutate in (
            lambda row: row.update(effective_intensity="standard", execution_topology="staged"),
            lambda row: row.update(schema_version=99),
            lambda row: row["nodes"][0].update(registered_worker=True),
            lambda row: row["nodes"][0].update(terminal=False),
        ):
            with self.subTest(mutate=mutate):
                tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
                base = Path(tmp.name)
                routes = self._routes_dir(base)
                jobs = base / "state" / "dispatch" / "jobs.log"
                route_file = routes / f"{self.ROUTE_ID}.json"
                self._record(route_file, str(base / "release"), str(jobs), direct=True)
                row = json.loads(route_file.read_text(encoding="utf-8"))
                mutate(row)
                route_file.write_text(json.dumps(row), encoding="utf-8")
                self._registry(jobs, [])
                env = {"HARNESS_STATE_ROOT": str(base / "state"), "AGENT_DISPATCH_JOBS": str(jobs)}
                results, reason = self._scan(base, env)
                self.assertEqual(reason, "")
                self.assertEqual([route for route, _home in results], [self.ROUTE_ID])

    def test_direct_inline_no_rows_keeps_a_related_row_in_another_registry(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        (results, reason), environ, _sealed = self._direct_no_rows(base)
        self.assertEqual((results, reason), ([], ""))
        other = base / "other" / "jobs.log"
        self._registry(other, [("done", f"owner_route_id={self.ROUTE_ID},worker_type=owner,attempt_id=lost")])
        environ["AGENT_DISPATCH_JOBS"] = str(other)
        results, reason = self._scan(base, environ)
        self.assertEqual(reason, "")
        self.assertEqual([route for route, _home in results], [self.ROUTE_ID])

    def test_direct_inline_no_rows_keeps_when_a_veto_registry_is_unavailable(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        (_initial, _reason), environ, _sealed = self._direct_no_rows(base)
        environ["AGENT_DISPATCH_JOBS"] = str(base / "missing" / "jobs.log")
        results, reason = self._scan(base, environ)
        self.assertEqual(reason, "")
        self.assertEqual([route for route, _home in results], [self.ROUTE_ID])

    def test_direct_inline_no_rows_keeps_for_any_inline_finish_state(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        (initial, _reason), _environ, _jobs = self._direct_no_rows(base)
        self.assertEqual(initial, [])
        finish = (base / ".agent_reports" / ".runtime" / "inline-finish" / "v1"
                  / self.ROUTE_ID / "finish.json")
        finish.parent.mkdir(parents=True)
        finish.write_text("not-json\n", encoding="utf-8")
        (results, reason), _env, _jobs = self._direct_no_rows(base)
        self.assertEqual(reason, "")
        self.assertEqual([route for route, _home in results], [self.ROUTE_ID])

    def test_direct_inline_no_rows_keeps_when_session_route_chain_names_it(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        (_initial, _reason), environ, _jobs = self._direct_no_rows(base)
        chain_root = base / "route-chains"
        ledger = chain_root / "codex" / "session-fixture.jsonl"
        ledger.parent.mkdir(parents=True)
        ledger.write_text(json.dumps({
            "v": 1, "event": "start", "route_id": self.ROUTE_ID,
        }) + "\n", encoding="utf-8")
        environ["FLEET_ROUTE_CHAIN_DIR"] = str(chain_root)
        results, reason = self._scan(base, environ)
        self.assertEqual(reason, "")
        self.assertEqual([route for route, _home in results], [self.ROUTE_ID])

    def test_inline_finish_publication_changes_route_discovery_fingerprint(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        inventory: dict = {}
        (_initial, _reason), _environ, _jobs = self._direct_no_rows(base, inventory=inventory)
        snapshot = distribution._snapshot_discovery_inputs(inventory, [])
        finish = (base / ".agent_reports" / ".runtime" / "inline-finish" / "v1"
                  / self.ROUTE_ID / "finish.json")
        finish.parent.mkdir(parents=True)
        finish.write_text("pending\n", encoding="utf-8")
        self.assertTrue(distribution._discovery_inputs_changed(snapshot))

    def test_route_chain_publication_changes_route_discovery_fingerprint(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        inventory: dict = {}
        (_initial, _reason), environ, _jobs = self._direct_no_rows(base)
        chain_root = base / "route-chains"
        environ["FLEET_ROUTE_CHAIN_DIR"] = str(chain_root)
        self._scan(base, environ, inventory)
        snapshot = distribution._snapshot_discovery_inputs(inventory, [])
        ledger = chain_root / "codex" / "session-fixture.jsonl"
        ledger.parent.mkdir(parents=True)
        ledger.write_text(json.dumps({"v": 1, "event": "start", "route_id": self.ROUTE_ID}) + "\n",
                          encoding="utf-8")
        self.assertTrue(distribution._discovery_inputs_changed(snapshot))

    def test_a_missing_or_unreadable_registry_keeps_the_pin(self):
        self.assertTrue(self._pins([], write_registry=False))
        self.assertTrue(self._pins([], jobs=None))
        self.assertTrue(self._pins([], jobs=""))

    def test_a_malformed_registry_row_keeps_the_pin(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        routes = self._routes_dir(base)
        jobs_path = base / "state" / "jobs.log"
        self._record(routes / f"{self.ROUTE_ID}.json", str(base / "release"), str(jobs_path))
        jobs_path.parent.mkdir(parents=True)
        jobs_path.write_text(
            f"2026-09-06T00:00:00Z\tdone\trepo\tworktree\tslug\troute_id={self.ROUTE_ID}\n"
            "this row has too few fields\n", encoding="utf-8")
        results, reason = self._scan(base)
        self.assertEqual(reason, "")
        self.assertEqual([r for r, _ in results], [self.ROUTE_ID],
                         "a registry we cannot fully parse cannot certify completion")

    def test_a_closed_route_is_still_released_the_old_way(self):
        # The pre-existing rule must be untouched: an outcome sibling releases
        # the route even with a live row.
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        routes = self._routes_dir(base)
        jobs_path = base / "state" / "jobs.log"
        self._record(routes / f"{self.ROUTE_ID}.json", str(base / "release"), str(jobs_path))
        self._registry(jobs_path, [("open", f"route_id={self.ROUTE_ID},attempt_id=att-1")])
        (routes / f"{self.ROUTE_ID}.outcome.json").write_text("{}", encoding="utf-8")
        results, reason = self._scan(base)
        self.assertEqual(reason, "")
        self.assertEqual(results, [])

    # -- the two ways this could answer for the wrong route ------------------

    def test_only_the_routes_own_sealed_registry_can_declare_it_finished(self):
        # Defect C, B2: a registry this route never wrote to is not evidence
        # about it. Round 1 (M9): the first version of this test could not
        # falsify a union reader -- the sealed `open` row short-circuited before
        # any ambient row was read, so "sealed only" and "sealed union ambient"
        # gave the same verdict. The discriminating fixture is a sealed registry
        # with NO rows for the route and an ambient one that says `done`:
        # sealed-only keeps the pin, a union reader releases it.
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        routes = self._routes_dir(base)
        sealed = base / "sealed" / "jobs.log"
        ambient = base / "ambient" / "jobs.log"
        self._record(routes / f"{self.ROUTE_ID}.json", str(base / "release"), str(sealed))
        self._registry(sealed, [("done", "route_id=rt-1111111111111111,attempt_id=att-x")])
        self._registry(ambient, [("done", f"route_id={self.ROUTE_ID},attempt_id=att-1")])
        results, reason = self._scan(base, {"AGENT_DISPATCH_JOBS": str(ambient)})
        self.assertEqual(reason, "")
        self.assertEqual([r for r, _ in results], [self.ROUTE_ID],
                         "an ambient registry may not certify completion")

    def test_any_other_registry_may_still_veto_a_release(self):
        # The asymmetry that closes the alias hole (review 🟡6): only the sealed
        # registry may say "finished", but a live row ANYWHERE keeps the pin.
        # It can only ever be more conservative.
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        routes = self._routes_dir(base)
        sealed = base / "sealed" / "jobs.log"
        ambient = base / "ambient" / "jobs.log"
        self._record(routes / f"{self.ROUTE_ID}.json", str(base / "release"), str(sealed))
        self._registry(sealed, [("done", f"route_id={self.ROUTE_ID},attempt_id=att-1")])
        # sealed alone would release it
        self.assertEqual([r for r, _ in self._scan(base)[0]], [])
        self._registry(ambient, [("open", f"route_id={self.ROUTE_ID},attempt_id=att-2")])
        results, reason = self._scan(base, {"AGENT_DISPATCH_JOBS": str(ambient)})
        self.assertEqual(reason, "")
        self.assertEqual([r for r, _ in results], [self.ROUTE_ID])

    def test_a_live_depth1_owner_keeps_the_pin(self):
        # Round 1 (blocking 1): a depth-1 owner is not a route node -- its row
        # carries `owner_route_id` and never `route_id`. Matching only
        # `route_id=` made a live owner invisible, so a route whose node rows
        # were all terminal (the normal state between two serial stages, and the
        # whole of `code-report`) read as finished and dropped its pin while its
        # owner was still running. Measured on the live registry: 77 rows carry
        # `owner_route_id=` and no `route_id=`; 0 rows carry both.
        self.assertTrue(self._pins([
            ("done", f"route_id={self.ROUTE_ID},route_node=plan,attempt_id=att-1"),
            ("open", f"owner_route_id={self.ROUTE_ID},route_node=_owner,attempt_id=att-2"),
        ]), "a running owner is not finished work")

    def test_a_terminal_owner_row_alone_does_not_keep_the_pin(self):
        # The other half: `owner_route_id` must be read as this route's row for
        # BOTH verdicts, not only for keeping the pin.
        self.assertFalse(self._pins([
            ("done", f"owner_route_id={self.ROUTE_ID},route_node=_owner,attempt_id=att-2"),
        ]))

    def test_an_unclosed_owner_awaiting_correction_keeps_its_contract_release(self):
        for note, failure in (("dead-worker-blocked", "blocked"), ("dead-worker-fail", "fail")):
            with self.subTest(note=note):
                self.assertTrue(self._pins([
                    ("done", f"owner_route_id={self.ROUTE_ID},worker_type=owner,"
                             f"attempt_id=att-2,note={note},failure_class={failure}"),
                ]), "same-route correction still needs the sealed capabilities")

    def test_a_finished_replacement_releases_a_historical_owner_pause(self):
        self.assertFalse(self._pins([
            ("done", f"owner_route_id={self.ROUTE_ID},worker_type=owner,attempt_id=att-1,"
                     "note=dead-worker-blocked,failure_class=blocked"),
            ("done", f"owner_route_id={self.ROUTE_ID},worker_type=owner,attempt_id=att-2,"
                     "note=completed-marker,failure_class=pass"),
            ("done", f"route_id={self.ROUTE_ID},worker_type=stage,attempt_id=att-3,"
                     "note=dead-worker-blocked,failure_class=blocked"),
        ]), "only the current owner decides whether correction is still awaited")

    def test_a_settled_runtime_owner_keeps_its_same_route_contract_release(self):
        for note in ("dead-runtime-exit", "dead-runtime-error"):
            with self.subTest(note=note):
                self.assertTrue(self._pins([
                    ("done", f"owner_route_id={self.ROUTE_ID},worker_type=owner,"
                             f"attempt_id=att-2,note={note},launch_started=1,"
                             "supervisor_lease=flock-v1,supervisor_lease_file=/tmp/lease"),
                ]), "runtime continuation still reads the sealed capabilities")

    def test_runtime_retention_excludes_stale_launches_and_finished_replacements(self):
        for extra in ("launch_started=0,supervisor_lease=flock-v1,supervisor_lease_file=/tmp/lease",
                      "launch_started=1", "launch_started=1,supervisor_lease=flock-v1"):
            with self.subTest(extra=extra):
                self.assertFalse(self._pins([
                    ("done", f"owner_route_id={self.ROUTE_ID},worker_type=owner,"
                             f"attempt_id=att-1,note=dead-runtime-exit,{extra}"),
                ]), "an unstarted or unsupervised death has no settlement continuation")
        self.assertFalse(self._pins([
            ("done", f"owner_route_id={self.ROUTE_ID},worker_type=owner,attempt_id=att-1,"
                     "note=dead-runtime-exit,launch_started=1,supervisor_lease=flock-v1,"
                     "supervisor_lease_file=/tmp/lease"),
            ("done", f"owner_route_id={self.ROUTE_ID},worker_type=owner,attempt_id=att-2,"
                     "note=completed-marker,failure_class=pass"),
        ]), "a finished successor releases the historical runtime continuation")

    def test_a_closed_route_releases_even_an_answerable_owner(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        routes = self._routes_dir(base)
        jobs = base / "jobs.log"
        record = routes / f"{self.ROUTE_ID}.json"
        self._record(record, str(base / "release"), str(jobs))
        self._registry(jobs, [("done", f"owner_route_id={self.ROUTE_ID},worker_type=owner,"
                             "attempt_id=att-1,note=dead-worker-blocked,failure_class=blocked")])
        record.with_suffix(".outcome.json").write_text("{}", encoding="utf-8")
        self.assertEqual(self._scan(base), ([], ""))

    def test_the_standalone_pause_projection_matches_same_route_correction(self):
        # The embedded installer is stdlib-only. Check its projection against
        # the runtime's existing answerable result policy, including deaths.
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "utilities"))
        import route_authority
        for status in ("done", "killed", "cancelled", "open"):
            for note, failure in (("dead-worker-blocked", "blocked"),
                                  ("dead-worker-blocked", ""),
                                  ("dead-worker-fail", "fail"),
                                  ("dead-worker-fail", "runtime-error"),
                                  ("dead-launch-runtime-root-mismatch", "runtime-error"),
                                  ("dead-invalid-envelope", "fail"),
                                  ("completed-marker", "pass")):
                meta = {"worker_type": "owner", "owner_route_id": self.ROUTE_ID,
                        "note": note, "failure_class": failure}
                line = "\t".join(["date", status, "repo", "worktree", "att-1",
                                  ",".join(f"{k}={v}" for k, v in meta.items())])
                with self.subTest(status=status, note=note, failure=failure):
                    paused = distribution._route_registry_index(line)["paused"]
                    self.assertEqual(self.ROUTE_ID in paused,
                                     bool(route_authority.answerable_owner_end(status, meta)))
        base = {"worker_type": "owner", "owner_route_id": self.ROUTE_ID,
                "note": "dead-contract", "failure_class": "contract",
                "classifier_source": "supervisor-terminal-v1", "process_exit": "0",
                "reconcile_reason": "final-handoff-invalid", "terminal_event": "claude-result"}
        variants = [(base, True),
                    ({**base, "worker_type": "stage"}, False),
                    ({**base, "process_exit": "1"}, False),
                    ({**base, "reconcile_reason": "other"}, False),
                    ({**base, "classifier_source": "other"}, False)]
        for meta, expected in variants:
            line = "\t".join(["date", "done", "repo", "worktree", "att-1",
                              ",".join(f"{k}={v}" for k, v in meta.items())])
            with self.subTest(format_meta=meta):
                paused = distribution._route_registry_index(line)["paused"]
                self.assertEqual(self.ROUTE_ID in paused, expected)
                self.assertEqual(bool(route_authority.answerable_owner_end("done", meta)), expected)

    def test_installer_mirror_matches_route_authority(self):
        """Hand-built runtime-end shapes (SR rt-aad5, A39, A42); the installer copy and the runtime agree."""
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "utilities"))
        import route_authority
        owner = {"worker_type": "owner", "owner_route_id": self.ROUTE_ID, "launch_started": "1",
                 "supervisor_lease": "flock-v1", "supervisor_lease_file": "/tmp/lease"}
        rows = [
            ({**owner, "note": "dead-runtime-exit", "failure_class": "runtime"}, True),
            ({**owner, "note": "dead-runtime-error"}, True),
            ({**owner, "note": "dead-protocol", "failure_class": "protocol",
              "terminal_event": "dispatch.supervisor.error", "reconcile_reason": "terminal-event-missing"}, True),
            ({**owner, "note": "dead-protocol", "failure_class": "protocol",
              "terminal_event": "dispatch.supervisor.error", "reconcile_reason": "a-reason-no-harness-named-yet"}, True),
            ({**owner, "note": "dead-protocol", "failure_class": "protocol",
              "terminal_event": "dispatch.supervisor.done"}, False),
            ({**owner, "note": "dead-protocol", "failure_class": "protocol",
              "terminal_event": "dispatch.supervisor.error", "launch_started": "0"}, False),
            ({**owner, "note": "dead-protocol", "failure_class": "protocol",
              "terminal_event": "dispatch.supervisor.error", "supervisor_lease": ""}, False),
        ]
        for meta, expected in rows:
            line = "\t".join(["date", "done", "repo", "worktree", "att-1",
                              ",".join(f"{k}={v}" for k, v in meta.items())])
            with self.subTest(meta=meta):
                self.assertEqual(self.ROUTE_ID in distribution._route_registry_index(line)["paused"], expected)
                self.assertEqual(route_authority.runtime_owner_can_resume("done", meta), expected)

    def test_the_status_vocabulary_is_an_allowlist(self):
        # Round 1 (blocking 2): written first as a denylist of live states, so a
        # status word this reader does not know -- a partially written field, a
        # hand-repaired row, a word a future cycle adds the way killed/cancelled
        # were added before anything wrote them -- read as "this route is over".
        for status in ("queued", "", "DONE", "done-ish"):
            with self.subTest(status):
                self.assertTrue(self._pins([
                    (status, f"route_id={self.ROUTE_ID},attempt_id=att-1"),
                ]), f"unknown status {status!r} must keep the pin")
        for status in ("done", "killed", "cancelled"):
            with self.subTest(status):
                self.assertFalse(self._pins([
                    (status, f"route_id={self.ROUTE_ID},attempt_id=att-1"),
                ]), f"{status} is terminal in the rest of the tree")

    def test_a_longer_route_id_is_not_matched_by_its_own_prefix(self):
        # Round 1 (M8): the comment claimed two properties and the suite covered
        # one. `source_route_id=` was tested; prefix containment was not.
        self.assertTrue(self._pins([
            ("done", f"route_id={self.ROUTE_ID}ff,attempt_id=att-1"),
        ]))

    def test_a_record_whose_stem_and_body_disagree_keeps_the_pin(self):
        # Round 1 (🟡5): the caller reports `path.stem` as the route identity and
        # documents it as authoritative; reading `route_id` from the body was a
        # second source for that one value. 83 records on disk already disagree.
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        routes = self._routes_dir(base)
        jobs_path = base / "state" / "jobs.log"
        record = routes / f"{self.ROUTE_ID}.json"
        record.write_text(json.dumps({
            "route_id": "rt-1111111111111111", "schema_version": 2,
            "launch_compatibility_tuple": {
                "launch_home": {"kind": "launch_home", "path": str(base / "release")},
                "jobs_path": {"kind": "jobs_path", "path": str(jobs_path)},
            },
        }), encoding="utf-8")
        self._registry(jobs_path, [
            ("done", f"route_id={self.ROUTE_ID},attempt_id=att-1"),
            ("done", "route_id=rt-1111111111111111,attempt_id=att-2"),
        ])
        results, reason = self._scan(base)
        self.assertEqual(reason, "")
        self.assertEqual([r for r, _ in results], [self.ROUTE_ID])

    def test_terminality_never_rescues_a_record_that_names_no_launch_home(self):
        # Round 1 (M7): "an undecidable record stays undecidable" was tested only
        # for an UNPARSABLE record. The case where the ordering actually matters
        # is a record that parses, has a valid sealed registry with all-terminal
        # rows, and no `launch_home` -- `_UNDECIDABLE` (scan fails closed) versus
        # `None` (silently skipped, protection gone).
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        routes = self._routes_dir(base)
        jobs_path = base / "state" / "jobs.log"
        (routes / f"{self.ROUTE_ID}.json").write_text(json.dumps({
            "route_id": self.ROUTE_ID, "schema_version": 2,
            "launch_compatibility_tuple": {
                "jobs_path": {"kind": "jobs_path", "path": str(jobs_path)},
            },
        }), encoding="utf-8")
        self._registry(jobs_path, [("done", f"route_id={self.ROUTE_ID},attempt_id=att-1")])
        # The record names a release only through its sealed registry path:
        # that release stays, terminal rows or not.
        release = base / "data" / "releases" / "v3.61.10"
        release.mkdir(parents=True)
        record = routes / f"{self.ROUTE_ID}.json"
        record.write_text(record.read_text(encoding="utf-8").replace(
            str(jobs_path), str(release / ".dispatch" / "jobs.log")), encoding="utf-8")
        self._registry(release / ".dispatch" / "jobs.log",
                       [("done", f"route_id={self.ROUTE_ID},attempt_id=att-1")])
        with mock.patch.object(distribution, "data_root", return_value=base / "data"):
            results, reason = self._scan(base)
        self.assertEqual(reason, "")
        self.assertEqual(results, [(self.ROUTE_ID, str(release))])

    def test_a_lineage_field_is_not_this_routes_row(self):
        # `source_route_id=rt-x` contains `route_id=rt-x` as a substring. The
        # prefilter is allowed to match it; the confirmation must not.
        self.assertTrue(self._pins([
            ("done", f"source_route_id={self.ROUTE_ID},route_id=rt-1111111111111111,"
                     "attempt_id=att-1"),
        ]), "a continuation descendant's row says nothing about the ancestor")

    def test_an_undecidable_record_stays_undecidable(self):
        # Terminality is read from the record body, so it must never be able to
        # release a record we could not trust in the first place.
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        routes = self._routes_dir(base)
        (routes / f"{self.ROUTE_ID}.json").write_text("{ truncated", encoding="utf-8")
        (base / "data" / "releases" / "v-other").mkdir(parents=True)
        with mock.patch.object(distribution, "data_root", return_value=base / "data"):
            results, reason = self._scan(base)
        # It names no release, so it can hold none -- nor release one.
        self.assertEqual(reason, "")
        self.assertEqual(results, [])

_MODULE_HOME = None
_MODULE_ENVIRONMENT = None
_PREVIOUS_TEMP_DIR = None


def setUpModule() -> None:
    global _MODULE_HOME, _MODULE_ENVIRONMENT, _PREVIOUS_TEMP_DIR
    _MODULE_HOME = tempfile.TemporaryDirectory(prefix="ds-")
    _MODULE_ENVIRONMENT = fixture_env.patched_environment(
        Path(_MODULE_HOME.name) / "fixture", Path(__file__).resolve().parents[2],
        base={"PATH": os.environ.get("PATH", "")},
    )
    _MODULE_ENVIRONMENT.__enter__()
    temporary_root = Path(os.environ["HEARTING_FIXTURE_ROOT"]) / "tests-temp"
    temporary_root.mkdir(parents=True, exist_ok=True)
    _PREVIOUS_TEMP_DIR = tempfile.tempdir
    tempfile.tempdir = str(temporary_root)


def tearDownModule() -> None:
    global _MODULE_HOME, _MODULE_ENVIRONMENT, _PREVIOUS_TEMP_DIR
    tempfile.tempdir = _PREVIOUS_TEMP_DIR
    _PREVIOUS_TEMP_DIR = None
    if _MODULE_ENVIRONMENT is not None:
        _MODULE_ENVIRONMENT.__exit__(None, None, None)
        _MODULE_ENVIRONMENT = None
    if _MODULE_HOME is not None:
        _MODULE_HOME.cleanup()
        _MODULE_HOME = None


if __name__ == "__main__":
    unittest.main()
