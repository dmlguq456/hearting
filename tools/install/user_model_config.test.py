#!/usr/bin/env python3
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest import mock


HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location(
    "user_model_config", HERE / "user_model_config.py"
)
assert SPEC and SPEC.loader
CONFIG = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CONFIG)


class UserModelConfigTest(unittest.TestCase):
    def fixture(self):
        temporary = tempfile.TemporaryDirectory()
        root = Path(temporary.name)
        source = root / "source" / "models.conf"
        source.parent.mkdir()
        source.write_text("CFG_MODEL=default\n", encoding="utf-8")
        return temporary, root, source

    def test_seed_once_preserves_custom_bytes_across_source_updates(self):
        temporary, root, source = self.fixture()
        with temporary:
            home = root / "runtime"
            created = CONFIG.seed_model_config("claude", source, home)
            self.assertEqual(created["status"], "created")
            destination = home / "agent-config" / "models.conf"
            destination.write_bytes(b"CFG_MODEL=custom\n")
            before_mtime = destination.stat().st_mtime_ns
            source.write_bytes(b"CFG_MODEL=new-release\nCFG_MODEL_PROFILE_BALANCED=light:high\n")
            unchanged = CONFIG.seed_model_config("claude", source, home)
            self.assertEqual(unchanged["status"], "unchanged")
            self.assertEqual(destination.read_bytes(), b"CFG_MODEL=custom\n")
            self.assertEqual(destination.stat().st_mtime_ns, before_mtime)

    def test_fresh_claude_install_seeds_haiku_without_changing_balanced(self):
        root = HERE.parents[1]
        with mock.patch.object(sys, "path", [str(root / "utilities"), *sys.path]):
            from model_profile import resolve_runtime_profile

        source = root / "adapters" / "claude" / "config" / "models.conf"
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            self.assertEqual(CONFIG.seed_model_config("claude", source, home)["status"], "created")
            with mock.patch.object(sys, "path", [str(root / "utilities"), *sys.path]):
                light, receipt = resolve_runtime_profile("claude", "light", runtime=home)
                balanced, _ = resolve_runtime_profile("claude", "balanced", runtime=home)
            self.assertEqual(receipt.source, "user")
            self.assertEqual((light["model"], light["budget"]), ("claude-haiku-5-5", "xhigh"))
            self.assertEqual((balanced["model"], balanced["budget"]), ("sonnet", "high"))

    def test_codex_legacy_directory_link_migrates(self):
        temporary, root, source = self.fixture()
        with temporary:
            home = root / "runtime"
            home.mkdir()
            (home / "agent-config").symlink_to(source.parent, target_is_directory=True)
            result = CONFIG.seed_model_config("codex", source, home)
            destination = home / "agent-config" / "models.conf"
            self.assertEqual(result["status"], "migrated")
            self.assertTrue(destination.is_file())
            self.assertFalse((home / "agent-config").is_symlink())

    def test_foreign_links_block(self):
        temporary, root, source = self.fixture()
        with temporary:
            home = root / "runtime"
            foreign = root / "foreign"
            foreign.mkdir()
            home.mkdir()
            (home / "agent-config").symlink_to(foreign, target_is_directory=True)
            with self.assertRaises(CONFIG.UserModelConfigError):
                CONFIG.seed_model_config("codex", source, home)

    def test_dry_run_does_not_create_runtime_home(self):
        temporary, root, source = self.fixture()
        with temporary:
            home = root / "runtime"
            result = CONFIG.seed_model_config("opencode", source, home, dry_run=True)
            self.assertEqual(result["status"], "planned")
            self.assertFalse(home.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
