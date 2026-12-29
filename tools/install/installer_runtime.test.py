#!/usr/bin/env python3
"""Installer-level fault injection at the Codex launcher retirement boundary.

`runtime_activation.test.py` and `runtime-activation.test.sh` already prove
`runtime_activation.py`'s own multi-runtime rollback and the end-to-end
protected-ingress lifecycle against a full adapter fixture. This module
isolates `installer.py`'s `cmd_runtime` rollback wiring instead: it stubs the
runtime-projection collaborator (`runtime_activation.capture_runtime_state` /
`activate` / `refresh` / `restore_runtime_state` / `discard_runtime_state`) so
a failure can be injected precisely after legacy launcher removal
(`HARNESS_INSTALLER_FAIL_AFTER_LAUNCHER=1`) and asserts the launcher state is
restored to its exact pre-transaction bytes.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import hashlib
import os
import json
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from argparse import Namespace
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import installer  # noqa: E402
import bootstrap  # noqa: E402
import herdr_integration  # noqa: E402
import codex_launcher  # noqa: E402
import runtime_activation  # noqa: E402
import fixture_env  # noqa: E402
import manifest  # noqa: E402
import paths  # noqa: E402


def _write_executable(path: Path) -> None:
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)


@contextmanager
def _stubbed_runtime_projection():
    fake_report = {"runtime": "codex", "freshness": "fresh", "next_action": "none"}
    with mock.patch.multiple(
        runtime_activation,
        validate_request=mock.DEFAULT,
        capture_runtime_state=mock.DEFAULT,
        seal_runtime_state=mock.DEFAULT,
        restore_runtime_state=mock.DEFAULT,
        discard_runtime_state=mock.DEFAULT,
        activate=mock.DEFAULT,
        refresh=mock.DEFAULT,
    ) as mocks:
        mocks["capture_runtime_state"].return_value = {
            "fake": "snapshot",
            "_sealed": True,
        }
        mocks["activate"].return_value = dict(fake_report)
        mocks["refresh"].return_value = dict(fake_report)
        yield mocks


class PeerReconnectTest(unittest.TestCase):
    def test_committed_install_reconnects_cached_displays_using_the_new_release(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            utility = root / "utilities/human_wait_state.py"
            utility.parent.mkdir()
            utility.touch()
            with mock.patch.object(installer.distribution.subprocess, "Popen") as launch:
                self.assertTrue(installer.distribution.reconnect_cached_displays(root))
                args, kwargs = launch.call_args
                self.assertEqual(args[0], [sys.executable, str(utility), "--reconnect-cache"])
                self.assertEqual(kwargs["env"]["AGENT_HOME"], str(root))
                launch.side_effect = OSError("fixture spawn failure")
                self.assertFalse(installer.distribution.reconnect_cached_displays(root))

    def test_activation_reconnects_resources_using_the_new_release(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            utility = root / "utilities" / "resource-observers.py"
            utility.parent.mkdir()
            utility.touch()
            with mock.patch.object(runtime_activation.subprocess, "Popen") as launch:
                self.assertTrue(runtime_activation.reconnect_resource_observers(root))
                args, kwargs = launch.call_args
                self.assertEqual(args[0], [sys.executable, str(utility)])
                self.assertEqual(kwargs['env']['AGENT_HOME'], str(root))
                launch.side_effect = OSError('fixture spawn failure')
                self.assertFalse(runtime_activation.reconnect_resource_observers(root))

    def test_callback_uses_activated_root_and_keeps_existing_registry(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            utility = root / "utilities" / "peer-steward.py"
            utility.parent.mkdir()
            utility.touch()
            with mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": "/fixture/jobs.log"}), \
                 mock.patch.object(runtime_activation.subprocess, "Popen") as launch:
                self.assertTrue(runtime_activation.reconnect_peer_obligations(root))
                args, kwargs = launch.call_args
                self.assertEqual(args[0], [sys.executable, str(utility), "__ensure-obligations",
                                           "--lifecycle-root", str(root)])
                self.assertEqual(kwargs["env"]["AGENT_HOME"], str(root))
                self.assertEqual(kwargs["env"]["AGENT_DISPATCH_JOBS"], "/fixture/jobs.log")


class LauncherCommitBoundaryTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.home = root / "home"
        self.vendor_bin = root / "vendor-bin"
        self.home.mkdir()
        self.vendor_bin.mkdir()
        self.codex_home = self.home / ".codex"
        self.vendor_codex = self.vendor_bin / "codex"
        _write_executable(self.vendor_codex)
        # Synthetic user-owned surfaces the plan names explicitly
        # (credentials, sessions, config): no launcher install, refresh,
        # uninstall, or rollback transaction in this module may ever touch
        # these bytes.
        self.codex_home.mkdir(parents=True)
        (self.codex_home / "sessions").mkdir()
        self.protected_files = {
            self.codex_home / "auth.json": "protected-credential\n",
            self.codex_home / "sessions" / "existing-session.jsonl": "protected-session\n",
            self.codex_home / "config.toml": "protected-config\n",
        }
        for path, content in self.protected_files.items():
            path.write_text(content, encoding="utf-8")
        env = fixture_env.build_environment(
            root,
            Path(__file__).resolve().parents[2],
            base={"PATH": os.environ.get("PATH", "")},
        )
        env.update({
            "CODEX_HOME": str(self.codex_home),
            "PATH": str(self.vendor_bin) + os.pathsep + env.get("PATH", ""),
            # An unsupported shell name makes `_profile_path()` return None
            # unconditionally, so no launcher/uninstall transaction in this
            # module ever resolves a profile path from the ambient
            # SHELL/ZDOTDIR/XDG_CONFIG_HOME of the process running the test
            # (which would otherwise point outside the private fixture home
            # at a real, unrelated shell startup file). Shell-specific
            # profile-mapping behavior is exhaustively covered by
            # `codex_launcher.test.py`, not this module.
            "SHELL": "/bin/installer-runtime-test-unsupported-shell",
        })
        env.pop("HARNESS_BIN_DIR", None)
        fixture_env.prepare_environment(env)
        self._env_patch = mock.patch.dict(os.environ, env, clear=True)
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        os.environ.pop("HARNESS_INSTALLER_FAIL_AFTER_LAUNCHER", None)
        self.addCleanup(os.environ.pop, "HARNESS_INSTALLER_FAIL_AFTER_LAUNCHER", None)
        os.environ.pop("HARNESS_INSTALLER_FAIL_AFTER_UNINSTALL_LAUNCHER", None)
        self.addCleanup(
            os.environ.pop, "HARNESS_INSTALLER_FAIL_AFTER_UNINSTALL_LAUNCHER", None
        )

    def _assert_protected_surfaces_untouched(self):
        for path, content in self.protected_files.items():
            self.assertEqual(
                path.read_text(encoding="utf-8"),
                content,
                f"protected user-owned surface was mutated: {path}",
            )

    def _install_legacy_launcher(self):
        result = codex_launcher.install(dry_run=False)
        self.assertEqual(result["status"], "created")

    def _args(self, command):
        return Namespace(
            runtime=["codex"],
            runtime_command=command,
            mode="linked",
            source=str(Path(self._tmp.name) / "source"),
            scope="global",
            strict=False,
            report_bundle_root=None,
        )

    def _uninstall_args(self):
        return Namespace(
            runtimes=["codex"],
            target="codex",
            scope="global",
            dry_run=False,
        )

    def test_packaged_distribution_activation_reaches_real_inventory_ensure(self):
        # Keep the real _activate_release argv construction and parser/cmd_runtime
        # consumer. Only runtime projection work is stubbed; ensure() is real.
        real_run = installer.distribution.subprocess.run
        def run_packaged(argv, *args, **kwargs):
            if not (isinstance(argv, list) and len(argv) > 1 and argv[0] == "sh"
                    and argv[1].endswith("tools/install/harness.sh")):
                return real_run(argv, *args, **kwargs)
            env = kwargs["env"]
            args = installer.build_parser().parse_args(argv[2:])
            with mock.patch.dict(os.environ, env, clear=True), _stubbed_runtime_projection():
                payload = installer.cmd_runtime(args)
            return type("Completed", (), {
                "returncode": payload["exit"], "stdout": json.dumps(payload), "stderr": ""
            })()

        with mock.patch.object(installer.distribution.subprocess, "run", side_effect=run_packaged):
            first = installer.distribution._activate_release(Path(__file__).resolve().parents[2], ["codex"])
        self.assertEqual(first["runtimes"], ["codex"])
        self.assertEqual(first["report"]["compute_hosts_config"]["status"], "created")
        inventory = Path(os.environ["XDG_CONFIG_HOME"]) / "hearting/compute-hosts.yaml"
        self.assertTrue(inventory.is_file())
        self.assertEqual(inventory.stat().st_mode & 0o777, 0o600)
        original = inventory.read_bytes()
        stamp = inventory.stat().st_mtime_ns
        inventory.write_text("user-owned inventory\n", encoding="utf-8")
        os.utime(inventory, ns=(stamp, stamp))
        with _stubbed_runtime_projection():
            args = installer.build_parser().parse_args([
                "runtime", "refresh", "--runtime", "codex", "--json",
            ])
            result = installer.cmd_runtime(args)
        self.assertEqual(result["exit"], installer.EXIT_OK)
        self.assertEqual(result["compute_hosts_config"]["status"], "preserved")
        self.assertEqual(inventory.read_text(encoding="utf-8"), "user-owned inventory\n")
        self.assertEqual(inventory.stat().st_mtime_ns, stamp)
        override = Path(self._tmp.name) / "custom-config" / "inventory.yaml"
        with mock.patch.dict(os.environ, {"COMPUTE_HOSTS_CONFIG": str(override)}), \
             _stubbed_runtime_projection():
            args = installer.build_parser().parse_args([
                "runtime", "refresh", "--runtime", "codex", "--json",
            ])
            result = installer.cmd_runtime(args)
        self.assertEqual(result["compute_hosts_config"]["status"], "created")
        self.assertTrue(override.is_file())
        self.assertEqual(inventory.read_text(encoding="utf-8"), "user-owned inventory\n")

    def test_real_packaged_harness_activation_creates_inventory(self):
        root = Path(__file__).resolve().parents[2]
        env = os.environ.copy()
        env["HARNESS_SCHEDULER_NO_ACTIVATE"] = "1"
        codex_config = Path(env["CODEX_HOME"]) / "config.toml"
        codex_config.write_text("", encoding="utf-8")
        result = subprocess.run(
            ["sh", str(root / "tools/install/harness.sh"), "runtime", "activate",
             "--runtime", "codex", "--mode", "packaged", "--source", str(root), "--json"],
            env=env, text=True, capture_output=True, timeout=180,
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["compute_hosts_config"]["status"], "created")
        self.assertTrue(any("compute-hosts-config: created" in line
                            for line in payload.get("lines", [])), payload)
        inventory = Path(env["XDG_CONFIG_HOME"]) / "hearting/compute-hosts.yaml"
        self.assertTrue(inventory.is_file())
        self.assertEqual(inventory.stat().st_mode & 0o777, 0o600)

    def test_activation_holding_more_path_locks_than_the_soft_open_file_limit_succeeds(self):
        # macOS starts every process, the launchd update job included, at a soft
        # limit of 256 open files, and a full activation holds about 250 path locks.
        import resource
        soft_limit = 64
        hard = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
        if hard != resource.RLIM_INFINITY and hard < 1024:
            self.skipTest("hard open-file limit too low to raise")
        root = Path(__file__).resolve().parents[2]
        needed = len(runtime_activation._activation_owned_paths("codex", str(root), "global"))
        self.assertGreater(needed, soft_limit)
        env = os.environ.copy()
        env["HARNESS_SCHEDULER_NO_ACTIVATE"] = "1"
        (Path(env["CODEX_HOME"]) / "config.toml").write_text("", encoding="utf-8")

        def lower_soft_limit():
            resource.setrlimit(resource.RLIMIT_NOFILE, (soft_limit, hard))

        result = subprocess.run(
            ["sh", str(root / "tools/install/harness.sh"), "runtime", "activate",
             "--runtime", "codex", "--mode", "linked", "--source", str(root), "--json"],
            env=env, text=True, capture_output=True, timeout=180, preexec_fn=lower_soft_limit,
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(json.loads(result.stdout)["exit"], installer.EXIT_OK)

    def test_refresh_keeps_shared_history_key_in_common_ensure_path(self):
        target = self.home / ".local/bin/hearting"
        target.parent.mkdir(parents=True)
        source = self.home / "hearting-source"
        _write_executable(source)
        target.symlink_to(source)
        launchers = [{"name": "hearting", "target": str(target),
                      "status": "unchanged"}]
        with _stubbed_runtime_projection(), \
             mock.patch.object(bootstrap, "install_launchers", return_value=launchers) as install, \
             mock.patch.object(herdr_integration, "ensure_history_key",
                               return_value={"status": "unchanged", "changed": False}) as ensure:
            result = installer.cmd_runtime(self._args("refresh"))
        self.assertEqual(result["exit"], installer.EXIT_OK)
        install.assert_called_once_with(dry_run=True)
        ensure.assert_called_once_with(str(target), dry_run=False)

    def test_refresh_and_activate_print_what_the_activation_did_to_the_model_table_once(self):
        launchers = [{"name": "hearting", "target": str(self.home / ".local/bin/hearting"),
                      "status": "unchanged"}]
        history = {"status": "unchanged", "changed": False}
        said = ["model follow: codex tier/deep a -> b (high) · backup models.conf.bak"]
        for command in ("refresh", "activate"):
            with self.subTest(command=command), _stubbed_runtime_projection() as mocks, \
                 mock.patch.object(bootstrap, "install_launchers", return_value=launchers), \
                 mock.patch.object(herdr_integration, "ensure_history_key", return_value=history):
                for name in ("activate", "refresh"):
                    mocks[name].return_value["model_follow_lines"] = list(said)
                result = installer.cmd_runtime(self._args(command))
            self.assertEqual(result["exit"], installer.EXIT_OK)
            self.assertEqual(result["lines"].count(said[0]), 1)
        with _stubbed_runtime_projection(), \
             mock.patch.object(bootstrap, "install_launchers", return_value=launchers), \
             mock.patch.object(herdr_integration, "ensure_history_key", return_value=history):
            result = installer.cmd_runtime(self._args("refresh"))
        self.assertEqual(result["exit"], installer.EXIT_OK)
        self.assertFalse([line for line in result["lines"] if line.startswith("model follow")])

    def test_an_activation_that_fails_after_it_edited_the_model_table_still_says_what_it_edited(self):
        said = "model follow: codex tier/deep a -> b (high) · backup models.conf.bak"

        def edit_then_fail(*_args, **_kwargs):
            runtime_activation.MODEL_FOLLOW_LINES.append(said)  # what `_follow_models` records
            raise runtime_activation.ActivationError("fixture failure after the table was edited")
        for command in ("activate", "refresh"):
            with self.subTest(command=command), _stubbed_runtime_projection() as mocks:
                mocks[command].side_effect = edit_then_fail
                result = installer.cmd_runtime(self._args(command))
            self.assertEqual(result["exit"], installer.EXIT_BLOCKED)
            self.assertEqual(result["lines"].count(said), 1)
            self.assertLess(result["lines"].index(said),
                            next(i for i, line in enumerate(result["lines"]) if ": blocked:" in line))

    def test_activation_reconnects_once_and_rollback_never_reconnects(self):
        with _stubbed_runtime_projection() as mocks, \
             mock.patch.object(runtime_activation, "reconnect_peer_obligations") as reconnect, \
             mock.patch.object(installer.distribution, "reconnect_cached_displays") as cache_reconnect:
            mocks["activate"].return_value["active_root"] = "/fixture/release"
            result = installer.cmd_runtime(self._args("activate"))
            self.assertEqual(result["exit"], installer.EXIT_OK)
            reconnect.assert_called_once_with("/fixture/release")
            cache_reconnect.assert_called_once_with("/fixture/release")
        os.environ["HARNESS_INSTALLER_FAIL_AFTER_LAUNCHER"] = "1"
        with _stubbed_runtime_projection() as mocks, \
             mock.patch.object(runtime_activation, "reconnect_peer_obligations") as reconnect, \
             mock.patch.object(installer.distribution, "reconnect_cached_displays") as cache_reconnect:
            mocks["refresh"].return_value["active_root"] = "/fixture/release"
            result = installer.cmd_runtime(self._args("refresh"))
            self.assertEqual(result["exit"], installer.EXIT_BLOCKED)
            reconnect.assert_not_called()
            cache_reconnect.assert_not_called()

    def test_injected_failure_after_launcher_retirement_restores_exact_prior_state(self):
        self._install_legacy_launcher()
        with _stubbed_runtime_projection():
            first = installer.cmd_runtime(self._args("activate"))
        # Activation itself retires the pre-existing launcher, so seed it
        # again to exercise rollback at the retirement boundary.
        self._install_legacy_launcher()
        self.assertEqual(first["exit"], installer.EXIT_OK)

        state_path = codex_launcher.state_path(self.codex_home)
        self.assertTrue(state_path.exists())
        wrapper_target = codex_launcher.wrapper_path(codex_launcher.default_bin_dir())
        self.assertTrue(wrapper_target.exists())
        committed_state_bytes = state_path.read_bytes()
        committed_wrapper_bytes = wrapper_target.read_bytes()

        os.environ["HARNESS_INSTALLER_FAIL_AFTER_LAUNCHER"] = "1"
        with _stubbed_runtime_projection() as mocks:
            second = installer.cmd_runtime(self._args("refresh"))
            restore_runtime_state = mocks["restore_runtime_state"]

        self.assertEqual(second["exit"], installer.EXIT_BLOCKED)
        self.assertIn("injected failure after launcher commit boundary", second["lines"][-1])
        restore_runtime_state.assert_called_once_with(
            {"fake": "snapshot", "_sealed": True}
        )

        # The installer's rollback restores the legacy wrapper and state to
        # their exact pre-refresh bytes.
        self.assertEqual(state_path.read_bytes(), committed_state_bytes)
        self.assertEqual(wrapper_target.read_bytes(), committed_wrapper_bytes)
        status = codex_launcher.status(codex_home=self.codex_home)
        self.assertTrue(status["installed"])
        self.assertEqual(status["real_command"], str(self.vendor_codex))
        self._assert_protected_surfaces_untouched()

    def test_no_injection_leaves_refresh_committed(self):
        self._install_legacy_launcher()
        for command in ("activate", "refresh"):
            with _stubbed_runtime_projection() as mocks:
                result = installer.cmd_runtime(self._args(command))
                discard_runtime_state = mocks["discard_runtime_state"]
                restore_runtime_state = mocks["restore_runtime_state"]
            self.assertEqual(result["exit"], installer.EXIT_OK)
            discard_runtime_state.assert_called_once_with(
                {"fake": "snapshot", "_sealed": True}
            )
            restore_runtime_state.assert_not_called()
        status = codex_launcher.status(codex_home=self.codex_home)
        self.assertFalse(status["installed"])
        self._assert_protected_surfaces_untouched()

    def test_reinstall_after_activate_is_idempotent_at_installer_level(self):
        self._install_legacy_launcher()
        with _stubbed_runtime_projection():
            first = installer.cmd_runtime(self._args("activate"))
        self.assertEqual(first["exit"], installer.EXIT_OK)
        state_path = codex_launcher.state_path(self.codex_home)
        wrapper_target = codex_launcher.wrapper_path(codex_launcher.default_bin_dir())
        self.assertFalse(state_path.exists())
        self.assertFalse(wrapper_target.exists())

        # Reinstall: activate again over an already-activated runtime.
        with _stubbed_runtime_projection() as mocks:
            second = installer.cmd_runtime(self._args("activate"))
            mocks["restore_runtime_state"].assert_not_called()

        self.assertEqual(second["exit"], installer.EXIT_OK)
        status = codex_launcher.status(codex_home=self.codex_home)
        self.assertFalse(status["installed"])
        self._assert_protected_surfaces_untouched()

    def test_full_uninstall_removes_managed_launcher(self):
        with _stubbed_runtime_projection():
            first = installer.cmd_runtime(self._args("activate"))
        self.assertEqual(first["exit"], installer.EXIT_OK)
        self._install_legacy_launcher()
        wrapper_target = codex_launcher.wrapper_path(codex_launcher.default_bin_dir())
        self.assertTrue(wrapper_target.exists())

        result = installer.cmd_uninstall(self._uninstall_args())
        self.assertEqual(result["exit"], installer.EXIT_OK)
        self.assertFalse(wrapper_target.exists())
        status = codex_launcher.status(codex_home=self.codex_home)
        self.assertFalse(status["installed"])
        self._assert_protected_surfaces_untouched()

    def test_full_global_uninstall_removes_managed_fleet_names_and_preserves_foreign(self):
        bin_dir = self.home / ".local" / "bin"
        bin_dir.mkdir(parents=True)
        foreign_target = self.home / "user-tools" / "fleet-monitor"
        foreign_target.parent.mkdir()
        foreign_target.write_text("user-owned\n", encoding="utf-8")
        (bin_dir / "fleet-monitor").symlink_to(foreign_target)

        installed = {
            row["name"]: row
            for row in bootstrap.install_launchers(home=self.home)
        }
        self.assertEqual(installed["fleet"]["status"], "created")
        self.assertEqual(installed["fleet-monitor"]["status"], "skipped-collision")
        self.assertEqual(installed["fleet2"]["status"], "created")
        fleet = bin_dir / "fleet"
        fleet2 = bin_dir / "fleet2"

        partial = installer.cmd_uninstall(self._uninstall_args())
        self.assertEqual(partial["exit"], installer.EXIT_OK)
        self.assertTrue(fleet.is_symlink())
        self.assertTrue(fleet2.is_symlink())

        full = installer.cmd_uninstall(Namespace(
            runtimes=["claude", "codex", "opencode"], target="all",
            scope="global", dry_run=False,
        ))
        self.assertEqual(full["exit"], installer.EXIT_OK, full["lines"])
        self.assertFalse(fleet.exists() or fleet.is_symlink())
        self.assertFalse(fleet2.exists() or fleet2.is_symlink())
        self.assertEqual((bin_dir / "fleet-monitor").resolve(), foreign_target.resolve())
        self.assertTrue(any(
            "common fleet-monitor launcher — preserved-foreign" in line
            for line in full["lines"]
        ))
        self._assert_protected_surfaces_untouched()

    def test_partial_uninstall_fault_injection_restores_exact_launcher_state(self):
        with _stubbed_runtime_projection():
            first = installer.cmd_runtime(self._args("activate"))
        self.assertEqual(first["exit"], installer.EXIT_OK)
        self._install_legacy_launcher()

        state_path = codex_launcher.state_path(self.codex_home)
        wrapper_target = codex_launcher.wrapper_path(codex_launcher.default_bin_dir())
        committed_state_bytes = state_path.read_bytes()
        committed_wrapper_bytes = wrapper_target.read_bytes()

        os.environ["HARNESS_INSTALLER_FAIL_AFTER_UNINSTALL_LAUNCHER"] = "1"
        result = installer.cmd_uninstall(self._uninstall_args())

        self.assertEqual(result["exit"], installer.EXIT_BLOCKED)
        self.assertIn(
            "injected failure after uninstall launcher commit boundary",
            result["lines"][-1],
        )

        # The launcher's own uninstall() call ran and committed (removed the
        # wrapper); the installer's rollback must have restored it — a
        # partial uninstall must never leave the protected ingress removed
        # while the rest of the runtime's uninstall never ran.
        self.assertTrue(wrapper_target.exists())
        self.assertEqual(state_path.read_bytes(), committed_state_bytes)
        self.assertEqual(wrapper_target.read_bytes(), committed_wrapper_bytes)
        status = codex_launcher.status(codex_home=self.codex_home)
        self.assertTrue(status["installed"])
        self.assertEqual(status["real_command"], str(self.vendor_codex))
        self._assert_protected_surfaces_untouched()


class StatusVersionSkewTest(unittest.TestCase):
    def _status_args(self, runtimes):
        return Namespace(runtimes=runtimes, target=None, scope="user", plugin=False)

    def _fake_activation(self, source_root):
        return {"freshness": "fresh", "mode": "packaged", "source_root": source_root}

    def _fake_driver(self, version):
        driver = mock.Mock()
        driver.status.return_value = {"channel": "dev", "version": version, "drift_count": 0}
        return driver

    def test_global_status_includes_passive_shell_wait_reason(self):
        args = Namespace(runtimes=["claude"], target=None, scope="global", plugin=False)
        client = mock.Mock()
        client.bindings.return_value = [{"harness": "claude", "sid": "sid-test"}]
        client.upgrade_wait_reason.return_value = "popup-open"
        with mock.patch.object(runtime_activation, "status", return_value=self._fake_activation("/src/claude")), \
             mock.patch.object(installer, "get_driver", return_value=self._fake_driver("1.0.0")), \
             mock.patch.object(installer.distribution, "managed_status", return_value=None), \
             mock.patch.object(installer.session_shell_install, "_client", return_value=client):
            result = installer.cmd_status(args)
        self.assertEqual(result["session_shell_waiting"][0]["reason"], "popup-open")
        self.assertTrue(any("sid-test" in line for line in result["lines"]))

    def test_status_reads_only_selected_runtime_shells(self):
        bindings = [{"harness": h, "sid": h + "-sid"} for h in ("claude", "codex", "opencode")]
        for flags, expected in ((["--runtime", "codex"], {"codex"}),
                                (["--runtime", "claude", "--runtime", "opencode"], {"claude", "opencode"}),
                                ([], {"claude", "codex", "opencode"})):
            with self.subTest(flags=flags):
                args = installer.build_parser().parse_args(["status", *flags])
                client = mock.Mock()
                client.bindings.return_value = bindings
                client.upgrade_wait_reason.return_value = "popup-open"
                with mock.patch.object(runtime_activation, "status", return_value=self._fake_activation("/src")), \
                     mock.patch.object(installer, "get_driver", return_value=self._fake_driver("1.0.0")), \
                     mock.patch.object(installer.distribution, "managed_status", return_value=None), \
                     mock.patch.object(installer.session_shell_install, "_client", return_value=client):
                    result = installer.cmd_status(args)
                self.assertEqual({item["harness"] for item in result["session_shell_waiting"]}, expected)
                self.assertEqual({call.args[0]["harness"] for call in client.upgrade_wait_reason.call_args_list}, expected)

    def test_status_reports_skew_when_runtimes_disagree(self):
        args = self._status_args(["claude", "codex"])
        drivers = {"claude": self._fake_driver("1.0.0"), "codex": self._fake_driver("2.0.0")}
        with mock.patch.object(runtime_activation, "status",
                               side_effect=lambda rt, scope: self._fake_activation(f"/src/{rt}")), \
             mock.patch.object(installer, "get_driver", side_effect=lambda rt: drivers[rt]):
            result = installer.cmd_status(args)
        self.assertTrue(any(line.startswith("version-skew:") for line in result["lines"]))
        self.assertTrue(any(line.startswith("next:") for line in result["lines"]))
        skew_checks = [c for c in result["checks"] if c["id"] == "runtime.version-skew"]
        self.assertEqual(len(skew_checks), 1)
        self.assertFalse(skew_checks[0]["ok"])
        self.assertEqual(result["version_skew"]["versions"], ["1.0.0", "2.0.0"])

    def test_status_exit_code_is_unchanged_under_skew(self):
        args = self._status_args(["claude", "codex"])
        drivers = {"claude": self._fake_driver("1.0.0"), "codex": self._fake_driver("2.0.0")}
        with mock.patch.object(runtime_activation, "status",
                               side_effect=lambda rt, scope: self._fake_activation(f"/src/{rt}")), \
             mock.patch.object(installer, "get_driver", side_effect=lambda rt: drivers[rt]):
            result = installer.cmd_status(args)
        self.assertEqual(result["exit"], installer.EXIT_OK)

    def test_status_is_silent_when_versions_agree(self):
        args = self._status_args(["claude", "codex"])
        drivers = {"claude": self._fake_driver("1.0.0"), "codex": self._fake_driver("1.0.0")}
        with mock.patch.object(runtime_activation, "status",
                               side_effect=lambda rt, scope: self._fake_activation(f"/src/{rt}")), \
             mock.patch.object(installer, "get_driver", side_effect=lambda rt: drivers[rt]):
            result = installer.cmd_status(args)
        self.assertFalse(any(line.startswith("version-skew:") for line in result["lines"]))
        self.assertNotIn("version_skew", result)

    def test_status_does_not_call_surface_skew(self):
        args = self._status_args(["claude", "codex"])
        drivers = {"claude": self._fake_driver("1.0.0"), "codex": self._fake_driver("1.0.0")}
        with mock.patch.object(runtime_activation, "status",
                               side_effect=lambda rt, scope: self._fake_activation(f"/src/{rt}")), \
             mock.patch.object(installer, "get_driver", side_effect=lambda rt: drivers[rt]), \
             mock.patch.object(runtime_activation, "surface_skew") as fake_skew:
            installer.cmd_status(args)
            fake_skew.assert_not_called()

    def _activation_unless(self, missing):
        def activation(rt, scope):
            if rt == missing:
                return {"freshness": "missing", "mode": None, "source_root": None}
            return self._fake_activation(f"/src/{rt}")
        return activation

    def test_status_ignores_a_runtime_that_was_never_installed(self):
        args = self._status_args(["claude", "codex", "opencode"])
        drivers = {"claude": self._fake_driver("1.0.0"), "codex": self._fake_driver("1.0.0"),
                   "opencode": self._fake_driver("not-installed")}
        with mock.patch.object(runtime_activation, "status",
                               side_effect=self._activation_unless("opencode")), \
             mock.patch.object(installer, "get_driver", side_effect=lambda rt: drivers[rt]):
            result = installer.cmd_status(args)
        self.assertIn("opencode: channel=dev version=not-installed drift=0 projection=not-activated",
                      result["lines"])
        self.assertFalse(any(line.startswith("version-skew:") for line in result["lines"]))
        self.assertNotIn("version_skew", result)

    def test_status_still_compares_a_copy_install_without_activation(self):
        args = self._status_args(["claude", "opencode"])
        drivers = {"claude": self._fake_driver("1.0.0"), "opencode": self._fake_driver("0.9.0")}
        with mock.patch.object(runtime_activation, "status",
                               side_effect=self._activation_unless("opencode")), \
             mock.patch.object(installer, "get_driver", side_effect=lambda rt: drivers[rt]):
            result = installer.cmd_status(args)
        self.assertEqual(result["version_skew"]["versions"], ["0.9.0", "1.0.0"])

    def _managed_status_lines(self, failure):
        args = Namespace(runtimes=["claude"], target=None, scope="global", plugin=False)
        managed = {"channel": "managed-release", "version": "v1.0.0", "release_root": "/r/v1.0.0",
                   "runtimes": ["claude"], "pinned_version": None, "auto_update_failure": failure}
        with mock.patch.object(installer.distribution, "managed_status", return_value=managed), \
             mock.patch.object(runtime_activation, "status",
                               side_effect=lambda rt, scope: self._fake_activation("/r/v1.0.0")):
            result = installer.cmd_status(args)
        self.assertEqual(result["exit"], installer.EXIT_OK)
        return [line for line in result["lines"] if line.startswith("auto-update:")]

    def test_status_says_in_one_line_that_the_last_scheduled_update_failed(self):
        failure = {"at": "2026-12-09T08:52:30.000001+00:00", "reason": "activation-timeout",
                   "detail": "runtime activation timed out after 300s"}
        self.assertEqual(self._managed_status_lines(failure), [
            "auto-update: last scheduled update failed at 2026-12-09T08:52:30Z"
            " (activation-timeout: runtime activation timed out after 300s)"
        ])
        self.assertEqual(self._managed_status_lines(None), [])

    def test_a_mac_timeout_line_names_the_one_step_that_moves_its_job(self):
        # Until an update run by hand moves an older plist, each scheduled run times out.
        failure = {"at": "2026-12-09T08:52:30+00:00", "reason": "activation-timeout",
                   "detail": "runtime activation timed out after 300s"}
        with mock.patch.dict(os.environ, {"HARNESS_TEST_PLATFORM": "darwin"}):
            darwin = self._managed_status_lines(failure)
            other = self._managed_status_lines({**failure, "reason": "release-unavailable"})
        self.assertEqual(darwin, [
            "auto-update: last scheduled update failed at 2026-12-09T08:52:30Z"
            " (activation-timeout: runtime activation timed out after 300s);"
            " next: run hearting update once by hand"
        ])
        self.assertFalse(other[0].endswith("once by hand"), other)
        with mock.patch.dict(os.environ, {"HARNESS_TEST_PLATFORM": "linux"}):
            linux = self._managed_status_lines(failure)
        self.assertEqual(linux, [
            "auto-update: last scheduled update failed at 2026-12-09T08:52:30Z"
            " (activation-timeout: runtime activation timed out after 300s)"
        ])


class ManagedUpdateSchedulerLineTest(unittest.TestCase):
    """`hearting update` says when the daily LaunchAgent was left unregistered."""

    def _lines(self, timer_refresh):
        args = Namespace(runtimes=None, dry_run=False, scope="global", plugin=False, reapply=False,
                         version=None, auto=False, force_prune_unproven=False)
        release = {"status": "up-to-date", "version": "v1.0.0", "release_root": "/r/v1.0.0",
                   "runtimes": [], "skipped": {}, "session_action": {}, "timer_refresh": timer_refresh}
        with mock.patch.object(installer.distribution, "is_managed", return_value=True), \
             mock.patch.object(installer.distribution, "update", return_value=release):
            result = installer.cmd_update(args)
        self.assertEqual(result["exit"], installer.EXIT_OK)
        self.assertEqual([check["id"] for check in result["checks"]], ["update.release"])
        return [line for line in result["lines"] if line.startswith("auto-update:")]

    def test_a_launch_agent_left_unregistered_is_said_with_its_next_step(self):
        self.assertEqual(self._lines({
            "status": "configured-manual", "kind": "launch-agent",
            "detail": "Bootstrap failed: 5: Input/output error\nmore",
        }), [
            "auto-update: the daily check could not be registered again"
            " (Bootstrap failed: 5: Input/output error); next: run hearting auto-update enable"
        ])

    def test_a_foreign_plist_a_working_job_and_linux_say_nothing(self):
        for refresh in (
            {"status": "skipped", "kind": "launch-agent", "detail": "ownership-unproved: foreign"},
            {"status": "registered", "kind": "launch-agent"},
            {"status": "refreshed", "kind": "launch-agent"},
            {"status": "current", "kind": "launch-agent"},
            {"status": "deferred", "kind": "launch-agent"},
            {"status": "configured-manual", "kind": "systemd-user", "detail": "no user bus"},
            {"status": "skipped", "kind": "systemd-user", "detail": "x"},
        ):
            self.assertEqual(self._lines(refresh), [], refresh)


class InstalledRuntimeTargetsTest(unittest.TestCase):
    """No target, or ``all``, names the runtimes installed here, not every known one."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        environment = fixture_env.patched_environment(
            self._tmp.name,
            Path(__file__).resolve().parents[2],
            base={"PATH": os.environ.get("PATH", "")},
        )
        environment.__enter__()
        self.addCleanup(environment.__exit__, None, None, None)

    def _write_record(self, record):
        record.parent.mkdir(parents=True, exist_ok=True)
        record.write_text("{}", encoding="utf-8")

    def _activate(self, runtime):
        self._write_record(paths.harness_state_dir(runtime, "global") / "activation.json")

    def _copy_install(self, runtime):
        self._write_record(manifest._manifest_path(runtime, "global"))

    def _args(self, target=None, runtimes=None):
        return Namespace(runtimes=runtimes, target=target, scope="global")

    def test_verify_default_names_the_installed_runtimes(self):
        self._activate("claude")
        self._copy_install("codex")
        for argv in (["verify"], ["verify", "all"]):
            with self.subTest(argv=argv):
                args = installer.build_parser().parse_args(argv)
                self.assertEqual(installer.resolve_runtimes(args, installed_only=True), ["claude", "codex"])

    def test_verify_default_names_every_runtime_when_none_is_installed(self):
        self.assertEqual(installer.resolve_runtimes(self._args(), installed_only=True),
                         list(installer.RUNTIMES))

    def test_named_runtime_is_kept_even_when_not_installed(self):
        self._activate("claude")
        self.assertEqual(installer.resolve_runtimes(self._args("opencode"), installed_only=True),
                         ["opencode"])
        self.assertEqual(
            installer.resolve_runtimes(self._args(runtimes=["opencode"]), installed_only=True),
            ["opencode"],
        )

    def test_other_commands_keep_every_runtime_by_default(self):
        self._activate("claude")
        self.assertEqual(installer.resolve_runtimes(self._args()), list(installer.RUNTIMES))

    def test_verify_does_not_check_a_runtime_that_was_never_installed(self):
        self._activate("claude")
        self._activate("codex")
        args = installer.build_parser().parse_args(["verify"])
        report = {"ok": True, "status": "ok", "freshness": "fresh", "next_action": "none"}
        with mock.patch.object(runtime_activation, "doctor", return_value=report) as doctor, \
             mock.patch.object(installer.verifier, "run") as legacy_checks, \
             mock.patch.object(installer.bootstrap, "compute_hosts_status",
                               return_value={"status": "missing", "target": "x"}), \
             mock.patch.object(installer.bootstrap, "compute_hosts_expected", return_value=False):
            result = installer.cmd_verify(args)
        self.assertEqual(result["runtime"], ["claude", "codex"])
        self.assertEqual([call.args[0] for call in doctor.call_args_list], ["claude", "codex"])
        legacy_checks.assert_not_called()
        self.assertFalse(any(check["id"].startswith("opencode.") for check in result["checks"]))

    def test_doctor_names_what_is_off_without_herdr_in_one_optional_line(self):
        args = installer.build_parser().parse_args(["runtime", "doctor", "--runtime", "claude"])
        report = {"ok": True, "status": "ok", "freshness": "fresh", "next_action": "none"}
        skew = {"ok": True, "surfaces": [], "compared": [], "skewed": []}
        real_which = shutil.which
        for herdr, expected in ((None, 1), ("/usr/bin/herdr", 0)):
            which = lambda name, _herdr=herdr: _herdr if name == "herdr" else real_which(name)
            # installer and host_probes share the one `shutil` module.
            with mock.patch.object(runtime_activation, "doctor", return_value=dict(report)), \
                 mock.patch.object(runtime_activation, "surface_skew", return_value=skew), \
                 mock.patch.object(installer.shutil, "which", side_effect=which):
                result = installer.cmd_runtime(args)
            optional = [line for line in result["lines"] if line.startswith("optional: herdr")]
            self.assertEqual(len(optional), expected)
            self.assertEqual(result["exit"], installer.EXIT_OK)

    def test_runtime_all_names_the_activated_runtimes(self):
        self._activate("claude")
        self._activate("codex")
        self._copy_install("opencode")  # a copy install has no activation to refresh
        for command in ("status", "doctor", "refresh"):
            self.assertEqual(installer._runtime_targets("all", command, "global"),
                             ["claude", "codex"])
            self.assertEqual(installer._runtime_targets(["all"], command, "global"),
                             ["claude", "codex"])
        self.assertEqual(installer._runtime_targets(["all"], "activate", "global"),
                         list(runtime_activation.RUNTIMES))

    def test_runtime_all_keeps_a_runtime_named_beside_it(self):
        self._activate("claude")
        self.assertEqual(installer._runtime_targets(["all", "opencode"], "refresh", "global"),
                         ["claude", "opencode"])

    def test_runtime_all_names_every_runtime_when_none_is_activated(self):
        self.assertEqual(installer._runtime_targets(["all"], "refresh", "global"),
                         list(runtime_activation.RUNTIMES))


