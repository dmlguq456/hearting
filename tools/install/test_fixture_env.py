#!/usr/bin/env python3

from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import os
from pathlib import Path
import hashlib
import tempfile
import unittest
from unittest import mock

import fixture_env
import safe_fs


class FixtureEnvironmentTest(unittest.TestCase):
    def test_all_path_selectors_are_rebound(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw).resolve()
            source = root / "source"
            source.mkdir()
            hostile = {
                "HOME": "/outside/home",
                "ZDOTDIR": "/outside/zdot",
                "XDG_CACHE_HOME": "/outside/cache",
                "TMPDIR": "/outside/tmp",
                "AGENT_DISPATCH_JOBS": "/outside/jobs.log",
                "HEARTING_MODEL_CONFIG_HOME": "/outside/model-config",
                "PATH": os.environ.get("PATH", ""),
            }
            env = fixture_env.build_environment(root / "fixture", source, base=hostile)
            fixture = Path(env["HEARTING_FIXTURE_ROOT"])
            path_keys = fixture_env._SCRUB - {"AGENT_HOME", "HEARTING_SAFE_LOCK_ROOT"}
            for key in path_keys:
                if key in env:
                    self.assertTrue(
                        Path(env[key]).is_relative_to(fixture),
                        f"{key} escaped fixture: {env[key]}",
                    )
            self.assertNotIn("HEARTING_MODEL_CONFIG_HOME", env)
            self.assertIn("unset HEARTING_MODEL_CONFIG_HOME", fixture_env.shell_exports(env))
            self.assertEqual(env["ZDOTDIR"], env["HOME"])
            self.assertEqual(env["AGENT_HOME"], str(source))

    def test_launcher_pinned_paths_do_not_survive_into_the_fixture(self) -> None:
        # A dispatched worker carries pins for the operator's real files
        # (HEARTING_USER_DISPATCH_DEFAULTS above all: build_worker_home sets it
        # so the worker still reads the user config). A fixture env built from
        # that worker env must not keep any of them pointing outside.
        pinned = {
            "DISPATCH_DEFAULTS_CONFIG": "/outside/hearting/dispatch-defaults.yaml",
            "HEARTING_USER_DISPATCH_DEFAULTS": '["/outside/hearting/dispatch-defaults.yaml"]',
            "COMPUTE_HOSTS_CONFIG": "/outside/hearting/compute-hosts.yaml",
            "CLAUDE_SECURESTORAGE_CONFIG_DIR": "/outside/claude-secure",
            "CLAUDE_HOME": "/outside/hearting-claude",
            "OPENCODE_CONFIG_DIR": "/outside/opencode-config",
            "OPENCODE_CONFIG": "/outside/opencode.json",
            "OPENCODE_DB": "/outside/opencode.db",
            "OPENCODE_AUTH": "/outside/auth.json",
            "OPENCODE_DATA_DIR": "/outside/opencode-data",
            "OPENCODE_DATA_HOME": "/outside/opencode-home",
            "OPENCODE_MODELS_PATH": "/outside/models.json",
            "OPENCODE_EXPORT_FILE": "/outside/export.json",
            "HEARTING_OPENCODE_MODELS_CACHE": "/outside/models-cache",
            "CODEX_SQLITE_HOME": "/outside/codex-sqlite",
            "HEARTING_WORKER_HOME": "/outside/worker-home",
            "AGENT_MODEL_GOVERNOR_ROOT": "/outside/governor",
            "AGENT_RUNTIME_DIR": "/outside/runtime",
            "AGENT_RAW_DATA_DIR": "/outside/raw",
            "AGENT_ARTIFACT_CYCLE_DIR": "/outside/cycle",
            "AGENT_ARTIFACT_OUTPUT_DIR": "/outside/output",
            "AGENT_ARTIFACT_PARENT_OUTPUT_DIR": "/outside/parent-output",
            "AGENT_ROUTE_FILE": "/outside/route.json",
            "AGENT_OWNER_ROUTE_FILE": "/outside/owner-route.json",
            "AGENT_DISPATCH_WORKTREE": "/outside/worktree",
            "AGENT_PEER_LEDGER_ROOT": "/outside/peer-ledger",
            "AGENT_WORKFLOW_ROOT": "/outside/workflow",
            "AGENT_DISPATCH_COMPLETION_STATE_FILE": "/outside/completion.json",
            "AGENT_DISPATCH_SUPERVISOR_LEASE_FILE": "/outside/lease.json",
            "AGENT_DISPATCH_EXECUTION_ACCESS_FILE": "/outside/grant.json",
            "HARNESS_DATA_ROOT": "/outside/harness-data",
            "MEM_SYNC_DIR": "/outside/mem-sync",
            "FLEET_SESSION_REGISTRY_DIR": "/outside/fleet-registry",
            "HERDR_SOCKET_PATH": "/outside/herdr.sock",
            "PYTHONPYCACHEPREFIX": "/outside/pycache",
            "CLAUDE_CODE_TMPDIR": "/outside/claude-tmp",
            "TMUX_TMPDIR": "/outside/tmux-tmp",
        }
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw).resolve()
            source = root / "source"
            source.mkdir()
            fixture = root / "fixture"
            env = fixture_env.build_environment(fixture, source, base=dict(pinned))
            for key, outside in pinned.items():
                self.assertNotEqual(env.get(key), outside, f"{key} survived the fixture env")
                if key in env:
                    self.assertTrue(
                        Path(env[key]).is_relative_to(fixture),
                        f"{key} escaped fixture: {env[key]}",
                    )
            self.assertEqual(env["CLAUDE_CODE_TMPDIR"], str(fixture))
            self.assertEqual(env["TMUX_TMPDIR"], str(fixture))
            self.assertIn("unset DISPATCH_DEFAULTS_CONFIG", fixture_env.shell_exports(env))

            # The 2026-12-17 incident shape: with the pin gone, the settings
            # writer's own path resolution lands inside the fixture (its
            # XDG_CONFIG_HOME), never on the operator's real config file.
            import dispatch_settings

            with fixture_env.patched_environment(fixture / "nested", source, base=dict(pinned)) as applied:
                self.assertNotIn("DISPATCH_DEFAULTS_CONFIG", applied)
                resolved = dispatch_settings.config_path()
                self.assertTrue(
                    resolved.is_relative_to(fixture / "nested"),
                    f"config_path escaped fixture: {resolved}",
                )
                self.assertEqual(resolved.name, "dispatch-defaults.yaml")

    def test_an_empty_or_relative_root_is_refused_instead_of_becoming_the_checkout(self) -> None:
        # A failed `mktemp -d` hands an empty root to `fixture_env.py shell "$TMP"`; resolving it
        # made the current checkout the fixture root and the caller's EXIT trap deleted it.
        for root in ("", "relative/root"):
            with self.assertRaises(ValueError):
                fixture_env.build_environment(root, Path(__file__).resolve().parents[2])
        import contextlib, io
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()) as out:
            rc = fixture_env.main(["shell", "", str(Path(__file__).resolve().parents[2])])
        self.assertEqual(rc, 2)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("nothing was exported", err.getvalue())

    def test_safe_fs_rejects_outside_target_before_lock_creation(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            base = Path(raw).resolve()
            fixture = base / "fixture"
            source = base / "source"
            source.mkdir()
            env = fixture_env.build_environment(fixture, source, base={})
            fixture_env.prepare_environment(env)
            lock_root = safe_fs._lock_root()
            outside = base / "outside"
            key = hashlib.sha256(os.fsencode(str(outside))).hexdigest()
            outside_lock = lock_root / f"{key}.lock"
            self.assertFalse(outside_lock.exists())
            with mock.patch.dict(os.environ, env, clear=True):
                with self.assertRaisesRegex(safe_fs.SafetyError, "target-outside-fixture"):
                    safe_fs.authority(
                        outside,
                        owner="fixture-test",
                        allowed_paths=(outside,),
                    )
            self.assertFalse(outside_lock.exists())


if __name__ == "__main__":
    unittest.main()
