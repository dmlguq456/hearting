"""The managed Codex footer apply adds current identity without replacing user settings."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "utilities"))
import codex_queue_delivery  # noqa: E402

SCRIPT = ROOT / "adapters/codex/bin/apply-tui-config.sh"
FRAGMENT = ROOT / "adapters/codex/config/tui-statusline.toml"


class NewCodexHomeTest(unittest.TestCase):
    """Whichever command writes a Codex setting first makes the home private; an existing home keeps its mode."""

    INSTALLER = [sys.executable, str(ROOT / "tools/install/installer.py")]
    ENTRIES = {
        "apply-tui-config": [str(SCRIPT)],
        "preflight tui-config": [str(ROOT / "adapters/codex/bin/preflight.sh"), "tui-config"],
        "install-runtime-projection": [str(ROOT / "adapters/codex/bin/install-runtime-projection.sh")],
        "install": [*INSTALLER, "install", "codex"],
        "runtime activate": [*INSTALLER, "runtime", "activate", "--runtime", "codex", "--mode", "linked", "--source", str(ROOT)],
        "model config seed": [sys.executable, str(ROOT / "tools/install/user_model_config.py"), "--adapter", "codex",
                              "--source", str(ROOT / "adapters/codex/config/models.conf"), "--runtime-home", "{home}"],
    }

    def run_entry(self, command, root, agent_home=ROOT):
        user, home = root / "user", root / "user/.codex"
        user.mkdir(exist_ok=True)
        env = {**os.environ, "HOME": str(user), "CODEX_HOME": str(home), "AGENT_HOME": str(agent_home),
               "XDG_STATE_HOME": str(user / ".local/state"), "XDG_DATA_HOME": str(user / ".local/share"),
               "XDG_CONFIG_HOME": str(user / ".config"), "XDG_CACHE_HOME": str(user / ".cache"),
               "PYTHONDONTWRITEBYTECODE": "1"}
        done = subprocess.run([part.format(home=home) for part in command], env=env, cwd=root, umask=0o002,
                              capture_output=True, text=True, timeout=120, check=False)
        self.assertEqual(done.returncode, 0, done.stdout[-1500:] + done.stderr[-1500:])
        return home

    def test_every_first_writer_makes_a_home_the_native_history_reader_accepts(self):
        for name, command in self.ENTRIES.items():
            with self.subTest(entry=name), tempfile.TemporaryDirectory(prefix="codex-home-") as temp:
                home = self.run_entry(command, Path(temp))
                self.assertEqual(stat.S_IMODE(home.stat().st_mode), 0o700)
                self.assertTrue(codex_queue_delivery._native_file(home, directory=True))

    def test_a_packaged_activation_builds_its_bundle_in_a_private_home(self):
        sys.path.insert(0, str(ROOT / "tools/install"))
        self.addCleanup(sys.path.remove, str(ROOT / "tools/install"))
        import runtime_activation
        self.addCleanup(os.umask, os.umask(0o002))
        for name, mode, expected in (("new", None, 0o700), ("existing", 0o775, 0o775)):
            with self.subTest(home=name), tempfile.TemporaryDirectory(prefix="codex-home-") as temp:
                release, home = Path(temp) / "release", Path(temp) / "user/.codex"
                release.mkdir()
                (release / "RELEASE_VERSION").write_text("v0.0.0\n", encoding="utf-8")
                if mode is not None:
                    home.mkdir(parents=True)
                    home.chmod(mode)
                with mock.patch.dict(os.environ, {"CODEX_HOME": str(home)}):
                    bundle = runtime_activation._build_bundle("codex", release, "release:v0.0.0:fixture", "global")
                self.assertTrue(bundle.is_relative_to(home))
                self.assertEqual(stat.S_IMODE(home.stat().st_mode), expected)

    def test_a_projection_without_the_tui_fragment_still_links_into_a_private_home(self):
        for name, mode, expected in (("new", None, 0o700), ("existing", 0o775, 0o775)):
            with self.subTest(home=name), tempfile.TemporaryDirectory(prefix="codex-home-") as temp:
                partial, config = Path(temp) / "partial", Path(temp) / "partial/adapters/codex/config"
                config.mkdir(parents=True)
                (config / "models.conf").write_bytes((ROOT / "adapters/codex/config/models.conf").read_bytes())
                (partial / "adapters/codex/bin").symlink_to(ROOT / "adapters/codex/bin", target_is_directory=True)
                for part in ("core", "tools", "utilities", "codex_setting"):
                    (partial / part).symlink_to(ROOT / part, target_is_directory=True)
                if mode is not None:
                    existing = Path(temp) / "user/.codex"
                    existing.mkdir(parents=True)
                    existing.chmod(mode)
                home = self.run_entry(self.ENTRIES["install-runtime-projection"], Path(temp), partial)
                self.assertFalse((home / "config.toml").exists())
                self.assertTrue((home / "hooks.json").is_symlink())
                self.assertEqual(stat.S_IMODE(home.stat().st_mode), expected)

    def test_an_existing_home_keeps_its_mode(self):
        for name in ("apply-tui-config", "install-runtime-projection", "model config seed"):
            with self.subTest(entry=name), tempfile.TemporaryDirectory(prefix="codex-home-") as temp:
                existing = Path(temp) / "user/.codex"
                existing.mkdir(parents=True)
                existing.chmod(0o775)
                home = self.run_entry(self.ENTRIES[name], Path(temp))
                self.assertEqual(stat.S_IMODE(home.stat().st_mode), 0o775)


class ApplyTuiConfigTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="codex-tui-apply-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "home"
        self.codex_home = self.root / "codex"
        self.home.mkdir()
        self.codex_home.mkdir()
        self.config = self.codex_home / "config.toml"

    def apply_config(self):
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(self.home),
            "CODEX_HOME": str(self.codex_home),
            "AGENT_HOME": str(ROOT),
            "LC_ALL": "C.UTF-8",
        }
        return subprocess.run([str(SCRIPT)], env=env, capture_output=True,
                              text=True, check=False)

    def test_custom_footer_and_unrelated_values_are_preserved(self):
        custom = ["project-name", "git-branch", "context-used", "model-with-reasoning",
                  "weekly-limit", "context-window-size", "approval-mode", "fast-mode",
                  "thread-title"]
        self.config.write_text(
            'daemon_auto_start = false\n'
            '[tui]\n'
            'status_line = [\n' + "".join(f'  "{item}",\n' for item in custom) + ']\n'
            'status_line_use_colors = false\n'
            'notifications = false\n'
            '\n[[mcp_servers.fixture]]\n'
            'command = "keep-this"\n',
            encoding="utf-8",
        )

        result = self.apply_config()
        self.assertEqual(result.returncode, 0, result.stderr)
        parsed = tomllib.loads(self.config.read_text(encoding="utf-8"))
        self.assertEqual(parsed["tui"]["status_line"], ["thread-id", *custom])
        self.assertIs(parsed["tui"]["status_line_use_colors"], False)
        self.assertIs(parsed["tui"]["notifications"], False)
        self.assertIs(parsed["daemon_auto_start"], False)
        self.assertEqual(parsed["mcp_servers"]["fixture"][0]["command"], "keep-this")

    def test_symlinked_config_keeps_link_and_updates_target(self):
        target = self.root / "shared" / "config.toml"
        target.parent.mkdir()
        original = ('model = "preserve"\n[tui]\n'
                    'status_line = ["project-name", "thread-id", "custom"]\n'
                    'status_line_use_colors = false\n').encode()
        target.write_bytes(original)
        link_target = os.path.relpath(target, self.codex_home)
        self.config.symlink_to(link_target)

        first = self.apply_config()
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertTrue(self.config.is_symlink())
        self.assertEqual(os.readlink(self.config), link_target)
        self.assertEqual((self.codex_home / "config.toml.pre-harness-tui").read_bytes(), original)
        parsed = tomllib.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(parsed["model"], "preserve")
        self.assertEqual(parsed["tui"]["status_line"],
                         ["thread-id", "project-name", "custom"])
        self.assertIs(parsed["tui"]["status_line_use_colors"], False)
        once = target.read_bytes()

        second = self.apply_config()
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn("changed=no", second.stdout)
        self.assertEqual(target.read_bytes(), once)
        self.assertTrue(self.config.is_symlink())
        self.assertEqual(os.readlink(self.config), link_target)

    def test_existing_thread_id_is_not_duplicated_and_second_apply_is_noop(self):
        self.config.write_text(
            'daemon_auto_start = false\n[tui]\n'
            'status_line = ["thread-id", "custom-item"]\n'
            'status_line_use_colors = false\n',
            encoding="utf-8",
        )
        first = self.apply_config()
        self.assertEqual(first.returncode, 0, first.stderr)
        first_text = self.config.read_text(encoding="utf-8")
        second = self.apply_config()
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn("changed=no", second.stdout)
        self.assertEqual(self.config.read_text(encoding="utf-8"), first_text)
        self.assertEqual(tomllib.loads(first_text)["tui"]["status_line"],
                         ["thread-id", "custom-item"])

    def test_new_config_uses_managed_defaults_with_thread_id_first(self):
        result = self.apply_config()
        self.assertEqual(result.returncode, 0, result.stderr)
        defaults = tomllib.loads(FRAGMENT.read_text(encoding="utf-8"))["tui"]
        applied = tomllib.loads(self.config.read_text(encoding="utf-8"))["tui"]
        self.assertEqual(applied, defaults)
        self.assertEqual(applied["status_line"][0], "thread-id")

    def test_thread_id_moves_first_and_other_items_keep_order(self):
        for items in (("project-name", "thread-title", "custom-item", "thread-id"),
                      ("project-name", "thread-id", "thread-title", "custom-item"),
                      ("project-name", "thread-title", "custom-item", "thread-id", "thread-id")):
            with self.subTest(items=items):
                self.config.write_text('[tui]\nstatus_line = ' + repr(list(items)).replace("'", '"')
                                       + '\nstatus_line_use_colors = false\n')
                result = self.apply_config()
                self.assertEqual(result.returncode, 0, result.stderr)
                applied = tomllib.loads(self.config.read_text())["tui"]
                self.assertEqual(applied["status_line"],
                                 ["thread-id"] + [item for item in items if item != "thread-id"])
                self.assertIs(applied["status_line_use_colors"], False)

    def test_explicit_empty_and_invalid_config_are_handled_without_loss(self):
        self.config.write_text('[tui]\nstatus_line = []\nstatus_line_use_colors = false\n')
        result = self.apply_config()
        self.assertEqual(result.returncode, 0, result.stderr)
        parsed = tomllib.loads(self.config.read_text())["tui"]
        self.assertEqual(parsed["status_line"], ["thread-id"])
        self.assertIs(parsed["status_line_use_colors"], False)

        for invalid in ("[tui\nstatus_line = [\"custom\"]\n", "[tui]\nstatus_line = 7\n"):
            with self.subTest(invalid=invalid):
                before = invalid.encode()
                self.config.write_bytes(before)
                result = self.apply_config()
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.config.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