class UpdateSkipHintTest(unittest.TestCase):
    def _update_args(self):
        return Namespace(dry_run=False, scope="global", plugin=False, reapply=False,
                         version="latest", runtimes=["claude", "codex", "opencode"],
                         auto=False, force_prune_unproven=False)

    def _managed_result(self, skipped):
        return {
            "status": "updated", "version": "9.9.9", "runtimes": [],
            "session_action": {}, "skipped": skipped, "release_root": "/releases/9.9.9",
            "preserved": [], "report_lines": [],
        }

    def test_each_closed_reason_gets_its_own_hint(self):
        skipped = {"claude": "missing", "codex": "linked", "opencode": "foreign"}
        with mock.patch.object(installer.distribution, "is_managed", return_value=True), \
             mock.patch.object(installer.distribution, "update", return_value=self._managed_result(skipped)):
            result = installer.cmd_update(self._update_args())
        hints = result["skipped_hints"]
        self.assertEqual(set(hints), {"claude", "codex", "opencode"})
        self.assertEqual(len(set(hints.values())), 3)
        for rt in ("claude", "codex", "opencode"):
            self.assertIn({"id": f"update.skipped.{rt}", "ok": False,
                           "detail": f"{skipped[rt]}: {hints[rt]}"}, result["checks"])

    def test_release_skipped_map_is_untouched(self):
        skipped = {"claude": "missing"}
        with mock.patch.object(installer.distribution, "is_managed", return_value=True), \
             mock.patch.object(installer.distribution, "update", return_value=self._managed_result(skipped)):
            result = installer.cmd_update(self._update_args())
        self.assertEqual(result["release"]["skipped"], skipped)

    def test_update_exit_code_is_unchanged(self):
        skipped = {"claude": "missing"}
        with mock.patch.object(installer.distribution, "is_managed", return_value=True), \
             mock.patch.object(installer.distribution, "update", return_value=self._managed_result(skipped)):
            result = installer.cmd_update(self._update_args())
        self.assertEqual(result["exit"], installer.EXIT_OK)

    def test_unknown_reason_keeps_legacy_line_format(self):
        skipped = {"claude": "some-new-reason"}
        with mock.patch.object(installer.distribution, "is_managed", return_value=True), \
             mock.patch.object(installer.distribution, "update", return_value=self._managed_result(skipped)):
            result = installer.cmd_update(self._update_args())
        self.assertIn("skipped: claude (some-new-reason)", result["lines"])
        self.assertNotIn("skipped_hints", result)

    def test_managed_update_prints_activation_preserved_paths(self):
        release = self._managed_result({})
        release["preserved"] = [{"runtime": "claude", "path": "/fixture/.claude/skill"}]
        release["report_lines"] = ["activation report detail"]
        with mock.patch.object(installer.distribution, "is_managed", return_value=True), \
             mock.patch.object(installer.distribution, "update", return_value=release):
            result = installer.cmd_update(self._update_args())
        self.assertIn("activation report detail", result["lines"])
        self.assertIn("preserved user-changed: /fixture/.claude/skill", result["lines"])


class ReapplyDryRunTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        environment = fixture_env.patched_environment(
            self._tmp.name,
            Path(__file__).resolve().parents[2],
            base={"PATH": os.environ.get("PATH", "")},
        )
        environment.__enter__()
        self.addCleanup(environment.__exit__, None, None, None)

    def test_manifest_dry_run_classifies_without_changing_runtime_tree(self):
        runtime_home = paths.runtime_home("claude")
        target = runtime_home / "settings.json"
        target.parent.mkdir(parents=True)
        target.write_bytes(b"user setting\n")
        state = paths.harness_state_dir("claude")
        pristine = state / "pristine" / "settings.json"
        pristine.parent.mkdir(parents=True)
        pristine.write_bytes(b"old setting\n")
        source = Path(self._tmp.name) / "canonical-settings.json"
        source.write_bytes(b"new setting\n")
        manifest._write_manifest(
            manifest._manifest_path("claude", "global"),
            {"version": "fixture", "files": {"settings.json": "old-hash"}},
        )
        before = {
            path.relative_to(runtime_home): path.read_bytes()
            for path in runtime_home.rglob("*")
            if path.is_file()
        }
        with mock.patch.object(
            manifest, "check_drift",
            return_value=[{"runtime": "claude", "path": "settings.json", "detail": "hash mismatch"}],
        ), mock.patch.object(
            manifest, "_three_way_merge",
            return_value=(True, b"user setting\nmerged setting\n", False, False),
        ):
            result = manifest.reapply(
                ["claude"], sources={"claude": {"settings.json": source}}, dry_run=True
            )
        after = {
            path.relative_to(runtime_home): path.read_bytes()
            for path in runtime_home.rglob("*")
            if path.is_file()
        }
        self.assertEqual(result["reapplied"], [{"runtime": "claude", "path": "settings.json"}])
        self.assertEqual(before, after)

    def test_cli_forwards_dry_run_and_reports_each_reapply_classification(self):
        args = Namespace(
            dry_run=True, scope="global", plugin=False, reapply=True,
            version="latest", runtimes=["claude"], auto=False,
            force_prune_unproven=False,
        )
        classified = {
            "reapplied": [{"runtime": "claude", "path": "settings.json"}],
            "conflicts": [{"runtime": "claude", "path": "conflict.json", "status": "conflict"}],
            "verify_failed": [{"runtime": "claude", "path": "verify.json", "status": "verify_failed"}],
            "missing": [{"runtime": "claude", "path": "missing.json"}],
        }
        with mock.patch.object(installer.distribution, "is_managed", return_value=False), \
             mock.patch.object(installer.manifest, "check_drift", return_value=[]), \
             mock.patch.object(installer.projector, "plan", return_value={"claude": []}), \
             mock.patch.object(installer.manifest, "reapply", return_value=classified) as reapply:
            result = installer.cmd_update(args)
        self.assertTrue(reapply.call_args.kwargs["dry_run"])
        self.assertIn("would reapply: claude/settings.json", result["lines"])
        self.assertIn("would reapply 1 file(s)", result["lines"])
        self.assertIn("conflict: claude/conflict.json (conflict)", result["lines"])
        self.assertIn("verify_failed: claude/verify.json (verify_failed)", result["lines"])
        self.assertIn("missing: claude/missing.json", result["lines"])

    def _tree_signature(self, root):
        if not root.exists():
            return ()
        entries = [root, *sorted(root.rglob("*"), key=os.fspath)]
        signature = []
        for path in entries:
            info = os.lstat(path)
            if stat.S_ISREG(info.st_mode):
                payload = hashlib.sha256(path.read_bytes()).hexdigest()
            elif stat.S_ISLNK(info.st_mode):
                payload = os.readlink(path)
            else:
                payload = None
            signature.append((
                str(path.relative_to(root)),
                stat.S_IFMT(info.st_mode),
                stat.S_IMODE(info.st_mode),
                payload,
                info.st_mtime_ns,
            ))
        return tuple(signature)

    def test_cli_dry_run_matches_real_git_merge_file_without_mutating_tree(self):
        if shutil.which("git") is None:
            self.skipTest("git is not installed")

        for scenario in ("clean", "conflict"):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as root:
                environment = fixture_env.build_environment(
                    root,
                    Path(__file__).resolve().parents[2],
                    base={"PATH": os.environ.get("PATH", "")},
                )
                fixture_env.prepare_environment(environment)
                with mock.patch.dict(os.environ, environment, clear=True):
                    runtime_home = paths.runtime_home("claude")
                    state = paths.harness_state_dir("claude")
                    runtime_home.mkdir(parents=True, exist_ok=True)
                    pristine_dir = state / "pristine"
                    pristine_dir.mkdir(parents=True, exist_ok=True)
                    base = b"managed=old\nshared=base\n"
                    if scenario == "clean":
                        local = b"managed=old\nshared=base\nlocal=user\n"
                        canonical = b"managed=new\nshared=base\n"
                    else:
                        local = b"managed=local\nshared=base\n"
                        canonical = b"managed=canonical\nshared=base\n"
                    dest = runtime_home / "settings.json"
                    dest.write_bytes(local)
                    pristine = pristine_dir / "settings.json"
                    pristine.write_bytes(base)
                    no_source = runtime_home / "no-source.json"
                    no_source.write_bytes(b"user-only\n")
                    missing_path = "missing.json"
                    no_source_pristine = pristine_dir / "no-source.json"
                    no_source_pristine.write_bytes(b"canonical-old\n")
                    source = Path(root) / "canonical-settings.json"
                    source.write_bytes(canonical)
                    manifest._write_manifest(
                        manifest._manifest_path("claude", "global"),
                        {
                            "schema": 1,
                            "runtime": "claude",
                            "scope": "global",
                            "version": "fixture",
                            "timestamp": "fixture",
                            "files": {
                                "settings.json": hashlib.sha256(base).hexdigest(),
                                "no-source.json": hashlib.sha256(b"canonical-old\n").hexdigest(),
                                missing_path: hashlib.sha256(b"missing\n").hexdigest(),
                            },
                        },
                    )
                    args = Namespace(
                        dry_run=True, scope="global", plugin=False, reapply=True,
                        version="latest", runtimes=["claude"], auto=False,
                        force_prune_unproven=False,
                    )
                    plan = {"claude": [{
                        "action": "copy_once", "dest": str(dest), "source": str(source)
                    }]}

                    def update(dry_run):
                        args.dry_run = dry_run
                        with mock.patch.object(
                            installer.distribution, "is_managed", return_value=False
                        ), mock.patch.object(
                            installer.projector, "plan", return_value=plan
                        ):
                            return installer.cmd_update(args)

                    before_home = self._tree_signature(runtime_home)
                    before_state = self._tree_signature(state)
                    dry = update(True)
                    self.assertEqual(before_home, self._tree_signature(runtime_home))
                    self.assertEqual(before_state, self._tree_signature(state))
                    self.assertFalse((state / "local-patches" / "settings.json").exists())
                    self.assertFalse((state / "local-patches" / "backup-meta.json").exists())
                    self.assertIn("missing: claude/missing.json", dry["lines"])
                    self.assertIn(
                        "verify_failed: claude/no-source.json (no canonical source provided)",
                        dry["lines"],
                    )

                    args.dry_run = False
                    real = update(False)
                    self.assertEqual(
                        [line.replace("would reapply:", "reapplied:") for line in dry["lines"]
                         if line.startswith(("would reapply:", "conflict:", "verify_failed:", "missing:"))],
                        [line for line in real["lines"]
                         if line.startswith(("reapplied:", "conflict:", "verify_failed:", "missing:"))],
                    )


