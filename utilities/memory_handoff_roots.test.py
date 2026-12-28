#!/usr/bin/env python3
"""The synthetic handoff scenario keeps per-account output boundaries."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import importlib.util
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

spec = importlib.util.spec_from_file_location("handoff_scenario", Path(__file__).with_name("memory_handoff_scenario.test.py"))
scenario = importlib.util.module_from_spec(spec)
spec.loader.exec_module(scenario)


class AccountRootsTest(unittest.TestCase):
    def test_uses_os_account_not_environment_and_keeps_three_separate_roots(self):
        with mock.patch.object(scenario.pwd, "getpwuid", return_value=SimpleNamespace(pw_name="example")), \
             mock.patch.dict(os.environ, {"HOME": "/tmp/another-user", "AGENT_ARTIFACT_ROOT": "/tmp/other"}):
            raw, artifact, runtime = scenario.account_roots()
        self.assertEqual(raw, Path("/home/nas/user/example/DB/_agent_raw/hearting"))
        self.assertEqual(artifact, Path("/home/nas/user/example/personal/hearting/.agent_reports"))
        self.assertEqual(runtime, Path("/home/nas/user/example/personal/hearting/.agent_runtime"))
        self.assertFalse(scenario.under(raw, artifact))
        self.assertFalse(scenario.under(runtime, artifact))
        self.assertFalse(scenario.under(raw.parent / "other", raw))

    def test_cli_accepts_only_the_role_root_or_temp(self):
        from contextlib import nullcontext

        roots = tuple(Path('/var/tmp/fixture-' + role) for role in ('raw', 'artifact', 'runtime'))
        raw, artifact, runtime = roots
        with mock.patch.object(scenario, 'account_roots', return_value=roots), \
             mock.patch.object(scenario, 'scenario_scratch', return_value=nullcontext(Path('/tmp/scratch'))), \
             mock.patch.object(scenario, 'run_replay', return_value=0) as replay:
            for raw_arg, output_arg in ((raw / 'cycle', artifact / 'cycle'),
                                        (Path('/tmp/raw-fixture'), Path('/tmp/output-fixture'))):
                with mock.patch.object(sys, 'argv', ['scenario', '--raw-dir', str(raw_arg),
                                                    '--output', str(output_arg)]):
                    self.assertEqual(scenario.main(), 0)
                replay.assert_called()
            for args in (['--raw-dir', '/var/tmp/outside/raw', '--output', str(artifact / 'cycle')],
                         ['--raw-dir', str(raw / 'cycle'), '--output', '/var/tmp/outside/artifact'],
                         ['--runtime-dir', '/var/tmp/outside/runtime']):
                with mock.patch.object(sys, 'argv', ['scenario', *args]), \
                     mock.patch.object(sys, 'stderr'):
                    with self.assertRaises(SystemExit) as rejected:
                        scenario.main()
                self.assertEqual(rejected.exception.code, 2)

    def test_missing_os_account_still_allows_temporary_replay_and_rejects_other_roots(self):
        from contextlib import nullcontext

        with mock.patch.object(scenario.pwd, 'getpwuid', side_effect=KeyError('unknown uid')) as lookup, \
             mock.patch.object(scenario, 'scenario_scratch', return_value=nullcontext(Path('/tmp/scratch'))), \
             mock.patch.object(scenario, 'run_replay', return_value=0) as replay:
            for args in ([], ['--raw-dir', '/tmp/fixture-raw', '--output', '/tmp/fixture-output']):
                with self.subTest(args=args), mock.patch.object(sys, 'argv', ['scenario', *args]):
                    self.assertEqual(scenario.main(), 0)
            self.assertEqual(replay.call_count, 2)
            lookup.assert_not_called()
            for args in (['--raw-dir', '/var/tmp/outside/raw', '--output', '/tmp/fixture-output'],
                         ['--raw-dir', '/tmp/fixture-raw', '--output', '/var/tmp/outside/artifact'],
                         ['--runtime-dir', '/var/tmp/outside/runtime']):
                with self.subTest(args=args), mock.patch.object(sys, 'argv', ['scenario', *args]), \
                     mock.patch.object(sys, 'stderr'):
                    with self.assertRaises(SystemExit) as rejected:
                        scenario.main()
                self.assertEqual(rejected.exception.code, 2)

    def test_symlink_escape_is_not_inside_the_authorized_root(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root = base / "root"
            root.mkdir()
            outside = base / "outside"
            outside.mkdir()
            (root / "link").symlink_to(outside, target_is_directory=True)
            self.assertTrue(scenario.under(root / "inside", root))
            self.assertFalse(scenario.under(root / "link" / "file", root))


if __name__ == "__main__":
    unittest.main()