_MODULE_HOME = None
_MODULE_ENVIRONMENT = None
_PREVIOUS_TEMP_DIR = None


def setUpModule():
    global _MODULE_HOME, _MODULE_ENVIRONMENT, _PREVIOUS_TEMP_DIR
    _MODULE_HOME = tempfile.TemporaryDirectory(prefix="ir-")
    _MODULE_ENVIRONMENT = fixture_env.patched_environment(
        Path(_MODULE_HOME.name) / "fixture",
        Path(__file__).resolve().parents[2],
        base={"PATH": os.environ.get("PATH", "")},
    )
    _MODULE_ENVIRONMENT.__enter__()
    temporary_root = Path(os.environ["HEARTING_FIXTURE_ROOT"]) / "tests-temp"
    temporary_root.mkdir(parents=True, exist_ok=True)
    _PREVIOUS_TEMP_DIR = tempfile.tempdir
    tempfile.tempdir = str(temporary_root)


def tearDownModule():
    global _MODULE_HOME, _MODULE_ENVIRONMENT, _PREVIOUS_TEMP_DIR
    tempfile.tempdir = _PREVIOUS_TEMP_DIR
    _PREVIOUS_TEMP_DIR = None
    if _MODULE_ENVIRONMENT is not None:
        _MODULE_ENVIRONMENT.__exit__(None, None, None)
        _MODULE_ENVIRONMENT = None
    if _MODULE_HOME is not None:
        _MODULE_HOME.cleanup()
        _MODULE_HOME = None


class InstallPermissionNoticeTest(unittest.TestCase):
    """The install summary announces the bypass default for Claude workers."""

    @staticmethod
    def _render(result, as_json=False, **kwargs):
        import contextlib
        import io
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            installer.distribution._print_result(result, as_json, **kwargs)
        return out.getvalue()

    def test_install_with_claude_names_default_and_file(self):
        text = self._render({"status": "installed", "runtimes": ["claude", "codex"]}, install_notice=True)
        for needle in ("bypass", "dispatch-defaults.yaml", "claude_permission_mode", "allowlist"):
            self.assertIn(needle, text)

    def test_other_runtimes_and_updates_stay_quiet(self):
        self.assertNotIn("bypass", self._render({"status": "installed", "runtimes": ["codex"]}, install_notice=True))
        self.assertNotIn("bypass", self._render({"status": "updated", "runtimes": ["claude"]}))

    def test_json_output_is_unchanged(self):
        text = self._render({"status": "installed", "runtimes": ["claude"]}, True, install_notice=True)
        self.assertNotIn("bypass", text)


class InstallEntranceNoticeTest(unittest.TestCase):
    """The install summary ends with where results land and how to open them."""

    def test_the_entrance_line_names_the_artifact_place_and_the_command(self):
        line = installer._ui_text("install.entrance")
        self.assertTrue(line)
        self.assertIn(".agent_reports/", line)
        self.assertIn("hearting reports", line)


if __name__ == "__main__":
    unittest.main()
